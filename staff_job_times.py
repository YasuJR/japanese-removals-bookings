"""Staff Portal hour calculations. Read-only — does not change booking saves.

Scheduled hours use start_time / finish_time, else duration_hours.
Actual hours prefer actual_start_time / actual_finish_time / actual_duration.
Completed / Invoiced / Paid jobs fall back to the saved booking start/finish
or duration_hours when dedicated actual_* columns are empty. Issued invoices
with confirmed labour times use the same start/finish (or billed duration when
times are absent). Quote schedules on un-invoiced jobs are never copied into
Actual.
"""

import re
from datetime import date, datetime, time as dt_time
from typing import Any, Dict, List, Optional, Tuple

import job_status
from booking_times import format_time_12h, normalize_time_input
from display_dates import normalize_move_date

DEFAULT_EXTRA_PAID_MINUTES = 30
# Extra Pay choices on the Staff Portal Edit panel (2026-12-16). Any whole number of
# minutes 0..MAX_EXTRA_PAID_MINUTES can also be typed in.
EXTRA_PAY_MINUTE_PRESETS = (0, 15, 30, 45, 60, 90, 120)
MAX_EXTRA_PAID_MINUTES = 600


def extra_pay_minute_options(current: Any = None) -> List[int]:
    """Presets, plus the saved value when it is not a preset (so it is never lost)."""
    options = list(EXTRA_PAY_MINUTE_PRESETS)
    try:
        value = int(current or 0)
    except (TypeError, ValueError):
        value = 0
    if value > 0 and value not in options:
        options.append(value)
        options.sort()
    return options


def extra_pay_option_label(minutes: int) -> str:
    if not minutes:
        return "None (0 min)"
    return "+{0} ({1} min)".format(format_hours_short(round(minutes / 60.0, 2)), int(minutes))

_CLOCK_12H = re.compile(
    r"(\d{1,2}):(\d{2})(?::\d{2})?\s*([AaPp]\.?[Mm]\.?)"
)


def _from_12h_clock(text: str) -> str:
    match = _CLOCK_12H.search(str(text or "").strip())
    if not match:
        return ""
    hour = int(match.group(1))
    minute = int(match.group(2))
    suffix = match.group(3).upper().replace(".", "")
    if hour < 1 or hour > 12 or minute > 59:
        return ""
    if suffix == "AM":
        hour = 0 if hour == 12 else hour
    else:
        hour = hour if hour == 12 else hour + 12
    return "{0:02d}:{1:02d}".format(hour, minute)


def parse_actual_clock(value: Any) -> str:
    """Normalize stored actual times to HH:MM.

    Accepts HH:MM, ISO datetimes, datetime/time values, and 12-hour
    strings such as 8:00 AM / 10:30 AM.
    """
    if isinstance(value, datetime):
        return "{0:02d}:{1:02d}".format(value.hour, value.minute)
    if isinstance(value, dt_time):
        return "{0:02d}:{1:02d}".format(value.hour, value.minute)
    text = str(value or "").strip()
    if not text:
        return ""
    from_12h = _from_12h_clock(text)
    if from_12h:
        return from_12h
    return normalize_time_input(text)


def format_actual_clock(value: Any) -> str:
    hm = parse_actual_clock(value)
    if not hm:
        return ""
    return format_time_12h(hm)


def format_worked_duration(minutes: Any) -> str:
    try:
        total = int(minutes)
    except (TypeError, ValueError):
        return ""
    if total < 0:
        total = 0
    hours, mins = divmod(total, 60)
    if hours and mins:
        return "{0}hr {1}min".format(hours, mins)
    if hours:
        return "{0}hr".format(hours)
    return "{0}min".format(mins)


def duration_hours_to_minutes(hours: Any) -> int:
    """Stored duration_hours to minutes. Does not use start/finish times."""
    if isinstance(hours, bool) or hours is None:
        return 0
    if isinstance(hours, (int, float)):
        value = float(hours)
    else:
        text = str(hours).strip()
        if not text:
            return 0
        text = re.sub(r"(?i)\s*h(?:ou)?rs?\s*$", "", text).strip()
        try:
            value = float(text)
        except (TypeError, ValueError):
            return 0
    if value <= 0:
        return 0
    minutes = int(round(value * 60.0))
    return minutes if minutes > 0 else 0


def format_hours_as_worked(hours: Any) -> str:
    """Convert decimal hours such as 2.5 / 5.75 / 4.0 / 2.5hr to 2hr 30min form."""
    minutes = duration_hours_to_minutes(hours)
    if minutes <= 0:
        return ""
    return format_worked_duration(minutes)


def format_weekly_worked(minutes: Any) -> str:
    """Hours and minutes for weekly/day totals. Never decimal hours."""
    try:
        total = int(minutes)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        return "0hr"
    return format_worked_duration(total)


def parse_actual_duration_minutes(value: Any) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    if minutes <= 0:
        return None
    return minutes


def extra_paid_minutes(source: Optional[Dict[str, Any]]) -> int:
    """Staff-only extra paid minutes from booking_crew_hours. Never from bookings."""
    if not source:
        return 0
    raw = source.get("extra_paid_minutes")
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        return 0
    return minutes if minutes > 0 else 0


def extra_paid_hours(source: Optional[Dict[str, Any]]) -> Optional[float]:
    minutes = extra_paid_minutes(source)
    if minutes <= 0:
        return None
    return round(minutes / 60.0, 2)


def booking_for_crew_member(
    booking: Dict[str, Any], crew_hours: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Overlay per-crew scheduled/actual times without changing the booking row."""
    merged = dict(booking)
    merged.pop("extra_paid_minutes", None)
    if not crew_hours:
        return merged
    for key in (
        "start_time",
        "finish_time",
        "actual_start_time",
        "actual_finish_time",
    ):
        value = str(crew_hours.get(key) or "").strip()
        if value:
            merged[key] = value
    extra_minutes = extra_paid_minutes(crew_hours)
    if extra_minutes > 0:
        merged["extra_paid_minutes"] = extra_minutes
    return merged


def _crew_hours_has_personal_schedule(crew_hours: Dict[str, Any]) -> bool:
    return bool(
        str(crew_hours.get("start_time") or "").strip()
        or str(crew_hours.get("finish_time") or "").strip()
    )


def get_staff_job_times(
    booking: Dict[str, Any],
    *,
    crew_id: Optional[int] = None,
    crew_hours: Optional[Dict[str, Any]] = None,
    crew_name: str = "",
) -> Dict[str, Any]:
    """Effective times for one staff member or booking-level (All Staff).

    Priority for individual staff (crew_id set):
      1. booking_crew_hours row for that crew_id only
      2. booking row for any field not overridden
    Never reads another crew member's override.

    With crew_name and a booking that has Additional Crew, the job times are first set to
    the Work Period(s) that person worked (work_periods.booking_for_staff).
    """
    base = dict(booking)
    if crew_id is not None and crew_name:
        import work_periods

        base = work_periods.booking_for_staff(base, crew_name)
    booking_start = normalize_time_input(base.get("start_time"))
    booking_finish = normalize_time_input(base.get("finish_time"))
    booking_actual_start = parse_actual_clock(base.get("actual_start_time"))
    booking_actual_finish = parse_actual_clock(base.get("actual_finish_time"))

    if crew_id is None:
        effective = base
        personal_start = ""
        personal_finish = ""
        personal_actual_start = ""
        personal_actual_finish = ""
        has_override = False
    else:
        has_override = crew_hours is not None
        effective = booking_for_crew_member(base, crew_hours)
        if crew_hours is not None:
            personal_start = normalize_time_input(crew_hours.get("start_time"))
            personal_finish = normalize_time_input(crew_hours.get("finish_time"))
            personal_actual_start = parse_actual_clock(
                crew_hours.get("actual_start_time")
            )
            personal_actual_finish = parse_actual_clock(
                crew_hours.get("actual_finish_time")
            )
            # Empty actuals mean "cleared" only when this staff also overrode
            # start/finish. Extra Pay-only rows keep the booking actual times.
            if (
                not personal_actual_start
                and not personal_actual_finish
                and _crew_hours_has_personal_schedule(crew_hours)
            ):
                effective["actual_start_time"] = ""
                effective["actual_finish_time"] = ""
                effective["actual_duration"] = None
        else:
            personal_start = ""
            personal_finish = ""
            personal_actual_start = ""
            personal_actual_finish = ""

    effective_start = normalize_time_input(effective.get("start_time")) or booking_start
    effective_finish = (
        normalize_time_input(effective.get("finish_time")) or booking_finish
    )
    effective_actual_start = parse_actual_clock(effective.get("actual_start_time"))
    effective_actual_finish = parse_actual_clock(effective.get("actual_finish_time"))

    return {
        "crew_id": crew_id,
        "booking_start": booking_start,
        "booking_finish": booking_finish,
        "booking_actual_start": booking_actual_start,
        "booking_actual_finish": booking_actual_finish,
        "effective_start": effective_start,
        "effective_finish": effective_finish,
        "effective_actual_start": effective_actual_start,
        "effective_actual_finish": effective_actual_finish,
        "personal_start": personal_start,
        "personal_finish": personal_finish,
        "personal_actual_start": personal_actual_start,
        "personal_actual_finish": personal_actual_finish,
        "has_personal_override": bool(
            has_override and crew_hours and _crew_hours_has_personal_schedule(crew_hours)
        ),
        "has_crew_hours_row": crew_hours is not None,
        "effective_row": effective,
    }


def booking_move_date(booking: Dict[str, Any]) -> Optional[date]:
    iso = normalize_move_date(
        booking.get("date_iso") or booking.get("move_date")
    )
    if not iso:
        return None
    try:
        return date.fromisoformat(iso)
    except ValueError:
        return None


def recorded_actual_minutes(booking: Dict[str, Any]) -> Optional[int]:
    """Minutes from actual_start_time / actual_finish_time when both are set.

    Returns 0 when both times exist but finish is not after start (e.g. 9:18 PM
    – 9:18 PM). Returns None when either actual time is missing so callers can
    fall back to Owner booking start/finish. Never uses duration_hours.
    """
    start = parse_actual_clock(booking.get("actual_start_time"))
    finish = parse_actual_clock(booking.get("actual_finish_time"))
    if not start or not finish:
        return None
    import work_periods

    merged = work_periods.union_minutes_for_span(booking, start, finish)
    if merged is not None:
        return merged
    return duration_minutes_between(start, finish)


def worked_minutes(booking: Dict[str, Any], today: Optional[date] = None) -> int:
    """Worked minutes for Staff Portal Actual Worked / WEEKLY ACTUAL.

    Prefers Owner/Admin Actual Start / Finish when both are stored. Otherwise
    uses Edit Booking start_time / finish_time. Does not use duration_hours
    or 08:00/18:00 defaults. Cancelled jobs, future jobs (move_date after
    today), and jobs missing a usable start or finish are 0. Does not split
    by crew size.
    """
    if job_status.display(booking) == "Cancelled":
        return 0
    if today is not None:
        move = booking_move_date(booking)
        if move is not None and move > today:
            return 0
    recorded = recorded_actual_minutes(booking)
    if recorded is not None:
        return recorded
    start = parse_actual_clock(
        booking.get("owner_start_hm")
        or booking.get("start_time")
    )
    finish = parse_actual_clock(
        booking.get("owner_finish_hm")
        or booking.get("finish_time")
    )
    if not start or not finish:
        return 0
    return duration_minutes_between(start, finish)


def sum_worked_minutes(
    jobs: List[Dict[str, Any]], today: Optional[date] = None
) -> int:
    return sum(worked_minutes(job, today) for job in jobs)


def estimated_minutes(booking: Dict[str, Any]) -> int:
    """Minutes from stored duration_hours. Never start/finish or actual times."""
    if job_status.display(booking) == "Cancelled":
        return 0
    stored = booking.get("estimated_minutes")
    if stored not in (None, ""):
        try:
            minutes = int(stored)
            return minutes if minutes > 0 else 0
        except (TypeError, ValueError):
            pass
    return duration_hours_to_minutes(booking.get("duration_hours"))


def sum_estimated_minutes(jobs: List[Dict[str, Any]]) -> int:
    return sum(estimated_minutes(job) for job in jobs)


def duration_minutes_between(start_value: Any, finish_value: Any) -> int:
    start_hm = parse_actual_clock(start_value)
    finish_hm = parse_actual_clock(finish_value)
    if not start_hm or not finish_hm:
        return 0
    start = datetime.strptime(start_hm, "%H:%M")
    finish = datetime.strptime(finish_hm, "%H:%M")
    seconds = (finish - start).total_seconds()
    if seconds < 0:
        return 0
    return int(round(seconds / 60.0))


def parse_actual_times_from_form(form: Any) -> Tuple[str, str, Optional[int], List[str]]:
    """Read admin Actual Start / Finish. Does not touch scheduled times."""
    start = parse_actual_clock(form.get("actual_start_time") if hasattr(form, "get") else "")
    finish = parse_actual_clock(form.get("actual_finish_time") if hasattr(form, "get") else "")
    errors: List[str] = []
    duration: Optional[int] = None
    if finish and not start:
        errors.append("Actual start time is required when actual finish time is set.")
        return start, finish, duration, errors
    if start and finish:
        minutes = duration_minutes_between(start, finish)
        if minutes <= 0:
            errors.append("Actual finish time must be after actual start time.")
        else:
            duration = minutes
    return start, finish, duration, errors


def format_hours_short(hours: Any) -> str:
    """Display hours as 2hr / 2.5hr / 2.75hr. Empty when missing or invalid."""
    if hours is None or hours == "":
        return ""
    try:
        value = float(hours)
    except (TypeError, ValueError):
        return ""
    if value < 0:
        return ""
    rounded = round(value, 2)
    if abs(rounded - int(rounded)) < 1e-9:
        text = str(int(rounded))
    else:
        text = "{0:.2f}".format(rounded).rstrip("0").rstrip(".")
    return "{0}hr".format(text)


_COMPLETED_WORK_STATUSES = frozenset({"Completed", "Invoiced", "Paid"})


def _hours_from_booking_start_finish(booking: Dict[str, Any]) -> Optional[float]:
    """Hours from stored start_time / finish_time. Does not invent default clocks."""
    from booking_times import duration_hours_from_times

    start = parse_actual_clock(
        booking.get("owner_start_hm") or booking.get("start_time")
    )
    finish = parse_actual_clock(
        booking.get("owner_finish_hm") or booking.get("finish_time")
    )
    hours = duration_hours_from_times(start, finish)
    if hours is None:
        return None
    import work_periods

    merged = work_periods.union_minutes_for_span(booking, start, finish)
    if merged is not None:
        return round(merged / 60.0, 2)
    return round(float(hours), 2)


def _hours_from_duration_hours(booking: Dict[str, Any]) -> Optional[float]:
    from booking_times import parse_duration_hours

    stored = parse_duration_hours(booking.get("duration_hours"))
    if stored is None:
        return None
    return round(float(stored), 2)


def scheduled_hours(booking: Dict[str, Any]) -> Optional[float]:
    """Planned hours from stored start/finish. Falls back to duration_hours only."""
    from_times = _hours_from_booking_start_finish(booking)
    if from_times is not None:
        return from_times
    return _hours_from_duration_hours(booking)


def _dedicated_actual_hours(booking: Dict[str, Any]) -> Optional[float]:
    """Hours from actual_start_time / actual_finish_time or actual_duration minutes."""
    recorded = recorded_actual_minutes(booking)
    if recorded is not None:
        return round(recorded / 60.0, 2)
    duration = parse_actual_duration_minutes(booking.get("actual_duration"))
    if duration is not None:
        return round(duration / 60.0, 2)
    return None


def _recorded_completed_hours(booking: Dict[str, Any]) -> Optional[float]:
    """Worked hours saved on Completed / Invoiced / Paid bookings.

    Edit Booking stores finished job times in start_time, finish_time, and
    duration_hours (the same columns Invoice / Daily Jobs use). Dedicated
    actual_* columns are often empty on existing completed jobs.
    """
    from_times = _hours_from_booking_start_finish(booking)
    if from_times is not None:
        return from_times
    return _hours_from_duration_hours(booking)


def _invoice_confirmed_labour_hours(
    booking: Dict[str, Any], today: Optional[date] = None
) -> Optional[float]:
    """Labour hours fixed on an issued invoice when actual_* columns are empty."""
    from dashboard_data import perth_today
    from outstanding_invoices_data import invoice_has_been_issued

    if not invoice_has_been_issued(booking):
        return None
    move = booking_move_date(booking)
    reference = today or perth_today()
    if move is not None and move > reference:
        return None
    from_times = _hours_from_booking_start_finish(booking)
    if from_times is not None:
        return from_times
    return _hours_from_duration_hours(booking)


def actual_hours(
    booking: Dict[str, Any], today: Optional[date] = None
) -> Optional[float]:
    """Recorded work hours for Staff Portal Actual.

    Prefer actual_start_time / actual_finish_time, then actual_duration.
    For Completed / Invoiced / Paid jobs with those columns empty, use the
    saved booking start/finish or duration_hours. When an invoice has been
    issued and labour time is fixed on the booking, use that same source
    even if job status is still Confirmed. Quote/Confirmed schedules without
    an issued invoice are never treated as Actual.
    """
    if job_status.display(booking) == "Cancelled":
        return None
    dedicated = _dedicated_actual_hours(booking)
    if dedicated is not None:
        return dedicated
    if job_status.display(booking) in _COMPLETED_WORK_STATUSES:
        return _recorded_completed_hours(booking)
    return _invoice_confirmed_labour_hours(booking, today)


def callout_hours(booking: Dict[str, Any]) -> Optional[float]:
    """Call-out hours from callout_minutes, with legacy fee/rate fallback."""
    import callout_pricing

    return callout_pricing.callout_hours(booking)


def staff_callout_parts(
    pricing: Dict[str, Any], staff_row: Optional[Dict[str, Any]] = None
) -> Tuple[Optional[float], Optional[int], str]:
    """(hours, minutes, source) of the call-out paid to one person.

    source is "main" (the booking's call-out), "additional" (the Additional Work Period's
    call-out) or "" (none). The two are kept apart per person (2026-12-16):
      * no Additional Crew / All Staff / main crew only -> the main call-out (unchanged)
      * Additional Crew only                             -> the Additional call-out
      * on both                                          -> the larger of the two, never both,
                                                           so one person is paid one call-out
    Staff time only: the invoice call-out lines are not read or changed here.
    """
    import callout_pricing
    import work_periods

    role = (staff_row or {}).get(work_periods.STAFF_PERIOD_KEY)
    main_hours = callout_hours(pricing)
    main_minutes = callout_pricing.minutes_for_booking(pricing)
    if main_minutes is None and main_hours:
        main_minutes = int(round(main_hours * 60))
    main = (main_hours, main_minutes, "main") if main_hours else (None, None, "")
    if role not in ("additional", "both"):
        return main
    second = work_periods.period_two(pricing) or {}
    extra_minutes = int(second.get("callout_minutes") or 0)
    extra = (
        (round(extra_minutes / 60.0, 2), extra_minutes, "additional")
        if extra_minutes > 0
        else (None, None, "")
    )
    if role == "additional":
        return extra
    # both: one call-out per person — the larger one.
    if (extra[0] or 0) > (main[0] or 0):
        return extra
    return main


def staff_callout_hours(pricing: Dict[str, Any], staff_row: Optional[Dict[str, Any]] = None) -> Optional[float]:
    """Call-out hours paid to one person (see staff_callout_parts)."""
    return staff_callout_parts(pricing, staff_row)[0]


def staff_callout_label(pricing: Dict[str, Any], staff_row: Optional[Dict[str, Any]] = None) -> str:
    """"+ 0.5hr (30 min)" for the main call-out, "+ 0.5hr (30 min, Additional)" for the
    Additional Work Period's; "" when this person gets none."""
    hours, minutes, source = staff_callout_parts(pricing, staff_row)
    if not hours:
        return ""
    if source == "additional":
        return "+ {0} ({1} min, Additional)".format(format_hours_short(hours), int(minutes or 0))
    import callout_pricing

    return callout_pricing.staff_callout_hours_label(pricing, format_hours_short=format_hours_short)


def break_hours(booking: Dict[str, Any]) -> float:
    """Unpaid break hours from booking_extra_charges (same rows Invoice uses)."""
    from extra_charges import break_hours_from_booking

    return break_hours_from_booking(booking)


def staff_break_hours(pricing: Dict[str, Any], staff_row: Optional[Dict[str, Any]] = None) -> float:
    """Break hours for one person. With Additional Crew, Period 2 breaks ("… (Period 2)")
    count for Period 2 staff and the other breaks for main staff; otherwise all of them."""
    import work_periods

    role = (staff_row or {}).get(work_periods.STAFF_PERIOD_KEY)
    if not role or role == "both":
        return break_hours(pricing)
    from extra_charges import break_minutes_from_charge

    charges = pricing.get("extra_charges")
    if charges is None and pricing.get("id"):
        import database as db

        charges = db.list_extra_charges(int(pricing["id"]))
    total = 0.0
    for item in charges or []:
        if work_periods.staff_breaks_apply(staff_row, item.get("description")):
            total += break_minutes_from_charge(item, pricing.get("hourly_rate"))
    return round(total / 60.0, 2) if total > 0 else 0.0


def paid_hours(
    booking: Dict[str, Any],
    today: Optional[date] = None,
    *,
    pricing_booking: Optional[Dict[str, Any]] = None,
) -> Optional[float]:
    """Actual Hours - Unpaid Break + Call Out + Extra Pay.

    Extra Pay is staff-only (booking_crew_hours.extra_paid_minutes) and is
    never written to the booking or invoice. None when actual is not recorded.
    """
    actual = actual_hours(booking, today)
    if actual is None:
        return None
    pricing = pricing_booking if pricing_booking is not None else booking
    callout = staff_callout_hours(pricing, booking) or 0.0
    break_deduction = staff_break_hours(pricing, booking)
    extra = extra_paid_hours(booking) or 0.0
    return round(actual - break_deduction + callout + extra, 2)


def hours_or_zero(value: Optional[float]) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def job_time_state(booking: Dict[str, Any]) -> Dict[str, Any]:
    start_raw = str(booking.get("actual_start_time") or "").strip()
    finish_raw = str(booking.get("actual_finish_time") or "").strip()
    start_hm = parse_actual_clock(start_raw)
    finish_hm = parse_actual_clock(finish_raw)
    started = bool(start_hm)
    finished = bool(finish_hm)
    duration = booking.get("actual_duration")
    computed = duration_minutes_between(start_hm, finish_hm) if started and finished else 0
    if computed:
        duration = computed
    worked = format_worked_duration(duration) if duration not in (None, "") else ""
    started_display = format_actual_clock(start_hm) if started else ""
    finished_display = format_actual_clock(finish_hm) if finished else ""
    actual_range = ""
    if started and finished:
        actual_range = "{0} – {1}".format(started_display, finished_display)
    elif started:
        actual_range = started_display
    status = job_status.display(booking)
    return {
        "actual_start_hm": start_hm,
        "actual_finish_hm": finish_hm,
        "actual_start_time": start_raw,
        "actual_finish_time": finish_raw,
        "actual_duration": duration,
        "has_actual": started or finished,
        "started_display": started_display,
        "finished_display": finished_display,
        "actual_range_display": actual_range,
        "worked_display": worked,
        "is_completed_status": status == "Completed",
        "status_display": status if status == "Completed" else "",
    }
