"""Daily Jobs page — all bookings on one calendar day."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

import database as db
import job_status
import wg_orders
from booking_times import (
    duration_hours_from_times,
    effective_finish_hm,
    effective_start_hm,
    format_time_12h,
    job_start_minutes,
    job_start_sort_key,
    normalize_time_input,
)
from crew import crew_from_storage
from display_dates import normalize_move_date


def format_job_duration_label(hours: Optional[float]) -> str:
    """Display hours as 2hr / 2.5hr / 2.25hr from Start–Finish duration."""
    if hours is None:
        return ""
    try:
        value = float(hours)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    rounded = round(value, 2)
    if abs(rounded - int(rounded)) < 1e-9:
        text = str(int(rounded))
    else:
        text = "{0:.2f}".format(rounded).rstrip("0").rstrip(".")
    return "{0}hr".format(text)


def callout_hours_from_booking(booking: Dict[str, Any]) -> Optional[float]:
    """Payroll call-out hours from callout_minutes (legacy fee/rate fallback)."""
    import callout_pricing

    return callout_pricing.callout_hours(booking)


def format_callout_hours_label(hours: Optional[float]) -> str:
    """Display as '+ 0.5hr call out'. Empty when there is no call-out time."""
    base = format_job_duration_label(hours)
    if not base:
        return ""
    return "+ {0} call out".format(base)


def _time_to_minutes(hm: str) -> int:
    parts = (hm or "08:00").split(":")
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except (IndexError, ValueError):
        return 8 * 60


def _crew_slash_display(booking: Dict[str, Any]) -> str:
    import work_periods

    names = crew_from_storage(booking.get("crew"))
    suffix = work_periods.additional_crew_suffix(booking, " / ")
    if suffix:
        return (" / ".join(names) if names else "—") + suffix
    return " / ".join(names) if names else "—"


def _date_heading(date_iso: str) -> str:
    try:
        return datetime.strptime(date_iso[:10], "%Y-%m-%d").strftime("%A, %d %B")
    except ValueError:
        return date_iso


def _serialize_job(booking: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(booking)
    iso = normalize_move_date(row.get("move_date"))
    if iso:
        row["move_date"] = iso
    start_hm = effective_start_hm(row)
    finish_hm = normalize_time_input(row.get("finish_time")) or effective_finish_hm(row)
    start_display = format_time_12h(start_hm)
    finish_display = format_time_12h(finish_hm)
    duration_hours = duration_hours_from_times(start_hm, finish_hm)
    callout_hours = callout_hours_from_booking(row)
    paid_hours = round((duration_hours or 0) + (callout_hours or 0), 2)
    crew_list = crew_from_storage(row.get("crew"))
    return {
        "id": int(row["id"]),
        "customer_name": (row.get("customer_name") or "—").strip(),
        "phone": (row.get("phone") or "").strip(),
        "pickup_address": (row.get("pickup_address") or "—").strip(),
        "pickup_address_2": (row.get("pickup_address_2") or "").strip(),
        **wg_orders.staff_fields(row),
        "delivery_address": (row.get("delivery_address") or "—").strip(),
        "notes": (row.get("notes") or "").strip(),
        "status": job_status.display(row),
        "num_movers": int(row.get("num_movers") or 0),
        "crew_display": _crew_slash_display(row),
        "crew_list": crew_list,
        "time_range": "{0} – {1}".format(start_display, finish_display),
        "duration_hours": duration_hours,
        "duration_label": format_job_duration_label(duration_hours),
        "callout_hours": callout_hours,
        "callout_hours_label": format_callout_hours_label(callout_hours),
        "paid_hours": paid_hours,
        "start_display": start_display,
        "finish_display": finish_display,
        "start_minutes": job_start_minutes(
            {
                "id": row.get("id"),
                "start_time": row.get("start_time"),
                "start_hm": start_hm,
                "has_start_time": bool(normalize_time_input(row.get("start_time"))),
            }
        ),
        "finish_minutes": _time_to_minutes(finish_hm),
    }


def build_daily_jobs(date_iso: str) -> Dict[str, Any]:
    """Load bookings for one day, sorted by start time."""
    date_iso = normalize_move_date(date_iso) or (date_iso or "").strip()
    rows = db.list_by_date(date_iso)
    # Crew documents (daily / weekly schedule): Check to Confirm email imports stay hidden.
    jobs = [_serialize_job(dict(row)) for row in rows if not job_status.is_check_to_confirm(row)]
    jobs.sort(key=job_start_sort_key)

    for index, job in enumerate(jobs, start=1):
        job["job_number"] = index
        job["job_label"] = "JOB {0}".format(index)

    crews: set = set()
    for job in jobs:
        crews.update(job.get("crew_list") or [])

    earliest: Optional[Dict[str, Any]] = None
    latest: Optional[Dict[str, Any]] = None
    if jobs:
        earliest = min(jobs, key=lambda job: job["start_minutes"])
        latest = max(jobs, key=lambda job: job["finish_minutes"])

    total_paid_hours = round(sum(float(job.get("paid_hours") or 0) for job in jobs), 2)

    return {
        "date_iso": date_iso,
        "date_heading": _date_heading(date_iso),
        "jobs": jobs,
        "summary": {
            "total_jobs": len(jobs),
            "crews": sorted(crews),
            "crew_display": " / ".join(sorted(crews)) if crews else "—",
            "earliest_start": earliest["start_display"] if earliest else "—",
            "latest_finish": latest["finish_display"] if latest else "—",
            "total_paid_hours": total_paid_hours,
            "total_paid_hours_label": format_job_duration_label(total_paid_hours)
            or "0hr",
        },
    }
