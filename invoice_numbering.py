"""Sequential local invoice numbers (1, 2, 3…) stored in the database."""

import re
from datetime import date
from typing import Any, Dict, Optional

import database as db

DEFAULT_ABN = "93 645 845 227"
_INVOICE_NUMERIC_RE = re.compile(r"^INV[-\s]*(\d+)$", re.I)


def _numeric_suffix(raw: Optional[str]) -> Optional[int]:
    """Parse a plain or INV-prefixed invoice reference into its numeric part."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    match = _INVOICE_NUMERIC_RE.match(text)
    if match:
        return int(match.group(1))
    return None


def reference_number_for_booking(booking: Dict[str, Any]) -> Optional[int]:
    """
    Numeric invoice reference for display — stored invoice_number first, else booking id.
    Does not modify stored data.
    """
    if not isinstance(booking, dict):
        booking = dict(booking)
    stored = _numeric_suffix((booking.get("invoice_number") or "").strip())
    if stored is not None:
        return stored
    booking_id = booking.get("id")
    if booking_id is not None and str(booking_id).strip().isdigit():
        return int(booking_id)
    return None


def format_invoice_number(raw: Optional[str]) -> str:
    """
    Display format for a stored invoice number — INV25, INV100 (no zero-padding).

    Plain numeric values (e.g. "25") become INV25. INV-prefixed values are
    normalised. Non-standard stored values (e.g. legacy Xero codes) are returned
    unchanged.
    """
    num = _numeric_suffix(raw)
    if num is not None:
        return "INV{0}".format(num)
    text = (raw or "").strip()
    return text


def normalize_invoice_search_text(query: str) -> str:
    """Lowercase and remove spaces for invoice number matching."""
    return re.sub(r"\s+", "", (query or "").strip().lower())


def invoice_search_sql_clauses(query: str) -> tuple:
    """
    SQL OR-clauses matching bookings.invoice_number for a search query.

    Handles INV56, inv 56, plain 56 (numeric reference), case-insensitive.
    """
    compact = normalize_invoice_search_text(query)
    if not compact:
        return [], []

    safe = compact.replace("%", "").replace("_", "")
    clauses: list = []
    params: list = []

    normalized_col = "LOWER(REPLACE(COALESCE(invoice_number, ''), ' ', ''))"
    clauses.append("{0} LIKE ?".format(normalized_col))
    params.append("%{0}%".format(safe))

    numeric = _numeric_suffix(compact)
    if numeric is not None:
        for variant in (
            str(numeric),
            "inv{0}".format(numeric),
            "inv-{0}".format(numeric),
        ):
            clauses.append("{0} = ?".format(normalized_col))
            params.append(variant)
    return clauses, params


def numeric_sequence_value(raw: Optional[str]) -> int:
    """Extract the numeric sequence from a stored invoice number, if any."""
    num = _numeric_suffix(raw)
    return num if num is not None else 0


def display_invoice_number(booking: Dict[str, Any]) -> str:
    """Formatted invoice number for PDF/UI — uses booking id when none stored."""
    if not isinstance(booking, dict):
        booking = dict(booking)
    ref = reference_number_for_booking(booking)
    if ref is not None:
        return "INV{0}".format(ref)
    legacy = (booking.get("invoice_number") or "").strip()
    if legacy:
        return legacy
    return "—"


def stored_invoice_number_display(booking: Any) -> str:
    """
    Format a value already stored in bookings.invoice_number.

    Returns '' when that column is empty. Does not fall back to booking id
    and does not allocate a number. Dashboard display should use
    outstanding_invoices_data.dashboard_invoice_number_for_row instead,
    which matches Invoice PDF / invoice detail.
    """
    if booking is None:
        return ""
    if not isinstance(booking, dict):
        if hasattr(booking, "keys"):
            booking = dict(booking)
        else:
            return ""
    stored = str(booking.get("invoice_number") or "").strip()
    if not stored:
        return ""
    return format_invoice_number(stored)


def ensure_booking_invoice_number(booking_id: int) -> str:
    """
    Assign the next sequential invoice number when a booking has none yet.
    Editing, PDF download, and preview must not call this.
    """
    row = db.get_booking(booking_id)
    if not row:
        return ""
    booking = dict(row)
    existing = (booking.get("invoice_number") or "").strip()
    if existing:
        return existing

    number = str(db.allocate_invoice_number())
    fields = {"invoice_number": number}
    if not (booking.get("invoice_issue_date") or "").strip():
        # Invoice Date = the job date (not the day the number happened to be assigned).
        import invoice_dates

        issue = invoice_dates.default_issue_date(booking)
        fields["invoice_issue_date"] = issue
        fields["invoice_due_date"] = invoice_dates.due_date_for_issue(issue)
    db.update_booking_invoice_fields(booking_id, fields)
    return number
