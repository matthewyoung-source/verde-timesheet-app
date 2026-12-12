import os
import secrets
from datetime import datetime, date, timedelta

from flask import (
    Blueprint, render_template, redirect, url_for, request, flash, current_app, abort,
    send_from_directory, send_file,
)
from flask_login import login_required, current_user
from sqlalchemy import func

from extensions import db
from models import User, Client, Assignment, WeeklyPacket, TimesheetEntry, Expense, WeekSubmission, JobRun, ContractorPayment, BillingLine
from werkzeug.utils import secure_filename
from utils import week_bounds, business_today
import billing
import packets
import xero_integration

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def _require_admin():
    if not current_user.is_admin():
        abort(403)


def _generate_temp_password():
    # Words-and-digits so Matthew can read it aloud/text it easily, e.g. "amber-plank-8341".
    words = ["amber", "cedar", "plank", "ridge", "delta", "birch", "quartz", "meadow", "harbor", "cinder"]
    return f"{secrets.choice(words)}-{secrets.choice(words)}-{secrets.randbelow(9000) + 1000}"


@admin_bp.route("/run-packets", methods=["POST"])
@login_required
def run_packets_now():
    """Build this week's packets right now instead of waiting for Sunday
    night. Safe to press twice: weeks that already have a packet are skipped."""
    _require_admin()
    from scheduler_jobs import run_packets
    week_of = None
    raw = (request.form.get("week_of") or "").strip()
    if raw:
        try:
            week_of = date.fromisoformat(raw)
        except ValueError:
            flash("That week date wasn't recognised.", "error")
            return redirect(url_for("admin.dashboard"))
    result = run_packets(current_app._get_current_object(), source="manual", week_of=week_of)
    flash(("Packets built. " if result.ok else "Packet run had problems: ") + result.message, "success" if result.ok else "error")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/")
@login_required
def dashboard():
    _require_admin()
    today = business_today()
    monday, sunday = week_bounds(today)
    recent_packets = WeeklyPacket.query.order_by(WeeklyPacket.week_start.desc(), WeeklyPacket.id.desc()).limit(8).all()
    pending_packets = (
        WeeklyPacket.query.filter_by(approval_status="pending")
        .order_by(WeeklyPacket.week_start.desc()).all()
    )
    contractors = User.query.filter_by(role="contractor").order_by(User.name).all()
    xero_connected = xero_integration.is_connected()
    last_packets = JobRun.latest_finished("weekly_packets")
    last_reminder = JobRun.latest_finished("daily_reminder")

    # Who has logged what this week, one row per active assignment.
    days = [monday + timedelta(days=i) for i in range(7)]
    submitted = {
        s.assignment_id: s for s in WeekSubmission.query.filter_by(week_start=monday).all()
    }
    week_rows = []
    for a in Assignment.query.filter_by(active=True).all():
        entries = a.timesheet_entries.filter(
            TimesheetEntry.work_date >= monday, TimesheetEntry.work_date <= sunday
        ).all()
        by_day = {e.work_date: float(e.hours or 0) for e in entries}
        expenses = a.expenses.filter(
            Expense.expense_date >= monday, Expense.expense_date <= sunday
        ).all()
        week_rows.append({
            "assignment": a,
            "hours": round(sum(by_day.values()), 2),
            "days": [(d, by_day.get(d)) for d in days],
            "expense_count": len(expenses),
            "expense_total": round(sum(float(x.amount or 0) for x in expenses), 2),
            "unconfirmed": sum(1 for x in expenses if not x.is_amount_confirmed),
            "submitted": submitted.get(a.id),
            "last_logged": max((e.work_date for e in entries), default=None),
        })
    week_rows.sort(key=lambda r: (r["assignment"].contractor.name, r["assignment"].client.name))
    expenses_this_week = round(sum(r["expense_total"] for r in week_rows), 2)

    # Live money view of the week so far: what it will bill, what it costs,
    # and the margin. Assignments without a pay rate can't be costed yet.
    billed_this_week = cost_this_week = 0.0
    uncosted = 0
    for r in week_rows:
        if not r["hours"] and not r["expense_count"]:
            continue
        a = r["assignment"]
        fig = billing.compute_week(
            a,
            a.timesheet_entries.filter(TimesheetEntry.work_date >= monday, TimesheetEntry.work_date <= sunday).all(),
            a.expenses.filter(Expense.expense_date >= monday, Expense.expense_date <= sunday).all(),
            billing_lines=packets.week_lines(a, monday, sunday),
        )
        r["billed"] = fig["invoice_total"]
        r["margin"] = fig["margin"]
        billed_this_week += fig["invoice_total"]
        if fig["contractor_cost"] is None:
            uncosted += 1
        else:
            cost_this_week += fig["contractor_cost"]
    margin_this_week = round(billed_this_week - cost_this_week, 2) if not uncosted else None
    margin_pct_this_week = round(margin_this_week / billed_this_week * 100, 1) if margin_this_week is not None and billed_this_week else None

    active_contractor_count = User.query.filter_by(role="contractor", active=True).count()
    active_assignment_count = Assignment.query.filter_by(active=True).count()
    pending_approval_count = WeeklyPacket.query.filter_by(approval_status="pending").count()
    hours_this_week = (
        db.session.query(func.coalesce(func.sum(TimesheetEntry.hours), 0))
        .filter(TimesheetEntry.work_date >= monday, TimesheetEntry.work_date <= sunday)
        .scalar()
    )

    return render_template(
        "admin_dashboard.html",
        last_packets=last_packets, last_reminder=last_reminder,
        billed_this_week=round(billed_this_week, 2), margin_this_week=margin_this_week,
        margin_pct_this_week=margin_pct_this_week, uncosted=uncosted,
        contractors=contractors,
        recent_packets=recent_packets,
        pending_packets=pending_packets,
        week_rows=week_rows,
        expenses_this_week=expenses_this_week,
        today=today,
        monday=monday,
        sunday=sunday,
        xero_connected=xero_connected,
        active_contractor_count=active_contractor_count,
        active_assignment_count=active_assignment_count,
        pending_approval_count=pending_approval_count,
        hours_this_week=hours_this_week,
    )


@admin_bp.route("/packets")
@login_required
def packets_list():
    """Every weekly packet, newest first, filterable by approval status."""
    _require_admin()
    status = request.args.get("status", "all")
    contractor_id = request.args.get("contractor", type=int)
    q = WeeklyPacket.query.join(Assignment, WeeklyPacket.assignment_id == Assignment.id)
    if status == "pending":
        q = q.filter(WeeklyPacket.approval_status == "pending")
    elif status == "approved":
        q = q.filter(WeeklyPacket.approval_status == "approved")
    elif status == "xero_failed":
        q = q.filter(WeeklyPacket.xero_invoice_status == "failed")
    if contractor_id:
        q = q.filter(Assignment.contractor_id == contractor_id)
    rows = q.order_by(WeeklyPacket.week_start.desc(), WeeklyPacket.id.desc()).limit(200).all()

    counts = {
        "all": WeeklyPacket.query.count(),
        "pending": WeeklyPacket.query.filter_by(approval_status="pending").count(),
        "approved": WeeklyPacket.query.filter_by(approval_status="approved").count(),
        "xero_failed": WeeklyPacket.query.filter_by(xero_invoice_status="failed").count(),
    }
    contractors = User.query.filter_by(role="contractor").order_by(User.name).all()
    return render_template(
        "admin_packets.html", packets=rows, status=status, counts=counts,
        contractors=contractors, selected_contractor=contractor_id,
    )


@admin_bp.route("/contractors", methods=["GET", "POST"])
@login_required
def contractors():
    _require_admin()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "").strip()

        if not name or not email or not password:
            flash("Name, email, and a starting password are required.", "error")
        elif User.query.filter_by(email=email).first():
            flash("A user with that email already exists.", "error")
        else:
            user = User(name=name, email=email, role="contractor")
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            flash(f"Added contractor {name}.", "success")
        return redirect(url_for("admin.contractors"))

    all_contractors = User.query.filter_by(role="contractor").order_by(User.name).all()
    clients = Client.query.filter_by(active=True).order_by(Client.name).all()
    return render_template("admin_contractors.html", contractors=all_contractors, clients=clients)


@admin_bp.route("/contractors/<int:user_id>")
@login_required
def contractor_detail(user_id):
    """One contractor: this week's hours day by day, what it will bill,
    what it costs and the margin, per assignment, plus every past packet.
    ?week=YYYY-MM-DD (a Monday) looks at another week."""
    _require_admin()
    c = User.query.get_or_404(user_id)
    if c.role != "contractor":
        abort(404)
    today = business_today()
    week_arg = request.args.get("week")
    try:
        anchor = date.fromisoformat(week_arg) if week_arg else today
    except ValueError:
        anchor = today
    monday, sunday = week_bounds(anchor)
    days = [monday + timedelta(days=i) for i in range(7)]
    submitted = {s.assignment_id: s for s in WeekSubmission.query.filter_by(week_start=monday).all()}
    packets_this_week = {p.assignment_id: p for p in WeeklyPacket.query.filter_by(week_start=monday).all()}

    week_rows = []
    week_hours = week_billed = week_cost = 0.0
    uncosted = 0
    for a in c.assignments.order_by(Assignment.active.desc(), Assignment.start_date.desc()).all():
        entries = a.timesheet_entries.filter(
            TimesheetEntry.work_date >= monday, TimesheetEntry.work_date <= sunday
        ).order_by(TimesheetEntry.work_date).all()
        expenses = a.expenses.filter(
            Expense.expense_date >= monday, Expense.expense_date <= sunday
        ).order_by(Expense.expense_date).all()
        if not a.active and not entries and not expenses:
            continue  # ended assignment with nothing this week
        by_day = {}
        for e in entries:
            by_day[e.work_date] = by_day.get(e.work_date, 0.0) + float(e.hours or 0)
        fig = billing.compute_week(a, entries, expenses, billing_lines=packets.week_lines(a, monday, sunday))
        week_hours += fig["total_hours"]
        week_billed += fig["invoice_total"]
        if fig["contractor_cost"] is None:
            uncosted += 1
        else:
            week_cost += fig["contractor_cost"]
        week_rows.append({
            "assignment": a,
            "days": [(d, by_day.get(d)) for d in days],
            "entries": entries,
            "expenses": expenses,
            "fig": fig,
            "submitted": submitted.get(a.id),
            "packet": packets_this_week.get(a.id),
            "unconfirmed": sum(1 for x in expenses if not x.is_amount_confirmed),
        })
    week_margin = round(week_billed - week_cost, 2) if not uncosted else None
    week_margin_pct = round(week_margin / week_billed * 100, 1) if week_margin is not None and week_billed else None

    history = (
        WeeklyPacket.query.join(Assignment, WeeklyPacket.assignment_id == Assignment.id)
        .filter(Assignment.contractor_id == c.id)
        .order_by(WeeklyPacket.week_start.desc(), WeeklyPacket.id.desc()).all()
    )
    hist_hours = round(sum(float(p.total_hours or 0) for p in history), 2)
    hist_billed = round(sum(float(p.invoice_total or 0) for p in history), 2)
    costed = [p for p in history if p.contractor_cost is not None]
    hist_cost = round(sum(float(p.contractor_cost or 0) for p in costed), 2)
    hist_margin = round(sum(float(p.invoice_total or 0) - float(p.contractor_cost or 0) for p in costed), 2) if costed else None
    hist_margin_pct = None
    if hist_margin is not None:
        billed_costed = sum(float(p.invoice_total or 0) for p in costed)
        hist_margin_pct = round(hist_margin / billed_costed * 100, 1) if billed_costed else None

    return render_template(
        "admin_contractor_detail.html",
        c=c, today=today, monday=monday, sunday=sunday, days=days,
        prev_week=monday - timedelta(days=7), next_week=monday + timedelta(days=7),
        is_current_week=(monday == week_bounds(today)[0]),
        week_rows=week_rows, week_hours=round(week_hours, 2), week_billed=round(week_billed, 2),
        week_cost=round(week_cost, 2), week_margin=week_margin, week_margin_pct=week_margin_pct, uncosted=uncosted,
        history=history, hist_hours=hist_hours, hist_billed=hist_billed, hist_cost=hist_cost,
        hist_margin=hist_margin, hist_margin_pct=hist_margin_pct, uncosted_history=len(history) - len(costed),
        payments=ContractorPayment.query.filter_by(contractor_id=c.id)
        .order_by(ContractorPayment.paid_on.desc(), ContractorPayment.id.desc()).all(),
    )


@admin_bp.route("/contractors/<int:user_id>/payments", methods=["POST"])
@login_required
def add_payment(user_id):
    """File a payment receipt PDF on the contractor's Payments page. Only do
    this once the payment has actually gone out."""
    _require_admin()
    c = User.query.get_or_404(user_id)
    f = request.files.get("pdf")
    try:
        paid_on = date.fromisoformat(request.form.get("paid_on", ""))
        amount = round(float(request.form.get("amount", "")), 2)
    except ValueError:
        flash("Payment date and amount are required.", "error")
        return redirect(url_for("admin.contractor_detail", user_id=c.id))
    ref = (request.form.get("receipt_ref") or "").strip()[:80]
    data = f.read() if f else b""
    if not ref or not data.startswith(b"%PDF"):
        flash("Attach the receipt PDF and give it its receipt number.", "error")
        return redirect(url_for("admin.contractor_detail", user_id=c.id))
    p = ContractorPayment.query.filter_by(receipt_ref=ref).first() or ContractorPayment(receipt_ref=ref)
    p.contractor_id, p.paid_on, p.amount = c.id, paid_on, amount
    p.period = (request.form.get("period") or "").strip()[:200] or None
    p.pdf_filename, p.pdf_data = secure_filename(f.filename) or f"{ref}.pdf", data
    db.session.add(p)
    db.session.commit()
    flash(f"Receipt {ref} added to {c.name}'s Payments page.", "success")
    return redirect(url_for("admin.contractor_detail", user_id=c.id))


@admin_bp.route("/payments/<int:payment_id>/delete", methods=["POST"])
@login_required
def delete_payment(payment_id):
    _require_admin()
    p = ContractorPayment.query.get_or_404(payment_id)
    uid = p.contractor_id
    db.session.delete(p)
    db.session.commit()
    flash("Receipt removed from the contractor's Payments page.", "success")
    return redirect(url_for("admin.contractor_detail", user_id=uid))


@admin_bp.route("/clients", methods=["GET", "POST"])
@login_required
def clients():
    _require_admin()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        billing_email = request.form.get("billing_email", "").strip()
        if not name:
            flash("Client name is required.", "error")
        else:
            db.session.add(Client(name=name, billing_email=billing_email or None))
            db.session.commit()
            flash(f"Added client {name}.", "success")
        return redirect(url_for("admin.clients"))

    all_clients = Client.query.order_by(Client.name).all()
    return render_template("admin_clients.html", clients=all_clients)


@admin_bp.route("/assignments", methods=["POST"])
@login_required
def create_assignment():
    _require_admin()
    contractor_id = request.form.get("contractor_id")
    client_id = request.form.get("client_id")
    billing_rate = request.form.get("billing_rate", "").strip()
    role_title = request.form.get("role_title", "").strip()

    try:
        billing_rate_val = float(billing_rate)
    except ValueError:
        flash("Enter a valid billing rate.", "error")
        return redirect(url_for("admin.contractors"))

    assignment = Assignment(
        contractor_id=contractor_id,
        client_id=client_id,
        billing_rate=billing_rate_val,
        role_title=role_title or None,
    )
    _apply_billing_fields(assignment, request.form)
    db.session.add(assignment)
    db.session.commit()
    flash("Assignment and billing details saved.", "success")
    return redirect(url_for("admin.contractors"))


def _money_or_none(raw):
    raw = (raw or "").strip()
    if raw == "":
        return None
    return float(raw)


def _apply_billing_fields(assignment, form):
    """Reads the invoicing fields shared by the add and edit assignment forms."""
    try:
        assignment.overtime_rate = _money_or_none(form.get("overtime_rate"))
        assignment.pay_rate = _money_or_none(form.get("pay_rate"))
        assignment.overtime_pay_rate = _money_or_none(form.get("overtime_pay_rate"))
        assignment.per_diem_bill_rate = _money_or_none(form.get("per_diem_bill_rate"))
        assignment.per_diem_contractor_rate = _money_or_none(form.get("per_diem_contractor_rate"))
        days = (form.get("per_diem_days") or "").strip()
        assignment.per_diem_days = int(days) if days != "" else 7
        brk = (form.get("daily_break_hours") or "").strip()
        assignment.daily_break_hours = float(brk) if brk != "" else 0
    except ValueError:
        pass  # leave whatever was there; the field-level checks on the form stop most of this
    assignment.po_number = (form.get("po_number") or "").strip() or None
    assignment.invoice_reference_prefix = (form.get("invoice_reference_prefix") or "").strip() or None


@admin_bp.route("/assignments/<int:assignment_id>/billing", methods=["POST"])
@login_required
def update_billing(assignment_id):
    _require_admin()
    assignment = Assignment.query.get_or_404(assignment_id)
    billing_rate = request.form.get("billing_rate", "").strip()
    try:
        if billing_rate:
            assignment.billing_rate = float(billing_rate)
    except ValueError:
        flash("Enter a valid billing rate.", "error")
        return redirect(url_for("admin.contractors"))
    _apply_billing_fields(assignment, request.form)
    db.session.commit()
    flash(f"Billing details updated for {assignment.contractor.name} at {assignment.client.name}.", "success")
    return redirect(url_for("admin.contractors"))


@admin_bp.route("/assignments/<int:assignment_id>/rate", methods=["POST"])
@login_required
def update_rate(assignment_id):
    _require_admin()
    assignment = Assignment.query.get_or_404(assignment_id)
    billing_rate = request.form.get("billing_rate", "").strip()
    try:
        assignment.billing_rate = float(billing_rate)
        db.session.commit()
        flash("Billing rate updated.", "success")
    except ValueError:
        flash("Enter a valid billing rate.", "error")
    return redirect(url_for("admin.contractors"))


@admin_bp.route("/users/<int:user_id>/reset-password", methods=["POST"])
@login_required
def reset_password(user_id):
    _require_admin()
    user = User.query.get_or_404(user_id)
    temp_password = _generate_temp_password()
    user.set_password(temp_password)
    db.session.commit()
    flash(f"New temporary password for {user.name}: {temp_password} (share this with them directly -- it won't be shown again).", "success")
    return redirect(request.referrer or url_for("admin.dashboard"))


@admin_bp.route("/contractors/<int:user_id>/delete", methods=["POST"])
@login_required
def delete_contractor(user_id):
    """Remove a contractor account and everything attached to it: assignments,
    hours, receipts (and the photo files), week submissions, packets (and the
    PDFs). Meant for test accounts and people who never started. Refused when
    any packet has already gone to Xero, because that invoice is a real
    financial record; end the assignment instead in that case."""
    _require_admin()
    user = User.query.get_or_404(user_id)
    if user.role != "contractor":
        flash("Only contractor accounts can be deleted here.", "error")
        return redirect(url_for("admin.contractors"))

    assignments = user.assignments.all()
    assignment_ids = [a.id for a in assignments]
    packets = (
        WeeklyPacket.query.filter(WeeklyPacket.assignment_id.in_(assignment_ids)).all()
        if assignment_ids else []
    )
    invoiced = [p for p in packets if p.xero_invoice_id]
    if invoiced:
        flash(
            f"{user.name} has {len(invoiced)} packet(s) already invoiced in Xero, so the account "
            "can't be deleted. End the assignment instead to stop further submissions.",
            "error",
        )
        return redirect(url_for("admin.contractors"))

    upload_dir = current_app.config["UPLOAD_FOLDER"]
    pdf_dir = current_app.config["PDF_FOLDER"]
    removed_files = 0
    if assignment_ids:
        for exp in Expense.query.filter(Expense.assignment_id.in_(assignment_ids)).all():
            path = os.path.join(upload_dir, exp.photo_filename or "")
            if exp.photo_filename and os.path.isfile(path):
                try:
                    os.remove(path)
                    removed_files += 1
                except OSError:
                    pass
            db.session.delete(exp)
        for packet in packets:
            path = os.path.join(pdf_dir, packet.pdf_filename or "")
            if packet.pdf_filename and os.path.isfile(path):
                try:
                    os.remove(path)
                    removed_files += 1
                except OSError:
                    pass
            db.session.delete(packet)
        TimesheetEntry.query.filter(TimesheetEntry.assignment_id.in_(assignment_ids)).delete(synchronize_session=False)
        BillingLine.query.filter(BillingLine.assignment_id.in_(assignment_ids)).delete(synchronize_session=False)
        WeekSubmission.query.filter(WeekSubmission.assignment_id.in_(assignment_ids)).delete(synchronize_session=False)
        for a in assignments:
            db.session.delete(a)

    name = user.name
    db.session.delete(user)
    db.session.commit()
    flash(
        f"Deleted {name}: {len(assignments)} assignment(s), {len(packets)} packet(s) and "
        f"{removed_files} file(s) removed.",
        "success",
    )
    return redirect(url_for("admin.contractors"))


@admin_bp.route("/assignments/<int:assignment_id>/end", methods=["POST"])
@login_required
def end_assignment(assignment_id):
    _require_admin()
    assignment = Assignment.query.get_or_404(assignment_id)
    assignment.active = False
    assignment.end_date = business_today()
    db.session.commit()
    flash(f"Ended {assignment.contractor.name}'s assignment with {assignment.client.name}.", "success")
    return redirect(url_for("admin.contractors"))


@admin_bp.route("/clients/<int:client_id>/toggle-approval", methods=["POST"])
@login_required
def toggle_client_approval(client_id):
    _require_admin()
    client = Client.query.get_or_404(client_id)
    client.requires_client_approval = not client.requires_client_approval
    db.session.commit()
    flash(
        f"Client sign-off {'enabled' if client.requires_client_approval else 'disabled'} for {client.name}.",
        "success",
    )
    return redirect(url_for("admin.clients"))


@admin_bp.route("/clients/<int:client_id>/contacts", methods=["POST"])
@login_required
def create_client_contact(client_id):
    _require_admin()
    client = Client.query.get_or_404(client_id)
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()

    if not name or not email:
        flash("Name and email are required for a client contact login.", "error")
    elif User.query.filter_by(email=email).first():
        flash("A user with that email already exists.", "error")
    else:
        temp_password = _generate_temp_password()
        contact = User(name=name, email=email, role="client", client_id=client.id)
        contact.set_password(temp_password)
        db.session.add(contact)
        db.session.commit()
        flash(f"Added client contact {name}. Temporary password: {temp_password}", "success")

    return redirect(url_for("admin.clients"))


@admin_bp.route("/packets/<int:packet_id>", methods=["GET", "POST"])
@login_required
def packet_detail(packet_id):
    _require_admin()
    packet = WeeklyPacket.query.get_or_404(packet_id)
    assignment = packet.assignment

    entries = assignment.timesheet_entries.filter(
        TimesheetEntry.work_date >= packet.week_start, TimesheetEntry.work_date <= packet.week_end
    ).order_by(TimesheetEntry.work_date).all()
    packet_expenses = assignment.expenses.filter(
        Expense.expense_date >= packet.week_start, Expense.expense_date <= packet.week_end
    ).order_by(Expense.expense_date).all()

    if request.method == "POST":
        action = request.form.get("action")

        removed = []
        for entry in entries:
            start_raw = request.form.get(f"start_{entry.id}", "").strip()
            end_raw = request.form.get(f"end_{entry.id}", "").strip()
            hours_raw = request.form.get(f"hours_{entry.id}", "").strip()
            # Admin cleared the day completely (no times, no hours or 0):
            # remove it so it doesn't print on the timesheet.
            if (f"start_{entry.id}" in request.form and not start_raw and not end_raw
                    and hours_raw in ("", "0", "0.0", "0.00")):
                db.session.delete(entry)
                removed.append(entry)
                continue
            start_t = _parse_time(start_raw)
            end_t = _parse_time(end_raw)
            if start_t and end_t:
                entry.start_time = start_t
                entry.end_time = end_t
                entry.hours = billing.hours_from_times(start_t, end_t, assignment.daily_break_hours)
            elif hours_raw:
                try:
                    entry.hours = float(hours_raw)
                except ValueError:
                    pass
            if f"notes_{entry.id}" in request.form:
                entry.notes = request.form.get(f"notes_{entry.id}", "").strip()[:300] or None

        if removed:
            entries = [e for e in entries if e not in removed]

        # Days with nothing logged yet (a weekend demob, a day the contractor
        # forgot): the admin can add them here, with a note for the PDF.
        logged_days = {e.work_date for e in entries}
        added = []
        for day in billing.week_days(packet.week_start):
            if day in logged_days:
                continue
            key = day.isoformat()
            start_t = _parse_time(request.form.get(f"new_start_{key}", "").strip())
            end_t = _parse_time(request.form.get(f"new_end_{key}", "").strip())
            hours_raw = request.form.get(f"new_hours_{key}", "").strip()
            notes = request.form.get(f"new_notes_{key}", "").strip()[:300] or None
            hours = None
            if start_t and end_t:
                hours = billing.hours_from_times(start_t, end_t, assignment.daily_break_hours)
            elif hours_raw:
                try:
                    hours = float(hours_raw)
                except ValueError:
                    hours = None
                start_t = end_t = None
            if hours is None or hours <= 0 or hours > 24:
                continue
            new_entry = TimesheetEntry(
                assignment_id=assignment.id, work_date=day, hours=hours,
                start_time=start_t, end_time=end_t, notes=notes,
            )
            db.session.add(new_entry)
            added.append(new_entry)
        if added:
            entries = sorted(entries + added, key=lambda e: e.work_date)

        # Receipts the admin removed (ticked "Remove") or re-dated. A receipt
        # removed here is deleted from the week (the photo file stays on disk);
        # a receipt re-dated outside this week moves to that week's packet.
        kept_expenses = []
        for exp in packet_expenses:
            if request.form.get(f"remove_{exp.id}"):
                db.session.delete(exp)
                continue
            date_raw = request.form.get(f"date_{exp.id}", "").strip()
            if date_raw:
                try:
                    new_date = datetime.strptime(date_raw, "%Y-%m-%d").date()
                except ValueError:
                    new_date = None
                if new_date and new_date != exp.expense_date:
                    exp.expense_date = new_date
                    if not (packet.week_start <= new_date <= packet.week_end):
                        continue  # moved to another week: out of this packet
            kept_expenses.append(exp)
        packet_expenses = sorted(kept_expenses, key=lambda x: x.expense_date)

        for exp in packet_expenses:
            amount_raw = request.form.get(f"amount_{exp.id}", "").strip()
            if amount_raw:
                try:
                    exp.amount = float(amount_raw)
                except ValueError:
                    pass
            category = request.form.get(f"category_{exp.id}", "").strip()
            if category:
                exp.category = category

        _save_billing_lines(packet, request.form)

        per_diem_raw = request.form.get("per_diem_days", "").strip()
        per_diem_days = None
        if per_diem_raw != "":
            try:
                per_diem_days = max(0, min(7, int(per_diem_raw)))
            except ValueError:
                per_diem_days = None

        packets.regenerate_packet(packet, entries, packet_expenses, per_diem_days=per_diem_days)

        if action == "approve":
            packet.approval_status = "approved"
            packet.approved_at = datetime.utcnow()
            xero_result = packets.approve_in_xero(packet)
            db.session.commit()
            if xero_result == "approved":
                flash("Packet approved and locked, and the invoice is approved in Xero.", "success")
            elif xero_result == "not_connected":
                flash("Packet approved and locked. No Xero invoice to approve for this week.", "warning")
            else:
                flash("Packet approved and locked, but Xero did not approve the invoice. Use Approve invoice in Xero to retry.", "warning")
        else:
            db.session.commit()
            flash("Packet updated and PDF regenerated.", "success")

        return redirect(url_for("admin.packet_detail", packet_id=packet.id))

    lines = packets.week_lines(assignment, packet.week_start, packet.week_end)
    figures = billing.compute_week(assignment, entries, packet_expenses, packet.per_diem_days, billing_lines=lines)

    return render_template(
        "admin_packet_detail.html",
        billing_lines=lines,
        line_kinds=BillingLine.KINDS,
        packet=packet,
        assignment=assignment,
        entries=entries,
        expenses=packet_expenses,
        figures=figures,
        categories=list(billing.EXPENSE_CATEGORIES.keys()),
        week_days=billing.week_days(packet.week_start),
    )


def _save_billing_lines(packet, form):
    """Admin-only billing lines on the packet screen: edit or remove the ones
    already on the week, and add one new line. Contractors never see these."""
    assignment = packet.assignment
    for line in packets.week_lines(assignment, packet.week_start, packet.week_end):
        if form.get(f"bl_remove_{line.id}"):
            db.session.delete(line)
            continue
        hours_raw = form.get(f"bl_hours_{line.id}", "").strip()
        if hours_raw:
            try:
                hours = float(hours_raw)
                if 0 < hours <= 24:
                    line.hours = hours
            except ValueError:
                pass
        kind = form.get(f"bl_kind_{line.id}", "").strip()
        if kind in BillingLine.KINDS:
            line.kind = kind
        if f"bl_note_{line.id}" in form:
            line.note = form.get(f"bl_note_{line.id}", "").strip()[:200] or None
        line.pay_contractor = bool(form.get(f"bl_paid_{line.id}"))

    hours_raw = form.get("bl_new_hours", "").strip()
    kind = form.get("bl_new_kind", "").strip()
    date_raw = form.get("bl_new_date", "").strip()
    if hours_raw and kind in BillingLine.KINDS and date_raw:
        try:
            hours = float(hours_raw)
            day = date.fromisoformat(date_raw)
        except ValueError:
            return
        if 0 < hours <= 24 and packet.week_start <= day <= packet.week_end:
            db.session.add(BillingLine(
                assignment_id=assignment.id, work_date=day, kind=kind, hours=hours,
                pay_contractor=bool(form.get("bl_new_paid")),
                note=form.get("bl_new_note", "").strip()[:200] or None,
            ))
    db.session.flush()


def _parse_time(raw):
    """'08:00' from an <input type=time> -> datetime.time, else None."""
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%H:%M").time()
    except ValueError:
        return None


@admin_bp.route("/packets/<int:packet_id>/approve-xero", methods=["POST"])
@login_required
def approve_packet_in_xero(packet_id):
    """Approve the Xero invoice for a packet that was approved in the app while
    its invoice was still a draft (or when the first attempt failed)."""
    _require_admin()
    packet = WeeklyPacket.query.get_or_404(packet_id)
    if packet.approval_status != "approved":
        flash("Approve the packet first; that approves the invoice in Xero as well.", "warning")
        return redirect(url_for("admin.packet_detail", packet_id=packet.id))
    result = packets.approve_in_xero(packet)
    db.session.commit()
    if result == "approved":
        flash("Invoice approved in Xero.", "success")
    elif result == "not_connected":
        flash("No Xero invoice is linked to this packet.", "warning")
    else:
        flash("Xero did not approve the invoice. Check it in Xero and try again.", "danger")
    return redirect(url_for("admin.packet_detail", packet_id=packet.id))


@admin_bp.route("/packets/<int:packet_id>/regenerate", methods=["POST"])
@login_required
def regenerate_packet_now(packet_id):
    """Rebuild a packet's PDF (and Xero draft) without changing any figures --
    handy after updating a logo or assignment billing details."""
    _require_admin()
    packet = WeeklyPacket.query.get_or_404(packet_id)
    entries, expenses = packets.week_rows(packet.assignment, packet.week_start, packet.week_end)
    packets.regenerate_packet(packet, entries, expenses, per_diem_days=packet.per_diem_days)
    db.session.commit()
    flash("PDF regenerated.", "success")
    return redirect(url_for("admin.packet_detail", packet_id=packet.id))


@admin_bp.route("/assignments/<int:assignment_id>/generate-now", methods=["POST"])
@login_required
def generate_packet_now(assignment_id):
    """Build this week's packet on demand instead of waiting for Sunday night."""
    _require_admin()
    assignment = Assignment.query.get_or_404(assignment_id)
    monday, sunday = week_bounds()
    existing = WeeklyPacket.query.filter_by(assignment_id=assignment.id, week_start=monday).first()
    if existing:
        flash("This week's packet already exists -- open it to regenerate.", "error")
        return redirect(url_for("admin.packet_detail", packet_id=existing.id))
    entries, expenses = packets.week_rows(assignment, monday, sunday)
    if not entries and not expenses and not packets.week_lines(assignment, monday, sunday):
        flash("Nothing logged this week yet for that assignment.", "error")
        return redirect(url_for("admin.contractors"))
    packet = packets.create_packet(assignment, monday, sunday)
    db.session.commit()
    flash("Packet generated.", "success")
    return redirect(url_for("admin.packet_detail", packet_id=packet.id))


@admin_bp.route("/assignments/<int:assignment_id>/start-packet", methods=["POST"])
@login_required
def start_packet_for_week(assignment_id):
    """Admin only: open a packet for a week the contractor logged nothing in
    (e.g. hours confirmed from the client's own records), so the days can be
    filled in on the packet screen. Never overwrites an existing packet."""
    _require_admin()
    assignment = Assignment.query.get_or_404(assignment_id)
    raw = (request.form.get("week_of") or "").strip()
    try:
        week_of = date.fromisoformat(raw) if raw else business_today()
    except ValueError:
        flash("That week date wasn't recognised.", "error")
        return redirect(url_for("admin.dashboard"))
    monday, sunday = week_bounds(week_of)
    existing = WeeklyPacket.query.filter_by(assignment_id=assignment.id, week_start=monday).first()
    if existing:
        flash("That week already has a packet -- opened it for you.", "error")
        return redirect(url_for("admin.packet_detail", packet_id=existing.id))
    packet = packets.create_packet(assignment, monday, sunday)
    db.session.commit()
    flash("Empty packet started. Fill in the days below, then save.", "success")
    return redirect(url_for("admin.packet_detail", packet_id=packet.id))


@admin_bp.route("/reports")
@login_required
def reports():
    _require_admin()

    _backfill_packet_money()

    client_stats = (
        db.session.query(
            Client.name,
            func.coalesce(func.sum(WeeklyPacket.total_hours), 0),
            func.coalesce(func.sum(WeeklyPacket.total_expenses), 0),
            func.coalesce(func.sum(WeeklyPacket.total_hours * Assignment.billing_rate), 0),
            func.coalesce(func.sum(WeeklyPacket.invoice_total), 0),
            func.sum(WeeklyPacket.contractor_cost),
            func.count(WeeklyPacket.id),
            func.count(WeeklyPacket.contractor_cost),
        )
        .join(Assignment, Assignment.client_id == Client.id)
        .join(WeeklyPacket, WeeklyPacket.assignment_id == Assignment.id)
        .group_by(Client.name)
        .order_by(Client.name)
        .all()
    )

    # "Billed" = hours x the client billing rate. There's no separate
    # contractor pay-rate field in this app, so this is what clients are
    # billed for the contractor's time, not what the contractor is paid.
    contractor_stats = (
        db.session.query(
            User.name,
            func.coalesce(func.sum(WeeklyPacket.total_hours), 0),
            func.coalesce(func.sum(WeeklyPacket.total_hours * Assignment.billing_rate), 0),
            func.coalesce(func.sum(WeeklyPacket.invoice_total), 0),
            func.sum(WeeklyPacket.contractor_cost),
            func.count(WeeklyPacket.id),
            func.count(WeeklyPacket.contractor_cost),
        )
        .join(Assignment, Assignment.contractor_id == User.id)
        .join(WeeklyPacket, WeeklyPacket.assignment_id == Assignment.id)
        .group_by(User.name)
        .order_by(User.name)
        .all()
    )

    status_counts = dict(
        db.session.query(WeeklyPacket.approval_status, func.count(WeeklyPacket.id))
        .group_by(WeeklyPacket.approval_status)
        .all()
    )
    client_approval_counts = dict(
        db.session.query(WeeklyPacket.client_approval_status, func.count(WeeklyPacket.id))
        .group_by(WeeklyPacket.client_approval_status)
        .all()
    )

    pending_packets = (
        WeeklyPacket.query.filter_by(approval_status="pending")
        .order_by(WeeklyPacket.week_start.desc())
        .all()
    )

    total_invoiced = float(sum(row[4] for row in client_stats) or 0)
    total_cost = float(sum((row[5] or 0) for row in client_stats) or 0)
    all_costed = all(row[6] == row[7] for row in client_stats)
    total_margin = round(total_invoiced - total_cost, 2) if (client_stats and all_costed) else None

    return render_template(
        "admin_reports.html",
        total_invoiced=total_invoiced, total_margin=total_margin,
        client_stats=client_stats,
        contractor_stats=contractor_stats,
        status_counts=status_counts,
        client_approval_counts=client_approval_counts,
        pending_packets=pending_packets,
    )


def _backfill_packet_money():
    """Packets generated before invoice_total / contractor_cost existed get
    them worked out from the same figures the PDF used, so Reports covers
    history too. Cheap: only touches packets that are missing a value."""
    todo = [
        pk for pk in WeeklyPacket.query.filter(
            (WeeklyPacket.invoice_total.is_(None)) | (WeeklyPacket.contractor_cost.is_(None))
        ).all()
        if pk.invoice_total is None or pk.assignment.pay_rate is not None
    ]
    for packet in todo:
        entries, expenses = packets.week_rows(packet.assignment, packet.week_start, packet.week_end)
        fig = billing.compute_week(packet.assignment, entries, expenses, per_diem_days=packet.per_diem_days,
                                   billing_lines=packets.week_lines(packet.assignment, packet.week_start, packet.week_end))
        packet.invoice_total = fig["invoice_total"]
        packet.contractor_cost = fig["contractor_cost"]
    if todo:
        db.session.commit()


@admin_bp.route("/backup.zip")
@login_required
def backup():
    """One zip with everything: every receipt photo, every packet PDF, and
    all the data as JSON (no password hashes). Kept outside Render so a
    lost disk is an inconvenience, not a disaster."""
    _require_admin()
    import io
    import json
    import zipfile
    from datetime import datetime as _dt, date as _date
    from decimal import Decimal
    from flask import send_file
    from models import Client as _Client, JobRun as _JobRun

    def plain(obj):
        out = {}
        for col in obj.__table__.columns:
            v = getattr(obj, col.name)
            if isinstance(v, (_dt, _date)):
                v = v.isoformat()
            elif isinstance(v, Decimal):
                v = float(v)
            elif hasattr(v, "isoformat"):
                v = v.isoformat()
            out[col.name] = v
        return out

    tables = [User, _Client, Assignment, TimesheetEntry, BillingLine, Expense, WeeklyPacket, WeekSubmission, _JobRun]
    payload = {"exported_at": _dt.utcnow().isoformat() + "Z", "tables": {}}
    for model in tables:
        rows = [plain(r) for r in model.query.all()]
        if model is User:
            for r in rows:
                r.pop("password_hash", None)
        payload["tables"][model.__table__.name] = rows

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("data.json", json.dumps(payload, indent=1))
        for folder, prefix in ((current_app.config["UPLOAD_FOLDER"], "receipts"), (current_app.config["PDF_FOLDER"], "packets")):
            if not os.path.isdir(folder):
                continue
            for name in sorted(os.listdir(folder)):
                path = os.path.join(folder, name)
                if os.path.isfile(path):
                    z.write(path, f"{prefix}/{name}")
    buf.seek(0)
    stamp = business_today().strftime("%Y-%m-%d")
    return send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name=f"verde-timesheets-backup-{stamp}.zip")


@admin_bp.route("/packets/<int:packet_id>/download")
@login_required
def download_packet(packet_id):
    _require_admin()
    packet = WeeklyPacket.query.get_or_404(packet_id)
    if not packet.pdf_filename:
        abort(404)
    return send_from_directory(current_app.config["PDF_FOLDER"], packet.pdf_filename, as_attachment=True)


@admin_bp.route("/packets/<int:packet_id>/download-full")
@login_required
def download_full_packet(packet_id):
    """Invoice + timesheet + expenses + receipts as one PDF, ready to send."""
    _require_admin()
    packet = WeeklyPacket.query.get_or_404(packet_id)
    merged, invoice_included = packets.full_packet_pdf(packet)
    if merged is None:
        abort(404)
    if not invoice_included:
        flash("Xero invoice could not be fetched, so this download is the timesheet packet only.", "error")
    name = packet.pdf_filename.replace("timesheet_", "invoice_and_timesheet_", 1)
    return send_file(merged, mimetype="application/pdf", as_attachment=True, download_name=name)


@admin_bp.route("/xero/connect")
@login_required
def xero_connect():
    _require_admin()
    client_id = current_app.config["XERO_CLIENT_ID"]
    redirect_uri = current_app.config["XERO_REDIRECT_URI"]
    if not client_id:
        flash("Add XERO_CLIENT_ID and XERO_CLIENT_SECRET to the app's environment first (see README).", "error")
        return redirect(url_for("admin.dashboard"))
    url = xero_integration.build_authorize_url(client_id, redirect_uri, state="verde")
    return redirect(url)


@admin_bp.route("/xero/callback")
@login_required
def xero_callback():
    _require_admin()
    code = request.args.get("code")
    client_id = current_app.config["XERO_CLIENT_ID"]
    client_secret = current_app.config["XERO_CLIENT_SECRET"]
    redirect_uri = current_app.config["XERO_REDIRECT_URI"]

    if not code:
        flash("Xero did not return an authorization code.", "error")
        return redirect(url_for("admin.dashboard"))

    try:
        xero_integration.exchange_code_for_token(code, client_id, client_secret, redirect_uri)
        flash("Connected to Xero.", "success")
    except Exception as exc:
        flash(f"Could not connect to Xero: {exc}", "error")

    return redirect(url_for("admin.dashboard"))
