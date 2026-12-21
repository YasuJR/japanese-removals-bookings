"""Customer billing work periods (Booking Edit / Invoice).

Period 1 is the booking itself: start_time, finish_time, num_movers, hourly_rate.
Period 2 is optional, for jobs where the number of movers changed part-way:
bookings.work_period_2_start / _finish / _movers / _rate. Existing bookings have
these empty, so they stay single-period and their invoices are unchanged.

Work periods are for the customer's invoice only. Staff Paid Hours still come from
staff_job_times (booking times, actual times and Staff Portal individual overrides).
The main call-out fee is charged once per job, never once per period. Period 2 can
have its own optional call-out (work_period_2_callout_minutes, default 0, priced at
Period 2's hourly rate; work_period_2_callout_override wins when set). It is a
separate "Additional Call out fee" invoice line and never changes the main one.

Additional Crew (work_period_2_crew, CSV like bookings.crew): staff who worked Period 2.
It is for staff hours only and never changes the invoice. A booking without it keeps the
old rule (everyone in bookings.crew works the booking's start→finish). With it:
  * main crew only       → booking start→finish (unchanged)
  * Additional crew only → Period 2 start→finish; booking-level actual times, the main
                           call-out hours and Period 1 breaks don't apply to them
  * in both              → the two spans merged, overlap counted once
Personal Staff Portal overrides (booking_crew_hours), Extra Pay and breaks still apply on
top. Call-out per person (staff_job_times.staff_callout_parts, 2026-12-16): main crew
get the main call-out, Additional crew the Additional call-out (work_period_2_callout_minutes),
someone on both gets the larger one once. Without Additional Crew nobody gets the
Additional call-out (it stays billing only, as before).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import callout_pricing
import mover_pricing
from booking_times import duration_hours_from_times, normalize_time_input

CREW_FIELD = "work_period_2_crew"
CREW_FORM_FIELD = "work_period_2_crew"
STAFF_PERIOD_KEY = "_staff_work_period"  # "main" / "additional" / "both" on a staff overlay row
UNION_MINUTES_KEY = "_staff_period_union_minutes"
UNION_SPAN_KEY = "_staff_period_union_span"

FIELDS = (
    "work_period_2_start",
    "work_period_2_finish",
    "work_period_2_movers",
    "work_period_2_rate",
    "work_period_2_callout_minutes",
    "work_period_2_callout_override",
    "work_period_2_crew",
)
# Additional Work Period call-out choices (minutes). 0 = no additional call-out (the default).
CALLOUT_MINUTE_PRESETS = (0, 15, 30, 45, 60, 90, 120, 150, 180, 210, 240, 270, 300)
MAX_CALLOUT_MINUTES = 24 * 60
FORM_FLAG = "work_period_2_enabled"
MAX_MOVERS = 20


def empty_fields() -> Dict[str, Any]:
    return {
        "work_period_2_start": "",
        "work_period_2_finish": "",
        "work_period_2_movers": None,
        "work_period_2_rate": None,
        "work_period_2_callout_minutes": 0,
        "work_period_2_callout_override": None,
        "work_period_2_crew": "",
    }


def callout_minute_options(current: Any = None) -> List[int]:
    """Choices for the Additional Work Period call-out select; a saved non-preset value stays."""
    options = list(CALLOUT_MINUTE_PRESETS)
    value = _int(current)
    if value is not None and 0 <= value <= MAX_CALLOUT_MINUTES and value not in options:
        options.append(value)
        options.sort()
    return options


def callout_fee(rate: Any, minutes: Any, override: Any = None) -> float:
    """Period 2 call-out: the override when set (>= 0), else rate × minutes / 60."""
    value = _float(override)
    if value is not None and value >= 0:
        return round(value, 2)
    return callout_pricing.fee_amount(rate, minutes)


def _int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> Optional[float]:
    try:
        text = str(value).strip()
        return float(text) if text else None
    except (TypeError, ValueError):
        return None


def period_two(booking: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The saved Period 2, or None when the booking has only Period 1."""
    start = normalize_time_input(booking.get("work_period_2_start"))
    finish = normalize_time_input(booking.get("work_period_2_finish"))
    movers = _int(booking.get("work_period_2_movers"))
    if not start or not finish or not movers or movers < 1:
        return None
    hours = duration_hours_from_times(start, finish)
    if hours is None:
        return None
    rate = _float(booking.get("work_period_2_rate"))
    if rate is None:
        # Read-time fallback for a Period 2 saved without a rate: the table that was in
        # force before 2026-12-21, so an existing invoice never changes. New saves always
        # store the rate (parse_form).
        rate = mover_pricing.LEGACY_MOVER_HOURLY_RATES.get(movers)
    if rate is None:
        return None
    callout_minutes = _int(booking.get("work_period_2_callout_minutes")) or 0
    if callout_minutes < 0:
        callout_minutes = 0
    override = _float(booking.get("work_period_2_callout_override"))
    if override is not None and override < 0:
        override = None
    return {
        "start": start,
        "finish": finish,
        "movers": movers,
        "rate": float(rate),
        "hours": hours,
        "callout_minutes": callout_minutes,
        "callout_override": override,
        "callout_fee": callout_fee(rate, callout_minutes, override),
    }


def additional_callout_fee(booking: Dict[str, Any]) -> float:
    """The Additional Work Period call-out fee (0 without Period 2 or without its call-out)."""
    second = period_two(booking)
    return second["callout_fee"] if second else 0.0


def has_period_two(booking: Dict[str, Any]) -> bool:
    return period_two(booking) is not None


def _parse_crew(form: Any, existing_crew_value: Any = None) -> str:
    """Additional Crew checkboxes (active crew only); deactivated names already saved stay."""
    from crew import active_crew_names, crew_from_storage, crew_storage_value

    if hasattr(form, "getlist"):
        selected = form.getlist(CREW_FORM_FIELD)
    else:
        raw = form.get(CREW_FORM_FIELD, [])
        selected = raw if isinstance(raw, list) else [raw] if raw else []
    active = list(active_crew_names())
    historical = [n for n in crew_from_storage(existing_crew_value) if n not in active]
    names: List[str] = []
    for name in historical + [n for n in selected if n in active]:
        if name and name not in names:
            names.append(name)
    return crew_storage_value(names)


def parse_form(
    form: Any,
    *,
    start_time: str = "",
    finish_time: str = "",
    existing_crew_value: Any = None,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """
    Period 2 fields from the Booking Edit form.

    Returns (None, []) when the form has no work-period section (e.g. New Booking or
    other forms), so saving never clears a Period 2 it didn't show. With the section
    present but switched off, returns empty fields (Period 2 removed).
    """
    if FORM_FLAG not in form:
        return None, []
    if str(form.get(FORM_FLAG) or "").strip() != "1":
        return empty_fields(), []

    errors: List[str] = []
    start = normalize_time_input(form.get("work_period_2_start"))
    finish = normalize_time_input(form.get("work_period_2_finish"))
    movers = _int(form.get("work_period_2_movers"))
    rate_raw = str(form.get("work_period_2_rate") or "").strip()

    if not start or not finish:
        errors.append("Additional work period: enter both start and finish time.")
    elif duration_hours_from_times(start, finish) is None:
        errors.append("Additional work period: finish time must be after start time.")
    if movers is None or movers < 1 or movers > MAX_MOVERS:
        errors.append("Additional work period: number of movers must be 1–{0}.".format(MAX_MOVERS))
        movers = None

    rate: Optional[float] = None
    if rate_raw:
        rate = _float(rate_raw)
        if rate is None or rate < 0:
            errors.append("Additional work period: hourly rate must be a non-negative number.")
            rate = None
    elif movers:
        # Same standard rate table as Period 1 (day of the week × movers, standard_rates).
        rate = mover_pricing.hourly_rate_for_movers(movers, form.get("move_date"))
        if rate is None:
            errors.append(
                "Additional work period: there is no standard rate for {0} movers — enter the hourly rate.".format(movers)
            )

    callout_raw = str(form.get("work_period_2_callout_minutes") or "").strip()
    callout_minutes = 0
    if callout_raw:
        callout_minutes = _int(callout_raw)
        if callout_minutes is None or callout_minutes < 0 or callout_minutes > MAX_CALLOUT_MINUTES:
            errors.append("Additional work period: call out time must be 0–{0} whole minutes.".format(MAX_CALLOUT_MINUTES))
            callout_minutes = 0
    override_raw = str(form.get("work_period_2_callout_override") or "").strip()
    override: Optional[float] = None
    if override_raw:
        override = _float(override_raw)
        if override is None or override < 0:
            errors.append("Additional work period: override call out fee must be a non-negative number.")
            override = None
        else:
            override = round(override, 2)

    # Period 2 may overlap Period 1 (fully or partly): extra staff can join mid-job,
    # or the same hours can be billed for a different crew size. Each period is still
    # its own labour line; start_time/finish_time are kept for callers' signature.

    return {
        "work_period_2_start": start,
        "work_period_2_finish": finish,
        "work_period_2_movers": movers,
        "work_period_2_rate": rate,
        "work_period_2_callout_minutes": callout_minutes,
        "work_period_2_callout_override": override,
        "work_period_2_crew": _parse_crew(form, existing_crew_value),
    }, errors


def labour_lines(booking: Dict[str, Any], *, hourly_rate: float, hours: float) -> List[Dict[str, Any]]:
    """
    One labour line per work period. Period 1 uses the booking's hourly rate and
    invoice hours (start→finish), exactly as before; Period 2 its own movers/rate.
    """
    lines = [
        {
            "period": 1,
            "start": normalize_time_input(booking.get("start_time")),
            "finish": normalize_time_input(booking.get("finish_time")),
            "movers": _int(booking.get("num_movers")),
            "hours": float(hours),
            "rate": float(hourly_rate),
            "amount": round(float(hourly_rate) * float(hours), 2),
        }
    ]
    second = period_two(booking)
    if second:
        lines.append(
            {
                "period": 2,
                "start": second["start"],
                "finish": second["finish"],
                "movers": second["movers"],
                "hours": second["hours"],
                "rate": second["rate"],
                "amount": round(second["rate"] * second["hours"], 2),
            }
        )
    return lines


# ---------------------------------------------------------------- Additional Crew (staff hours)


def _minutes(hm: str) -> Optional[int]:
    try:
        hours, minutes = str(hm).split(":")[:2]
        return int(hours) * 60 + int(minutes)
    except (TypeError, ValueError):
        return None


def _hm(total: int) -> str:
    return "{0:02d}:{1:02d}".format(total // 60, total % 60)


def additional_crew(booking: Dict[str, Any]) -> List[str]:
    """Names on the Additional Work Period (empty when there is no valid Period 2)."""
    from crew import crew_from_storage

    names = crew_from_storage(booking.get(CREW_FIELD))
    if not names or period_two(booking) is None:
        return []
    return names


def all_crew(booking: Dict[str, Any]) -> List[str]:
    """Main crew, then Additional crew not already on the main crew."""
    from crew import crew_from_storage

    names = list(crew_from_storage(booking.get("crew")))
    for name in additional_crew(booking):
        if name not in names:
            names.append(name)
    return names


def staff_assignment(booking: Dict[str, Any], name: str) -> Optional[str]:
    """"main", "additional", "both", or None when that person isn't on the job."""
    from crew import crew_from_storage

    if not name:
        return None
    in_main = name in crew_from_storage(booking.get("crew"))
    in_extra = name in additional_crew(booking)
    if in_main and in_extra:
        return "both"
    if in_extra:
        return "additional"
    if in_main:
        return "main"
    return None


def _main_span(booking: Dict[str, Any]) -> Tuple[Optional[int], Optional[int], bool]:
    """Period 1 span for staff: booking actual times when both are recorded, else start→finish."""
    from staff_job_times import parse_actual_clock

    actual_start = _minutes(parse_actual_clock(booking.get("actual_start_time")))
    actual_finish = _minutes(parse_actual_clock(booking.get("actual_finish_time")))
    if actual_start is not None and actual_finish is not None and actual_finish > actual_start:
        return actual_start, actual_finish, True
    start = _minutes(normalize_time_input(booking.get("start_time")))
    finish = _minutes(normalize_time_input(booking.get("finish_time")))
    if start is not None and finish is not None and finish > start:
        return start, finish, False
    return None, None, False


def union_minutes(spans: List[Tuple[int, int]]) -> int:
    """Total minutes covered by the spans, overlaps counted once."""
    total = 0
    end = None
    for start, finish in sorted(spans):
        if end is None or start >= end:
            total += finish - start
            end = finish
        elif finish > end:
            total += finish - end
            end = finish
    return total


def booking_for_staff(booking: Dict[str, Any], name: str) -> Dict[str, Any]:
    """The booking as one staff member worked it (a copy; the booking row is never changed).

    Without Additional Crew it is the booking as it is (old behaviour)."""
    out = dict(booking)
    second = period_two(booking)
    if not name or second is None or not additional_crew(booking):
        return out
    role = staff_assignment(booking, name)
    if role is None:
        return out
    out[STAFF_PERIOD_KEY] = role
    if role == "main":
        return out
    p2_start, p2_finish = _minutes(second["start"]), _minutes(second["finish"])
    if role == "additional":
        out["start_time"] = second["start"]
        out["finish_time"] = second["finish"]
        out["duration_hours"] = second["hours"]
        out["actual_start_time"] = ""
        out["actual_finish_time"] = ""
        out["actual_duration"] = None
        return out
    # both: merge the main span and Period 2, overlap once.
    m_start, m_finish, from_actual = _main_span(booking)
    if m_start is None or p2_start is None or p2_finish is None:
        return out
    span_start, span_finish = min(m_start, p2_start), max(m_finish, p2_finish)
    covered = union_minutes([(m_start, m_finish), (p2_start, p2_finish)])
    out["start_time"] = _hm(span_start)
    out["finish_time"] = _hm(span_finish)
    out["duration_hours"] = round(covered / 60.0, 2)
    if covered != span_finish - span_start:
        out[UNION_MINUTES_KEY] = covered
        out[UNION_SPAN_KEY] = (_hm(span_start), _hm(span_finish))
    if from_actual:
        out["actual_start_time"] = _hm(span_start)
        out["actual_finish_time"] = _hm(span_finish)
    else:
        out["actual_start_time"] = ""
        out["actual_finish_time"] = ""
    out["actual_duration"] = None
    return out


def union_minutes_for_span(row: Dict[str, Any], start: str, finish: str) -> Optional[int]:
    """Merged minutes for a 'both' staff row when its span is still the merged one
    (a personal time override replaces it with plain start→finish)."""
    span = row.get(UNION_SPAN_KEY)
    if not span or row.get(UNION_MINUTES_KEY) is None:
        return None
    if (normalize_time_input(start), normalize_time_input(finish)) != (span[0], span[1]):
        return None
    return int(row[UNION_MINUTES_KEY])


def is_period_two_break(description: Any) -> bool:
    return "(period 2)" in str(description or "").lower()


def staff_breaks_apply(row: Dict[str, Any], description: Any) -> bool:
    """Which break rows reduce this staff member's hours (only with Additional Crew)."""
    role = row.get(STAFF_PERIOD_KEY)
    if role == "main":
        return not is_period_two_break(description)
    if role == "additional":
        return is_period_two_break(description)
    return True


def staff_gets_main_callout(row: Dict[str, Any]) -> bool:
    """The main call-out hours belong to the main crew; Additional-only staff get the
    Additional call-out instead (staff_job_times.staff_callout_parts)."""
    return row.get(STAFF_PERIOD_KEY) != "additional"


def additional_person_hours(booking: Dict[str, Any]) -> float:
    """Extra staff hours the Additional Crew adds on top of the main job (for Staff Cost):
    each Additional-only person's Period 2 hours, plus for anyone on both the Period 2 time
    outside the main span."""
    second = period_two(booking)
    names = additional_crew(booking)
    if second is None or not names:
        return 0.0
    from crew import crew_from_storage

    main = set(crew_from_storage(booking.get("crew")))
    p2_start, p2_finish = _minutes(second["start"]), _minutes(second["finish"])
    start = _minutes(normalize_time_input(booking.get("start_time")))
    finish = _minutes(normalize_time_input(booking.get("finish_time")))
    total = 0
    for name in names:
        if name not in main or start is None or finish is None or finish <= start:
            total += p2_finish - p2_start
        else:
            total += union_minutes([(start, finish), (p2_start, p2_finish)]) - (finish - start)
    return round(total / 60.0, 2)


def additional_crew_suffix(booking: Dict[str, Any], sep: str = ", ") -> str:
    """" + Additional: Ken (12:00 PM – 3:00 PM)" for crew displays; "" without Additional Crew."""
    names = additional_crew(booking)
    if not names:
        return ""
    from booking_times import format_time_12h

    second = period_two(booking) or {}
    return " + Additional: {0} ({1} – {2})".format(
        sep.join(names), format_time_12h(second.get("start")), format_time_12h(second.get("finish"))
    )
