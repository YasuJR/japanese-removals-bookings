"""Standard hourly rates by day of the week and crew size (2026-12-21).

The base hourly rate of a booking depends on its job date (move_date) and the number of
movers:

    Weekday (Mon–Fri)  1 man $143  2 men $215  3 men $287
    Saturday           1 man $163  2 men $235  3 men $307
    Sunday             1 man $183  2 men $255  3 men $327

The table is editable in Settings → Standard hourly rates and is stored in the database
(``integration_settings['standard_rates']``) so it survives redeploys. A job date is a
calendar date, so its weekday needs no time zone; "today" (no date yet) is Australia/Perth.
Crew sizes outside the table (4+ movers) have no standard rate: the rate is typed in.

Only *new* values use this: Booking New / Edit apply it when the hourly rate is still on
the standard (``hourly_rate_auto`` = 1), website quotes, SMS / email enquiries, WG Days and
the Period 2 default. Stored booking rates, issued invoices and payments are never changed.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

import config

SETTINGS_KEY = "standard_rates"
DAY_TYPES = ("weekday", "saturday", "sunday")
DAY_LABELS = {"weekday": "Weekday (Mon–Fri)", "saturday": "Saturday", "sunday": "Sunday"}
DAY_LABELS_JA = {"weekday": "平日（月〜金）", "saturday": "土曜日", "sunday": "日曜日"}
CREW_SIZES = (1, 2, 3)
DEFAULT_RATES: Dict[str, Dict[int, float]] = {
    "weekday": {1: 143.0, 2: 215.0, 3: 287.0},
    "saturday": {1: 163.0, 2: 235.0, 3: 307.0},
    "sunday": {1: 183.0, 2: 255.0, 3: 327.0},
}
MAX_RATE = 2000.0


def perth_today() -> date:
    return datetime.now(ZoneInfo(config.TIMEZONE)).date()


def _parse_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def day_type(move_date: Any = None) -> str:
    """weekday / saturday / sunday for a job date (Perth today when there is none)."""
    day = _parse_date(move_date) or perth_today()
    weekday = day.weekday()  # Monday = 0
    if weekday == 5:
        return "saturday"
    if weekday == 6:
        return "sunday"
    return "weekday"


def _clean(table: Any) -> Dict[str, Dict[int, float]]:
    out = {k: dict(v) for k, v in DEFAULT_RATES.items()}
    if not isinstance(table, dict):
        return out
    for day in DAY_TYPES:
        row = table.get(day)
        if not isinstance(row, dict):
            continue
        for size in CREW_SIZES:
            raw = row.get(str(size), row.get(size))
            try:
                value = round(float(raw), 2)
            except (TypeError, ValueError):
                continue
            if 0 < value <= MAX_RATE:
                out[day][size] = value
    return out


def get_rates() -> Dict[str, Dict[int, float]]:
    """The current table (DB, else the defaults). Never raises."""
    try:
        import database as db

        stored = db.get_integration_settings(SETTINGS_KEY) or {}
    except Exception:
        stored = {}
    return _clean(stored.get("rates"))


def save_rates(table: Dict[str, Dict[int, float]], username: str = "") -> None:
    import database as db

    clean = _clean(table)
    db.save_integration_settings(
        SETTINGS_KEY,
        {
            "rates": {d: {str(s): clean[d][s] for s in CREW_SIZES} for d in DAY_TYPES},
            "updated_at": datetime.now(ZoneInfo(config.TIMEZONE)).isoformat(timespec="seconds"),
            "updated_by": username,
        },
    )


def parse_settings_form(form) -> tuple:
    """(table, errors) from the Settings form fields rate_<day>_<size>."""
    table: Dict[str, Dict[int, float]] = {d: {} for d in DAY_TYPES}
    errors = []
    for day in DAY_TYPES:
        for size in CREW_SIZES:
            raw = (form.get("rate_{0}_{1}".format(day, size)) or "").strip()
            try:
                value = round(float(raw), 2)
                if not (0 < value <= MAX_RATE):
                    raise ValueError
            except (TypeError, ValueError):
                errors.append(
                    "{0} · {1}: enter a rate between $0.01 and ${2:,.0f}.".format(
                        DAY_LABELS[day], crew_label(size), MAX_RATE
                    )
                )
                continue
            table[day][size] = value
    return table, errors


def crew_label(size: int) -> str:
    return "1 Man" if int(size) == 1 else "{0} Men".format(int(size))


def rate_for(move_date: Any, num_movers: Any, rates: Optional[Dict[str, Dict[int, float]]] = None) -> Optional[float]:
    """Standard hourly rate, or None for a crew size outside the table."""
    try:
        size = int(num_movers)
    except (TypeError, ValueError):
        return None
    table = rates if rates is not None else get_rates()
    return table.get(day_type(move_date), {}).get(size)


def new_booking_pricing(move_date: Any, num_movers: Any, callout_minutes: int = 30) -> Dict[str, Any]:
    """Rate / call-out for a booking created outside the form (quote, SMS, email, WG Day):
    the standard rate, else the company default rate; call-out = rate × minutes / 60."""
    import callout_pricing
    from integrations import company_config

    rate = rate_for(move_date, num_movers)
    if rate is None:
        rate = float(company_config.default_invoice_fields()["hourly_rate"])
    return {
        "hourly_rate": float(rate),
        "callout_minutes": int(callout_minutes),
        "callout_fee": callout_pricing.fee_amount(rate, int(callout_minutes)),
    }


def describe(move_date: Any, num_movers: Any) -> str:
    rate = rate_for(move_date, num_movers)
    if rate is None:
        return ""
    return "{0} · {1}: ${2:.2f}/hr".format(DAY_LABELS[day_type(move_date)], crew_label(int(num_movers)), rate)


def rates_json() -> str:
    """The table for the browser (mover_pricing.js): {"weekday": {"1": 143.0, ...}, ...}."""
    table = get_rates()
    return json.dumps({d: {str(s): table[d][s] for s in CREW_SIZES} for d in DAY_TYPES})
