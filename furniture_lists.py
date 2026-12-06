"""Customer furniture lists: storage, access tokens, photos and booking links.

Access model
- Customer: only via the unguessable ``access_token`` in /furniture/<token>.
  The token gives access to that one list (and its photos) and nothing else.
- ``public_id`` (e.g. FL-7K3Q9P) is a short reference for enquiries/emails. It
  grants no access on its own; only office users can look a list up by it.
- Office (login_required): every list, edit, link/unlink to bookings.
- Staff Portal: a signed, expiring per-booking link (``staff_link_token``)
  that only shows lists for jobs the staff member can see in the portal.
"""

from __future__ import annotations

import io
import json
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl
from zoneinfo import ZoneInfo

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import config
import database as db
import furniture_catalog as catalog
import furniture_volumes

logger = logging.getLogger(__name__)

STATUS_NOT_STARTED = "not_started"
STATUS_IN_PROGRESS = "in_progress"
STATUS_SUBMITTED = "submitted"
STATUS_LABELS = {
    STATUS_NOT_STARTED: "Not started",
    STATUS_IN_PROGRESS: "In progress",
    STATUS_SUBMITTED: "Submitted",
}

SOURCE_BOOKING = "booking"
SOURCE_WEBSITE = "website"

MAX_PHOTOS = 30
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
PHOTO_MAX_EDGE = 2000
PHOTO_JPEG_QUALITY = 82
ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP", "GIF", "MPO"}
WEBSITE_LISTS_PER_IP_PER_HOUR = 20
STAFF_LINK_MAX_AGE = 60 * 60 * 24 * 30

RETURN_HOSTS = {"japaneseremovals.com.au", "www.japaneseremovals.com.au"}
# Website lists opened without a return address go back to the quote form here.
DEFAULT_RETURN_URL = "https://japaneseremovals.com.au/contact-us/"

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{24,64}$")
_PUBLIC_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PUBLIC_ID_RE = re.compile(r"\bFL[\s-]?([A-HJ-NP-Z2-9]{6})\b", re.IGNORECASE)

_LIST_COLUMNS = (
    "id, public_id, access_token, booking_id, source, status, contact_name, "
    "contact_email, contact_phone, contact_move_date, return_url, content_json, "
    "estimated_m3, item_count, photo_count, created_at, updated_at, submitted_at, "
    "last_edited_by, enquiry_received_at, enquiry_fetch_count, baseline_json, baseline_at, "
    "superseded_by_id, superseded_at, linked_at, link_method, contact_pickup, contact_delivery, "
    "match_status, match_reason"
)
# A booking can have several lists over time (a customer re-sent a new one). The current list is
# the one not replaced by a newer list; older ones stay linked as history.
_CURRENT_FIRST = "CASE WHEN superseded_by_id IS NULL THEN 0 ELSE 1 END, id DESC"


class FurnitureError(ValueError):
    """User-facing validation error."""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_perth(iso_text: Any) -> str:
    text = str(iso_text or "").strip()
    if not text:
        return ""
    try:
        moment = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return text
    local = moment.astimezone(ZoneInfo(config.TIMEZONE))
    return local.strftime("%a %-d %b %Y, %-I:%M %p")


def _row_dict(row: Any, versions: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """List row → view dict. ``versions`` = this list's history (booking-wide when linked);
    loaded here when not given (pages that show many lists pass them in one query)."""
    if row is None:
        return None
    item = dict(row)
    try:
        item["content"] = catalog.sanitize_content(
            json.loads(item.get("content_json") or "{}"), keep_units=True
        )
    except (TypeError, ValueError):
        item["content"] = catalog.sanitize_content({})
    if not item["content"]["rooms"] and item.get("status") == STATUS_NOT_STARTED:
        item["content"] = catalog.default_content()
    item["status_label"] = STATUS_LABELS.get(item.get("status"), "Not started")
    item["updated_display"] = format_perth(item.get("updated_at"))
    item["submitted_display"] = format_perth(item.get("submitted_at"))
    item["enquiry_display"] = format_perth(item.get("enquiry_received_at"))
    item["baseline"] = None
    if item.get("baseline_json"):
        try:
            item["baseline"] = catalog.sanitize_content(json.loads(item["baseline_json"]), keep_units=True)
        except (TypeError, ValueError):
            item["baseline"] = None
    item["baseline_display"] = format_perth(item.get("baseline_at"))
    _apply_history(item, versions)
    item["changes"] = catalog.compare_to_baseline(item["content"], item["baseline"])
    item["estimated_m3"] = float(item.get("estimated_m3") or 0)
    item["quote_flow"] = is_quote_flow(item)
    return item


def is_quote_flow(row: Dict[str, Any]) -> bool:
    """Flow A: a list started on the website, not (yet) tied to a booking. It is a draft until
    the website enquiry is sent; saving never notifies anyone."""
    return row.get("source") == SOURCE_WEBSITE and not row.get("booking_id")


def customer_status_label(row: Dict[str, Any]) -> str:
    if row.get("quote_flow") or is_quote_flow(row):
        if row.get("enquiry_received_at"):
            return "Received with your quote request"
        return "Draft — sent with your quote request"
    return row.get("status_label") or STATUS_LABELS.get(row.get("status"), "Not started")


def normalize_public_id(value: Any) -> str:
    match = PUBLIC_ID_RE.search(str(value or "").strip())
    return "FL-{0}".format(match.group(1).upper()) if match else ""


def _new_public_id(conn) -> str:
    for _ in range(50):
        candidate = "FL-" + "".join(secrets.choice(_PUBLIC_ALPHABET) for _ in range(6))
        if not conn.execute(
            "SELECT 1 FROM furniture_lists WHERE public_id = ?", (candidate,)
        ).fetchone():
            return candidate
    raise RuntimeError("Could not allocate a furniture list id")


def safe_return_url(value: Any) -> str:
    """Only allow https links back to the company website (no open redirects)."""
    text = str(value or "").strip()
    if not text or len(text) > 500:
        return ""
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in RETURN_HOSTS:
        return ""
    query = [(k, v) for k, v in parse_qsl(parsed.query) if k != "furniture_list"]
    return urlunparse(parsed._replace(query=urlencode(query), fragment=""))


def return_link(row: Dict[str, Any]) -> str:
    base = safe_return_url(row.get("return_url"))
    if not base and is_quote_flow(row):
        base = DEFAULT_RETURN_URL
    if not base:
        return ""
    parsed = urlparse(base)
    query = parse_qsl(parsed.query) + [("furniture_list", row["public_id"])]
    return urlunparse(parsed._replace(query=urlencode(query), fragment="quote"))


# ---------------------------------------------------------------- lookups

def get_by_token(token: Any) -> Optional[Dict[str, Any]]:
    text = str(token or "")
    if not _TOKEN_RE.match(text):
        return None
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT {0} FROM furniture_lists WHERE access_token = ?".format(_LIST_COLUMNS),
            (text,),
        ).fetchone()
    found = _row_dict(row)
    # Constant-time confirm (the SQL match already did the lookup).
    if found and not secrets.compare_digest(found["access_token"], text):
        return None
    return found


def get_by_id(list_id: Any) -> Optional[Dict[str, Any]]:
    try:
        lid = int(list_id)
    except (TypeError, ValueError):
        return None
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT {0} FROM furniture_lists WHERE id = ?".format(_LIST_COLUMNS), (lid,)
        ).fetchone()
    return _row_dict(row)


def get_by_public_id(value: Any) -> Optional[Dict[str, Any]]:
    public_id = normalize_public_id(value)
    if not public_id:
        return None
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT {0} FROM furniture_lists WHERE public_id = ?".format(_LIST_COLUMNS),
            (public_id,),
        ).fetchone()
    return _row_dict(row)


def get_for_booking(booking_id: Any) -> Optional[Dict[str, Any]]:
    try:
        bid = int(booking_id)
    except (TypeError, ValueError):
        return None
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT {0} FROM furniture_lists WHERE booking_id = ? ORDER BY {1} LIMIT 1".format(
                _LIST_COLUMNS, _CURRENT_FIRST
            ),
            (bid,),
        ).fetchone()
    return _row_dict(row)


def map_for_bookings(booking_ids: Iterable[Any]) -> Dict[int, Dict[str, Any]]:
    """booking_id → light summary (no content) for many bookings in one query."""
    ids = sorted({int(b) for b in booking_ids if str(b or "").strip().isdigit()})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT id, public_id, booking_id, status, estimated_m3, item_count, photo_count, "
            "updated_at FROM furniture_lists WHERE booking_id IN ({0}) ORDER BY {1}".format(
                placeholders, _CURRENT_FIRST
            ),
            tuple(ids),
        ).fetchall()
    out: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        bid = int(item["booking_id"])
        if bid in out:
            continue
        item["status_label"] = STATUS_LABELS.get(item.get("status"), "Not started")
        out[bid] = item
    return out


_LIST_INDEX_SQL = (
    "SELECT f.id, f.public_id, f.booking_id, f.source, f.status, f.contact_name, "
    "f.contact_email, f.contact_phone, f.contact_move_date, f.estimated_m3, "
    "f.item_count, f.photo_count, f.created_at, f.updated_at, f.submitted_at, f.match_status, f.match_reason, "
    "b.customer_name AS booking_customer, b.move_date AS booking_move_date, "
    "b.phone AS booking_phone, b.email AS booking_email "
    "FROM furniture_lists f LEFT JOIN bookings b ON b.id = f.booking_id "
    "ORDER BY f.updated_at DESC, f.id DESC"
)


def _index_rows(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Read only: every furniture list (newest update first) with its booking's name / phone / email."""
    sql, params = _LIST_INDEX_SQL, ()
    if limit is not None:
        sql, params = sql + " LIMIT ?", (int(limit),)
    with db.get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["status_label"] = STATUS_LABELS.get(item.get("status"), "Not started")
        item["updated_display"] = format_perth(item.get("updated_at"))
        out.append(item)
    return out


def count_lists() -> int:
    with db.get_connection() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM furniture_lists").fetchone()
    return int(dict(row)["n"])


def list_recent(limit: int = 200) -> List[Dict[str, Any]]:
    return _index_rows(limit)


def _phone_national(value: Any) -> str:
    """Digits of a phone number in 0-prefixed national form: "+61 411 270 966" / "0411-270-966" → "0411270966"."""
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("0061"):
        digits = digits[2:]
    if digits.startswith("61") and len(digits) >= 11:
        digits = "0" + digits[2:]
    return digits


def _query_phone_forms(text: str) -> List[str]:
    """Phone digits a query may mean: as typed, and with +61 / 61 / 0061 turned into a leading 0."""
    digits = re.sub(r"\D", "", text)
    if not digits:
        return []
    forms = {digits}
    for prefix in ("0061", "61"):
        if digits.startswith(prefix) and len(digits) > len(prefix):
            forms.add("0" + digits[len(prefix):])
    if text.strip().startswith("+") and digits.startswith("61"):
        forms.discard(digits)
    return sorted(forms)


_PHONE_QUERY = re.compile(r"^[\s\d+()\-.]+$")


def _search_fields(item: Dict[str, Any]) -> Dict[str, Any]:
    ref = str(item.get("public_id") or "")
    booking_id = str(item.get("booking_id") or "")
    text = " ".join(str(item.get(k) or "") for k in (
        "contact_name", "booking_customer", "contact_email", "booking_email"))
    return {
        # The code after "FL-" (every reference starts with FL-, so "f" must not match them all).
        "ref": re.sub(r"[^a-z0-9]", "", ref.lower().split("-", 1)[-1]),
        "text": text.lower(),
        "phones": [p for p in (_phone_national(item.get("contact_phone")), _phone_national(item.get("booking_phone"))) if p],
        "booking_id": booking_id,
    }


def _matches_phone(fields: Dict[str, Any], text: str) -> bool:
    forms = _query_phone_forms(text)
    return bool(forms) and any(f in p for f in forms for p in fields["phones"])


def _matches_token(fields: Dict[str, Any], token: str) -> bool:
    key = re.sub(r"[^a-z0-9]", "", token)
    if key == "fl":                      # just the "FL-" prefix typed so far: every reference
        return True
    for ref_key in (key, key[2:] if key.startswith("fl") else ""):
        if ref_key and ref_key in fields["ref"]:
            return True
    if token in fields["text"]:
        return True
    bare = token.lstrip("#")
    if bare.isdigit() and fields["booking_id"].startswith(bare):
        return True
    return bool(_PHONE_QUERY.match(token)) and _matches_phone(fields, token)


def search_lists(query: Any = "") -> List[Dict[str, Any]]:
    """Admin Furniture Lists search over **all** saved lists (read only, newest update first).

    Partial and case-insensitive: FL reference anywhere ("3hs", "sfj2", "fl-3hs", no "FL-" needed),
    customer name (list contact or linked booking), email, phone (spaces / hyphens / +61 vs 0
    ignored) and booking ID ("123" or "#123"). Several words must all match. Empty → every list.
    Never writes and never triggers automatic linking."""
    q = str(query or "").strip().lower()[:120]
    rows = _index_rows()
    if not q:
        return rows
    tokens = q.split()
    phone_like = bool(_PHONE_QUERY.match(q)) and len(re.sub(r"\D", "", q)) >= 2
    out = []
    for item in rows:
        fields = _search_fields(item)
        if (phone_like and _matches_phone(fields, q)) or all(_matches_token(fields, t) for t in tokens):
            out.append(item)
    return out


# ---------------------------------------------------------------- writes

def create_list(
    source: str = SOURCE_BOOKING,
    booking_id: Optional[int] = None,
    return_url: str = "",
    created_ip: str = "",
) -> Dict[str, Any]:
    now = now_iso()
    content = json.dumps(catalog.default_content())
    with db.get_connection() as conn:
        public_id = _new_public_id(conn)
        token = secrets.token_urlsafe(32)
        cursor = conn.execute(
            "INSERT INTO furniture_lists (public_id, access_token, booking_id, source, status, "
            "return_url, content_json, created_at, updated_at, created_ip) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                public_id,
                token,
                booking_id,
                source,
                STATUS_NOT_STARTED,
                safe_return_url(return_url),
                content,
                now,
                now,
                (created_ip or "")[:64],
            ),
        )
        list_id = cursor.lastrowid
        conn.commit()
    return get_by_id(list_id)


def website_lists_created_recently(ip_address: str) -> int:
    cutoff = datetime.now(timezone.utc).timestamp() - 3600
    cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM furniture_lists WHERE created_ip = ? AND created_at >= ?",
            ((ip_address or "")[:64], cutoff_iso),
        ).fetchone()
    return int(dict(row)["c"]) if row else 0


def ensure_for_booking(booking_id: int) -> Dict[str, Any]:
    existing = get_for_booking(booking_id)
    if existing:
        return existing
    return create_list(SOURCE_BOOKING, booking_id=int(booking_id))


def _clean_contact(raw: Dict[str, Any]) -> Dict[str, str]:
    def text(key: str, limit: int) -> str:
        return " ".join(str(raw.get(key) or "").split())[:limit]

    move_date = text("move_date", 10)
    if move_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", move_date):
        move_date = ""
    return {
        "contact_name": text("name", 120),
        "contact_email": text("email", 160),
        "contact_phone": text("phone", 40),
        "contact_move_date": move_date,
        "contact_pickup": text("pickup", 200),
        "contact_delivery": text("delivery", 200),
    }


def save_content(
    row: Dict[str, Any],
    payload: Dict[str, Any],
    editor: str,
    submit: bool = False,
) -> Dict[str, Any]:
    volumes = furniture_volumes.effective_volumes()
    content = catalog.sanitize_content(payload.get("content") if isinstance(payload, dict) else {})
    # Items already in the list keep their m³; only newly added items use today's standard.
    content = catalog.freeze_units(content, row.get("content"), volumes)
    summary = catalog.summarize(content, volumes)
    contact = _clean_contact(payload.get("contact") or {}) if isinstance(payload, dict) else {}
    status = row.get("status") or STATUS_NOT_STARTED
    if submit and editor == "customer" and is_quote_flow(row):
        # Flow A: the list is only received when the website enquiry is sent (furniture_enquiry).
        submit = False
    if submit:
        status = STATUS_SUBMITTED
    elif status == STATUS_NOT_STARTED and (
        catalog.has_content(content) or any(contact.values())
    ):
        status = STATUS_IN_PROGRESS
    now = now_iso()
    submitted_at = now if submit else (row.get("submitted_at") or "")
    fields = {}
    if status == STATUS_SUBMITTED and not row.get("baseline_json"):
        # Freeze the first submitted version. A list submitted before baselines existed uses the
        # version it had before this edit, so this edit already shows as a change.
        first = row.get("content") if row.get("status") == STATUS_SUBMITTED else content
        fields["baseline_json"] = json.dumps(first, ensure_ascii=False)
        fields["baseline_at"] = row.get("submitted_at") or now
    fields.update({
        "content_json": json.dumps(content, ensure_ascii=False),
        "estimated_m3": summary["estimated_m3"],
        "item_count": summary["item_count"],
        "status": status,
        "updated_at": now,
        "submitted_at": submitted_at,
        "last_edited_by": editor[:40],
    })
    if contact and row.get("source") == SOURCE_WEBSITE:
        fields.update(contact)
    assignments = ", ".join("{0} = ?".format(k) for k in fields)
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE furniture_lists SET {0} WHERE id = ?".format(assignments),
            tuple(fields.values()) + (int(row["id"]),),
        )
        conn.commit()
    if submit:
        # "Send list" (existing-booking link) = a new version when the content changed.
        record_version(int(row["id"]), source=editor)
    fresh = get_by_id(row["id"])
    if fresh and not fresh.get("booking_id") and fresh.get("source") == SOURCE_WEBSITE:
        # List created / updated: try to match it now (a draft only gets "Possible Match").
        try:
            import furniture_matching

            linked = furniture_matching.rematch_list(
                fresh, trigger="list saved by " + editor[:20], suggest_only=(editor == "customer")
            )
            if linked:
                fresh = get_by_id(row["id"])
        except Exception:
            logger.exception("Furniture list match on save failed for %s", row.get("id"))
    return fresh


def set_status(row: Dict[str, Any], status: str, editor: str) -> Dict[str, Any]:
    if status not in STATUS_LABELS:
        raise FurnitureError("Unknown status.")
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE furniture_lists SET status = ?, updated_at = ?, last_edited_by = ? WHERE id = ?",
            (status, now_iso(), editor[:40], int(row["id"])),
        )
        if status == STATUS_SUBMITTED:
            freeze_baseline(conn, row)
        conn.commit()
    if status == STATUS_SUBMITTED:
        record_version(int(row["id"]), source=editor)
    return get_by_id(row["id"])


def freeze_baseline(conn, row: Dict[str, Any]) -> None:
    """Keep the current list as the first submitted version, if none is kept yet."""
    if row.get("baseline_json"):
        return
    conn.execute(
        "UPDATE furniture_lists SET baseline_json = ?, baseline_at = ? WHERE id = ? AND baseline_json = ''",
        (json.dumps(row.get("content") or {}, ensure_ascii=False), now_iso(), int(row["id"])),
    )


def link_to_booking(list_id: int, booking_id: int, user: str = "", replace: bool = False) -> Dict[str, Any]:
    """Office link. ``replace`` = "Change Furniture List": the booking's current list is unlinked
    first (and never linked back to it automatically)."""
    row = get_by_id(list_id)
    if not row:
        raise FurnitureError("Furniture list not found.")
    if not db.get_booking(booking_id):
        raise FurnitureError("Booking #{0} not found.".format(booking_id))
    if row.get("booking_id") and int(row["booking_id"]) != int(booking_id):
        raise FurnitureError(
            "{0} is already linked to booking #{1}. Unlink it there first.".format(row["public_id"], row["booking_id"])
        )
    existing = get_for_booking(booking_id)
    if existing and int(existing["id"]) != int(row["id"]):
        if not replace:
            raise FurnitureError(
                "Booking #{0} already has furniture list {1}. Use “Change” to replace it.".format(
                    booking_id, existing["public_id"]
                )
            )
        unlink(existing["id"], user=user, reason="replaced by {0}".format(row["public_id"]))
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE furniture_lists SET booking_id = ?, linked_at = ?, link_method = ? WHERE id = ?",
            (int(booking_id), now_iso(), "office", int(row["id"])),
        )
        _adopt_versions(conn, int(row["id"]), int(booking_id))
        conn.commit()
    try:
        import furniture_matching

        furniture_matching.record_manual(row, booking_id, "linked by office", user)
    except Exception:
        logger.exception("Furniture link log failed for %s", row.get("id"))
    return get_by_id(row["id"])


def unlink(list_id: int, user: str = "", reason: str = "") -> None:
    """Office unlink. The pair is remembered as "not this customer", so automatic matching never
    links the list back to that booking."""
    before = get_by_id(list_id)
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE furniture_lists SET booking_id = NULL, superseded_by_id = NULL, superseded_at = '', "
            "link_method = '' WHERE id = ?",
            (int(list_id),),
        )
        # Its history leaves the booking with it; lists it had replaced become current again.
        conn.execute(
            "UPDATE furniture_list_versions SET booking_id = NULL WHERE list_id = ?", (int(list_id),)
        )
        conn.execute(
            "UPDATE furniture_lists SET superseded_by_id = NULL, superseded_at = '' WHERE superseded_by_id = ?",
            (int(list_id),),
        )
        conn.execute(
            "UPDATE furniture_lists SET match_status = '', match_reason = ? WHERE id = ?",
            ("Unlinked by the office.", int(list_id)),
        )
        conn.commit()
    if before and before.get("booking_id"):
        try:
            import furniture_matching

            furniture_matching.reject_pair(int(list_id), int(before["booking_id"]), user,
                                           trigger="office: unlink" + (" ({0})".format(reason) if reason else ""))
        except Exception:
            logger.exception("Furniture unlink log failed for %s", list_id)


def delete_list(list_id: int) -> None:
    with db.get_connection() as conn:
        conn.execute("DELETE FROM furniture_list_photos WHERE list_id = ?", (int(list_id),))
        conn.execute("DELETE FROM furniture_lists WHERE id = ?", (int(list_id),))
        # A list it had replaced becomes current again. Its versions are kept (history).
        conn.execute(
            "UPDATE furniture_lists SET superseded_by_id = NULL, superseded_at = '' WHERE superseded_by_id = ?",
            (int(list_id),),
        )
        conn.commit()


def auto_link_from_booking_text(booking: Any) -> Optional[Dict[str, Any]]:
    """Kept for the booking page: link lists named in the notes (see ``auto_link_for_booking``)."""
    linked = auto_link_for_booking(booking)
    return linked[0] if linked else None


# ---------------------------------------------------------------- versions (history)
#
# Every time a list is sent (website enquiry, "Send list", office "Submitted") its content is kept
# as a version, unless it is the same as the latest version (no duplicates). Versions are never
# deleted. Once a list is linked, its versions carry the booking id, so a booking's history also
# covers an older list the customer replaced with a new one.

def _version_dicts(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    out = []
    for raw in rows:
        item = dict(raw)
        try:
            item["content"] = catalog.sanitize_content(json.loads(item.get("content_json") or "{}"), keep_units=True)
        except (TypeError, ValueError):
            item["content"] = catalog.sanitize_content({})
        item["created_display"] = format_perth(item.get("created_at"))
        item["estimated_m3"] = float(item.get("estimated_m3") or 0)
        out.append(item)
    return out


_VERSION_COLUMNS = (
    "id, list_id, booking_id, version_no, content_json, content_hash, estimated_m3, item_count, "
    "source, created_at"
)


def versions_for(list_id: Any = None, booking_id: Any = None) -> List[Dict[str, Any]]:
    """History oldest → newest: the booking's (all its lists) when ``booking_id``, else the list's."""
    if booking_id:
        sql, args = "booking_id = ?", (int(booking_id),)
    elif list_id:
        sql, args = "list_id = ?", (int(list_id),)
    else:
        return []
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT {0} FROM furniture_list_versions WHERE {1} ORDER BY created_at, id".format(_VERSION_COLUMNS, sql),
            args,
        ).fetchall()
    return _version_dicts(rows)


def _versions_by_booking(booking_ids: Iterable[int], conn=None) -> Dict[int, List[Dict[str, Any]]]:
    """History for many bookings in one query (pass ``conn`` to reuse an open connection)."""
    ids = sorted({int(b) for b in booking_ids})
    out: Dict[int, List[Dict[str, Any]]] = {b: [] for b in ids}
    if not ids:
        return out
    if conn is None:
        with db.get_connection() as own:
            return _versions_by_booking(ids, own)
    rows = conn.execute(
        "SELECT {0} FROM furniture_list_versions WHERE booking_id IN ({1}) ORDER BY created_at, id".format(
            _VERSION_COLUMNS, ",".join("?" for _ in ids)
        ),
        tuple(ids),
    ).fetchall()
    for item in _version_dicts(rows):
        out.setdefault(int(item["booking_id"]), []).append(item)
    return out


def _apply_history(item: Dict[str, Any], versions: Optional[List[Dict[str, Any]]]) -> None:
    """Compare the list with the version before it: what changed in the latest update.

    The previous version is the second-newest when the list still equals the newest one, else the
    newest (the list was edited after it was last sent). Lists without history keep the old
    "first submitted version" comparison.
    """
    if versions is None:
        versions = versions_for(item.get("id"), item.get("booking_id"))
    item["versions"] = versions
    item["version_count"] = len(versions)
    item["previous_version"] = None
    item["diff"] = catalog.version_diff(None, item["content"])
    item["last_sent_display"] = versions[-1]["created_display"] if versions else ""
    if not versions:
        return
    current_hash = catalog.content_hash(item["content"])
    if versions[-1]["content_hash"] == current_hash:
        previous = versions[-2] if len(versions) >= 2 else None
    else:
        previous = versions[-1]
    if previous is None:
        # Sent once and unchanged since: compared with itself (no changes, nothing yellow).
        item["baseline"] = versions[-1]["content"]
        item["baseline_display"] = versions[-1]["created_display"]
        return
    item["previous_version"] = previous
    item["baseline"] = previous["content"]
    item["baseline_display"] = previous["created_display"]
    item["diff"] = catalog.version_diff(previous["content"], item["content"])
    item["diff"]["texts"] = [catalog.diff_line_text(line) for line in item["diff"]["lines"]]


def record_version(list_id: int, source: str) -> Optional[Dict[str, Any]]:
    """Keep the list's current content as a new version. None when it equals the latest version."""
    with db.get_connection() as conn:
        raw = conn.execute(
            "SELECT id, booking_id, content_json FROM furniture_lists WHERE id = ?", (int(list_id),)
        ).fetchone()
        if raw is None:
            return None
        row = dict(raw)
        try:
            content = catalog.sanitize_content(json.loads(row.get("content_json") or "{}"), keep_units=True)
        except (TypeError, ValueError):
            return None
        if not catalog.has_content(content):
            return None
        digest = catalog.content_hash(content)
        booking_id = row.get("booking_id")
        if booking_id:
            scope_sql, scope_args = "booking_id = ?", (int(booking_id),)
        else:
            scope_sql, scope_args = "list_id = ?", (int(list_id),)
        latest = conn.execute(
            "SELECT content_hash, version_no FROM furniture_list_versions WHERE {0} "
            "ORDER BY created_at DESC, id DESC LIMIT 1".format(scope_sql),
            scope_args,
        ).fetchone()
        if latest is not None and dict(latest)["content_hash"] == digest:
            return None
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM furniture_list_versions WHERE {0}".format(scope_sql), scope_args
        ).fetchone()
        summary = catalog.summarize(content)
        now = now_iso()
        conn.execute(
            "INSERT INTO furniture_list_versions (list_id, booking_id, version_no, content_json, content_hash, "
            "estimated_m3, item_count, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(list_id),
                int(booking_id) if booking_id else None,
                int(dict(count)["n"] or 0) + 1,
                json.dumps(content, ensure_ascii=False),
                digest,
                summary["estimated_m3"],
                summary["item_count"],
                (source or "")[:40],
                now,
            ),
        )
        conn.commit()
    return {"list_id": int(list_id), "content_hash": digest, "created_at": now}


def list_changed_since_last_version(row: Dict[str, Any]) -> bool:
    """True when the list differs from its own latest version (or has none yet)."""
    versions = versions_for(list_id=row["id"])
    if not versions:
        return catalog.has_content(row["content"])
    return versions[-1]["content_hash"] != catalog.content_hash(row["content"])


def _adopt_versions(conn, list_id: int, booking_id: int) -> None:
    """A list was linked: its versions join the booking's history (an identical latest version
    is not repeated, so the same list sent twice never shows as two updates)."""
    latest = conn.execute(
        "SELECT content_hash FROM furniture_list_versions WHERE booking_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (int(booking_id),),
    ).fetchone()
    latest_hash = dict(latest)["content_hash"] if latest is not None else None
    rows = conn.execute(
        "SELECT id, content_hash FROM furniture_list_versions WHERE list_id = ? AND booking_id IS NULL "
        "ORDER BY created_at, id",
        (int(list_id),),
    ).fetchall()
    for raw in rows:
        version = dict(raw)
        if version["content_hash"] == latest_hash:
            continue  # same content the booking already has: stays in the list's own history only
        conn.execute(
            "UPDATE furniture_list_versions SET booking_id = ? WHERE id = ?", (int(booking_id), int(version["id"]))
        )
        latest_hash = version["content_hash"]


def backfill_versions(conn) -> int:
    """Lists sent before history existed: version 1 = first submitted version, then the current
    list if it differs. Runs on boot; only touches lists that have no versions yet."""
    rows = conn.execute(
        "SELECT f.id, f.booking_id, f.content_json, f.baseline_json, f.baseline_at, f.submitted_at, "
        "f.updated_at FROM furniture_lists f WHERE f.status = ? AND NOT EXISTS "
        "(SELECT 1 FROM furniture_list_versions v WHERE v.list_id = f.id)",
        (STATUS_SUBMITTED,),
    ).fetchall()
    added = 0
    for raw in rows:
        row = dict(raw)
        snapshots = []
        for text, at, source in (
            (row.get("baseline_json"), row.get("baseline_at") or row.get("submitted_at"), "first submitted"),
            (row.get("content_json"), row.get("updated_at"), "before history"),
        ):
            if not text:
                continue
            try:
                content = catalog.sanitize_content(json.loads(text), keep_units=True)
            except (TypeError, ValueError):
                continue
            if not catalog.has_content(content):
                continue
            digest = catalog.content_hash(content)
            if snapshots and snapshots[-1][1] == digest:
                continue
            snapshots.append((content, digest, at or now_iso(), source))
        for number, (content, digest, at, source) in enumerate(snapshots, start=1):
            summary = catalog.summarize(content)
            conn.execute(
                "INSERT INTO furniture_list_versions (list_id, booking_id, version_no, content_json, "
                "content_hash, estimated_m3, item_count, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(row["id"]),
                    int(row["booking_id"]) if row.get("booking_id") else None,
                    number,
                    json.dumps(content, ensure_ascii=False),
                    digest,
                    summary["estimated_m3"],
                    summary["item_count"],
                    source,
                    at,
                ),
            )
            added += 1
    return added


# ---------------------------------------------------------------- automatic linking
#
# The matching rules live in furniture_matching.py (scores, Possible Match, log). Safety rules:
# * a list already linked to a booking is never moved to another booking automatically;
# * only website lists (flow A) are linked automatically; existing-booking lists already have one;
# * an FL number in the booking is not enough when the list's own phone / email clearly belong to
#   someone else (the office's own email / phone never count as the customer's);
# * a customer name alone never links anything.


def _norm_email(value: Any) -> str:
    import furniture_matching

    return furniture_matching.norm_email(value)


def _norm_phone(value: Any) -> str:
    import furniture_matching

    return furniture_matching.norm_phone(value)


def contact_conflict(row: Dict[str, Any], booking: Dict[str, Any]) -> bool:
    """The list names a phone / email and the booking has them too, but none of them match
    (office placeholder email / phone on either side are ignored)."""
    import furniture_matching as fm

    office_phone = fm.norm_phone(getattr(config, "COMPANY_PHONE", ""))

    def email(v):
        e = fm.norm_email(v)
        return "" if fm.is_office_email(e, set()) else e

    def phone(v):
        p = fm.norm_phone(v)
        return "" if p == office_phone else p

    pairs = [
        (email(row.get("contact_email")), email(booking.get("email"))),
        (phone(row.get("contact_phone")), phone(booking.get("phone"))),
    ]
    comparable = [(a, b) for a, b in pairs if a and b]
    return bool(comparable) and not any(a == b for a, b in comparable)


def _activity_at(row: Dict[str, Any]) -> str:
    return max(
        str(row.get("enquiry_received_at") or ""),
        str(row.get("submitted_at") or ""),
        str(row.get("updated_at") or ""),
    )


def link_as_update(row: Dict[str, Any], booking_id: int, method: str) -> Optional[Dict[str, Any]]:
    """Link a list to a booking automatically. If the booking already has a list, the newer of the
    two becomes current and the other stays linked as history. Never moves a list between bookings."""
    if row.get("booking_id"):
        return row if int(row["booking_id"]) == int(booking_id) else None
    current = get_for_booking(booking_id)
    now = now_iso()
    with db.get_connection() as conn:
        cursor = conn.execute(
            "UPDATE furniture_lists SET booking_id = ?, linked_at = ?, link_method = ? "
            "WHERE id = ? AND booking_id IS NULL",
            (int(booking_id), now, method[:60], int(row["id"])),
        )
        if not (cursor.rowcount or 0):
            conn.commit()
            return None  # linked elsewhere meanwhile
        if current and int(current["id"]) != int(row["id"]):
            if _activity_at(row) >= _activity_at(current):
                conn.execute(
                    "UPDATE furniture_lists SET superseded_by_id = ?, superseded_at = ? WHERE id = ?",
                    (int(row["id"]), now, int(current["id"])),
                )
            else:
                conn.execute(
                    "UPDATE furniture_lists SET superseded_by_id = ?, superseded_at = ? WHERE id = ?",
                    (int(current["id"]), now, int(row["id"])),
                )
        _adopt_versions(conn, int(row["id"]), int(booking_id))
        conn.commit()
    return get_by_id(row["id"])


def public_ids_in(text: Any) -> List[str]:
    seen: List[str] = []
    for match in PUBLIC_ID_RE.finditer(str(text or "")):
        public_id = "FL-{0}".format(match.group(1).upper())
        if public_id not in seen:
            seen.append(public_id)
    return seen


def auto_link_list(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A website list was just sent (enquiry): match it against every booking now
    (``furniture_matching``: certain → linked, unsure → "Possible Match" for the office)."""
    if not row or row.get("booking_id") or row.get("source") != SOURCE_WEBSITE:
        return None
    import furniture_matching

    return furniture_matching.rematch_list(row, trigger="website enquiry")


def auto_link_for_booking(booking: Any, extra_text: str = "", trigger: str = "booking saved") -> List[Dict[str, Any]]:
    """A booking was created / saved / confirmed: link website lists that belong to it.

    1. FL numbers in its notes (or ``extra_text``: the email thread / pasted enquiry it came from),
       unless the list's own email AND mobile clearly belong to someone else;
    2. then every open list this booking could own is re-matched (``furniture_matching``).
    """
    import furniture_matching

    data = dict(booking or {})
    if not data.get("id"):
        return []
    booking_id = int(data["id"])
    linked: List[Dict[str, Any]] = []
    for public_id in public_ids_in("{0}\n{1}".format(data.get("notes") or "", extra_text or "")):
        row = get_by_public_id(public_id)
        if not row or row.get("source") != SOURCE_WEBSITE:
            continue
        if row.get("booking_id"):
            if int(row["booking_id"]) != booking_id:
                with db.get_connection() as conn:
                    furniture_matching.log_event(
                        conn, event="not linked", list_row=row, booking_id=booking_id, trigger=trigger,
                        detail="{0} is in booking #{1} but already linked to booking #{2}.".format(
                            public_id, booking_id, row["booking_id"]),
                    )
                    conn.commit()
            continue
        if (int(row["id"]), booking_id) in furniture_matching._rejected_pairs([row["id"]]):
            continue
        if contact_conflict(row, data):
            with db.get_connection() as conn:
                furniture_matching.log_event(
                    conn, event="not linked", list_row=row, booking_id=booking_id, trigger=trigger,
                    detail="{0} is in booking #{1}, but the list's email and mobile belong to someone else.".format(
                        public_id, booking_id),
                )
                conn.commit()
            continue
        result = link_as_update(row, booking_id, furniture_matching.METHOD_FL)
        if result:
            with db.get_connection() as conn:
                conn.execute(
                    "UPDATE furniture_lists SET match_status = ?, match_reason = ? WHERE id = ?",
                    (furniture_matching.STATUS_LINKED, "FL number in booking #{0}".format(booking_id), int(row["id"])),
                )
                conn.execute(
                    "UPDATE furniture_link_suggestions SET status = 'closed' WHERE list_id = ? AND status = 'open'",
                    (int(row["id"]),),
                )
                furniture_matching.log_event(conn, event="linked", list_row=row, booking_id=booking_id,
                                             trigger=trigger, detail="Automatic: FL number in the booking.")
                conn.commit()
            linked.append(result)
    if str(data.get("status") or "") == "Cancelled":
        return linked
    for result in furniture_matching.rematch_for_booking(data, trigger=trigger):
        if all(int(r["id"]) != int(result["id"]) for r in linked):
            linked.append(result)
    return linked


def history_lists_for_booking(booking_id: Any) -> List[Dict[str, Any]]:
    """Older lists of this booking that a newer list replaced (shown as history)."""
    try:
        bid = int(booking_id)
    except (TypeError, ValueError):
        return []
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT id, public_id, status, estimated_m3, item_count, photo_count, updated_at, superseded_at "
            "FROM furniture_lists WHERE booking_id = ? AND superseded_by_id IS NOT NULL ORDER BY id DESC",
            (bid,),
        ).fetchall()
    out = []
    for raw in rows:
        item = dict(raw)
        item["status_label"] = STATUS_LABELS.get(item.get("status"), "Not started")
        item["updated_display"] = format_perth(item.get("updated_at"))
        item["superseded_display"] = format_perth(item.get("superseded_at"))
        out.append(item)
    return out


# ---------------------------------------------------------------- photos

def _refresh_photo_count(conn, list_id: int) -> None:
    count_row = conn.execute(
        "SELECT COUNT(*) AS c FROM furniture_list_photos WHERE list_id = ?", (list_id,)
    ).fetchone()
    conn.execute(
        "UPDATE furniture_lists SET photo_count = ?, updated_at = ? WHERE id = ?",
        (int(dict(count_row)["c"]), now_iso(), list_id),
    )


def process_image(raw: bytes) -> Tuple[bytes, int, int]:
    """Validate and re-encode as JPEG (strips EXIF/GPS, fixes rotation, max 2000px)."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not raw:
        raise FurnitureError("The photo is empty.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise FurnitureError("Photos must be 15 MB or smaller.")
    Image.MAX_IMAGE_PIXELS = 60_000_000
    try:
        probe = Image.open(io.BytesIO(raw))
        image_format = (probe.format or "").upper()
        probe.verify()
        image = Image.open(io.BytesIO(raw))
        image.load()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise FurnitureError("Please upload a JPG, PNG or WebP photo.")
    if image_format not in ALLOWED_IMAGE_FORMATS:
        raise FurnitureError("Please upload a JPG, PNG or WebP photo.")
    image = ImageOps.exif_transpose(image)
    if image.mode not in ("RGB", "L"):
        background = Image.new("RGB", image.size, (255, 255, 255))
        rgba = image.convert("RGBA")
        background.paste(rgba, mask=rgba.split()[-1])
        image = background
    elif image.mode == "L":
        image = image.convert("RGB")
    image.thumbnail((PHOTO_MAX_EDGE, PHOTO_MAX_EDGE))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=PHOTO_JPEG_QUALITY, optimize=True)
    return out.getvalue(), image.width, image.height


def add_photo(row: Dict[str, Any], raw: bytes, uploaded_by: str, caption: str = "") -> Dict[str, Any]:
    list_id = int(row["id"])
    with db.get_connection() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM furniture_list_photos WHERE list_id = ?", (list_id,)
        ).fetchone()
        if int(dict(count)["c"]) >= MAX_PHOTOS:
            raise FurnitureError("You can add up to {0} photos.".format(MAX_PHOTOS))
    data, width, height = process_image(raw)
    with db.get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO furniture_list_photos (list_id, content_type, data, size_bytes, width, "
            "height, caption, uploaded_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                list_id,
                "image/jpeg",
                db_binary(data),
                len(data),
                width,
                height,
                " ".join(str(caption or "").split())[:200],
                uploaded_by[:40],
                now_iso(),
            ),
        )
        photo_id = cursor.lastrowid
        if row.get("status") == STATUS_NOT_STARTED:
            conn.execute(
                "UPDATE furniture_lists SET status = ? WHERE id = ?",
                (STATUS_IN_PROGRESS, list_id),
            )
        _refresh_photo_count(conn, list_id)
        conn.commit()
    return {"id": int(photo_id), "width": width, "height": height, "size_bytes": len(data)}


def db_binary(data: bytes) -> Any:
    from db_backend import is_postgres

    if is_postgres():
        import psycopg2

        return psycopg2.Binary(data)
    return data


def list_photos(list_id: int) -> List[Dict[str, Any]]:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT id, size_bytes, width, height, caption, uploaded_by, created_at "
            "FROM furniture_list_photos WHERE list_id = ? ORDER BY id",
            (int(list_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_photo(list_id: int, photo_id: int) -> Optional[Dict[str, Any]]:
    """Photo bytes, only when it belongs to ``list_id`` (enforces per-list access)."""
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT id, list_id, content_type, data FROM furniture_list_photos "
            "WHERE id = ? AND list_id = ?",
            (int(photo_id), int(list_id)),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["data"] = bytes(item["data"])
    return item


def delete_photo(list_id: int, photo_id: int) -> bool:
    with db.get_connection() as conn:
        cursor = conn.execute(
            "DELETE FROM furniture_list_photos WHERE id = ? AND list_id = ?",
            (int(photo_id), int(list_id)),
        )
        deleted = (cursor.rowcount or 0) > 0
        _refresh_photo_count(conn, int(list_id))
        conn.commit()
    return deleted


# ---------------------------------------------------------------- staff links

def _staff_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(config.SECRET_KEY, salt="furniture-staff-v1")


def staff_link_token(booking_id: int) -> str:
    return _staff_serializer().dumps({"b": int(booking_id)})


def booking_id_from_staff_token(token: Any) -> Optional[int]:
    try:
        data = _staff_serializer().loads(str(token or ""), max_age=STAFF_LINK_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    try:
        return int(data.get("b"))
    except (AttributeError, TypeError, ValueError):
        return None


# Card summary categories (display grouping of existing catalogue keys, in this order).
CARD_CATEGORIES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("Beds", ("bed_", "bunk_bed", "cot")),
    ("Mattresses", ("mattress_",)),
    ("Sofas", ("sofa_",)),
    ("Fridges", ("fridge_", "bar_fridge", "freezer")),
    ("Washers / dryers", ("washing_machine", "dryer")),
    ("TVs", ("tv_small", "tv_large")),
    ("Wardrobes", ("wardrobe_",)),
    ("Boxes", ("box_",)),
)
# "Large items" uses only size data the list already has: the m³ stored per item
# (or, for "Other items", the customer's L×W×H) at or above this, or the
# catalogue's own "Heavy item" hint (piano, treadmill).
LARGE_ITEM_M3 = 1.0


def _category_for(key: str) -> Optional[str]:
    for label, prefixes in CARD_CATEGORIES:
        if any(key == p or key.startswith(p) for p in prefixes):
            return label
    return None


def staff_can_view(booking: Any, viewer_crew_name: Optional[str] = None) -> bool:
    """Who may see a booking's furniture list in the Staff Portal.

    Today every portal viewer may (the portal itself shows every job). When staff
    get individual logins, pass the logged-in crew name to limit it to their jobs.
    """
    if viewer_crew_name is None:
        return True
    crew = [name.strip().lower() for name in str(dict(booking or {}).get("crew") or "").split(",")]
    return viewer_crew_name.strip().lower() in crew


def staff_card_summary(row: Dict[str, Any]) -> Dict[str, Any]:
    """Short summary for a Staff Portal job card (counts only, no item lines)."""
    summary = catalog.summarize(row["content"])
    counts: Dict[str, int] = {}
    for room in summary["rooms"]:
        for line in room["lines"]:
            label = _category_for(line["key"])
            if label:
                counts[label] = counts.get(label, 0) + line["qty"]
    categories = [(label, counts[label]) for label, _p in CARD_CATEGORIES if counts.get(label)]
    return {
        "item_count": summary["item_count"],
        "estimated_m3": summary["estimated_m3"],
        "categories": categories,
        "has_notes": bool(summary["notes"].strip()),
        "changes_count": int((row.get("changes") or {}).get("count") or 0),
        "photo_count": int(row.get("photo_count") or 0),
        # "Furniture List Updated": the customer sent a changed list after an earlier one.
        "updated": bool(row.get("previous_version") and (row.get("diff") or {}).get("count")),
        "diff_texts": list((row.get("diff") or {}).get("texts") or []),
        "notes_changed": bool((row.get("diff") or {}).get("notes_changed")),
        "last_sent_display": row.get("last_sent_display") or "",
        "previous_display": (row.get("previous_version") or {}).get("created_display") or "",
    }


def staff_detail(row: Dict[str, Any]) -> Dict[str, Any]:
    """Full read-only list for the Staff Portal: rooms, large items, notes, changes."""
    summary = catalog.annotate_changes(catalog.summarize(row["content"]), row["changes"])
    large: List[Dict[str, Any]] = []
    for room in summary["rooms"]:
        for line in room["lines"]:
            heavy = "heavy" in catalog.ITEMS[line["key"]][2].lower()
            if heavy or line["unit_m3"] >= LARGE_ITEM_M3:
                large.append({"label": line["label"], "qty": line["qty"], "room": room["label"], "changed": line.get("changed")})
    for item in summary["custom_items"]:
        if item["m3"] is not None and item["m3"] / max(item["qty"], 1) >= LARGE_ITEM_M3:
            large.append({"label": item["name"], "qty": item["qty"], "room": item["room"], "changed": item.get("changed")})
    summary["large_items"] = large
    return summary


def attach_staff_links(jobs: List[Dict[str, Any]]) -> None:
    """Add furniture data to Staff Portal jobs in ONE query for all of them.

    Every job gets ``furniture`` (``None`` = not submitted, else a card summary);
    jobs with a list also keep ``furniture_token`` / ``furniture_status`` /
    ``furniture_m3``. Item lines are not built here: the card loads them on tap
    (``/staff/furniture/<token>/panel``).
    """
    ids = sorted({int(job["id"]) for job in jobs if str(job.get("id") or "").isdigit()})
    rows: Dict[int, Dict[str, Any]] = {}
    history: Dict[int, List[Dict[str, Any]]] = {}
    if ids:
        placeholders = ",".join("?" for _ in ids)
        with db.get_connection() as conn:
            found = conn.execute(
                "SELECT {0} FROM furniture_lists WHERE booking_id IN ({1}) ORDER BY {2}".format(
                    _LIST_COLUMNS, placeholders, _CURRENT_FIRST
                ),
                tuple(ids),
            ).fetchall()
            for raw in found:
                bid = int(dict(raw)["booking_id"])
                if bid not in rows:
                    rows[bid] = raw
            history = _versions_by_booking(rows.keys(), conn)
    tokens: Dict[int, str] = {}
    for job in jobs:
        job["furniture"] = None
        bid = int(job.get("id") or 0)
        raw = rows.get(bid)
        if raw is None:
            continue
        if isinstance(raw, dict) and "content" in raw:
            row = raw
        else:
            row = _row_dict(raw, history.get(bid, []))
            rows[bid] = row
        if row.get("status") == STATUS_NOT_STARTED or not catalog.has_content(row["content"]):
            continue
        if bid not in tokens:
            tokens[bid] = staff_link_token(bid)
        job["furniture_token"] = tokens[bid]
        job["furniture_status"] = row["status_label"]
        job["furniture_m3"] = float(row.get("estimated_m3") or 0)
        card = staff_card_summary(row)
        card.update({"token": tokens[bid], "status": row["status"], "status_label": row["status_label"],
                     "updated_display": row["updated_display"]})
        job["furniture"] = card


# ---------------------------------------------------------------- view model

def editor_state(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "public_id": row["public_id"],
        "status": row["status"],
        "status_label": row["status_label"],
        "updated_display": row["updated_display"],
        "source": row["source"],
        "content": row["content"],
        "contact": {
            "name": row.get("contact_name") or "",
            "email": row.get("contact_email") or "",
            "phone": row.get("contact_phone") or "",
            "move_date": row.get("contact_move_date") or "",
            "pickup": row.get("contact_pickup") or "",
            "delivery": row.get("contact_delivery") or "",
        },
        "photos": list_photos(row["id"]),
        "estimated_m3": row["estimated_m3"],
    }
