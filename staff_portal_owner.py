"""Staff Portal owner/admin edit permissions and booking updates."""

from __future__ import annotations

from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Tuple

from flask import abort, flash, g, redirect, request, url_for

import auth
import database as db
import job_status
import staff_job_times
from booking_times import duration_hours_from_times, normalize_time_input
from crew import active_crew_names, crew_storage_value, merge_crew_for_edit

STAFF_PORTAL_STATUS_OPTIONS: List[str] = [
    "Confirmed",
    "On Route",
    "In Progress",
    "Completed",
    "Invoiced",
    "Paid",
    "Cancelled",
]


def can_manage_staff_portal(user: Any) -> bool:
    """Owner/Admin may edit Staff Portal job fields and star points."""
    return auth.is_admin_user(user)


def owner_required(view: Callable) -> Callable:
    """Office login required; non-admin users receive HTTP 403."""

    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any):
        if g.get("user") is None:
            flash("Please log in to continue.", "error")
            return redirect(url_for("login", next=request.path))
        if not can_manage_staff_portal(g.user):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _row_value(row: Any, key: str, default: Any = "") -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _parse_callout_minutes(form: Any) -> Tuple[Optional[int], List[str]]:
    from callout_pricing import parse_callout_minutes_form

    return parse_callout_minutes_form(form)


def parse_owner_job_edit_form(
    form: Any, booking_row: Any
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    errors: List[str] = []
    start = normalize_time_input(form.get("start_time") if hasattr(form, "get") else "")
    finish = normalize_time_input(form.get("finish_time") if hasattr(form, "get") else "")

    status = job_status.validate(form.get("status") if hasattr(form, "get") else "")
    if status is None:
        errors.append("Invalid job status.")
    elif status not in STAFF_PORTAL_STATUS_OPTIONS:
        errors.append("Status is not allowed from Staff Portal.")

    crew_names = merge_crew_for_edit(_row_value(booking_row, "crew"), form)
    if not crew_names:
        errors.append("Select at least one crew member.")

    notes = str(form.get("notes") if hasattr(form, "get") else "").strip()
    callout_minutes, callout_errors = _parse_callout_minutes(form)
    if callout_errors:
        errors.extend(callout_errors)

    actual_start, actual_finish, minutes, actual_errors = (
        staff_job_times.parse_actual_times_from_form(form)
    )
    errors.extend(actual_errors)

    if errors or callout_minutes is None or status is None:
        return None, errors

    duration = duration_hours_from_times(start, finish)
    duration_hours = (
        str(duration) if duration is not None else str(_row_value(booking_row, "duration_hours"))
    )

    try:
        hourly_rate = float(_row_value(booking_row, "hourly_rate") or 0)
    except (TypeError, ValueError):
        hourly_rate = 0.0
    from callout_pricing import resolve_callout_fee

    callout_fee = resolve_callout_fee(
        hourly_rate,
        callout_minutes,
        override_fee=form.get("callout_fee_override") if hasattr(form, "get") else None,
    )

    return {
        "start_time": start,
        "finish_time": finish,
        "duration_hours": duration_hours,
        "crew_csv": crew_storage_value(crew_names),
        "status": status,
        "notes": notes,
        "callout_minutes": callout_minutes,
        "callout_fee": callout_fee,
        "actual_start": actual_start,
        "actual_finish": actual_finish,
        "actual_minutes": minutes,
    }, []


def _parse_staff_crew_times_form(
    form: Any,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    start = normalize_time_input(form.get("start_time") if hasattr(form, "get") else "")
    finish = normalize_time_input(form.get("finish_time") if hasattr(form, "get") else "")
    actual_start, actual_finish, _, actual_errors = (
        staff_job_times.parse_actual_times_from_form(form)
    )
    if actual_errors:
        return None, actual_errors
    extra_minutes, extra_errors = parse_extra_pay_form(form)
    if extra_errors:
        return None, extra_errors
    return {
        "start_time": start,
        "finish_time": finish,
        "actual_start_time": actual_start or "",
        "actual_finish_time": actual_finish or "",
        "extra_paid_minutes": extra_minutes or 0,
    }, []


def parse_extra_pay_form(form: Any, prefix: str = "") -> Tuple[Optional[int], List[str]]:
    """Extra Pay minutes from the Edit panel: <prefix>extra_pay_minutes (preset select) and
    <prefix>extra_pay_custom (typed minutes; wins when filled). Returns (None, []) when the
    form has no Extra Pay field at all (callers then keep the saved value).

    Older forms sent only extra_pay=1 (the +0.5hr checkbox): still read as 30 / 0.
    """
    get = form.get if hasattr(form, "get") else (lambda _k, _d=None: None)
    custom = str(get(prefix + "extra_pay_custom") or "").strip()
    chosen = get(prefix + "extra_pay_minutes")
    if custom or chosen is not None:
        raw = custom or str(chosen or "").strip() or "0"
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            try:
                as_float = float(raw)
            except (TypeError, ValueError):
                return None, ["Extra Pay must be a whole number of minutes."]
            if as_float != int(as_float):
                return None, ["Extra Pay must be a whole number of minutes."]
            minutes = int(as_float)
        if minutes < 0 or minutes > staff_job_times.MAX_EXTRA_PAID_MINUTES:
            return None, [
                "Extra Pay must be between 0 and {0} minutes.".format(
                    staff_job_times.MAX_EXTRA_PAID_MINUTES
                )
            ]
        return minutes, []
    if prefix:
        return None, []
    extra_raw = str(get("extra_pay") or "").strip()
    extra_on = extra_raw.lower() in (
        "1",
        "on",
        "true",
        "yes",
        str(staff_job_times.DEFAULT_EXTRA_PAID_MINUTES),
    )
    return (staff_job_times.DEFAULT_EXTRA_PAID_MINUTES if extra_on else 0), []


def _upsert_or_delete_crew_hours(
    booking_id: int,
    crew_id: int,
    *,
    start_time: str = "",
    finish_time: str = "",
    actual_start_time: str = "",
    actual_finish_time: str = "",
    extra_paid_minutes: int = 0,
) -> None:
    extra = staff_job_times.extra_paid_minutes(
        {"extra_paid_minutes": extra_paid_minutes}
    )
    has_times = bool(
        str(start_time or "").strip()
        or str(finish_time or "").strip()
        or str(actual_start_time or "").strip()
        or str(actual_finish_time or "").strip()
    )
    if not has_times and extra <= 0:
        db.delete_booking_crew_hours(booking_id, crew_id)
        return
    db.upsert_booking_crew_hours(
        booking_id,
        crew_id,
        start_time=start_time,
        finish_time=finish_time,
        actual_start_time=actual_start_time,
        actual_finish_time=actual_finish_time,
        extra_paid_minutes=extra,
    )


def save_staff_crew_job_edit(
    booking_id: int, crew_id: int, form: Any, booking_row: Any
) -> Tuple[bool, List[str]]:
    """Save Staff Portal times for one crew member only; booking times unchanged."""
    data, errors = _parse_staff_crew_times_form(form)
    if errors or data is None:
        return False, errors

    # With Additional Crew, "the job's time" for this person is the period(s) they worked.
    import work_periods

    member = db.get_crew_member(int(crew_id))
    if member is not None and booking_row is not None:
        booking_row = work_periods.booking_for_staff(dict(booking_row), str(dict(member).get("name") or ""))

    booking_start = normalize_time_input(_row_value(booking_row, "start_time"))
    booking_finish = normalize_time_input(_row_value(booking_row, "finish_time"))
    booking_actual_start = staff_job_times.parse_actual_clock(
        _row_value(booking_row, "actual_start_time")
    )
    booking_actual_finish = staff_job_times.parse_actual_clock(
        _row_value(booking_row, "actual_finish_time")
    )

    same_scheduled = (
        (data["start_time"] or booking_start) == booking_start
        and (data["finish_time"] or booking_finish) == booking_finish
    )
    same_actual = (
        (data["actual_start_time"] or booking_actual_start or "")
        == (booking_actual_start or "")
        and (data["actual_finish_time"] or booking_actual_finish or "")
        == (booking_actual_finish or "")
    )
    extra_minutes = int(data.get("extra_paid_minutes") or 0)
    if same_scheduled and same_actual:
        start_store = ""
        finish_store = ""
        actual_start_store = ""
        actual_finish_store = ""
    else:
        start_store = data["start_time"]
        finish_store = data["finish_time"]
        actual_start_store = data["actual_start_time"]
        actual_finish_store = data["actual_finish_time"]
    _upsert_or_delete_crew_hours(
        booking_id,
        crew_id,
        start_time=start_store,
        finish_time=finish_store,
        actual_start_time=actual_start_store,
        actual_finish_time=actual_finish_store,
        extra_paid_minutes=extra_minutes,
    )
    return True, []


def set_staff_extra_pay_minutes(booking_id: int, crew_id: int, minutes: int) -> bool:
    """Set (replace, never add to) one staff member's Extra Pay minutes for one job.

    Only booking_crew_hours.extra_paid_minutes changes: personal times, Actual Hours, the
    booking, the invoice and other staff are untouched. 0 removes it. Returns True when the
    stored value changed."""
    row = db.get_booking_crew_hours(booking_id, crew_id) or {}
    current = staff_job_times.extra_paid_minutes(row)
    minutes = max(0, int(minutes or 0))
    if minutes == current:
        return False
    _upsert_or_delete_crew_hours(
        booking_id,
        crew_id,
        start_time=str(row.get("start_time") or ""),
        finish_time=str(row.get("finish_time") or ""),
        actual_start_time=str(row.get("actual_start_time") or ""),
        actual_finish_time=str(row.get("actual_finish_time") or ""),
        extra_paid_minutes=minutes,
    )
    return True


def set_staff_extra_pay(booking_id: int, crew_id: int, enabled: bool) -> None:
    """Toggle Extra Pay +0.5hr for one staff member (older buttons). Booking times unchanged."""
    set_staff_extra_pay_minutes(
        booking_id, crew_id, staff_job_times.DEFAULT_EXTRA_PAID_MINUTES if enabled else 0
    )


def job_staff_roster(booking: Any) -> List[Dict[str, Any]]:
    """Everyone on the job (main + Additional crew) with crew id and saved Extra Pay minutes,
    for the owner's All Staff Edit panel. Names without a crew record are skipped."""
    import work_periods

    if isinstance(booking, int) or (isinstance(booking, str) and booking.isdigit()):
        loaded = db.get_booking(int(booking))
        booking = dict(loaded) if loaded is not None else None
    row = dict(booking) if booking is not None else {}
    names = work_periods.all_crew(row)
    if not names or not row.get("id"):
        return []
    cache = g.setdefault("_staff_roster_by_name", None) if _has_app_context() else None
    if cache is None:
        cache = {str(m["name"]): int(m["id"]) for m in db.list_crew_members(active_only=False)}
        if _has_app_context():
            g._staff_roster_by_name = cache
    out = []
    for name in names:
        crew_id = cache.get(name)
        if crew_id is None:
            continue
        hours = db.get_booking_crew_hours(int(row["id"]), crew_id) or {}
        out.append(
            {
                "crew_id": crew_id,
                "name": name,
                "extra_paid_minutes": staff_job_times.extra_paid_minutes(hours),
            }
        )
    return out


def _has_app_context() -> bool:
    from flask import has_app_context

    return has_app_context()


def _all_staff_extra_pay_plan(booking_id: int, form: Any) -> Tuple[List[str], List[Tuple[Dict[str, Any], int]]]:
    booking = db.get_booking(booking_id)
    roster = job_staff_roster(dict(booking)) if booking is not None else []
    planned = []
    for person in roster:
        minutes, errors = parse_extra_pay_form(form, prefix="extra_pay__{0}__".format(person["crew_id"]))
        if errors:
            return ["{0}: {1}".format(person["name"], errors[0])], []
        if minutes is not None:
            planned.append((person, minutes))
    return [], planned


def validate_all_staff_extra_pay(booking_id: int, form: Any) -> List[str]:
    """Check the All Staff Edit panel's per-staff Extra Pay fields before anything is saved."""
    return _all_staff_extra_pay_plan(booking_id, form)[0]


def apply_all_staff_extra_pay(booking_id: int, form: Any) -> Tuple[List[str], List[str]]:
    """All Staff Edit: per-staff fields extra_pay__<crew_id>__extra_pay_minutes / _custom.
    Only staff still on the job are written, only when their value changed; times, the
    booking and the invoice are not touched. Returns (errors, names changed)."""
    errors, planned = _all_staff_extra_pay_plan(booking_id, form)
    if errors:
        return errors, []
    changed = []
    for person, minutes in planned:
        if set_staff_extra_pay_minutes(booking_id, person["crew_id"], minutes):
            changed.append(person["name"])
    return [], changed


def reset_staff_crew_times_to_job(booking_id: int, crew_id: int) -> None:
    """Clear personal start/finish/actual; keep Extra Pay if set."""
    row = db.get_booking_crew_hours(booking_id, crew_id)
    extra = staff_job_times.extra_paid_minutes(row)
    _upsert_or_delete_crew_hours(
        booking_id,
        crew_id,
        start_time="",
        finish_time="",
        actual_start_time="",
        actual_finish_time="",
        extra_paid_minutes=extra,
    )


def clear_staff_crew_actual_times(booking_id: int, crew_id: int) -> None:
    row = db.get_booking_crew_hours(booking_id, crew_id)
    if row is None:
        return
    db.upsert_booking_crew_hours(
        booking_id,
        crew_id,
        start_time=str(row.get("start_time") or ""),
        finish_time=str(row.get("finish_time") or ""),
        actual_start_time="",
        actual_finish_time="",
        extra_paid_minutes=staff_job_times.extra_paid_minutes(row),
    )


def save_owner_job_edit(booking_id: int, form: Any) -> Tuple[bool, List[str]]:
    row = db.get_booking(booking_id)
    if row is None:
        return False, ["Booking not found."]

    data, errors = parse_owner_job_edit_form(form, row)
    if errors or data is None:
        return False, errors

    ok = db.update_booking(
        booking_id=booking_id,
        customer_name=str(_row_value(row, "customer_name")),
        phone=str(_row_value(row, "phone")),
        email=str(_row_value(row, "email")),
        pickup_address=str(_row_value(row, "pickup_address")),
        delivery_address=str(_row_value(row, "delivery_address")),
        move_date=str(_row_value(row, "move_date")),
        num_movers=int(_row_value(row, "num_movers") or 0),
        notes=data["notes"],
        start_time=data["start_time"],
        finish_time=data["finish_time"],
        duration_hours=data["duration_hours"],
        crew=data["crew_csv"],
        hourly_rate=float(_row_value(row, "hourly_rate") or 0),
        callout_fee=data["callout_fee"],
        callout_minutes=data.get("callout_minutes"),
        gst_enabled=int(_row_value(row, "gst_enabled") or 1),
        payment_status=str(_row_value(row, "payment_status") or "Unpaid"),
        invoice_status=str(_row_value(row, "invoice_status") or ""),
        status=data["status"],
    )
    if not ok:
        return False, ["Could not save booking."]

    db.save_booking_actual_times(
        booking_id,
        data["actual_start"],
        data["actual_finish"],
        data["actual_minutes"],
    )
    return True, []
