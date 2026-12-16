"""Staff Portal — crew schedules, weekly hours, and job history.

Reads the existing bookings table only. Serializes operational fields and
never copies pricing, invoice, cost, or profit data into the page payload.
Staff view is selected via staff_id query parameter (or session when login is on).
"""

from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple
import logging
import re

import callout_pricing
import database as db
import furniture_lists
import job_status
import pickups
from booking_helpers import apple_maps_url, pickup_suburb, sms_href, tel_href
from booking_times import (
    display_start_time,
    effective_start_hm,
    format_time_12h,
    job_start_minutes,
    job_start_sort_key,
    normalize_time_input,
)
from crew import CREW_OPTIONS, active_crew_names, all_crew_names, crew_from_storage
from daily_jobs_data import _crew_slash_display
from dashboard_data import perth_today, week_range
from display_dates import (
    MONDAY_WEEKDAY_LABELS_SHORT,
    format_display_date,
    monday_week_grid_bounds,
    normalize_move_date,
)
import staff_job_times
import star_points
import wg_orders
import work_periods
from weekly_schedule_data import _day_heading, _week_range_heading

logger = logging.getLogger(__name__)

RANGE_TODAY = "today"
RANGE_CALENDAR = "calendar"
RANGE_WEEK = "week"
RANGE_HISTORY = "history"
STAFF_VIEW_ALL = "all"
CAL_VIEW_MONTH = "month"
CAL_VIEW_WEEK = "week"

RANGE_TABS: List[Tuple[str, str]] = [
    (RANGE_TODAY, "Today"),
    (RANGE_CALENDAR, "Calendar"),
    (RANGE_WEEK, "Weekly"),
    (RANGE_HISTORY, "History"),
]

JOBS_LOOKBACK_DAYS = 400
JOBS_LOOKAHEAD_DAYS = 180
HISTORY_LOOKBACK_DAYS = 400
MAX_WEEK_OFFSET_PAST = 104
MAX_WEEK_OFFSET_FUTURE = 12
MAX_CALENDAR_MONTH_OFFSET = 24


def normalize_staff_view(value: Any) -> Any:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("all", "everyone"):
        return STAFF_VIEW_ALL
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _staff_roster() -> List[Dict[str, Any]]:
    try:
        from flask import g

        cached = getattr(g, "staff_portal_roster", None)
        if cached is not None:
            return cached
    except RuntimeError:
        cached = None
    roster: List[Dict[str, Any]] = []
    for member in db.list_crew_members(active_only=True):
        try:
            roster.append(
                {
                    "id": int(member.get("id") or 0),
                    "name": str(member.get("name") or "").strip(),
                    "active": int(member.get("active") or 0),
                }
            )
        except (TypeError, ValueError):
            continue
    roster = [row for row in roster if row["id"] and row["name"]]
    if not roster:
        roster = [
            {"id": 0, "name": name, "active": 1}
            for name in (_crew_options() or CREW_OPTIONS)
        ]
    try:
        from flask import g

        g.staff_portal_roster = roster
    except RuntimeError:
        pass
    return roster


def resolve_portal_staff(
    view_staff_id: Any,
    session_staff_name: str = "",
    session_staff_id: Any = None,
) -> Tuple[str, Any, bool]:
    """Return (staff_name, selected_staff_id, is_all_staff)."""
    roster = _staff_roster()
    view = normalize_staff_view(view_staff_id)
    if view == STAFF_VIEW_ALL:
        return "", STAFF_VIEW_ALL, True
    if view is not None:
        try:
            view_id = int(view)
        except (TypeError, ValueError):
            view_id = 0
        staff = resolve_staff_id(view)
        if staff and view_id:
            return staff, view_id, False
        member = _crew_member_by_id(view_id)
        if member and view_id:
            return str(member.get("name") or "").strip(), view_id, False

    session_name = resolve_staff_name(session_staff_name)
    if session_name:
        for member in roster:
            if member["name"] == session_name:
                return session_name, member["id"], False
        member = _crew_member_by_name(session_name)
        if member:
            return session_name, int(member["id"]), False
        return session_name, session_staff_id, False

    if roster:
        return roster[0]["name"], roster[0]["id"], False
    return "", STAFF_VIEW_ALL, True


def portal_nav_params(
    *,
    staff_id: Any,
    range_key: str,
    week_offset: int = 0,
    calendar_year: Any = None,
    calendar_month: Any = None,
    calendar_day: Any = None,
    cal_view: str = CAL_VIEW_MONTH,
) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "staff_id": staff_id if staff_id is not None else STAFF_VIEW_ALL,
        "range": range_key,
        "week": week_offset,
    }
    if calendar_year:
        params["year"] = calendar_year
    if calendar_month:
        params["month"] = calendar_month
    if calendar_day:
        params["day"] = calendar_day
    if range_key == RANGE_CALENDAR:
        params["cal_view"] = normalize_cal_view(cal_view)
    return params


def normalize_cal_view(value: Any) -> str:
    key = str(value or "").strip().lower()
    if key == CAL_VIEW_WEEK:
        return CAL_VIEW_WEEK
    return CAL_VIEW_MONTH


def normalize_range(value: Any) -> str:
    key = str(value or "").strip().lower()
    if key in ("jobs", "tomorrow"):
        return RANGE_TODAY
    if key in {RANGE_TODAY, RANGE_CALENDAR, RANGE_WEEK, RANGE_HISTORY}:
        return key
    return RANGE_TODAY


def normalize_calendar_month(
    year: Any, month: Any, today: date
) -> Tuple[int, int]:
    try:
        y = int(year)
        m = int(month)
    except (TypeError, ValueError):
        return today.year, today.month
    if m < 1 or m > 12:
        return today.year, today.month
    if y < 2000 or y > 2100:
        return today.year, today.month
    return y, m


def normalize_calendar_day(
    day_iso: Any, year: int, month: int
) -> str:
    text = str(day_iso or "").strip()[:10]
    if not text:
        return ""
    try:
        picked = date.fromisoformat(text)
    except ValueError:
        return ""
    if picked.year != year or picked.month != month:
        return ""
    return picked.isoformat()


def _shift_month(year: int, month: int, delta: int) -> Tuple[int, int]:
    month += delta
    while month < 1:
        month += 12
        year -= 1
    while month > 12:
        month -= 12
        year += 1
    return year, month


def normalize_week_offset(value: Any) -> int:
    try:
        offset = int(value)
    except (TypeError, ValueError):
        return 0
    if offset < -MAX_WEEK_OFFSET_PAST:
        return -MAX_WEEK_OFFSET_PAST
    if offset > MAX_WEEK_OFFSET_FUTURE:
        return MAX_WEEK_OFFSET_FUTURE
    return offset


def _crew_options() -> List[str]:
    return list(active_crew_names() or CREW_OPTIONS)


def _known_staff_names() -> List[str]:
    names = list(all_crew_names() or [])
    for name in _crew_options():
        if name not in names:
            names.append(name)
    return names


def resolve_staff_name(staff_name: Any, options: Optional[Sequence[str]] = None) -> str:
    """Return the requested crew name only when it is a known staff member.

    Never falls back to another person.
    """
    names = list(options) if options is not None else _known_staff_names()
    requested = str(staff_name or "").strip()
    if requested and requested in names:
        return requested
    return ""


def _crew_member_by_id(crew_id: Any) -> Optional[Dict[str, Any]]:
    try:
        wanted = int(crew_id)
    except (TypeError, ValueError):
        return None
    if wanted <= 0:
        return None
    for member in db.list_crew_members(active_only=False):
        if int(member.get("id") or 0) == wanted:
            return dict(member)
    return None


def _crew_member_by_name(name: str) -> Optional[Dict[str, Any]]:
    text = str(name or "").strip()
    if not text:
        return None
    for member in db.list_crew_members(active_only=False):
        if str(member.get("name") or "").strip() == text:
            return dict(member)
    return None


def resolve_staff_id(staff_id: Any) -> str:
    """Map a crew_members.id to that member's name. Empty when unknown."""
    member = _crew_member_by_id(staff_id)
    if not member:
        return ""
    return str(member.get("name") or "").strip()


def bound_staff_identity(
    staff_name: Any = "",
    staff_id: Any = None,
    options: Optional[Sequence[str]] = None,
) -> str:
    """Server-side staff identity. Name wins; staff ID is a fallback lookup."""
    names = list(options) if options is not None else _known_staff_names()
    from_name = resolve_staff_name(staff_name, names)
    if from_name:
        return from_name
    from_id = resolve_staff_id(staff_id)
    return resolve_staff_name(from_id, names)


def staff_calendar_week_bounds(today: date, week_offset: int = 0) -> Tuple[str, str]:
    """Monday–Sunday (inclusive) for Staff Portal calendar week navigation."""
    monday, _ = week_range(today)
    monday = monday + timedelta(weeks=week_offset)
    sunday = monday + timedelta(days=6)
    return monday.isoformat(), sunday.isoformat()


def _calendar_week_job_ids(calendar: Dict[str, Any]) -> List[int]:
    ids: List[int] = []
    if not calendar or calendar.get("view") != CAL_VIEW_WEEK:
        return ids
    for day in calendar.get("days") or []:
        for card in day.get("jobs") or []:
            job_id = card.get("id")
            if job_id is not None:
                ids.append(int(job_id))
    return ids


def _calendar_month_job_ids_in_range(
    calendar: Dict[str, Any], start_iso: str, end_iso: str
) -> List[int]:
    ids: List[int] = []
    if not calendar or calendar.get("view") != CAL_VIEW_MONTH:
        return ids
    for week in calendar.get("month_grid") or []:
        for cell in week:
            if not cell.get("in_month"):
                continue
            iso = cell.get("date_iso") or ""
            if not iso or iso < start_iso or iso > end_iso:
                continue
            for card in cell.get("jobs") or []:
                job_id = card.get("id")
                if job_id is not None:
                    ids.append(int(job_id))
    return ids


def _range_dates(
    range_key: str,
    today: date,
    week_offset: int = 0,
    cal_year: int = 0,
    cal_month: int = 0,
    cal_view: str = CAL_VIEW_MONTH,
    cal_day: int = 0,
) -> Tuple[str, str]:
    if range_key == RANGE_TODAY:
        iso = today.isoformat()
        return iso, iso
    if range_key == RANGE_CALENDAR:
        if normalize_cal_view(cal_view) == CAL_VIEW_WEEK:
            return staff_calendar_week_bounds(today, week_offset)
        year, month = cal_year, cal_month
        if not year or not month:
            year, month = today.year, today.month
        last_day = monthrange(year, month)[1]
        return date(year, month, 1).isoformat(), date(year, month, last_day).isoformat()
    if range_key == RANGE_WEEK:
        return staff_calendar_week_bounds(today, week_offset)
    if range_key == RANGE_HISTORY:
        start = today - timedelta(days=HISTORY_LOOKBACK_DAYS)
        end = today - timedelta(days=1)
        return start.isoformat(), end.isoformat()
    start = today - timedelta(days=JOBS_LOOKBACK_DAYS)
    end = today + timedelta(days=JOBS_LOOKAHEAD_DAYS)
    return start.isoformat(), end.isoformat()


def _work_days_count(jobs: List[Dict[str, Any]]) -> int:
    dates = {job.get("date_iso") or "" for job in jobs}
    dates.discard("")
    return len(dates)


def _month_heading(year: int, month: int) -> str:
    anchor = date(year, month, 1)
    return anchor.strftime("%B %Y")


def _calendar_grid_bounds(year: int, month: int) -> Tuple[date, date, date, date]:
    first = date(year, month, 1)
    last = date(year, month, monthrange(year, month)[1])
    grid_start, grid_end = monday_week_grid_bounds(first, last)
    return grid_start, grid_end, first, last


def _dedupe_jobs_by_id(jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: set = set()
    unique: List[Dict[str, Any]] = []
    for job in jobs:
        job_id = job.get("id")
        if job_id is None:
            unique.append(job)
            continue
        try:
            key = int(job_id)
        except (TypeError, ValueError):
            key = job_id
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    return unique


def _calendar_status_class(job: Dict[str, Any]) -> str:
    status = str(job.get("status") or job.get("status_display") or "").strip().lower()
    if status in ("cancelled", "canceled"):
        return "cancelled"
    if status in ("completed",) or str(job.get("status_display") or "").upper() == "COMPLETED":
        return "completed"
    if status in ("paid", "invoiced") or str(job.get("status_display") or "").upper() in (
        "PAID",
        "INVOICED",
    ):
        return "paid"
    if status in ("confirmed", "on route", "in progress") or str(
        job.get("status_display") or ""
    ).upper() in ("CONFIRMED", "ON ROUTE", "IN PROGRESS"):
        return "confirmed"
    return "quote"


def _week_time_range(job: Dict[str, Any]) -> str:
    raw = str(job.get("scheduled_range_display") or "").strip()
    if raw:
        parts = re.split(r"\s*[–\-]\s*", raw, maxsplit=1)
        if len(parts) == 2:

            def _strip_ampm(text: str) -> str:
                return re.sub(r"\s*(AM|PM)\b", "", text, flags=re.IGNORECASE).strip()

            return "{0}–{1}".format(_strip_ampm(parts[0]), _strip_ampm(parts[1]))
        return raw
    return str(job.get("start_time") or "—")


def _calendar_job_card(job: Dict[str, Any]) -> Dict[str, Any]:
    status = str(job.get("status_display") or job.get("status") or "").strip()
    if status and status == status.upper() and " " not in status:
        status_label = status
    elif status:
        status_label = status.upper()
    else:
        status_label = ""
    return {
        "id": job.get("id"),
        "time_range": job.get("scheduled_range_display") or job.get("start_time") or "—",
        "time_range_week": _week_time_range(job),
        "start_display": job.get("start_time") or "—",
        "customer_name": job.get("customer_name") or "—",
        "crew_display": job.get("crew_display") or job.get("crew") or "—",
        "status_display": status_label,
        "status_class": _calendar_status_class(job),
        "pickup_address": job.get("pickup_address") or "",
        "delivery_address": job.get("delivery_address") or job.get("dropoff_address") or "",
        "phone": job.get("phone") or "",
        "notes": job.get("notes") or "",
        "tel_href": job.get("tel_href") or "",
        "sms_href": job.get("sms_href") or "",
        "pickup_map_url": job.get("pickup_map_url") or "",
        "pickup_address_2": job.get("pickup_address_2") or "",
        "pickup_2_map_url": job.get("pickup_2_map_url") or "",
        **wg_orders.copy_staff_fields(job),
        "delivery_map_url": job.get("delivery_map_url") or "",
        "furniture_token": job.get("furniture_token") or "",
        "furniture_status": job.get("furniture_status") or "",
        "furniture": job.get("furniture"),
        "job": job,
    }


def _sort_jobs_by_start_time(jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(jobs, key=job_start_sort_key)


def _group_calendar_jobs(
    jobs: List[Dict[str, Any]], start_iso: str, end_iso: str
) -> Dict[str, List[Dict[str, Any]]]:
    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for job in _dedupe_jobs_by_id(jobs):
        iso = job.get("date_iso") or ""
        if iso and start_iso <= iso <= end_iso:
            by_date.setdefault(iso, []).append(job)
    for iso in by_date:
        by_date[iso] = _sort_jobs_by_start_time(by_date[iso])
    return by_date


def _build_staff_calendar_month(
    jobs: List[Dict[str, Any]],
    year: int,
    month: int,
    today: date,
    selected_day_iso: str = "",
) -> Dict[str, Any]:
    grid_start, grid_end, month_first, month_last = _calendar_grid_bounds(year, month)
    by_date = _group_calendar_jobs(
        jobs, month_first.isoformat(), month_last.isoformat()
    )

    cells: List[Dict[str, Any]] = []
    month_grid: List[List[Dict[str, Any]]] = []
    week_row: List[Dict[str, Any]] = []
    current = grid_start
    today_iso = today.isoformat()
    while current <= grid_end:
        iso = current.isoformat()
        in_month = month_first <= current <= month_last
        day_jobs = by_date.get(iso, []) if in_month else []
        cell = {
            "date_iso": iso,
            "day_num": current.day,
            "in_month": in_month,
            "is_today": iso == today_iso,
            "has_jobs": bool(day_jobs),
            "job_count": len(day_jobs),
            "selected": iso == selected_day_iso,
            "jobs": [_calendar_job_card(job) for job in day_jobs],
        }
        cells.append(cell)
        week_row.append(cell)
        if len(week_row) == 7:
            month_grid.append(week_row)
            week_row = []
        current += timedelta(days=1)

    selected_jobs = by_date.get(selected_day_iso, []) if selected_day_iso else []
    prev_year, prev_month = _shift_month(year, month, -1)
    next_year, next_month = _shift_month(year, month, 1)
    is_current_month = year == today.year and month == today.month

    return {
        "view": CAL_VIEW_MONTH,
        "year": year,
        "month": month,
        "month_label": _month_heading(year, month).upper(),
        "weekday_labels": list(MONDAY_WEEKDAY_LABELS_SHORT),
        "cells": cells,
        "month_grid": month_grid,
        "selected_date_iso": selected_day_iso,
        "selected_date_display": _date_display(selected_day_iso) if selected_day_iso else "",
        "selected_jobs": selected_jobs,
        "prev_year": prev_year,
        "prev_month": prev_month,
        "next_year": next_year,
        "next_month": next_month,
        "is_current_month": is_current_month,
    }


def _build_staff_calendar_week(
    jobs: List[Dict[str, Any]],
    start_iso: str,
    end_iso: str,
    today: date,
    week_offset: int,
) -> Dict[str, Any]:
    by_date = _group_calendar_jobs(jobs, start_iso, end_iso)
    days: List[Dict[str, Any]] = []
    try:
        monday = date.fromisoformat(start_iso)
    except ValueError:
        monday, _ = week_range(today)
    weekday_names = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
    for offset in range(7):
        current = monday + timedelta(days=offset)
        iso = current.isoformat()
        day_jobs = by_date.get(iso, [])
        days.append(
            {
                "date_iso": iso,
                "day_num": current.day,
                "weekday_label": weekday_names[offset],
                "heading": "{0} {1}".format(weekday_names[offset], current.day),
                "is_today": current == today,
                "jobs": [_calendar_job_card(job) for job in day_jobs],
            }
        )
    sunday = monday + timedelta(days=6)
    start_iso = monday.isoformat()
    end_iso = sunday.isoformat()
    this_monday, _ = week_range(today)
    return {
        "view": CAL_VIEW_WEEK,
        "week_start": start_iso,
        "week_end": end_iso,
        "range_heading": _week_range_heading(monday, sunday),
        "weekday_labels": list(MONDAY_WEEKDAY_LABELS_SHORT),
        "days": days,
        "week_offset": week_offset,
        "prev_week_offset": week_offset - 1,
        "next_week_offset": week_offset + 1,
        "is_current_week": monday == this_monday and week_offset == 0,
        "year": monday.year,
        "month": monday.month,
    }


def _date_display(move_date: str) -> str:
    parts = format_display_date(move_date)
    return "{0} {1}".format(parts["weekday"], parts["day_month"])


def _week_label(start_iso: str, end_iso: str) -> str:
    start_parts = format_display_date(start_iso)
    end_parts = format_display_date(end_iso)
    return "{0} – {1}".format(start_parts["day_month"], end_parts["day_month"])


def _notes_text(booking: Dict[str, Any]) -> str:
    text = str(booking.get("notes") or "").strip()
    if not text or text in ("—", "-", "–"):
        return ""
    if text.lower() in ("not provided", "n/a", "na", "none"):
        return ""
    return text


def _should_hide_status(booking: Dict[str, Any]) -> bool:
    return job_status.display(booking) == "Cancelled"


def _unconfirmed_email_booking(booking: Dict[str, Any]) -> bool:
    """Check to Confirm (from email) is never shown to staff, even to the owner view."""
    return job_status.is_check_to_confirm(booking)


def _suburb_label(address: str) -> str:
    if not address:
        return ""
    label = pickup_suburb(address)
    if not label or label == "—":
        return address
    cleaned = re.sub(r"\s*W\.?A\.?\s*$", "", label, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*\d{4}\s*$", "", cleaned).strip()
    cleaned = re.sub(r"\s*W\.?A\.?\s*$", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned or label


def _scheduled_range_display(booking: Dict[str, Any]) -> str:
    start = normalize_time_input(booking.get("start_time"))
    finish = normalize_time_input(booking.get("finish_time"))
    if start and finish:
        return "{0} – {1}".format(format_time_12h(start), format_time_12h(finish))
    if start:
        return format_time_12h(start)
    if finish:
        return "{0} – {1}".format("TIME TBC", format_time_12h(finish))
    return "TIME TBC"


def _status_badge(booking: Dict[str, Any]) -> Tuple[str, bool]:
    status = job_status.display(booking)
    if status == "Completed":
        return "COMPLETED", True
    if status in ("Invoiced", "Paid", "On Route", "In Progress", "Confirmed"):
        return status.upper(), status in ("Invoiced", "Paid")
    return "", False


def _job_hours_payload(
    row: Dict[str, Any], today: date, hours_row: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    source = hours_row if hours_row is not None else row
    scheduled = staff_job_times.scheduled_hours(source)
    actual = staff_job_times.actual_hours(source, today)
    callout = staff_job_times.staff_callout_hours(row, source)
    break_h = staff_job_times.staff_break_hours(row, source)
    extra_h = staff_job_times.extra_paid_hours(source)
    paid = staff_job_times.paid_hours(
        source, today, pricing_booking=row
    )
    move = staff_job_times.booking_move_date(row)
    is_future = move is not None and move > today
    if actual is None:
        actual_display = "Not completed" if is_future else "—"
        paid_display = "—"
        has_actual_hours = False
    else:
        actual_display = staff_job_times.format_hours_short(actual) or "0hr"
        paid_display = staff_job_times.format_hours_short(paid) or "0hr"
        has_actual_hours = True
    import callout_pricing

    callout_label = staff_job_times.staff_callout_label(row, source) if callout else ""
    break_label = ""
    if break_h:
        break_label = "-{0}".format(staff_job_times.format_hours_short(break_h))
    extra_label = ""
    extra_minutes = staff_job_times.extra_paid_minutes(source)
    if extra_h:
        extra_label = "+{0}".format(staff_job_times.format_hours_short(extra_h))
    return {
        "scheduled_hours": scheduled,
        "scheduled_hours_display": staff_job_times.format_hours_short(scheduled)
        or "—",
        "scheduled_range_display": _scheduled_range_display(source),
        "actual_hours": actual,
        "actual_hours_display": actual_display,
        "has_actual_hours": has_actual_hours,
        "callout_hours": callout,
        "callout_hours_label": callout_label,
        "break_hours": break_h if break_h else None,
        "break_hours_label": break_label,
        "extra_pay_hours": extra_h,
        "extra_pay_hours_label": extra_label,
        "extra_paid_minutes": extra_minutes,
        "has_extra_pay": bool(extra_h),
        "paid_hours": paid,
        "paid_hours_display": paid_display,
    }


def _serialize_job(
    booking: Dict[str, Any],
    today: date,
    view_crew_id: Optional[int] = None,
    crew_hours: Optional[Dict[str, Any]] = None,
    view_crew_name: str = "",
) -> Dict[str, Any]:
    """Operational fields only — no rates, invoices, costs, or profit."""
    row = dict(booking)
    staff_times = staff_job_times.get_staff_job_times(
        row,
        crew_id=view_crew_id,
        crew_hours=crew_hours if view_crew_id else None,
        crew_name=view_crew_name if view_crew_id else "",
    )
    hours_row = staff_times["effective_row"]
    move_date = normalize_move_date(row.get("move_date")) or str(
        row.get("move_date") or ""
    ).strip()[:10]
    pickup = str(row.get("pickup_address") or "").strip()
    dropoff = str(row.get("delivery_address") or "").strip()
    phone = str(row.get("phone") or "").strip()
    stored_start = staff_times["booking_start"]
    display_start = staff_times["effective_start"]
    display_finish = staff_times["effective_finish"]
    start_hm = display_start or effective_start_hm(row)
    pickup_label = _suburb_label(pickup) if pickup else ""
    dropoff_label = _suburb_label(dropoff) if dropoff else ""
    times = staff_job_times.job_time_state(hours_row)
    owner_start_hm = staff_times["booking_start"]
    owner_finish_hm = staff_times["booking_finish"]
    personal_start_hm = staff_times["personal_start"]
    personal_finish_hm = staff_times["personal_finish"]
    hours = _job_hours_payload(row, today, hours_row=hours_row)
    estimated_minutes = staff_job_times.duration_hours_to_minutes(
        row.get("duration_hours")
    )
    estimated_duration = staff_job_times.format_hours_as_worked(
        row.get("duration_hours")
    ) or "—"
    status_display, is_done_status = _status_badge(row)
    status_value = job_status.display(row)
    callout_h = staff_job_times.callout_hours(row)
    crew_display = _crew_slash_display(row)
    payload = {
        "id": int(row["id"]),
        "date_iso": move_date,
        "date_display": _date_display(move_date) if move_date else "—",
        "start_time": format_time_12h(display_start)
        if display_start
        else ("TIME TBC" if not stored_start else format_time_12h(stored_start)),
        "start_hm": start_hm,
        "has_start_time": bool(display_start),
        "start_minutes": job_start_minutes(
            {
                "id": row.get("id"),
                "start_time": display_start,
                "start_hm": display_start or start_hm,
                "has_start_time": bool(display_start),
            }
        ),
        "owner_start_hm": owner_start_hm,
        "owner_finish_hm": owner_finish_hm,
        "personal_start_hm": personal_start_hm or owner_start_hm,
        "personal_finish_hm": personal_finish_hm or owner_finish_hm,
        "has_personal_time_override": staff_times["has_personal_override"],
        "booking_scheduled_range_display": _scheduled_range_display(row),
        "status": status_value,
        "callout_minutes_input": callout_pricing.minutes_for_booking(row)
        if callout_pricing.minutes_for_booking(row) is not None
        else 0,
        "customer_name": str(row.get("customer_name") or "").strip() or "—",
        "num_movers": int(row.get("num_movers") or 0),
        "pickup_address": pickup,
        "pickup_label": pickup_label or pickup,
        "dropoff_address": dropoff,
        "delivery_address": dropoff,
        "dropoff_label": dropoff_label or dropoff,
        "crew": crew_display,
        "crew_display": crew_display,
        "crew_names": work_periods.all_crew(row),
        # Main crew only (bookings.crew): the All Staff Edit crew checkboxes. Ticking from
        # crew_names moved Additional Crew into the main crew on save (fixed 2026-12-16).
        "main_crew_names": crew_from_storage(row.get("crew")),
        "work_period_role": staff_times["effective_row"].get(work_periods.STAFF_PERIOD_KEY) or "",
        "estimated_duration": estimated_duration,
        "estimated_minutes": estimated_minutes,
        "actual_worked_display": hours["actual_hours_display"],
        "has_actual_worked": hours["has_actual_hours"],
        "phone": phone,
        "notes": _notes_text(row),
        "tel_href": tel_href(phone),
        "sms_href": sms_href(phone),
        "pickup_map_url": apple_maps_url(pickup),
        "dropoff_map_url": apple_maps_url(dropoff),
        "delivery_map_url": apple_maps_url(dropoff),
        "status_display": status_display,
        "is_completed_status": bool(times.get("is_completed_status")) or is_done_status,
    }
    payload.update(pickups.staff_fields(row))
    payload.update(wg_orders.staff_fields(row))
    payload.update(times)
    payload.update(hours)
    payload["status_display"] = status_display
    payload["is_completed_status"] = bool(times.get("is_completed_status")) or is_done_status
    return payload


def _hours_summary(jobs: List[Dict[str, Any]]) -> Dict[str, Any]:
    scheduled = 0.0
    actual = 0.0
    callout = 0.0
    break_total = 0.0
    paid = 0.0
    for job in jobs:
        scheduled += staff_job_times.hours_or_zero(job.get("scheduled_hours"))
        actual += staff_job_times.hours_or_zero(job.get("actual_hours"))
        callout += staff_job_times.hours_or_zero(job.get("callout_hours"))
        break_total += staff_job_times.hours_or_zero(job.get("break_hours"))
        job_paid = job.get("paid_hours")
        if job_paid is not None:
            paid += float(job_paid)
    scheduled = round(scheduled, 2)
    actual = round(actual, 2)
    callout = round(callout, 2)
    break_total = round(break_total, 2)
    paid = round(paid, 2)
    return {
        "job_count": len(jobs),
        "scheduled_hours": scheduled,
        "scheduled_display": staff_job_times.format_hours_short(scheduled) or "0hr",
        "actual_hours": actual,
        "actual_display": staff_job_times.format_hours_short(actual) or "0hr",
        "callout_hours": callout,
        "callout_display": staff_job_times.format_hours_short(callout) or "0hr",
        "paid_hours": paid,
        "paid_display": staff_job_times.format_hours_short(paid) or "0hr",
    }


def _paid_hours_summary(jobs: List[Dict[str, Any]]) -> Dict[str, Any]:
    paid_total = 0.0
    counted = 0
    for job in jobs:
        paid = job.get("paid_hours")
        if paid is None:
            continue
        paid_total += float(paid)
        counted += 1
    paid_total = round(paid_total, 2)
    return {
        "paid_hours": paid_total,
        "paid_display": staff_job_times.format_hours_short(paid_total) or "0hr",
        "paid_job_count": counted,
    }


def _today_paid_summary(jobs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Sum Paid Hours for today's jobs where Actual Hours is recorded."""
    paid_total = 0.0
    counted = 0
    for job in jobs:
        paid = job.get("paid_hours")
        if paid is None:
            continue
        paid_total += float(paid)
        counted += 1
    paid_total = round(paid_total, 2)
    count = len(jobs)
    return {
        "job_count": count,
        "paid_job_count": counted,
        "paid_hours": paid_total,
        "paid_display": staff_job_times.format_hours_short(paid_total) or "0hr",
        "jobs_heading": (
            "No jobs today"
            if count == 0
            else "{0} Job{1}".format(count, "" if count == 1 else "s").upper()
        ),
    }


def _week_days(
    jobs: List[Dict[str, Any]], start_iso: str, end_iso: str, today: date
) -> List[Dict[str, Any]]:
    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for job in jobs:
        by_date.setdefault(job.get("date_iso") or "", []).append(job)
    try:
        start = date.fromisoformat(start_iso)
        end = date.fromisoformat(end_iso)
    except ValueError:
        return []
    days: List[Dict[str, Any]] = []
    current = start
    today_iso = today.isoformat()
    weekdays = (
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    )
    while current <= end:
        iso = current.isoformat()
        day_jobs = by_date.get(iso, [])
        hours = _hours_summary(day_jobs)
        paid_summary = _paid_hours_summary(day_jobs)
        days.append(
            {
                "date_iso": iso,
                "heading": weekdays[current.weekday()],
                "date_display": _date_display(iso),
                "date_heading": _date_display(iso),
                "is_today": iso == today_iso,
                "jobs": day_jobs,
                "job_count": hours["job_count"],
                "scheduled_display": hours["scheduled_display"],
                "actual_display": hours["actual_display"],
                "callout_display": hours["callout_display"],
                "paid_display": paid_summary["paid_display"],
                "paid_hours": paid_summary["paid_hours"],
                "worked_minutes": int(round(paid_summary["paid_hours"] * 60)),
                "worked_display": paid_summary["paid_display"],
            }
        )
        current += timedelta(days=1)
    return days


def _is_upcoming_today_job(job: Dict[str, Any]) -> bool:
    if job.get("is_completed_status"):
        return False
    status = str(job.get("status") or "").strip().lower()
    return status not in ("completed", "paid", "invoiced", "cancelled")


def _build_today_individual_view(jobs: List[Dict[str, Any]]) -> Dict[str, Any]:
    count = len(jobs)
    upcoming = [job for job in jobs if _is_upcoming_today_job(job)]
    completed = [job for job in jobs if not _is_upcoming_today_job(job)]
    completed = [
        job for job in completed if str(job.get("status") or "").lower() != "cancelled"
    ]
    next_job = upcoming[0] if upcoming else None
    remaining_jobs = list(upcoming[1:]) + completed
    heading = "TODAY — {0} JOB{1}".format(count, "" if count == 1 else "S")
    return {
        "heading": heading,
        "job_count": count,
        "next_job": next_job,
        "remaining_jobs": remaining_jobs,
    }


def _owner_weekly_job_from_portal(job: Dict[str, Any]) -> Dict[str, Any]:
    duration = job.get("scheduled_hours_display") or ""
    if duration in ("—", ""):
        duration = ""
    return {
        "id": job.get("id"),
        "time_range": job.get("scheduled_range_display")
        or job.get("start_time")
        or "Time TBC",
        "duration_label": duration,
        "customer_name": job.get("customer_name") or "—",
        "num_movers": job.get("num_movers") or 0,
        "crew_display": job.get("crew_display") or job.get("crew") or "—",
        "pickup_address": job.get("pickup_address") or "—",
        "pickup_address_2": job.get("pickup_address_2") or "",
        "delivery_address": job.get("delivery_address") or job.get("dropoff_address") or "—",
        "phone": job.get("phone") or "—",
        "status": job.get("status") or job.get("status_display") or "",
        "notes": job.get("notes") or "",
        "actual_hours_display": job.get("actual_hours_display") or "—",
        "break_hours_label": job.get("break_hours_label") or "",
        "callout_hours_label": job.get("callout_hours_label") or "",
        "extra_pay_hours_label": job.get("extra_pay_hours_label") or "",
        "paid_hours": job.get("paid_hours"),
        "paid_hours_display": job.get("paid_hours_display") or "—",
        **wg_orders.copy_staff_fields(job),
        "furniture": job.get("furniture"),
    }


def _build_owner_weekly_from_jobs(
    jobs: List[Dict[str, Any]], start_iso: str, end_iso: str, today: date
) -> Dict[str, Any]:
    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for job in jobs:
        iso = job.get("date_iso") or ""
        if iso:
            by_date[iso].append(job)
    try:
        start = date.fromisoformat(start_iso)
        end = date.fromisoformat(end_iso)
    except ValueError:
        return {"days": [], "range_heading": "", "week_start": start_iso, "week_end": end_iso}
    days: List[Dict[str, Any]] = []
    current = start
    total_jobs = 0
    while current <= end:
        iso = current.isoformat()
        day_jobs = [
            _owner_weekly_job_from_portal(job)
            for job in _sort_jobs_by_start_time(by_date.get(iso, []))
        ]
        total_jobs += len(day_jobs)
        days.append(
            {
                "date_iso": iso,
                "heading": _day_heading(current),
                "weekday": current.strftime("%A").upper(),
                "is_today": current == today,
                "is_weekend": current.weekday() >= 5,
                "jobs": day_jobs,
                "is_empty": not day_jobs,
            }
        )
        current += timedelta(days=1)
    monday = start
    sunday = end
    return {
        "week_start": start_iso,
        "week_end": end_iso,
        "range_heading": _week_range_heading(monday, sunday),
        "prev_week": (monday - timedelta(days=7)).isoformat(),
        "next_week": (monday + timedelta(days=7)).isoformat(),
        "this_week": monday.isoformat(),
        "is_this_week": False,
        "days": days,
        "total_jobs": total_jobs,
    }


def _history_weeks(
    jobs: List[Dict[str, Any]], today: date
) -> List[Dict[str, Any]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for job in jobs:
        iso = job.get("date_iso") or ""
        try:
            move = date.fromisoformat(iso)
        except ValueError:
            continue
        monday, sunday = week_range(move)
        key = monday.isoformat()
        grouped.setdefault(key, []).append(job)
    weeks: List[Dict[str, Any]] = []
    for monday_iso in sorted(grouped.keys(), reverse=True):
        monday = date.fromisoformat(monday_iso)
        sunday = monday + timedelta(days=6)
        week_jobs = grouped[monday_iso]
        week_jobs.sort(
            key=lambda job: (
                job.get("date_iso") or "",
                *job_start_sort_key(job),
            ),
            reverse=True,
        )
        summary = _hours_summary(week_jobs)
        weeks.append(
            {
                "week_start": monday_iso,
                "week_end": sunday.isoformat(),
                "label": _week_label(monday_iso, sunday.isoformat()),
                "is_current": week_range(today)[0].isoformat() == monday_iso,
                "jobs": week_jobs,
                "job_count": summary["job_count"],
                "paid_hours": summary["paid_hours"],
                "paid_display": summary["paid_display"],
                "scheduled_display": summary["scheduled_display"],
                "actual_display": summary["actual_display"],
                "callout_display": summary["callout_display"],
            }
        )
    return weeks


def _booking_date_iso(booking: Dict[str, Any]) -> str:
    return normalize_move_date(booking.get("move_date")) or str(
        booking.get("move_date") or ""
    ).strip()[:10]


def _staff_assigned(booking: Dict[str, Any], staff: str) -> bool:
    if not staff:
        return False
    return staff in work_periods.all_crew(booking)


def _load_all_rows(
    start_iso: str, end_iso: str, *, hide_cancelled: bool = True
) -> List[Dict[str, Any]]:
    if not start_iso or not end_iso:
        return []
    rows = [dict(row) for row in db.list_between_dates(start_iso, end_iso)]
    matched: List[Dict[str, Any]] = []
    for row in rows:
        if _unconfirmed_email_booking(row):
            continue
        if hide_cancelled and _should_hide_status(row):
            continue
        move_iso = _booking_date_iso(row)
        if move_iso and start_iso <= move_iso <= end_iso:
            matched.append(row)
    if matched:
        db.attach_extra_charges(matched)
    return matched


def _jobs_for_staff_name(
    jobs: List[Dict[str, Any]], staff_name: str
) -> List[Dict[str, Any]]:
    if not staff_name:
        return []
    matched = [
        job
        for job in jobs
        if staff_name in (job.get("crew_names") or [])
    ]
    matched.sort(key=job_start_sort_key)
    return matched


def _build_today_by_staff(
    jobs: List[Dict[str, Any]],
    roster: List[Dict[str, Any]],
    bookings_by_id: Dict[int, Dict[str, Any]],
    today: date,
) -> List[Dict[str, Any]]:
    """All Staff today: job cards use booking times; paid hours are per crew member."""
    booking_ids = list(bookings_by_id.keys())
    blocks: List[Dict[str, Any]] = []
    for member in roster:
        member_jobs = _jobs_for_staff_name(jobs, member["name"])
        crew_id = int(member.get("id") or 0)
        crew_hours_map = (
            db.map_booking_crew_hours(booking_ids, crew_id) if crew_id else {}
        )
        paid_total = 0.0
        paid_count = 0
        for job in member_jobs:
            booking = bookings_by_id.get(int(job.get("id") or 0))
            if not booking:
                continue
            staff_times = staff_job_times.get_staff_job_times(
                booking,
                crew_id=crew_id or None,
                crew_hours=crew_hours_map.get(int(booking["id"])),
                crew_name=member["name"],
            )
            paid = staff_job_times.paid_hours(staff_times["effective_row"], today)
            if paid is not None:
                paid_total += float(paid)
                paid_count += 1
        paid_total = round(paid_total, 2)
        blocks.append(
            {
                "staff_id": member["id"],
                "staff": member["name"],
                "jobs": member_jobs,
                "job_count": len(member_jobs),
                "paid_display": staff_job_times.format_hours_short(paid_total)
                or "0hr",
            }
        )
    return blocks


def _build_all_staff_week(
    jobs: List[Dict[str, Any]],
    start_iso: str,
    end_iso: str,
    today: date,
    roster: List[Dict[str, Any]],
) -> Dict[str, Any]:
    by_date: Dict[str, Dict[str, List[Dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for job in jobs:
        iso = job.get("date_iso") or ""
        for member in roster:
            if member["name"] in (job.get("crew_names") or []):
                by_date[iso][member["name"]].append(job)
    try:
        start = date.fromisoformat(start_iso)
        end = date.fromisoformat(end_iso)
    except ValueError:
        return {"days": [], "week_label": "", "week_paid_display": "0hr"}

    weekdays = (
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    )
    days: List[Dict[str, Any]] = []
    week_paid_total = 0.0
    current = start
    today_iso = today.isoformat()
    while current <= end:
        iso = current.isoformat()
        staff_blocks: List[Dict[str, Any]] = []
        for member in roster:
            member_jobs = _sort_jobs_by_start_time(
                by_date.get(iso, {}).get(member["name"], [])
            )
            paid_summary = _paid_hours_summary(member_jobs)
            week_paid_total += paid_summary["paid_hours"]
            staff_blocks.append(
                {
                    "staff_id": member["id"],
                    "staff": member["name"],
                    "jobs": member_jobs,
                    "job_count": len(member_jobs),
                    "paid_display": paid_summary["paid_display"],
                }
            )
        days.append(
            {
                "date_iso": iso,
                "heading": weekdays[current.weekday()],
                "date_display": _date_display(iso),
                "is_today": iso == today_iso,
                "staff_blocks": staff_blocks,
                "has_jobs": any(block["job_count"] for block in staff_blocks),
            }
        )
        current += timedelta(days=1)
    week_paid_total = round(week_paid_total, 2)
    return {
        "week_label": _week_label(start_iso, end_iso),
        "week_start": start_iso,
        "week_end": end_iso,
        "days": days,
        "week_paid_display": staff_job_times.format_hours_short(week_paid_total)
        or "0hr",
        "week_paid_hours": week_paid_total,
    }


def _load_rows(staff: str, start_iso: str, end_iso: str) -> List[Dict[str, Any]]:
    """Server-side fetch: date window, then only the logged-in staff's crew jobs."""
    if not staff or not start_iso or not end_iso:
        return []
    rows = [dict(row) for row in db.list_between_dates(start_iso, end_iso)]
    matched: List[Dict[str, Any]] = []
    for row in rows:
        if not _staff_assigned(row, staff):
            continue
        if _should_hide_status(row) or _unconfirmed_email_booking(row):
            continue
        move_iso = _booking_date_iso(row)
        if move_iso and start_iso <= move_iso <= end_iso:
            matched.append(row)
    if matched:
        db.attach_extra_charges(matched)
    return matched


def _split_job_sections(
    jobs: List[Dict[str, Any]], today: date
) -> List[Dict[str, Any]]:
    today_iso = today.isoformat()
    future: List[Dict[str, Any]] = []
    today_jobs: List[Dict[str, Any]] = []
    past: List[Dict[str, Any]] = []
    for job in jobs:
        iso = job.get("date_iso") or ""
        if iso == today_iso:
            today_jobs.append(job)
        elif iso > today_iso:
            future.append(job)
        else:
            past.append(job)
    future.sort(
        key=lambda job: (
            job.get("date_iso") or "",
            *job_start_sort_key(job),
        )
    )
    today_jobs.sort(key=job_start_sort_key)
    past.sort(
        key=lambda job: (
            job.get("date_iso") or "",
            *job_start_sort_key(job),
        ),
        reverse=True,
    )
    return [
        {"key": "future", "title": "Future", "jobs": future},
        {"key": "today", "title": "Today", "jobs": today_jobs},
        {"key": "past", "title": "Past", "jobs": past},
    ]


def build_staff_portal(
    staff_name: str = "",
    range_key: str = RANGE_TODAY,
    today: Optional[date] = None,
    week_offset: int = 0,
    staff_id: Any = None,
    calendar_year: Any = None,
    calendar_month: Any = None,
    calendar_day: Any = None,
    view_staff_id: Any = None,
    cal_view: Any = CAL_VIEW_MONTH,
    include_star_points: bool = True,
) -> Dict[str, Any]:
    if today is None:
        today = perth_today()

    roster = _staff_roster()
    staff, selected_staff_id, is_all_staff = resolve_portal_staff(
        view_staff_id,
        staff_name,
        staff_id,
    )
    active_range = normalize_range(range_key)
    offset = normalize_week_offset(week_offset)
    cal_year, cal_month = normalize_calendar_month(calendar_year, calendar_month, today)
    selected_day = normalize_calendar_day(calendar_day, cal_year, cal_month)
    active_cal_view = normalize_cal_view(cal_view)
    start_iso, end_iso = _range_dates(
        active_range,
        today,
        offset,
        cal_year,
        cal_month,
        active_cal_view,
        selected_day,
    )

    view_crew_id: Optional[int] = None
    if not is_all_staff and selected_staff_id not in (None, "", STAFF_VIEW_ALL):
        try:
            view_crew_id = int(selected_staff_id)
        except (TypeError, ValueError):
            view_crew_id = None

    if is_all_staff:
        hide_cancelled = active_range != RANGE_WEEK
        bookings = _load_all_rows(start_iso, end_iso, hide_cancelled=hide_cancelled)
    elif staff:
        bookings = _load_rows(staff, start_iso, end_iso)
    else:
        bookings = []

    crew_hours_map: Dict[int, Dict[str, Any]] = {}
    if view_crew_id and bookings:
        crew_hours_map = db.map_booking_crew_hours(
            [int(b["id"]) for b in bookings], view_crew_id
        )

    jobs: List[Dict[str, Any]] = []
    for booking in bookings:
        bid = int(booking["id"])
        jobs.append(
            _serialize_job(
                booking,
                today,
                view_crew_id=view_crew_id,
                crew_hours=crew_hours_map.get(bid),
                view_crew_name=staff if view_crew_id else "",
            )
        )

    jobs = _dedupe_jobs_by_id(jobs)
    try:
        furniture_lists.attach_staff_links(jobs)
    except Exception:
        logger.exception("Furniture list links failed in Staff Portal")
    if active_range == RANGE_TODAY:
        jobs.sort(key=job_start_sort_key)
    else:
        jobs.sort(
            key=lambda job: (
                job.get("date_iso") or "",
                *job_start_sort_key(job),
            )
        )

    range_label = dict(RANGE_TABS).get(active_range, "Today")
    count = len(jobs)
    today_summary = None
    today_view = None
    today_by_staff: List[Dict[str, Any]] = []
    owner_weekly = None
    bookings_by_id = {int(b["id"]): dict(b) for b in bookings}
    if active_range == RANGE_TODAY:
        if is_all_staff:
            today_by_staff = _build_today_by_staff(
                jobs, roster, bookings_by_id, today
            )
            jobs_label = "{0} Job{1} today".format(
                count, "" if count == 1 else "s"
            )
        else:
            staff_jobs = jobs
            today_summary = _today_paid_summary(staff_jobs)
            today_view = _build_today_individual_view(staff_jobs)
            jobs_label = today_view["heading"]
    elif active_range == RANGE_CALENDAR:
        if active_cal_view == CAL_VIEW_WEEK:
            jobs_label = _week_range_heading(
                date.fromisoformat(start_iso), date.fromisoformat(end_iso)
            )
        else:
            jobs_label = _month_heading(cal_year, cal_month)
    elif active_range == RANGE_WEEK:
        if is_all_staff:
            jobs_label = "All Staff This Week"
        else:
            jobs_label = "{0} shift{1} this week".format(count, "" if count == 1 else "s")
    elif active_range == RANGE_HISTORY:
        jobs_label = "{0} past Job{1}".format(count, "" if count == 1 else "s")
    else:
        jobs_label = "{0} Job{1}".format(count, "" if count == 1 else "s")

    calendar_view = None
    if active_range == RANGE_CALENDAR:
        if active_cal_view == CAL_VIEW_WEEK:
            calendar_view = _build_staff_calendar_week(
                jobs, start_iso, end_iso, today, offset
            )
        else:
            calendar_view = _build_staff_calendar_month(
                jobs, cal_year, cal_month, today, selected_day
            )

    week_days: List[Dict[str, Any]] = []
    owner_weekly = None
    if active_range == RANGE_WEEK:
        if is_all_staff:
            owner_weekly = _build_owner_weekly_from_jobs(
                jobs, start_iso, end_iso, today
            )
        else:
            week_days = _week_days(jobs, start_iso, end_iso, today)

    history_weeks = (
        _history_weeks(jobs, today)
        if active_range == RANGE_HISTORY and not is_all_staff
        else []
    )
    summary = _hours_summary(jobs if not is_all_staff else [])
    paid_summary = _paid_hours_summary(jobs if not is_all_staff else [])
    work_days = _work_days_count(jobs if not is_all_staff else [])
    weekly_worked = None
    if active_range == RANGE_WEEK and not is_all_staff:
        weekly_worked = {
            "staff": staff,
            "week_start": start_iso,
            "week_end": end_iso,
            "week_label": _week_label(start_iso, end_iso),
            "minutes": int(round(paid_summary["paid_hours"] * 60)),
            "display": paid_summary["paid_display"],
            "estimated_minutes": int(round(summary["scheduled_hours"] * 60)),
            "estimated_display": summary["scheduled_display"],
            "work_days": work_days,
            "scheduled_display": summary["scheduled_display"],
            "actual_display": summary["actual_display"],
            "callout_display": summary["callout_display"],
            "paid_display": paid_summary["paid_display"],
            "scheduled_hours": summary["scheduled_hours"],
            "actual_hours": summary["actual_hours"],
            "callout_hours": summary["callout_hours"],
            "paid_hours": paid_summary["paid_hours"],
        }

    nav_day = selected_day
    if active_range == RANGE_CALENDAR and active_cal_view == CAL_VIEW_WEEK:
        nav_day = ""
    nav = portal_nav_params(
        staff_id=selected_staff_id,
        range_key=active_range,
        week_offset=offset,
        calendar_year=cal_year,
        calendar_month=cal_month,
        calendar_day=nav_day,
        cal_view=active_cal_view,
    )

    star_points_view = None
    star_points_history: List[Dict[str, Any]] = []
    if (
        include_star_points
        and not is_all_staff
        and selected_staff_id not in (None, "", STAFF_VIEW_ALL)
    ):
        try:
            crew_id = int(selected_staff_id)
        except (TypeError, ValueError):
            crew_id = 0
        if crew_id:
            star_points_view = star_points.build_star_rewards_view(
                db.get_crew_star_points(crew_id), db.get_crew_big_stars(crew_id)
            )
            star_points_history = star_points.build_star_points_history_views(
                db.list_crew_star_point_events(crew_id)
            )

    star_overview: List[Dict[str, Any]] = []
    if include_star_points and is_all_staff:
        rewards = db.get_all_crew_star_rewards()
        for member in roster:
            try:
                member_id = int(member.get("id"))
            except (TypeError, ValueError):
                continue
            if not member_id:
                continue
            counts = rewards.get(member_id, {"small": 0, "big": 0})
            star_overview.append(
                {"name": member["name"], "id": member_id, **star_points.build_star_rewards_view(counts["small"], counts["big"])}
            )

    return {
        "staff": staff,
        "star_overview": star_overview,
        "staff_options": [member["name"] for member in roster],
        "staff_roster": roster,
        "selected_staff_id": selected_staff_id,
        "is_all_staff": is_all_staff,
        "nav_params": nav,
        "range": active_range,
        "range_label": range_label,
        "range_tabs": RANGE_TABS,
        "start_date": start_iso,
        "end_date": end_iso,
        "week_offset": offset,
        "prev_week_offset": offset - 1,
        "next_week_offset": offset + 1,
        "calendar_year": cal_year,
        "calendar_month": cal_month,
        "calendar_day": selected_day,
        "cal_view": active_cal_view,
        "calendar": calendar_view,
        "jobs": jobs,
        "job_count": count,
        "jobs_label": jobs_label,
        "week_days": week_days,
        "owner_weekly": owner_weekly,
        "today_by_staff": today_by_staff,
        "history_weeks": history_weeks,
        "weekly_worked": weekly_worked,
        "summary": summary,
        "work_days": work_days,
        "today_summary": today_summary,
        "today_view": today_view,
        "star_points": star_points_view,
        "star_points_history": star_points_history,
    }


def _pdf_status_label(job: Dict[str, Any]) -> str:
    label = str(job.get("status_display") or "").strip()
    if not label:
        label = str(job.get("status") or "").strip()
    return label.replace("_", " ").upper()


def _pdf_job(job: Dict[str, Any], is_all_staff: bool) -> Dict[str, Any]:
    """PDF card fields, copied from the same job dict the Weekly screen renders."""
    duration = job.get("duration_label")
    if duration is None:
        duration = job.get("scheduled_hours_display") or ""
    if duration in ("—", ""):
        duration = ""
    time_range = (
        job.get("time_range")
        if is_all_staff
        else job.get("scheduled_range_display") or job.get("start_time")
    )
    return {
        "id": job.get("id"),
        "time_range": time_range or "TIME TBC",
        "duration_label": duration,
        "customer_name": job.get("customer_name") or "—",
        "num_movers": job.get("num_movers") or "",
        "crew_display": job.get("crew_display") or job.get("crew") or "—",
        "pickup_address": job.get("pickup_address") or "—",
        "pickup_address_2": job.get("pickup_address_2") or "",
        "delivery_address": job.get("delivery_address")
        or job.get("dropoff_address")
        or "—",
        "phone": job.get("phone") or "—",
        "status": _pdf_status_label(job),
        "notes": job.get("notes") or "",
        "actual_hours_display": job.get("actual_hours_display") or "—",
        "break_hours_label": job.get("break_hours_label") or "",
        "callout_hours_label": job.get("callout_hours_label") or "",
        "extra_pay_hours_label": job.get("extra_pay_hours_label") or "",
        "paid_hours_display": job.get("paid_hours_display") or "—",
        "show_movers": is_all_staff,
    }


def build_staff_weekly_pdf_schedule(
    view_staff_id: Any,
    week_offset: Any = 0,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Weekly PDF payload built from the exact data the Weekly screen renders.

    Calls build_staff_portal(range=week) so the PDF shares the screen's booking
    query, staff filter, cancelled rule, per-staff time overrides, start-time
    sort and Paid Hours maths. Only the presentation differs.
    """
    if today is None:
        today = perth_today()
    portal = build_staff_portal(
        range_key=RANGE_WEEK,
        today=today,
        week_offset=week_offset,
        view_staff_id=view_staff_id,
        include_star_points=False,
    )
    is_all_staff = bool(portal.get("is_all_staff"))
    start_iso = portal["start_date"]
    end_iso = portal["end_date"]
    monday = date.fromisoformat(start_iso)
    sunday = date.fromisoformat(end_iso)
    range_heading = _week_range_heading(monday, sunday)

    if is_all_staff:
        source_days = (portal.get("owner_weekly") or {}).get("days") or []
    else:
        source_days = portal.get("week_days") or []
    by_iso = {day.get("date_iso"): day for day in source_days}

    days: List[Dict[str, Any]] = []
    total_jobs = 0
    for offset in range(7):
        day_date = monday + timedelta(days=offset)
        iso = day_date.isoformat()
        source = by_iso.get(iso) or {}
        pdf_jobs = [_pdf_job(job, is_all_staff) for job in source.get("jobs") or []]
        total_jobs += len(pdf_jobs)
        days.append(
            {
                "date_iso": iso,
                "heading": _day_heading(day_date),
                "is_weekend": day_date.weekday() >= 5,
                "is_today": day_date == today,
                "is_empty": not pdf_jobs,
                "jobs": pdf_jobs,
                "paid_display": None
                if is_all_staff
                else (source.get("paid_display") or "0hr"),
            }
        )

    if is_all_staff:
        return {
            "mode": "all",
            "staff_id_key": STAFF_VIEW_ALL,
            "title": "WEEKLY SCHEDULE",
            "week_start": start_iso,
            "week_end": end_iso,
            "range_heading": range_heading,
            "subtitle_lines": [
                "All Staff · {0}".format(range_heading),
                "{0} job{1} · times and hours are per booking".format(
                    total_jobs, "" if total_jobs == 1 else "s"
                ),
            ],
            "days": days,
            "total_jobs": total_jobs,
        }

    worked = portal.get("weekly_worked") or {}
    staff = portal.get("staff") or ""
    return {
        "mode": "individual",
        "staff_id_key": portal.get("selected_staff_id"),
        "staff": staff,
        "title": "WEEKLY STAFF SCHEDULE",
        "week_start": start_iso,
        "week_end": end_iso,
        "range_heading": range_heading,
        "subtitle_lines": [
            "Staff: {0} · {1}".format(staff, range_heading),
            "Work Days {0} · Scheduled {1} · Actual {2} · Call Out {3} · "
            "Weekly Paid Hours: {4}".format(
                worked.get("work_days", 0),
                worked.get("scheduled_display") or "0hr",
                worked.get("actual_display") or "0hr",
                worked.get("callout_display") or "0hr",
                worked.get("paid_display") or "0hr",
            ),
        ],
        "weekly_paid_display": worked.get("paid_display") or "0hr",
        "days": days,
        "total_jobs": total_jobs,
    }
