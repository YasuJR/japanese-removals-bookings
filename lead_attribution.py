"""Website quote → booking attribution (2026-12-06).

The WordPress quote form saves every enquiry (private ``jr_enquiry`` post, reference ``WQ-<post id>``)
and then posts one **anonymous** lead record here (``POST /api/website-leads``): where the visitor
first came from (channel / utm / referrer host), the first page they landed on, the furniture-list
reference and keyed hashes (HMAC-SHA256 with the shared FURNITURE_ENQUIRY_KEY) of the email and
mobile. No name, email, phone or address is ever sent or stored here.

A lead is linked to **one** booking, only on deterministic evidence (never a guess):
  1. the quote reference "WQ-<n>" is in the booking's notes / Check-to-Confirm review text,
  2. the lead's furniture list (FL-XXXXXX) is the list linked to the booking,
  3. the booking's email or mobile gives the same hash, the quote was saved at most
     LINK_DAYS_BEFORE days before (or LINK_DAYS_AFTER after) the booking was created, and that
     customer has exactly one such booking (several → left unlinked).

Confirmed counting: ``booking_confirmations`` gets one row per booking the first time its status
moves from a non-confirmed status into CONFIRMED_STATUSES (database.py calls ``record_status``
in create / update / update_status). Later re-saves, Cancel → Confirm again etc. never add a
second row. Bookings already confirmed before tracking started are never counted.
Nothing here changes bookings, invoices or payments.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import config
import database as db
import db_backend

CONFIRMED_STATUSES = frozenset({"Confirmed", "On Route", "In Progress", "Completed", "Invoiced", "Paid"})
LINK_DAYS_BEFORE = 120
LINK_DAYS_AFTER = 14
# Office test quotes: open the site with ?utm_campaign=jr-internal-test. Stored and linked like any
# lead (so the whole flow can be checked in production) but left out of every count.
TEST_CAMPAIGN = "jr-internal-test"

UNKNOWN = "unknown"
CHANNELS: Dict[str, str] = {
    "google_organic": "Google search (organic)",
    "google_ads": "Google Ads",
    "google_maps": "Google Maps / Business Profile",
    "other_search": "Other search engine",
    "social": "Social media",
    "referral": "Other website",
    "campaign": "Campaign link (UTM)",
    "email": "Email link",
    UNKNOWN: "Unknown (不明)",
}

_QUOTE_REF = re.compile(r"\bWQ-(\d{1,10})\b", re.I)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HOST = re.compile(r"^[a-z0-9.-]{1,120}$")
_PATH = re.compile(r"^/[A-Za-z0-9/_\-.%~]{0,200}$")
_UTM = re.compile(r"^[A-Za-z0-9 _\-.+/:|]{0,80}$")
_FL = re.compile(r"^FL-[A-HJ-NP-Z2-9]{6}$")


# ---------------------------------------------------------------- tables

def ensure_tables(conn) -> None:
    pk = "SERIAL PRIMARY KEY" if db_backend.is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS website_leads (
            id {pk},
            quote_ref TEXT NOT NULL UNIQUE,
            saved_at TEXT NOT NULL DEFAULT '',
            received_at TEXT NOT NULL DEFAULT '',
            channel TEXT NOT NULL DEFAULT 'unknown',
            utm_source TEXT NOT NULL DEFAULT '',
            utm_medium TEXT NOT NULL DEFAULT '',
            utm_campaign TEXT NOT NULL DEFAULT '',
            referrer_host TEXT NOT NULL DEFAULT '',
            landing_page TEXT NOT NULL DEFAULT '',
            furniture_list TEXT NOT NULL DEFAULT '',
            email_hash TEXT NOT NULL DEFAULT '',
            phone_hash TEXT NOT NULL DEFAULT '',
            booking_id INTEGER,
            linked_by TEXT NOT NULL DEFAULT '',
            linked_at TEXT NOT NULL DEFAULT '',
            is_test INTEGER NOT NULL DEFAULT 0
        )
        """.format(pk=pk)
    )
    if db_backend.is_postgres():
        conn.execute("ALTER TABLE website_leads ADD COLUMN IF NOT EXISTS is_test INTEGER NOT NULL DEFAULT 0")
    elif "is_test" not in {dict(r)["name"] for r in conn.execute("PRAGMA table_info(website_leads)").fetchall()}:
        conn.execute("ALTER TABLE website_leads ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_website_leads_saved ON website_leads(saved_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_website_leads_booking ON website_leads(booking_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS booking_confirmations (
            id {pk},
            booking_id INTEGER NOT NULL UNIQUE,
            first_confirmed_at TEXT NOT NULL DEFAULT '',
            from_status TEXT NOT NULL DEFAULT '',
            to_status TEXT NOT NULL DEFAULT ''
        )
        """.format(pk=pk)
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_booking_confirmations_at ON booking_confirmations(first_confirmed_at)")
    conn.execute("CREATE TABLE IF NOT EXISTS measurement_meta (meta_key TEXT PRIMARY KEY, meta_value TEXT NOT NULL DEFAULT '')")
    conn.execute(
        "INSERT INTO measurement_meta (meta_key, meta_value) VALUES ('tracking_started_at', ?) ON CONFLICT (meta_key) DO NOTHING",
        (now_iso(),),
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: Any) -> Optional[datetime]:
    """ISO UTC ("...Z"), or a booking's created_at ("YYYY-MM-DD HH:MM:SS[.ffffff][+00]", UTC)."""
    value = str(text or "").strip()
    if not value:
        return None
    value = value.replace("Z", "+00:00").replace("T", " ")
    for candidate in (value, value[:19]):
        try:
            moment = datetime.fromisoformat(candidate)
            return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_perth(text: Any) -> str:
    moment = _parse(text)
    if moment is None:
        return ""
    return moment.astimezone(ZoneInfo(config.TIMEZONE)).strftime("%a %-d %b %Y, %-I:%M %p")


def tracking_started_at() -> str:
    with db.get_connection() as conn:
        row = conn.execute("SELECT meta_value FROM measurement_meta WHERE meta_key = 'tracking_started_at'").fetchone()
    return str(dict(row)["meta_value"]) if row else ""


# ---------------------------------------------------------------- contact hashes

def norm_email(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if "@" in text else ""


def norm_phone(value: Any) -> str:
    """Last 9 digits of an Australian number (04… / +61 4… / spaces / hyphens all equal)."""
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("0061"):
        digits = digits[2:]
    if digits.startswith("61") and len(digits) >= 11:
        digits = "0" + digits[2:]
    return digits[-9:] if len(digits) >= 8 else ""


def contact_hash(kind: str, value: str) -> str:
    """HMAC-SHA256(key=FURNITURE_ENQUIRY_KEY, "email:<lower email>" / "phone:<last 9 digits>").
    The website computes the same value (inc/attribution.php)."""
    key = config.furniture_enquiry_key()
    if not key or not value:
        return ""
    return hmac.new(key.encode("utf-8"), "{0}:{1}".format(kind, value).encode("utf-8"), hashlib.sha256).hexdigest()


def booking_hashes(booking: Dict[str, Any]) -> Tuple[str, str]:
    return contact_hash("email", norm_email(booking.get("email"))), contact_hash("phone", norm_phone(booking.get("phone")))


# ---------------------------------------------------------------- confirmations

def record_status(conn, booking_id: int, old_status: Optional[str], new_status: str) -> None:
    """First move into a confirmed status → one row (never a second one for the same booking)."""
    if new_status not in CONFIRMED_STATUSES or (old_status in CONFIRMED_STATUSES):
        return
    conn.execute(
        "INSERT INTO booking_confirmations (booking_id, first_confirmed_at, from_status, to_status) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (booking_id) DO NOTHING",
        (int(booking_id), now_iso(), str(old_status or "(new booking)"), new_status),
    )


# ---------------------------------------------------------------- receiving leads

class LeadError(ValueError):
    pass


def clean_lead(payload: Dict[str, Any]) -> Dict[str, str]:
    """Strict whitelist: anything that could be personal data is rejected, not stored."""
    if not isinstance(payload, dict):
        raise LeadError("JSON object expected")
    ref = str(payload.get("quote_ref") or "").strip().upper()
    if not re.fullmatch(r"WQ-\d{1,10}", ref):
        raise LeadError("quote_ref must look like WQ-123")
    saved = _parse(payload.get("saved_at"))
    if saved is None:
        raise LeadError("saved_at must be an ISO date-time")
    channel = str(payload.get("channel") or UNKNOWN).strip().lower()
    if channel not in CHANNELS:
        channel = UNKNOWN
    out = {"quote_ref": ref, "saved_at": _iso(saved), "channel": channel}
    host = str(payload.get("referrer_host") or "").strip().lower()
    out["referrer_host"] = host if _HOST.match(host) else ""
    path = str(payload.get("landing_page") or "").strip()
    out["landing_page"] = path if _PATH.match(path) else ""
    for key in ("utm_source", "utm_medium", "utm_campaign"):
        value = str(payload.get(key) or "").strip()
        out[key] = value if _UTM.match(value) and "@" not in value else ""
    fl = str(payload.get("furniture_list") or "").strip().upper()
    out["furniture_list"] = fl if _FL.match(fl) else ""
    for key in ("email_hash", "phone_hash"):
        value = str(payload.get(key) or "").strip().lower()
        out[key] = value if _HEX64.match(value) else ""
    out["is_test"] = 1 if out["utm_campaign"].lower() == TEST_CAMPAIGN else 0
    return out


def receive_lead(payload: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Store one lead (idempotent on quote_ref: a re-send never counts twice). → (row, created)."""
    lead = clean_lead(payload)
    with db.get_connection() as conn:
        existing = conn.execute("SELECT * FROM website_leads WHERE quote_ref = ?", (lead["quote_ref"],)).fetchone()
        if existing:
            return dict(existing), False
        conn.execute(
            "INSERT INTO website_leads (quote_ref, saved_at, received_at, channel, utm_source, utm_medium, utm_campaign, "
            "referrer_host, landing_page, furniture_list, email_hash, phone_hash, is_test) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (quote_ref) DO NOTHING",
            (lead["quote_ref"], lead["saved_at"], now_iso(), lead["channel"], lead["utm_source"], lead["utm_medium"],
             lead["utm_campaign"], lead["referrer_host"], lead["landing_page"], lead["furniture_list"],
             lead["email_hash"], lead["phone_hash"], lead["is_test"]),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM website_leads WHERE quote_ref = ?", (lead["quote_ref"],)).fetchone())
    link_lead(row)
    return get_lead(row["quote_ref"]) or row, True


def get_lead(quote_ref: str) -> Optional[Dict[str, Any]]:
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM website_leads WHERE quote_ref = ?", (str(quote_ref).upper(),)).fetchone()
    return dict(row) if row else None


def lead_for_booking(booking_id: int) -> Optional[Dict[str, Any]]:
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM website_leads WHERE booking_id = ?", (int(booking_id),)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------- linking (deterministic only)

def _booking_text(booking: Dict[str, Any]) -> str:
    return " ".join(str(booking.get(k) or "") for k in ("notes", "gmail_review_json"))


def _booking_fl(conn, booking_id: int) -> str:
    row = conn.execute("SELECT public_id FROM furniture_lists WHERE booking_id = ? ORDER BY id DESC", (int(booking_id),)).fetchone()
    return str(dict(row)["public_id"]) if row else ""


def _in_window(lead: Dict[str, Any], booking: Dict[str, Any]) -> bool:
    saved, created = _parse(lead.get("saved_at")), _parse(booking.get("created_at"))
    if saved is None or created is None:
        return False
    return created - timedelta(days=LINK_DAYS_BEFORE) <= saved <= created + timedelta(days=LINK_DAYS_AFTER)


def _set_link(conn, lead_id: int, booking_id: int, how: str) -> bool:
    taken = conn.execute("SELECT id FROM website_leads WHERE booking_id = ?", (int(booking_id),)).fetchone()
    if taken:
        return False
    cur = conn.execute(
        "UPDATE website_leads SET booking_id = ?, linked_by = ?, linked_at = ? WHERE id = ? AND booking_id IS NULL",
        (int(booking_id), how, now_iso(), int(lead_id)),
    )
    return bool(getattr(cur, "rowcount", 1))


def link_booking(booking_id: int) -> Optional[str]:
    """Called after a booking is created / saved. Returns how it was linked, or None."""
    with db.get_connection() as conn:
        if conn.execute("SELECT id FROM website_leads WHERE booking_id = ?", (int(booking_id),)).fetchone():
            return None
        raw = conn.execute("SELECT * FROM bookings WHERE id = ?", (int(booking_id),)).fetchone()
        if raw is None:
            return None
        booking = dict(raw)
        open_leads = [dict(r) for r in conn.execute(
            "SELECT * FROM website_leads WHERE booking_id IS NULL ORDER BY saved_at DESC").fetchall()]
        if not open_leads:
            return None
        refs = {m.upper() for m in ("WQ-" + n for n in _QUOTE_REF.findall(_booking_text(booking)))}
        choice, how = None, ""
        by_ref = [l for l in open_leads if l["quote_ref"] in refs]
        if len(by_ref) == 1:
            choice, how = by_ref[0], "quote reference"
        if choice is None:
            fl = _booking_fl(conn, booking_id)
            # Office test quotes link ONLY by their WQ number (never by FL / contact: the office's own
            # phone or email can be on real bookings).
            by_fl = [l for l in open_leads if fl and l["furniture_list"] == fl and not l.get("is_test")]
            if len(by_fl) == 1:
                choice, how = by_fl[0], "furniture list"
        if choice is None:
            e_hash, p_hash = booking_hashes(booking)
            by_contact = [l for l in open_leads if not l.get("is_test") and _in_window(l, booking) and (
                (e_hash and l["email_hash"] == e_hash) or (p_hash and l["phone_hash"] == p_hash))]
            if by_contact and _only_booking_for_contact(conn, booking, by_contact[0]):
                choice, how = by_contact[0], "same email / mobile"   # newest quote of that customer
        if choice is None:
            return None
        ok = _set_link(conn, choice["id"], booking_id, how)
        conn.commit()
    return how if ok else None


def _contact_bookings(conn, lead: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Bookings (created in the lead's window) whose email / mobile hash equals the lead's."""
    saved = _parse(lead.get("saved_at"))
    if saved is None or not (lead.get("email_hash") or lead.get("phone_hash")):
        return []
    lo = (saved - timedelta(days=LINK_DAYS_AFTER)).strftime("%Y-%m-%d")
    hi = (saved + timedelta(days=LINK_DAYS_BEFORE + 1)).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT id, email, phone, created_at, status FROM bookings WHERE created_at >= ? AND created_at <= ?",
        (lo, hi),
    ).fetchall()
    out = []
    for raw in rows:
        booking = dict(raw)
        if str(booking.get("status") or "") == "Cancelled" or not _in_window(lead, booking):
            continue
        e_hash, p_hash = booking_hashes(booking)
        if (lead.get("email_hash") and e_hash == lead["email_hash"]) or (lead.get("phone_hash") and p_hash == lead["phone_hash"]):
            out.append(booking)
    return out


def _only_booking_for_contact(conn, booking: Dict[str, Any], lead: Dict[str, Any]) -> bool:
    ids = {int(b["id"]) for b in _contact_bookings(conn, lead)}
    return ids == {int(booking["id"])}


def link_lead(lead: Dict[str, Any]) -> Optional[str]:
    """Called when a lead arrives (the booking may already exist, e.g. created by phone first)."""
    if lead.get("booking_id"):
        return None
    with db.get_connection() as conn:
        found: List[Tuple[int, str]] = []
        like = "%{0}%".format(lead["quote_ref"])
        for raw in conn.execute("SELECT * FROM bookings WHERE notes LIKE ? OR gmail_review_json LIKE ?", (like, like)).fetchall():
            booking = dict(raw)
            refs = {("WQ-" + n).upper() for n in _QUOTE_REF.findall(_booking_text(booking))}
            if lead["quote_ref"].upper() in refs:   # exact: WQ-12 must not match WQ-123
                found.append((int(booking["id"]), "quote reference"))
        if not found and lead.get("is_test"):
            return None   # office test quotes: WQ number only
        if not found and lead.get("furniture_list"):
            raw = conn.execute("SELECT booking_id FROM furniture_lists WHERE public_id = ? AND booking_id IS NOT NULL",
                               (lead["furniture_list"],)).fetchone()
            if raw:
                found.append((int(dict(raw)["booking_id"]), "furniture list"))
        if not found:
            matches = _contact_bookings(conn, lead)
            if len(matches) == 1:
                found.append((int(matches[0]["id"]), "same email / mobile"))
        if len({b for b, _ in found}) != 1:
            return None   # none, or several bookings: never guess
        booking_id, how = found[0]
        ok = _set_link(conn, lead["id"], booking_id, how)
        conn.commit()
    return how if ok else None


def relink_open_leads(days: int = LINK_DAYS_BEFORE) -> int:
    """Try again for unlinked recent leads (the booking may have been created or edited since)."""
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    with db.get_connection() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM website_leads WHERE booking_id IS NULL AND saved_at >= ?", (since,)).fetchall()]
    return sum(1 for lead in rows if link_lead(lead))


# ---------------------------------------------------------------- report

def report(days: int = 28, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    started = _parse(tracking_started_at()) or now
    since = max(now - timedelta(days=int(days)), started)
    since_iso = _iso(since)
    with db.get_connection() as conn:
        all_leads = [dict(r) for r in conn.execute(
            "SELECT * FROM website_leads WHERE saved_at >= ? ORDER BY saved_at DESC", (since_iso,)).fetchall()]
        all_confirmations = [dict(r) for r in conn.execute(
            "SELECT c.booking_id, c.first_confirmed_at, c.from_status, l.channel, l.quote_ref, l.landing_page, "
            "COALESCE(l.is_test, 0) AS is_test FROM booking_confirmations c "
            "JOIN bookings b ON b.id = c.booking_id "            # deleted bookings are not counted
            "LEFT JOIN website_leads l ON l.booking_id = c.booking_id "
            "WHERE c.first_confirmed_at >= ? ORDER BY c.first_confirmed_at DESC", (since_iso,)).fetchall()]
    leads = [l for l in all_leads if not l.get("is_test")]
    confirmations = [c for c in all_confirmations if not c.get("is_test")]
    test_leads = [l for l in all_leads if l.get("is_test")]
    rows: Dict[str, Dict[str, Any]] = {k: {"channel": k, "label": v, "quotes": 0, "linked": 0, "confirmed": 0} for k, v in CHANNELS.items()}
    for lead in leads:
        rows[lead["channel"] if lead["channel"] in rows else UNKNOWN]["quotes"] += 1
        if lead.get("booking_id"):
            rows[lead["channel"] if lead["channel"] in rows else UNKNOWN]["linked"] += 1
    for item in confirmations:
        rows[item.get("channel") or UNKNOWN]["confirmed"] += 1
    landing: Dict[str, Dict[str, int]] = {}
    for lead in leads:
        page = lead.get("landing_page") or "(unknown)"
        landing.setdefault(page, {"quotes": 0})["quotes"] += 1
    for lead in leads:
        lead["saved_display"] = format_perth(lead.get("saved_at"))
        lead["channel_label"] = CHANNELS.get(lead["channel"], CHANNELS[UNKNOWN])
    for lead in test_leads:
        lead["saved_display"] = format_perth(lead.get("saved_at"))
        lead["channel_label"] = CHANNELS.get(lead["channel"], CHANNELS[UNKNOWN])
        lead["confirmed"] = any(c.get("quote_ref") == lead["quote_ref"] for c in all_confirmations)
    for item in confirmations:
        item["confirmed_display"] = format_perth(item.get("first_confirmed_at"))
        item["channel_label"] = CHANNELS.get(item.get("channel") or UNKNOWN, CHANNELS[UNKNOWN])
    return {
        "days": int(days),
        "since": since_iso,
        "since_display": format_perth(since_iso),
        "tracking_started": _iso(started),
        "tracking_started_display": format_perth(_iso(started)),
        "clipped": since > now - timedelta(days=int(days)),
        "rows": [r for r in rows.values() if r["quotes"] or r["confirmed"] or r["channel"] in ("google_organic", UNKNOWN)],
        "totals": {"quotes": len(leads), "linked": sum(1 for l in leads if l.get("booking_id")), "confirmed": len(confirmations),
                   "confirmed_from_quotes": sum(1 for c in confirmations if c.get("quote_ref"))},
        "landing_pages": sorted(landing.items(), key=lambda kv: (-kv[1]["quotes"], kv[0]))[:15],
        "leads": leads[:50],
        "test_leads": test_leads[:20],
        "confirmations": confirmations[:50],
    }
