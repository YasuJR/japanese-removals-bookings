"""Invoice Date (invoice_issue_date) rules — pure functions, no DB access.

The Invoice Date defaults to the booking's job date (move_date), not the day the
invoice happened to be created. The stored ``bookings.invoice_issue_date`` is what
every output shows (preview, PDF, Screenshot Mode, Save as Image, Xero), so these
rules only decide what gets *stored*:

* New invoice → the job date (Perth today only when the booking has no date).
* The office can type another date on Booking Edit → kept (``invoice_issue_date_manual``).
  Typing the job date itself (or clearing the field) goes back to "follow the job date".
* Not manual and not yet issued to the customer → follows the job date when the job date
  changes, and an old "created on" date on an upcoming job is replaced by the job date.
* An invoice already issued to the customer (sent, Invoiced, paid, receipt, authorised in
  Xero) never changes automatically.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import config

ISSUED_XERO_STATUSES = ("AUTHORISED", "SUBMITTED", "PAID")
ISSUED_JOB_STATUSES = ("Invoiced",)
ISSUED_PAYMENT_STATUSES = ("Paid", "Part Paid", "Partially Paid", "Overdue")


def perth_today() -> date:
    return datetime.now(ZoneInfo(config.TIMEZONE)).date()


def iso_date(value: Any) -> str:
    """YYYY-MM-DD from a str / date / datetime, else ''."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()[:10]
    if not text:
        return ""
    try:
        return datetime.strptime(text, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return ""


def parse_form_date(raw: Any) -> Tuple[str, Optional[str]]:
    """(iso, error). Blank → ('', None)."""
    text = str(raw or "").strip()
    if not text:
        return "", None
    iso = iso_date(text)
    if not iso or len(text) > 10 or not (2000 <= int(iso[:4]) <= 2100):
        return "", "Invoice Date must be a valid date (YYYY-MM-DD)."
    return iso, None


def job_date(booking: Dict[str, Any]) -> str:
    return iso_date((booking or {}).get("move_date"))


def default_issue_date(booking: Dict[str, Any]) -> str:
    """The job date, or Perth today when the booking has no valid date."""
    return job_date(booking) or perth_today().isoformat()


def stored_issue_date(booking: Dict[str, Any]) -> str:
    return iso_date((booking or {}).get("invoice_issue_date"))


def is_manual(booking: Dict[str, Any]) -> bool:
    try:
        return int((booking or {}).get("invoice_issue_date_manual") or 0) == 1
    except (TypeError, ValueError):
        return False


def issued_to_customer(booking: Dict[str, Any]) -> bool:
    """True once the customer may hold this invoice — its date is then frozen."""
    b = booking or {}
    if str(b.get("invoice_sent_at") or "").strip():
        return True
    if str(b.get("receipt_number") or "").strip():
        return True
    if str(b.get("paid_at") or "").strip():
        return True
    if str(b.get("status") or "").strip() in ISSUED_JOB_STATUSES:
        return True
    if str(b.get("payment_status") or "").strip() in ISSUED_PAYMENT_STATUSES:
        return True
    if str(b.get("invoice_status") or "").strip().upper() in ISSUED_XERO_STATUSES:
        return True
    return False


def display_issue_date(booking: Dict[str, Any]) -> str:
    """What every invoice output shows: the stored date, else the job date."""
    return stored_issue_date(booking) or default_issue_date(booking)


def due_date_for_issue(issue_iso: str) -> str:
    try:
        return (
            datetime.strptime(issue_iso, "%Y-%m-%d").date()
            + timedelta(days=config.INVOICE_DUE_DAYS)
        ).isoformat()
    except (TypeError, ValueError):
        return issue_iso or ""


def auto_issue_date(
    booking: Dict[str, Any],
    new_move_date: Any = None,
    previous_move_date: Any = None,
) -> str:
    """Stored date the automatic rule wants (may equal the current one).

    ``booking`` = the row before the save; ``new_move_date`` = the job date after it
    (defaults to the booking's own); ``previous_move_date`` = the job date before it.
    """
    stored = stored_issue_date(booking)
    new_job = iso_date(new_move_date) if new_move_date is not None else job_date(booking)
    prev_job = iso_date(previous_move_date)
    if stored and (is_manual(booking) or issued_to_customer(booking)):
        return stored
    if not new_job:
        return stored or perth_today().isoformat()
    if not stored:
        return new_job
    if stored in (new_job, prev_job):
        return new_job
    # An old "invoice created on" date on a job that has not happened yet: the
    # invoice cannot have been sent for it, so use the job date.
    if new_job >= perth_today().isoformat():
        return new_job
    return stored


def resolve_from_form(
    booking: Dict[str, Any], data: Dict[str, Any]
) -> Optional[Tuple[str, int]]:
    """(issue date, manual flag) for a Booking Edit save, or None when the form had no
    Invoice Date field (other forms never change it)."""
    if not data.get("invoice_issue_date_present"):
        return None
    new_job = iso_date(data.get("move_date")) or job_date(booking)
    posted = data.get("invoice_issue_date") or ""
    original = iso_date(data.get("invoice_issue_date_original"))
    if not posted:
        return (new_job or perth_today().isoformat()), 0
    if posted != original:
        # Typed by the office. Typing the job date itself = follow the job date again.
        return posted, (0 if posted == new_job else 1)
    issue = auto_issue_date(
        booking, new_move_date=new_job, previous_move_date=booking.get("move_date")
    )
    manual = 1 if (is_manual(booking) and issue != new_job) else 0
    return issue, manual


def changed_fields(
    booking: Dict[str, Any], issue: str, manual: int
) -> Dict[str, Any]:
    """Fields to write (empty when nothing changes). The due date moves with the issue
    date (issue + INVOICE_DUE_DAYS)."""
    fields: Dict[str, Any] = {}
    if issue and issue != stored_issue_date(booking):
        fields["invoice_issue_date"] = issue
        fields["invoice_due_date"] = due_date_for_issue(issue)
    if int(manual or 0) != (1 if is_manual(booking) else 0):
        fields["invoice_issue_date_manual"] = int(manual or 0)
    return fields
