"""SQLite or PostgreSQL storage for bookings and staff."""

import json
import logging
import secrets
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import booking_times
import db_backend
import invoice_numbering
import job_status
import wg_jobs

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent / "bookings.db"

BOOKING_EXTRA_COLUMNS = [
    ("google_calendar_event_id", "TEXT"),
    ("xero_invoice_id", "TEXT"),
    ("sms_last_sent_at", "TEXT"),
    ("start_time", "TEXT"),
    ("finish_time", "TEXT"),
    ("duration_hours", "TEXT"),
    ("crew", "TEXT"),
    ("hourly_rate", "REAL"),
    ("callout_fee", "REAL"),
    ("callout_minutes", "INTEGER"),
    ("gst_enabled", "INTEGER"),
    ("payment_status", "TEXT"),
    ("invoice_status", "TEXT"),
    ("invoice_number", "TEXT"),
    ("status", "TEXT"),
    ("invoice_issue_date", "TEXT"),
    ("invoice_due_date", "TEXT"),
    ("paid_at", "TEXT"),
    ("sms_move_reminder_sent_at", "TEXT"),
    ("sms_confirmation_sent_at", "TEXT"),
    ("sms_thank_you_sent_at", "TEXT"),
    ("sms_payment_reminder_sent_at", "TEXT"),
    ("invoice_custom_text", "TEXT"),
    ("invoice_description", "TEXT"),
    ("invoice_bank_account_name", "TEXT"),
    ("invoice_bank_bsb", "TEXT"),
    ("invoice_bank_account", "TEXT"),
    ("stripe_checkout_session_id", "TEXT"),
    ("payment_token", "TEXT"),
    ("stripe_payment_intent_id", "TEXT"),
    ("stripe_payment_status", "TEXT"),
    ("stripe_surcharge_amount", "REAL"),
    ("stripe_total_charged", "REAL"),
    ("xero_payment_id", "TEXT"),
    ("sms_payment_confirmation_sent_at", "TEXT"),
    ("sms_booking_confirmed_sent_at", "TEXT"),
    ("calendar_confirmed_synced_at", "TEXT"),
    ("staff_notification_sent_at", "TEXT"),
    ("on_route_at", "TEXT"),
    ("eta_sms_sent_at", "TEXT"),
    ("eta_minutes", "INTEGER"),
    ("driver_name", "TEXT"),
    ("completed_at", "TEXT"),
    ("review_request_scheduled_at", "TEXT"),
    ("review_request_sent_at", "TEXT"),
    ("review_request_cancelled_at", "TEXT"),
    ("double_booking_override_at", "TEXT"),
    ("gmail_message_id", "TEXT"),
    ("xero_invoice_automation_error", "TEXT"),
    ("staff_cost", "REAL"),
    ("fuel_cost", "REAL"),
    ("truck_cost", "REAL"),
    ("parking_cost", "REAL"),
    ("other_costs", "REAL"),
    ("profit_crew_hours", "REAL"),
    ("profit_hourly_wage", "REAL"),
    ("stripe_fee", "REAL"),
    ("gst_amount", "REAL"),
    ("net_revenue", "REAL"),
    ("estimated_profit", "REAL"),
    ("profit_margin_percent", "REAL"),
    ("payment_reminder_1_sent_at", "TEXT"),
    ("payment_reminder_2_sent_at", "TEXT"),
    ("payment_reminder_3_sent_at", "TEXT"),
    ("payment_reminders_cancelled_at", "TEXT"),
    ("truck_assigned", "TEXT"),
    ("source", "TEXT"),
    ("invoice_sent_at", "TEXT"),
    ("invoice_sent_to", "TEXT"),
    ("invoice_sent_method", "TEXT"),
    ("actual_start_time", "TEXT"),
    ("actual_finish_time", "TEXT"),
    ("actual_duration", "INTEGER"),
    # Optional second billing period (work_periods.py). Empty = Period 1 only.
    ("work_period_2_start", "TEXT"),
    ("work_period_2_finish", "TEXT"),
    ("work_period_2_movers", "INTEGER"),
    ("work_period_2_rate", "REAL"),
    # Optional call-out for Period 2 (NULL / 0 = none, so older bookings are unchanged).
    ("work_period_2_callout_minutes", "INTEGER"),
    ("work_period_2_callout_override", "REAL"),
    # Additional Crew for Period 2 (CSV like bookings.crew; staff hours only).
    ("work_period_2_crew", "TEXT"),
    # Payment receipt (receipts.py). amount_paid = invoice total at issue (full payment).
    ("payment_method", "TEXT"),
    ("receipt_number", "TEXT"),
    ("receipt_issued_at", "TEXT"),
    # 1 = the office typed this Invoice Date; 0/NULL = it follows the job date (invoice_dates.py).
    ("invoice_issue_date_manual", "INTEGER"),
    ("amount_paid", "REAL"),
    # Optional second pickup (pickups.py). Empty = single-pickup booking.
    ("pickup_address_2", "TEXT"),
    # WG Outdoor Life delivery orders (wg_orders.py; source = "wg_outdoor_life").
    ("wg_products", "TEXT"),
    ("wg_reference", "TEXT"),
    ("wg_payment_amount", "REAL"),
    ("wg_payment_type", "TEXT"),
    # WG Day (wg_orders.py): number of stops in wg_stops. NULL = not a WG Day.
    ("wg_stop_count", "INTEGER"),
    # Check to Confirm email imports (integrations/company_gmail.py): Gmail thread and
    # the missing / uncertain fields to highlight until the owner confirms.
    ("gmail_thread_id", "TEXT"),
    ("gmail_review_json", "TEXT"),
]

STAFF_EXTRA_COLUMNS = [
    ("is_admin", "INTEGER NOT NULL DEFAULT 0"),
]


def get_connection():
    return db_backend.get_connection()


def _ensure_columns(conn) -> None:
    existing = db_backend.table_columns(conn, "bookings")
    for name, col_type in BOOKING_EXTRA_COLUMNS:
        if name not in existing:
            conn.execute(
                "ALTER TABLE bookings ADD COLUMN {0} {1}".format(name, col_type)
            )
    _backfill_callout_minutes(conn)


def _backfill_callout_minutes(conn) -> None:
    import callout_pricing

    columns = db_backend.table_columns(conn, "bookings")
    if "callout_minutes" not in columns:
        return
    rows = conn.execute(
        """
        SELECT id, hourly_rate, callout_fee, callout_minutes
        FROM bookings
        WHERE callout_minutes IS NULL
        """
    ).fetchall()
    for row in rows:
        data = dict(row) if hasattr(row, "keys") else row
        inferred = callout_pricing.infer_minutes_from_legacy(
            data.get("hourly_rate"), data.get("callout_fee")
        )
        if inferred is None:
            continue
        conn.execute(
            "UPDATE bookings SET callout_minutes = ? WHERE id = ?",
            (inferred, int(data["id"])),
        )


def _ensure_staff_columns(conn) -> None:
    import config

    existing = db_backend.table_columns(conn, "staff_users")
    for name, col_type in STAFF_EXTRA_COLUMNS:
        if name not in existing:
            conn.execute(
                "ALTER TABLE staff_users ADD COLUMN {0} {1}".format(name, col_type)
            )
    for admin_username in ("admin", (config.STAFF_USERNAME or "").strip().lower()):
        if not admin_username:
            continue
        conn.execute(
            "UPDATE staff_users SET is_admin = 1 WHERE username = ? AND is_admin = 0",
            (admin_username,),
        )


CREW_EXTRA_COLUMNS = [
    ("star_points", "INTEGER NOT NULL DEFAULT 0"),
]


def _ensure_crew_columns(conn) -> None:
    existing = db_backend.table_columns(conn, "crew_members")
    for name, col_type in CREW_EXTRA_COLUMNS:
        if name not in existing:
            conn.execute(
                "ALTER TABLE crew_members ADD COLUMN {0} {1}".format(name, col_type)
            )
    conn.execute(
        "UPDATE crew_members SET star_points = 0 WHERE star_points IS NULL"
    )


def _ensure_booking_crew_hours_table(conn) -> None:
    if db_backend.is_postgres():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS booking_crew_hours (
                id SERIAL PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
                crew_id INTEGER NOT NULL REFERENCES crew_members(id) ON DELETE CASCADE,
                start_time TEXT NOT NULL DEFAULT '',
                finish_time TEXT NOT NULL DEFAULT '',
                actual_start_time TEXT NOT NULL DEFAULT '',
                actual_finish_time TEXT NOT NULL DEFAULT '',
                extra_paid_minutes INTEGER NOT NULL DEFAULT 0,
                UNIQUE (booking_id, crew_id)
            )
            """
        )
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS booking_crew_hours (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER NOT NULL,
                crew_id INTEGER NOT NULL,
                start_time TEXT NOT NULL DEFAULT '',
                finish_time TEXT NOT NULL DEFAULT '',
                actual_start_time TEXT NOT NULL DEFAULT '',
                actual_finish_time TEXT NOT NULL DEFAULT '',
                extra_paid_minutes INTEGER NOT NULL DEFAULT 0,
                UNIQUE (booking_id, crew_id)
            )
            """
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_booking_crew_hours_booking "
        "ON booking_crew_hours(booking_id)"
    )
    _ensure_booking_crew_hours_columns(conn)


def _ensure_gmail_confirmations_table(conn) -> None:
    """Sent "Confirmed" emails already looked at (company_gmail.py). One row per Gmail message."""
    pg = db_backend.is_postgres()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gmail_confirmations (
            id {pk},
            message_id TEXT NOT NULL UNIQUE,
            thread_id TEXT NOT NULL DEFAULT '',
            sent_at TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            customer_email TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            booking_id INTEGER,
            related_booking_id INTEGER,
            details_json TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT NOT NULL DEFAULT ''
        )
        """.format(pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT")
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_gmail_confirmations_thread ON gmail_confirmations(thread_id)")
    # One-worker-at-a-time leases (try_acquire_lease). TEXT times so SQLite and Postgres compare alike.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS job_leases (
            id {pk},
            lease_key TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL DEFAULT ''
        )
        """.format(pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT")
    )


def _ensure_lead_attribution_tables(conn) -> None:
    """Website quote → booking attribution and first-confirmation log (lead_attribution.py)."""
    import lead_attribution

    lead_attribution.ensure_tables(conn)


def _ensure_moving_tips_table(conn) -> None:
    """Moving Tips question box (moving_tips.py)."""
    import moving_tips

    moving_tips.ensure_tables(conn)


def _record_status(conn, booking_id: int, old_status: Optional[str], new_status: str) -> None:
    """First move into Confirmed (or later stages) → one booking_confirmations row. Never raises."""
    try:
        import lead_attribution

        lead_attribution.record_status(conn, booking_id, old_status, new_status)
    except Exception:  # measurement must never block saving a booking
        logger.exception("Could not record confirmation for booking %s", booking_id)


def _link_website_lead(booking_id: int) -> None:
    try:
        import lead_attribution

        lead_attribution.link_booking(booking_id)
    except Exception:
        logger.exception("Could not link website lead for booking %s", booking_id)


def _ensure_wg_stops_table(conn) -> None:
    """WG Day delivery stops (wg_orders.py). One booking = one WG Day."""
    pg = db_backend.is_postgres()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS wg_stops (
            id {pk},
            booking_id INTEGER NOT NULL{booking_fk},
            position INTEGER NOT NULL DEFAULT 0,
            customer TEXT NOT NULL DEFAULT '',
            products TEXT NOT NULL DEFAULT '',
            start_time TEXT NOT NULL DEFAULT '',
            finish_time TEXT NOT NULL DEFAULT '',
            address TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            payment_amount {real},
            payment_type TEXT NOT NULL DEFAULT '',
            reference TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT ''
        )
        """.format(
            pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT",
            booking_fk=" REFERENCES bookings(id) ON DELETE CASCADE" if pg else "",
            real="DOUBLE PRECISION" if pg else "REAL",
        )
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wg_stops_booking ON wg_stops(booking_id)")


def _backfill_furniture_versions(conn) -> None:
    """Give lists sent before version history existed their first version(s). Idempotent."""
    import furniture_lists

    try:
        added = furniture_lists.backfill_versions(conn)
        if added:
            logger.info("Furniture list history: %s version(s) created for older lists", added)
    except Exception:  # never block boot on history
        logger.exception("Furniture list version backfill failed")


def _ensure_furniture_list_tables(conn) -> None:
    """Customer furniture lists (furniture_lists.py) and their photos."""
    pg = db_backend.is_postgres()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_lists (
            id {pk},
            public_id TEXT NOT NULL UNIQUE,
            access_token TEXT NOT NULL UNIQUE,
            booking_id INTEGER{booking_fk},
            source TEXT NOT NULL DEFAULT 'booking',
            status TEXT NOT NULL DEFAULT 'not_started',
            contact_name TEXT NOT NULL DEFAULT '',
            contact_email TEXT NOT NULL DEFAULT '',
            contact_phone TEXT NOT NULL DEFAULT '',
            contact_move_date TEXT NOT NULL DEFAULT '',
            return_url TEXT NOT NULL DEFAULT '',
            content_json TEXT NOT NULL DEFAULT '{{}}',
            estimated_m3 {real} NOT NULL DEFAULT 0,
            item_count INTEGER NOT NULL DEFAULT 0,
            photo_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            submitted_at TEXT NOT NULL DEFAULT '',
            last_edited_by TEXT NOT NULL DEFAULT '',
            created_ip TEXT NOT NULL DEFAULT ''
        )
        """.format(
            pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT",
            booking_fk=" REFERENCES bookings(id) ON DELETE SET NULL" if pg else "",
            real="DOUBLE PRECISION" if pg else "REAL",
        )
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_list_photos (
            id {pk},
            list_id INTEGER NOT NULL{list_fk},
            content_type TEXT NOT NULL DEFAULT 'image/jpeg',
            data {blob} NOT NULL,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            width INTEGER NOT NULL DEFAULT 0,
            height INTEGER NOT NULL DEFAULT 0,
            caption TEXT NOT NULL DEFAULT '',
            uploaded_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT ''
        )
        """.format(
            pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT",
            list_fk=" REFERENCES furniture_lists(id) ON DELETE CASCADE" if pg else "",
            blob="BYTEA" if pg else "BLOB",
        )
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_furniture_lists_booking "
        "ON furniture_lists(booking_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_furniture_list_photos_list "
        "ON furniture_list_photos(list_id)"
    )
    # Website enquiry hand-off (flow A): when the website fetched the list PDF for an enquiry.
    existing = db_backend.table_columns(conn, "furniture_lists")
    for column, ddl in (
        ("enquiry_received_at", "TEXT NOT NULL DEFAULT ''"),
        ("enquiry_fetch_count", "INTEGER NOT NULL DEFAULT 0"),
        # First submitted version; later changes are shown in yellow (office, staff, PDF).
        ("baseline_json", "TEXT NOT NULL DEFAULT ''"),
        ("baseline_at", "TEXT NOT NULL DEFAULT ''"),
        # A newer list from the same customer replaced this one on its booking (kept as history).
        ("superseded_by_id", "INTEGER"),
        ("superseded_at", "TEXT NOT NULL DEFAULT ''"),
        # How the list got its booking: office / FL number in booking / customer contact.
        ("linked_at", "TEXT NOT NULL DEFAULT ''"),
        ("link_method", "TEXT NOT NULL DEFAULT ''"),
        # Optional "Moving from / to" on the website list (furniture_matching uses them).
        ("contact_pickup", "TEXT NOT NULL DEFAULT ''"),
        ("contact_delivery", "TEXT NOT NULL DEFAULT ''"),
        # Last automatic match result for an unlinked list: linked / possible / not_linked + why.
        ("match_status", "TEXT NOT NULL DEFAULT ''"),
        ("match_reason", "TEXT NOT NULL DEFAULT ''"),
        ("match_checked_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in existing:
            conn.execute("ALTER TABLE furniture_lists ADD COLUMN {0} {1}".format(column, ddl))
    # Possible matches shown to the office (status open / dismissed = "not this customer" / closed).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_link_suggestions (
            id {pk},
            list_id INTEGER NOT NULL,
            booking_id INTEGER NOT NULL,
            score INTEGER NOT NULL DEFAULT 0,
            reasons TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """.format(pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT")
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_furniture_link_suggestions_pair "
        "ON furniture_link_suggestions(list_id, booking_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_furniture_link_suggestions_booking "
        "ON furniture_link_suggestions(booking_id, status)"
    )
    # Every automatic / manual link, unlink, rejection and failed match (with the reason).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_link_log (
            id {pk},
            created_at TEXT NOT NULL DEFAULT '',
            list_id INTEGER,
            public_id TEXT NOT NULL DEFAULT '',
            booking_id INTEGER,
            event TEXT NOT NULL DEFAULT '',
            trigger_name TEXT NOT NULL DEFAULT '',
            score INTEGER,
            detail TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT ''
        )
        """.format(pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT")
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_furniture_link_log_list ON furniture_link_log(list_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_furniture_link_log_booking ON furniture_link_log(booking_id)")
    # Every submitted version of a list (history + "what changed since last time"). Never deleted.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_list_versions (
            id {pk},
            list_id INTEGER NOT NULL,
            booking_id INTEGER,
            version_no INTEGER NOT NULL DEFAULT 1,
            content_json TEXT NOT NULL DEFAULT '{{}}',
            content_hash TEXT NOT NULL DEFAULT '',
            estimated_m3 {real} NOT NULL DEFAULT 0,
            item_count INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT ''
        )
        """.format(
            pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT",
            real="DOUBLE PRECISION" if pg else "REAL",
        )
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_furniture_list_versions_list ON furniture_list_versions(list_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_furniture_list_versions_booking ON furniture_list_versions(booking_id)"
    )
    # Log of website → app PDF requests (/api/enquiry-list/<FL>.pdf), also used for rate limiting.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_api_log (
            id {pk},
            created_at TEXT NOT NULL DEFAULT '',
            ip TEXT NOT NULL DEFAULT '',
            public_id TEXT NOT NULL DEFAULT '',
            status_code INTEGER NOT NULL DEFAULT 0,
            outcome TEXT NOT NULL DEFAULT ''
        )
        """.format(pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT")
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_furniture_api_log_ip ON furniture_api_log(ip, created_at)"
    )
    # Admin overrides of the standard m³ per item (furniture_volumes.py) and their history.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_item_volumes (
            item_key TEXT PRIMARY KEY,
            m3 {real} NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT ''
        )
        """.format(real="DOUBLE PRECISION" if pg else "REAL")
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS furniture_item_volume_log (
            id {pk},
            item_key TEXT NOT NULL,
            old_m3 {real} NOT NULL DEFAULT 0,
            new_m3 {real} NOT NULL DEFAULT 0,
            action TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            changed_at TEXT NOT NULL DEFAULT '',
            changed_by TEXT NOT NULL DEFAULT ''
        )
        """.format(
            pk="SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT",
            real="DOUBLE PRECISION" if pg else "REAL",
        )
    )


def _ensure_booking_crew_hours_columns(conn) -> None:
    existing = db_backend.table_columns(conn, "booking_crew_hours")
    if "extra_paid_minutes" not in existing:
        conn.execute(
            "ALTER TABLE booking_crew_hours "
            "ADD COLUMN extra_paid_minutes INTEGER NOT NULL DEFAULT 0"
        )


def _ensure_star_point_history_table(conn) -> None:
    if db_backend.is_postgres():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crew_star_point_events (
                id SERIAL PRIMARY KEY,
                crew_id INTEGER NOT NULL,
                change_type TEXT NOT NULL,
                points_delta INTEGER NOT NULL,
                points_after INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                created_by_user_id INTEGER
            )
            """
        )
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crew_star_point_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crew_id INTEGER NOT NULL,
                change_type TEXT NOT NULL,
                points_delta INTEGER NOT NULL,
                points_after INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                created_by_user_id INTEGER
            )
            """
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_star_events_crew_id "
        "ON crew_star_point_events(crew_id)"
    )
    if "big_stars_after" not in db_backend.table_columns(conn, "crew_star_point_events"):
        conn.execute("ALTER TABLE crew_star_point_events ADD COLUMN big_stars_after INTEGER")
    _ensure_big_stars_table(conn)
    _migrate_star_points_to_big_stars(conn)


def _ensure_big_stars_table(conn) -> None:
    """One row per Big Star (10 Small Stars), for future bonus payments.

    A Big Star is never deleted: removing one (owner action or Reset All) sets
    revoked_at, so who earned what and when stays auditable.
    """
    if db_backend.is_postgres():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crew_big_stars (
                id SERIAL PRIMARY KEY,
                crew_id INTEGER NOT NULL,
                earned_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                awarded_by_user_id INTEGER,
                reason TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'milestone',
                revoked_at TIMESTAMP,
                revoked_by_user_id INTEGER,
                revoke_reason TEXT NOT NULL DEFAULT ''
            )
            """
        )
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crew_big_stars (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crew_id INTEGER NOT NULL,
                earned_at TEXT NOT NULL DEFAULT (datetime('now')),
                awarded_by_user_id INTEGER,
                reason TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'milestone',
                revoked_at TEXT,
                revoked_by_user_id INTEGER,
                revoke_reason TEXT NOT NULL DEFAULT ''
            )
            """
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_big_stars_crew_id ON crew_big_stars(crew_id)")


def _migrate_star_points_to_big_stars(conn) -> None:
    """Existing points ≥ 10 become Big Stars: 23 → 2 Big + 3 Small. Idempotent."""
    import star_points

    rows = conn.execute(
        "SELECT id, star_points FROM crew_members WHERE star_points >= ?",
        (star_points.SMALL_STARS_PER_BIG,),
    ).fetchall()
    for row in rows:
        data = dict(row)
        total = int(data["star_points"] or 0)
        big, small = divmod(total, star_points.SMALL_STARS_PER_BIG)
        crew_id = int(data["id"])
        for _ in range(big):
            conn.execute(
                "INSERT INTO crew_big_stars (crew_id, reason, source) VALUES (?, ?, 'migration')",
                (crew_id, "Converted from {0} existing Star Points".format(total)),
            )
        conn.execute("UPDATE crew_members SET star_points = ? WHERE id = ?", (small, crew_id))
        _insert_star_point_event(
            conn,
            crew_id,
            "migration",
            small - total,
            small,
            "Converted {0} Star Points → {1} Big Star{2} + {3} Small".format(
                total, big, "" if big == 1 else "s", small
            ),
            None,
            big_stars_after=_active_big_stars(conn, crew_id),
        )


def _seed_crew_and_trucks(conn) -> None:
    crew_count = conn.execute("SELECT COUNT(*) AS c FROM crew_members").fetchone()["c"]
    if int(crew_count) == 0:
        defaults = [
            ("Yasu", "0411111111", "Driver"),
            ("Tom", "0422222222", "Driver"),
            ("Ken", "0433333333", "Driver"),
        ]
        for name, phone, role in defaults:
            conn.execute(
                """
                INSERT INTO crew_members (name, phone, role, active)
                VALUES (?, ?, ?, 1)
                """,
                (name, phone, role),
            )
    truck_count = conn.execute("SELECT COUNT(*) AS c FROM trucks").fetchone()["c"]
    if int(truck_count) == 0:
        defaults = [
            ("Truck 1", "1ABC123", "Medium", "30 m³"),
            ("Truck 2", "2DEF456", "Large", "45 m³"),
        ]
        for name, registration, truck_type, capacity in defaults:
            conn.execute(
                """
                INSERT INTO trucks (name, registration, truck_type, capacity, active)
                VALUES (?, ?, ?, ?, 1)
                """,
                (name, registration, truck_type, capacity),
            )


_ISSUED_INVOICE_STATUSES = frozenset(
    {"DRAFT", "Draft Created", "AUTHORISED", "SUBMITTED", "PAID"}
)


def _booking_row_sequence_value(row: Any) -> int:
    """Highest invoice sequence represented by this booking.

    Stored invoice_number wins (INV25, 25, INV-25). Issued invoices with an
    empty invoice_number column are still shown as INV{id} on PDFs, so that
    id is reserved too.
    """
    if hasattr(row, "keys"):
        data = dict(row)
    else:
        data = {"invoice_number": row}
    stored = invoice_numbering.numeric_sequence_value(data.get("invoice_number"))
    if stored > 0:
        return stored
    xero_id = str(data.get("xero_invoice_id") or "").strip()
    issued = bool(
        (xero_id and not xero_id.startswith("LOCAL-"))
        or str(data.get("invoice_status") or "").strip() in _ISSUED_INVOICE_STATUSES
        or str(data.get("status") or "").strip() == "Invoiced"
        or str(data.get("invoice_sent_at") or "").strip()
    )
    if not issued:
        return 0
    try:
        return int(data.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _max_used_invoice_sequence(conn) -> int:
    """Max numeric invoice already in the bookings table. Never reads a file counter."""
    columns = db_backend.table_columns(conn, "bookings")
    if "invoice_number" not in columns:
        return 0
    select = ["id", "invoice_number"]
    for extra in ("invoice_status", "xero_invoice_id", "status", "invoice_sent_at"):
        if extra in columns:
            select.append(extra)
    rows = conn.execute(
        "SELECT {0} FROM bookings".format(", ".join(select))
    ).fetchall()
    max_used = 0
    for row in rows:
        max_used = max(max_used, _booking_row_sequence_value(row))
    return max_used


def _raw_connection(conn):
    """Unwrap request/compat wrappers to the sqlite3 or psycopg2 connection."""
    current = conn
    seen = set()
    while id(current) not in seen:
        seen.add(id(current))
        inner = getattr(current, "_conn", None)
        if inner is None:
            break
        current = inner
    return current


def _ensure_invoice_sequence(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS invoice_sequence (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            next_number INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    if db_backend.is_postgres():
        conn.execute(
            """
            INSERT INTO invoice_sequence (id, next_number)
            VALUES (1, 1)
            ON CONFLICT (id) DO NOTHING
            """
        )
    else:
        conn.execute(
            """
            INSERT OR IGNORE INTO invoice_sequence (id, next_number)
            VALUES (1, 1)
            """
        )
    _bootstrap_invoice_sequence(conn)


def _bootstrap_invoice_sequence(conn) -> None:
    """Keep the persisted counter at or above max(existing invoices)+1."""
    max_used = _max_used_invoice_sequence(conn)
    if max_used <= 0:
        return
    floor = max_used + 1
    conn.execute(
        """
        UPDATE invoice_sequence
        SET next_number = CASE WHEN next_number > ? THEN next_number ELSE ? END
        WHERE id = 1
        """,
        (floor, floor),
    )


def _next_invoice_number_locked(conn) -> int:
    """Return the next number while the invoice_sequence row is locked.

    Always at least max(stored/issued invoice numbers)+1, so a counter of 1
    after redeploy still continues (INV25 → INV26) and never duplicates.
    """
    row = conn.execute(
        "SELECT next_number FROM invoice_sequence WHERE id = 1"
    ).fetchone()
    if row is None:
        raise RuntimeError("invoice_sequence row missing")
    floor = _max_used_invoice_sequence(conn) + 1
    current = max(int(row["next_number"]), floor)
    conn.execute(
        "UPDATE invoice_sequence SET next_number = ? WHERE id = 1",
        (current + 1,),
    )
    conn.commit()
    return current


def allocate_invoice_number() -> int:
    """Atomically take the next invoice number (never reused, never below DB max).

    next_number lives in the PostgreSQL/SQLite table invoice_sequence, not in
    process memory or a local file. Redeploy/restart does not reset issued
    numbers: each allocate raises the persisted counter to
    max(existing invoices)+1 before handing one out.
    """
    with get_connection() as conn:
        _ensure_invoice_sequence(conn)
        postgres = bool(getattr(conn, "_is_postgres", False))
        if postgres:
            row = conn.execute(
                """
                SELECT next_number FROM invoice_sequence
                WHERE id = 1
                FOR UPDATE
                """
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO invoice_sequence (id, next_number)
                    VALUES (1, 1)
                    ON CONFLICT (id) DO NOTHING
                    """
                )
                conn.execute(
                    """
                    SELECT next_number FROM invoice_sequence
                    WHERE id = 1
                    FOR UPDATE
                    """
                ).fetchone()
            return _next_invoice_number_locked(conn)

        raw = _raw_connection(conn)
        try:
            conn.commit()
        except Exception:
            pass
        try:
            raw.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            pass
        try:
            return _next_invoice_number_locked(conn)
        except Exception:
            try:
                raw.rollback()
            except Exception:
                pass
            raise


def _booking_rows_for_invoice_scan(conn) -> List[Any]:
    columns = db_backend.table_columns(conn, "bookings")
    if "invoice_number" not in columns:
        return []
    select = ["id", "invoice_number", "customer_name"]
    for extra in (
        "invoice_status",
        "xero_invoice_id",
        "status",
        "invoice_sent_at",
        "hourly_rate",
        "callout_fee",
        "gst_enabled",
        "created_at",
        "invoice_issue_date",
    ):
        if extra in columns:
            select.append(extra)
    return conn.execute(
        "SELECT {0} FROM bookings".format(", ".join(select))
    ).fetchall()


def _stored_invoice_number_one_rows(conn) -> List[Dict[str, Any]]:
    """Bookings whose stored invoice_number is INV1 / 1. Empty-column INV{id} is ignored."""
    found: List[Dict[str, Any]] = []
    for row in _booking_rows_for_invoice_scan(conn):
        data = dict(row)
        stored = str(data.get("invoice_number") or "").strip()
        if not stored:
            continue
        if invoice_numbering.numeric_sequence_value(stored) != 1:
            continue
        found.append(data)
    found.sort(key=lambda item: int(item.get("id") or 0))
    return found


def _reassign_mistaken_invoice_number_one(
    conn, dry_run: bool = False
) -> Dict[str, Any]:
    """Move the stray stored INV1 from the sequence-reset bug to max+1.

    Booking id 1 is never changed (historical INV1 / empty-column fallback).
    Other invoice numbers, amounts, GST, and customer fields are not written.
    """
    _ensure_invoice_sequence(conn)
    stored_ones = _stored_invoice_number_one_rows(conn)
    stray_ones = [
        row for row in stored_ones if int(row.get("id") or 0) != 1
    ]
    max_used = _max_used_invoice_sequence(conn)
    report: Dict[str, Any] = {
        "target_id": None,
        "customer_name": None,
        "old_number": None,
        "new_number": None,
        "max_used_before": max_used,
        "kept_inv1_ids": [
            int(row["id"]) for row in stored_ones if int(row.get("id") or 0) == 1
        ],
        "changed": False,
        "skipped": None,
    }
    if not stray_ones:
        report["skipped"] = "no_stray_stored_inv1"
        return report
    if max_used <= 1:
        report["skipped"] = "no_higher_invoice_to_continue_from"
        return report

    target = stray_ones[-1]
    new_number = max_used + 1
    old_number = str(target.get("invoice_number") or "").strip()
    report["target_id"] = int(target["id"])
    report["customer_name"] = target.get("customer_name")
    report["old_number"] = old_number
    report["new_number"] = new_number
    report["invoice_status"] = target.get("invoice_status")
    report["created_at"] = target.get("created_at")
    if dry_run:
        report["skipped"] = "dry_run"
        return report

    cursor = conn.execute(
        """
        UPDATE bookings
        SET invoice_number = ?
        WHERE id = ?
          AND invoice_number = ?
        """,
        (str(new_number), int(target["id"]), old_number),
    )
    if int(cursor.rowcount or 0) != 1:
        report["skipped"] = "target_row_changed"
        return report

    _bootstrap_invoice_sequence(conn)
    floor = new_number + 1
    conn.execute(
        """
        UPDATE invoice_sequence
        SET next_number = CASE WHEN next_number > ? THEN next_number ELSE ? END
        WHERE id = 1
        """,
        (floor, floor),
    )
    report["changed"] = True
    logger.info(
        "Reassigned mistaken invoice %s on booking id=%s (%s) to %s; next_number >= %s",
        old_number,
        report["target_id"],
        report.get("customer_name"),
        new_number,
        floor,
    )
    return report


def reassign_mistaken_invoice_one(*, dry_run: bool = False) -> Dict[str, Any]:
    """Public helper: reassign stray stored INV1 to the next unused number."""
    with get_connection() as conn:
        report = _reassign_mistaken_invoice_number_one(conn, dry_run=dry_run)
        if not dry_run and report.get("changed"):
            conn.commit()
        return report


_INIT_DB_LOCK_KEY = 824739161
_DB_INITIALIZED = False


def reset_init_db_for_tests() -> None:
    """Allow tests to force schema initialization again."""
    global _DB_INITIALIZED
    _DB_INITIALIZED = False


def init_db() -> None:
    global _DB_INITIALIZED
    if _DB_INITIALIZED:
        return
    if db_backend.is_postgres():
        with get_connection() as conn:
            conn.execute("SELECT pg_advisory_lock(?)", (_INIT_DB_LOCK_KEY,))
            try:
                for ddl in db_backend.postgres_ddl():
                    conn.execute(ddl)
                _ensure_bank_transactions_table(conn)
                _ensure_columns(conn)
                _ensure_staff_columns(conn)
                _ensure_crew_columns(conn)
                _ensure_star_point_history_table(conn)
                _ensure_booking_crew_hours_table(conn)
                _ensure_furniture_list_tables(conn)
                _backfill_furniture_versions(conn)
                _ensure_wg_stops_table(conn)
                _ensure_gmail_confirmations_table(conn)
                _ensure_lead_attribution_tables(conn)
                _ensure_moving_tips_table(conn)
                _ensure_invoice_sequence(conn)
                _seed_crew_and_trucks(conn)
                _ensure_indexes(conn)
                _complete_existing_paid_jobs(conn)
                _sync_upcoming_invoice_issue_dates(conn)
                plan = _reassign_mistaken_invoice_number_one(conn, dry_run=True)
                if plan.get("target_id") and plan.get("new_number"):
                    logger.info(
                        "Confirming INV1 reassignment: booking id=%s %s -> INV%s (max was %s)",
                        plan.get("target_id"),
                        plan.get("old_number"),
                        plan.get("new_number"),
                        plan.get("max_used_before"),
                    )
                    _reassign_mistaken_invoice_number_one(conn)
            finally:
                conn.execute("SELECT pg_advisory_unlock(?)", (_INIT_DB_LOCK_KEY,))
        _DB_INITIALIZED = True
        return
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT NOT NULL,
                pickup_address TEXT NOT NULL,
                delivery_address TEXT NOT NULL,
                move_date TEXT NOT NULL,
                num_movers INTEGER NOT NULL,
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS staff_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS automation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER,
                automation_type TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS review_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER NOT NULL,
                token TEXT NOT NULL UNIQUE,
                channel TEXT NOT NULL DEFAULT 'sms',
                status TEXT NOT NULL DEFAULT 'scheduled',
                scheduled_at TEXT NOT NULL,
                sent_at TEXT,
                clicked_at TEXT,
                reviewed_at TEXT,
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sms_delivery_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER,
                automation_type TEXT NOT NULL DEFAULT '',
                template_key TEXT NOT NULL DEFAULT '',
                twilio_sid TEXT NOT NULL DEFAULT '',
                to_number TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued',
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS booking_extra_charges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER NOT NULL,
                description TEXT NOT NULL,
                quantity REAL NOT NULL DEFAULT 1,
                unit_price REAL NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (booking_id) REFERENCES bookings(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_gmail_messages (
                message_id TEXT NOT NULL PRIMARY KEY,
                booking_id INTEGER,
                subject TEXT NOT NULL DEFAULT '',
                processed_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crew_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                phone TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trucks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                registration TEXT NOT NULL DEFAULT '',
                truck_type TEXT NOT NULL DEFAULT '',
                capacity TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quote_rate_limit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip_address TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS draft_leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                move_date TEXT NOT NULL DEFAULT '',
                pickup_address TEXT NOT NULL DEFAULT '',
                delivery_address TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'SMS',
                confidence REAL NOT NULL DEFAULT 0,
                raw_message TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft',
                booking_id INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS integration_settings (
                setting_key TEXT NOT NULL PRIMARY KEY,
                setting_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        _ensure_bank_transactions_table(conn)
        _ensure_columns(conn)
        _ensure_staff_columns(conn)
        _ensure_crew_columns(conn)
        _ensure_star_point_history_table(conn)
        _ensure_booking_crew_hours_table(conn)
        _ensure_furniture_list_tables(conn)
        _backfill_furniture_versions(conn)
        _ensure_wg_stops_table(conn)
        _ensure_gmail_confirmations_table(conn)
        _ensure_lead_attribution_tables(conn)
        _ensure_moving_tips_table(conn)
        _ensure_invoice_sequence(conn)
        _seed_crew_and_trucks(conn)
        _ensure_indexes(conn)
        _complete_existing_paid_jobs(conn)
        _sync_upcoming_invoice_issue_dates(conn)
        conn.commit()
    _DB_INITIALIZED = True


def _complete_existing_paid_jobs(conn) -> None:
    """Paid bookings that are still Invoiced (etc.) become Completed."""
    conn.execute(
        """
        UPDATE bookings
        SET status = 'Completed'
        WHERE payment_status = 'Paid'
          AND COALESCE(status, '') NOT IN ('Completed', 'Cancelled')
        """
    )


def _sync_upcoming_invoice_issue_dates(conn) -> int:
    """Invoice Date = job date for invoices not yet issued to the customer (idempotent).

    Older code stamped the day the invoice number was assigned. Only bookings whose job
    date is today or later (Perth), not typed by hand, and not sent / Invoiced / paid /
    receipted / authorised in Xero are changed (invoice_dates.auto_issue_date). Past jobs
    and issued invoices keep their date. Never raises.
    """
    import invoice_dates

    today = invoice_dates.perth_today().isoformat()
    changed = 0
    pg = db_backend.is_postgres()
    if pg:
        conn.execute("SAVEPOINT sync_invoice_dates")
    try:
        rows = conn.execute(
            """
            SELECT id, move_date, status, payment_status, invoice_status,
                   invoice_issue_date, invoice_issue_date_manual, invoice_sent_at,
                   receipt_number, paid_at
            FROM bookings
            WHERE COALESCE(invoice_number, '') <> ''
              AND COALESCE(invoice_issue_date, '') <> ''
              AND move_date >= ?
            """,
            (today,),
        ).fetchall()
        for row in rows:
            booking = dict(row)
            if invoice_dates.stored_issue_date(booking) == invoice_dates.job_date(booking):
                continue
            issue = invoice_dates.auto_issue_date(booking)
            fields = invoice_dates.changed_fields(
                booking, issue, 1 if invoice_dates.is_manual(booking) else 0
            )
            if not fields.get("invoice_issue_date"):
                continue
            conn.execute(
                "UPDATE bookings SET invoice_issue_date = ?, invoice_due_date = ? WHERE id = ?",
                (fields["invoice_issue_date"], fields["invoice_due_date"], booking["id"]),
            )
            changed += 1
        if changed:
            logger.info("Invoice Date set to the job date on %s upcoming unissued invoice(s)", changed)
        if pg:
            conn.execute("RELEASE SAVEPOINT sync_invoice_dates")
    except Exception:
        logger.exception("Upcoming invoice date sync failed")
        if pg:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT sync_invoice_dates")
            except Exception:
                pass
        changed = 0
    return changed


def complete_existing_paid_jobs() -> int:
    """Backfill Job Status to Completed for bookings already Payment Paid."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE bookings
            SET status = 'Completed'
            WHERE payment_status = 'Paid'
              AND COALESCE(status, '') NOT IN ('Completed', 'Cancelled')
            """
        )
        conn.commit()
        return int(cursor.rowcount or 0)


def _ensure_bank_transactions_table(conn) -> None:
    """Create bank_transactions if missing. Never drops or rewrites booking data."""
    if db_backend.is_postgres():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bank_transactions (
                id SERIAL PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                transaction_date TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                reference TEXT NOT NULL DEFAULT '',
                amount DOUBLE PRECISION NOT NULL DEFAULT 0,
                match_status TEXT NOT NULL DEFAULT 'unmatched',
                matched_booking_id INTEGER,
                invoice_total DOUBLE PRECISION,
                invoice_token TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bank_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                transaction_date TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                reference TEXT NOT NULL DEFAULT '',
                amount REAL NOT NULL DEFAULT 0,
                match_status TEXT NOT NULL DEFAULT 'unmatched',
                matched_booking_id INTEGER,
                invoice_total REAL,
                invoice_token TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )


def _ensure_indexes(conn) -> None:
    for sql in (
        "CREATE INDEX IF NOT EXISTS idx_bookings_move_date ON bookings(move_date)",
        "CREATE INDEX IF NOT EXISTS idx_bookings_status ON bookings(status)",
        (
            "CREATE INDEX IF NOT EXISTS idx_booking_extra_charges_booking_id "
            "ON booking_extra_charges(booking_id)"
        ),
        (
            "CREATE INDEX IF NOT EXISTS idx_bank_transactions_status "
            "ON bank_transactions(match_status)"
        ),
    ):
        conn.execute(sql)


INTEGRATION_SETTING_STRIPE = "stripe"
INTEGRATION_SETTING_XERO = "xero"


def get_integration_settings(key: str) -> Dict[str, Any]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT setting_json FROM integration_settings WHERE setting_key = ?",
            (key,),
        ).fetchone()
    if not row:
        return {}
    raw = row["setting_json"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def save_integration_settings(key: str, data: Dict[str, Any]) -> None:
    payload = json.dumps(data, indent=2)
    with get_connection() as conn:
        if db_backend.is_postgres():
            conn.execute(
                """
                INSERT INTO integration_settings (setting_key, setting_json, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (setting_key) DO UPDATE SET
                    setting_json = EXCLUDED.setting_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, payload),
            )
        else:
            conn.execute(
                """
                INSERT OR REPLACE INTO integration_settings
                    (setting_key, setting_json, updated_at)
                VALUES (?, ?, datetime('now'))
                """,
                (key, payload),
            )
        conn.commit()


def create_staff_user(
    username: str,
    password_hash: str,
    display_name: str = "",
    is_admin: int = 0,
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO staff_users (username, password_hash, display_name, is_admin)
            VALUES (?, ?, ?, ?)
            """,
            (
                username.strip().lower(),
                password_hash,
                display_name or username,
                int(is_admin),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def get_staff_by_username(username: str) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM staff_users WHERE username = ?",
            (username.strip().lower(),),
        ).fetchone()


def get_staff_user(user_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT id, username, display_name, is_admin, created_at
            FROM staff_users WHERE id = ?
            """,
            (user_id,),
        ).fetchone()


def staff_user_count() -> int:
    with get_connection() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM staff_users").fetchone()
    return int(row["c"]) if row else 0


def create_booking(
    customer_name: str,
    phone: str,
    email: str,
    pickup_address: str,
    delivery_address: str,
    move_date: str,
    num_movers: int,
    notes: str,
    start_time: str = "",
    finish_time: str = "",
    duration_hours: str = "",
    crew: str = "",
    hourly_rate: float = 0.0,
    callout_fee: float = 0.0,
    callout_minutes: Optional[int] = None,
    gst_enabled: int = 1,
    payment_status: str = "Unpaid",
    invoice_status: str = "",
    status: str = job_status.DEFAULT_STATUS,
    gmail_message_id: str = "",
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO bookings (
                customer_name, phone, email,
                pickup_address, delivery_address,
                move_date, num_movers, notes,
                start_time, finish_time, duration_hours, crew,
                hourly_rate, callout_fee, callout_minutes, gst_enabled,
                payment_status, invoice_status, status,
                gmail_message_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                customer_name.strip(),
                phone.strip(),
                email.strip(),
                pickup_address.strip(),
                delivery_address.strip(),
                move_date,
                num_movers,
                (notes or "").strip(),
                (start_time or "").strip(),
                (finish_time or "").strip(),
                (duration_hours or "").strip(),
                (crew or "").strip(),
                hourly_rate,
                callout_fee,
                callout_minutes,
                int(gst_enabled),
                (payment_status or "Unpaid").strip(),
                (invoice_status or "").strip(),
                job_status.normalize(status),
                (gmail_message_id or "").strip(),
            ),
        )
        new_id = int(cursor.lastrowid)
        _record_status(conn, new_id, None, job_status.normalize(status))
        conn.commit()
    _link_website_lead(new_id)
    return new_id


def update_booking(
    booking_id: int,
    customer_name: str,
    phone: str,
    email: str,
    pickup_address: str,
    delivery_address: str,
    move_date: str,
    num_movers: int,
    notes: str,
    start_time: str = "",
    finish_time: str = "",
    duration_hours: str = "",
    crew: str = "",
    hourly_rate: float = 0.0,
    callout_fee: float = 0.0,
    callout_minutes: Optional[int] = None,
    gst_enabled: int = 1,
    payment_status: str = "Unpaid",
    invoice_status: str = "",
    status: str = job_status.DEFAULT_STATUS,
) -> bool:
    with get_connection() as conn:
        old = conn.execute("SELECT status FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        cursor = conn.execute(
            """
            UPDATE bookings SET
                customer_name = ?,
                phone = ?,
                email = ?,
                pickup_address = ?,
                delivery_address = ?,
                move_date = ?,
                num_movers = ?,
                notes = ?,
                start_time = ?,
                finish_time = ?,
                duration_hours = ?,
                crew = ?,
                hourly_rate = ?,
                callout_fee = ?,
                callout_minutes = ?,
                gst_enabled = ?,
                payment_status = ?,
                invoice_status = ?,
                status = ?
            WHERE id = ?
            """,
            (
                customer_name.strip(),
                phone.strip(),
                email.strip(),
                pickup_address.strip(),
                delivery_address.strip(),
                move_date,
                num_movers,
                (notes or "").strip(),
                (start_time or "").strip(),
                (finish_time or "").strip(),
                (duration_hours or "").strip(),
                (crew or "").strip(),
                hourly_rate,
                callout_fee,
                callout_minutes,
                int(gst_enabled),
                (payment_status or "Unpaid").strip(),
                (invoice_status or "").strip(),
                job_status.normalize(status),
                booking_id,
            ),
        )
        changed = cursor.rowcount > 0
        if changed and old is not None:
            _record_status(conn, booking_id, dict(old)["status"], job_status.normalize(status))
        conn.commit()
    if changed:
        _link_website_lead(booking_id)
    return changed


def update_booking_invoice_fields(
    booking_id: int, fields: Dict[str, Any]
) -> None:
    allowed = {
        "hourly_rate",
        "callout_fee",
        "callout_minutes",
        "gst_enabled",
        "payment_status",
        "invoice_status",
        "invoice_number",
        "xero_invoice_id",
        "invoice_issue_date",
        "invoice_due_date",
        "invoice_issue_date_manual",
        "paid_at",
        "invoice_custom_text",
        "invoice_description",
        "invoice_bank_account_name",
        "invoice_bank_bsb",
        "invoice_bank_account",
        "stripe_checkout_session_id",
        "stripe_payment_intent_id",
        "stripe_payment_status",
        "stripe_surcharge_amount",
        "stripe_total_charged",
        "xero_payment_id",
        "xero_invoice_automation_error",
        "payment_method",
    }
    parts = []
    values = []
    for key, val in fields.items():
        if key in allowed:
            parts.append("{0} = ?".format(key))
            values.append(val)
    if not parts:
        return
    values.append(booking_id)
    sql = "UPDATE bookings SET " + ", ".join(parts) + " WHERE id = ?"
    with get_connection() as conn:
        conn.execute(sql, values)
        conn.commit()


def update_booking_receipt_fields(booking_id: int, fields: Dict[str, Any]) -> None:
    """Receipt / payment-record fields only (receipts.py)."""
    allowed = ("payment_method", "receipt_number", "receipt_issued_at", "amount_paid", "paid_at")
    parts = [key for key in fields if key in allowed]
    if not parts:
        return
    sql = "UPDATE bookings SET " + ", ".join("{0} = ?".format(key) for key in parts) + " WHERE id = ?"
    with get_connection() as conn:
        conn.execute(sql, [fields[key] for key in parts] + [booking_id])
        conn.commit()


def update_booking_profit_fields(
    booking_id: int, fields: Dict[str, Any]
) -> None:
    allowed = {
        "staff_cost",
        "fuel_cost",
        "truck_cost",
        "parking_cost",
        "other_costs",
        "profit_crew_hours",
        "profit_hourly_wage",
        "stripe_fee",
        "gst_amount",
        "net_revenue",
        "estimated_profit",
        "profit_margin_percent",
    }
    parts = []
    values = []
    for key, val in fields.items():
        if key in allowed:
            parts.append("{0} = ?".format(key))
            values.append(val)
    if not parts:
        return
    values.append(booking_id)
    sql = "UPDATE bookings SET " + ", ".join(parts) + " WHERE id = ?"
    with get_connection() as conn:
        conn.execute(sql, values)
        conn.commit()


def update_booking_integration_fields(
    booking_id: int, fields: Dict[str, Any]
) -> None:
    allowed = {
        "google_calendar_event_id",
        "xero_invoice_id",
        "sms_last_sent_at",
        "sms_move_reminder_sent_at",
        "sms_confirmation_sent_at",
        "sms_thank_you_sent_at",
        "sms_payment_reminder_sent_at",
        "sms_payment_confirmation_sent_at",
        "sms_booking_confirmed_sent_at",
        "calendar_confirmed_synced_at",
        "staff_notification_sent_at",
        "on_route_at",
        "eta_sms_sent_at",
        "eta_minutes",
        "driver_name",
        "completed_at",
        "review_request_scheduled_at",
        "review_request_sent_at",
        "review_request_cancelled_at",
        "double_booking_override_at",
        "payment_reminder_1_sent_at",
        "payment_reminder_2_sent_at",
        "payment_reminder_3_sent_at",
        "payment_reminders_cancelled_at",
        "truck_assigned",
        "source",
        "invoice_sent_at",
        "invoice_sent_to",
        "invoice_sent_method",
    }
    parts = []
    values = []
    for key, val in fields.items():
        if key in allowed:
            parts.append("{0} = ?".format(key))
            values.append(val)
    if not parts:
        return
    values.append(booking_id)
    sql = "UPDATE bookings SET " + ", ".join(parts) + " WHERE id = ?"
    with get_connection() as conn:
        conn.execute(sql, values)
        conn.commit()


def update_booking_on_route_fields(
    booking_id: int, fields: Dict[str, Any]
) -> None:
    update_booking_integration_fields(booking_id, fields)


def save_booking_actual_times(
    booking_id: int,
    start_time: str,
    finish_time: str,
    duration_minutes: Optional[int],
) -> None:
    """Save owner-entered actual times. Does not change scheduled start/finish."""
    start_value = str(start_time or "").strip()
    finish_value = str(finish_time or "").strip()
    duration_value: Optional[int]
    if duration_minutes is None or duration_minutes == "":
        duration_value = None
    else:
        try:
            duration_value = int(duration_minutes)
        except (TypeError, ValueError):
            duration_value = None
        if duration_value is not None and duration_value < 0:
            duration_value = 0
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE bookings
            SET actual_start_time = ?, actual_finish_time = ?, actual_duration = ?
            WHERE id = ?
            """,
            (start_value, finish_value, duration_value, booking_id),
        )
        conn.commit()


def save_booking_wg_fields(booking_id: int, fields: Dict[str, Any]) -> None:
    """Save the WG Outdoor Life order fields (source, products, reference, payment)."""
    amount = fields.get("wg_payment_amount")
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE bookings
            SET source = ?, wg_products = ?, wg_reference = ?,
                wg_payment_amount = ?, wg_payment_type = ?
            WHERE id = ?
            """,
            (
                str(fields.get("source") or ""),
                str(fields.get("wg_products") or ""),
                str(fields.get("wg_reference") or ""),
                float(amount) if amount not in (None, "") else None,
                str(fields.get("wg_payment_type") or ""),
                booking_id,
            ),
        )
        conn.commit()


WG_STOP_FIELDS = (
    "customer", "products", "start_time", "finish_time", "address", "phone",
    "payment_amount", "payment_type", "reference", "notes",
)


def list_wg_stops(booking_id: int) -> List[Dict[str, Any]]:
    """A WG Day's stops in saved order (wg_orders sorts them by start time on save)."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM wg_stops WHERE booking_id = ? ORDER BY position ASC, id ASC",
            (booking_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def replace_wg_stops(booking_id: int, stops: List[Dict[str, Any]]) -> None:
    """Replace a WG Day's stops and keep bookings.wg_stop_count in step."""
    with get_connection() as conn:
        conn.execute("DELETE FROM wg_stops WHERE booking_id = ?", (booking_id,))
        for index, stop in enumerate(stops):
            amount = stop.get("payment_amount")
            values = [booking_id, index]
            for key in WG_STOP_FIELDS:
                if key == "payment_amount":
                    values.append(float(amount) if amount not in (None, "") else None)
                else:
                    values.append(str(stop.get(key) or ""))
            conn.execute(
                "INSERT INTO wg_stops (booking_id, position, {0}) VALUES (?, ?, {1})".format(
                    ", ".join(WG_STOP_FIELDS), ", ".join("?" * len(WG_STOP_FIELDS))
                ),
                values,
            )
        conn.execute(
            "UPDATE bookings SET source = ?, wg_stop_count = ? WHERE id = ?",
            ("wg_outdoor_life", len(stops), booking_id),
        )
        conn.commit()


def save_booking_pickup_address_2(booking_id: int, address: str) -> None:
    """Save (or clear, with "") the optional second pickup address."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE bookings SET pickup_address_2 = ? WHERE id = ?",
            ((address or "").strip(), booking_id),
        )
        conn.commit()


def save_booking_work_period_2(booking_id: int, fields: Dict[str, Any]) -> None:
    """Save (or clear, with empty values) the optional second billing work period."""
    movers = fields.get("work_period_2_movers")
    rate = fields.get("work_period_2_rate")
    callout_minutes = fields.get("work_period_2_callout_minutes")
    callout_override = fields.get("work_period_2_callout_override")
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE bookings
            SET work_period_2_start = ?, work_period_2_finish = ?,
                work_period_2_movers = ?, work_period_2_rate = ?,
                work_period_2_callout_minutes = ?, work_period_2_callout_override = ?,
                work_period_2_crew = ?
            WHERE id = ?
            """,
            (
                str(fields.get("work_period_2_start") or ""),
                str(fields.get("work_period_2_finish") or ""),
                int(movers) if movers else None,
                float(rate) if rate is not None else None,
                int(callout_minutes) if callout_minutes else 0,
                float(callout_override) if callout_override is not None else None,
                str(fields.get("work_period_2_crew") or ""),
                booking_id,
            ),
        )
        conn.commit()


def update_booking_status(booking_id: int, status: str) -> None:
    with get_connection() as conn:
        old = conn.execute("SELECT status FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        conn.execute(
            "UPDATE bookings SET status = ? WHERE id = ?",
            (job_status.normalize(status), booking_id),
        )
        if old is not None:
            _record_status(conn, booking_id, dict(old)["status"], job_status.normalize(status))
        conn.commit()


def update_booking_contact_fields(
    booking_id: int,
    *,
    email: str = "",
    phone: str = "",
) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE bookings SET email = ?, phone = ? WHERE id = ?",
            ((email or "").strip(), (phone or "").strip(), booking_id),
        )
        conn.commit()


def add_automation_log(
    automation_type: str,
    status: str,
    message: str,
    booking_id: Optional[int] = None,
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO automation_log (
                booking_id, automation_type, status, message
            ) VALUES (?, ?, ?, ?)
            """,
            (
                booking_id,
                automation_type.strip(),
                status.strip(),
                (message or "").strip(),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid or 0)


def list_automation_logs(
    limit: int = 50,
    automation_types: Optional[tuple] = None,
) -> List[Dict[str, Any]]:
    limit = max(int(limit), 1)
    with get_connection() as conn:
        if automation_types:
            placeholders = ", ".join("?" for _ in automation_types)
            rows = conn.execute(
                """
                SELECT id, booking_id, automation_type, status, message, created_at
                FROM automation_log
                WHERE automation_type IN ({0})
                ORDER BY id DESC
                LIMIT ?
                """.format(
                    placeholders
                ),
                (*automation_types, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, booking_id, automation_type, status, message, created_at
                FROM automation_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [dict(row) for row in rows]


def add_sms_delivery_log(
    booking_id: Optional[int],
    automation_type: str,
    template_key: str,
    twilio_sid: str,
    to_number: str,
    body: str,
    status: str,
    error_message: str = "",
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO sms_delivery_log (
                booking_id, automation_type, template_key, twilio_sid,
                to_number, body, status, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                booking_id,
                (automation_type or "").strip(),
                (template_key or "").strip(),
                (twilio_sid or "").strip(),
                (to_number or "").strip(),
                body or "",
                (status or "queued").strip().lower(),
                (error_message or "").strip(),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def update_sms_delivery_by_sid(
    twilio_sid: str,
    status: str,
    error_message: str = "",
) -> bool:
    if not (twilio_sid or "").strip():
        return False
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE sms_delivery_log
            SET status = ?, error_message = ?, updated_at = datetime('now')
            WHERE twilio_sid = ?
            """,
            (
                (status or "").strip().lower(),
                (error_message or "").strip(),
                twilio_sid.strip(),
            ),
        )
        conn.commit()
        return cursor.rowcount > 0


def list_sms_delivery_logs(limit: int = 50) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, booking_id, automation_type, template_key, twilio_sid,
                   to_number, body, status, error_message, created_at, updated_at
            FROM sms_delivery_log
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(int(limit), 1),),
        ).fetchall()
    return [dict(row) for row in rows]


def create_review_request(
    booking_id: int,
    token: str,
    channel: str,
    scheduled_at: str,
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO review_requests (
                booking_id, token, channel, status, scheduled_at
            ) VALUES (?, ?, ?, 'scheduled', ?)
            """,
            (booking_id, token.strip(), channel.strip(), scheduled_at),
        )
        conn.commit()
        return int(cursor.lastrowid)


def get_review_request_by_token(token: str) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM review_requests WHERE token = ?",
            (token.strip(),),
        ).fetchone()


def get_review_request_for_booking(booking_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT * FROM review_requests
            WHERE booking_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (booking_id,),
        ).fetchone()


def get_active_review_request_for_booking(booking_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT * FROM review_requests
            WHERE booking_id = ?
              AND status IN ('scheduled', 'sent', 'clicked')
            ORDER BY id DESC
            LIMIT 1
            """,
            (booking_id,),
        ).fetchone()


def list_due_review_requests(now_iso: str) -> List[sqlite3.Row]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM review_requests
            WHERE status = 'scheduled' AND scheduled_at <= ?
            ORDER BY scheduled_at ASC
            """,
            (now_iso,),
        ).fetchall()
    return list(rows)


def list_review_requests(limit: int = 50) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT r.*, b.customer_name
            FROM review_requests r
            LEFT JOIN bookings b ON b.id = r.booking_id
            ORDER BY r.id DESC
            LIMIT ?
            """,
            (max(int(limit), 1),),
        ).fetchall()
    return [dict(row) for row in rows]


def update_review_request_status(
    request_id: int,
    status: str,
    *,
    channel: Optional[str] = None,
    sent_at: Optional[str] = None,
    error: str = "",
) -> None:
    parts = ["status = ?"]
    values: List[Any] = [status.strip()]
    if channel is not None:
        parts.append("channel = ?")
        values.append(channel.strip())
    if sent_at is not None:
        parts.append("sent_at = ?")
        values.append(sent_at)
    if error:
        parts.append("error_message = ?")
        values.append(error.strip())
    values.append(request_id)
    sql = "UPDATE review_requests SET " + ", ".join(parts) + " WHERE id = ?"
    with get_connection() as conn:
        conn.execute(sql, values)
        conn.commit()


def cancel_review_request(request_id: int) -> bool:
    """Cancel a scheduled review request (not yet sent)."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE review_requests
            SET status = 'cancelled'
            WHERE id = ? AND status = 'scheduled'
            """,
            (request_id,),
        )
        conn.commit()
        return cursor.rowcount > 0


def mark_review_request_clicked(request_id: int, clicked_at: str) -> None:
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE review_requests
            SET status = 'clicked', clicked_at = ?
            WHERE id = ? AND status = 'sent'
            """,
            (clicked_at, request_id),
        )
        conn.commit()


def review_funnel_stats() -> Dict[str, int]:
    with get_connection() as conn:
        sent = conn.execute(
            """
            SELECT COUNT(*) AS c FROM review_requests
            WHERE sent_at IS NOT NULL AND sent_at != ''
            """
        ).fetchone()
        clicked = conn.execute(
            """
            SELECT COUNT(*) AS c FROM review_requests
            WHERE clicked_at IS NOT NULL AND clicked_at != ''
            """
        ).fetchone()
        received = conn.execute(
            """
            SELECT COUNT(*) AS c FROM review_requests
            WHERE status = 'reviewed'
            """
        ).fetchone()
    return {
        "sent": int(sent["c"]) if sent else 0,
        "clicked": int(clicked["c"]) if clicked else 0,
        "received": int(received["c"]) if received else 0,
    }


def list_created_between(start_date: str, end_date: str) -> List[sqlite3.Row]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM bookings
            WHERE date(created_at) >= date(?)
              AND date(created_at) <= date(?)
            ORDER BY created_at DESC, id DESC
            """,
            (start_date, end_date),
        ).fetchall()
    return list(rows)


def count_review_requests_by_status(status: str) -> int:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM review_requests WHERE status = ?",
            (status.strip(),),
        ).fetchone()
    return int(row["c"]) if row else 0


def average_review_rating() -> Optional[float]:
    """Placeholder for per-review ratings (use Google stats in review settings)."""
    return None


def mark_review_request_reviewed(request_id: int, reviewed_at: str) -> None:
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE review_requests
            SET status = 'reviewed', reviewed_at = ?
            WHERE id = ?
            """,
            (reviewed_at, request_id),
        )
        conn.commit()


def delete_booking(booking_id: int) -> bool:
    with get_connection() as conn:
        conn.execute("DELETE FROM wg_stops WHERE booking_id = ?", (booking_id,))
        # Email log (company_gmail.py): keep only the Gmail message id (so the email is never
        # imported again); remove what was read from it.
        conn.execute(
            """
            UPDATE gmail_confirmations SET summary = '', details_json = '', customer_email = '', subject = ''
            WHERE booking_id = ? OR related_booking_id = ?
            """,
            (booking_id, booking_id),
        )
        cursor = conn.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
        conn.commit()
        return cursor.rowcount > 0


def list_by_date(move_date: str) -> List[sqlite3.Row]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM bookings
            WHERE move_date = ?
            ORDER BY start_time ASC, id ASC
            """,
            (move_date,),
        ).fetchall()
    return list(rows)


def list_by_move_dates_grouped(
    bookings: List[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Load bookings grouped by move_date for conflict checks.

    Uses one range query covering all dates present in ``bookings`` so callers
    do not need one query per distinct move date.
    """
    from collections import defaultdict

    from display_dates import normalize_move_date

    dates = sorted(
        {
            normalize_move_date(item.get("move_date"))
            for item in bookings
            if normalize_move_date(item.get("move_date"))
        }
    )
    if not dates:
        return {}

    rows = list_between_dates(dates[0], dates[-1])
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        item = dict(row)
        key = normalize_move_date(item.get("move_date"))
        if key:
            grouped[key].append(item)
    return dict(grouped)


def list_between_dates(start_date: str, end_date: str) -> List[sqlite3.Row]:
    with get_connection() as conn:
        if db_backend.is_postgres():
            rows = conn.execute(
                """
                SELECT * FROM bookings
                WHERE move_date::date >= %s::date AND move_date::date <= %s::date
                ORDER BY move_date ASC, start_time ASC, id ASC
                """,
                (start_date, end_date),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM bookings
                WHERE move_date >= ? AND move_date <= ?
                ORDER BY move_date ASC, start_time ASC, id ASC
                """,
                (start_date, end_date),
            ).fetchall()
    return list(rows)


def sum_movers_between_dates(start_date: str, end_date: str) -> int:
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(num_movers), 0) AS total
            FROM bookings
            WHERE move_date >= ? AND move_date <= ?
            """,
            (start_date, end_date),
        ).fetchone()
    return int(row["total"]) if row else 0


def list_upcoming(today: Optional[str] = None) -> List[sqlite3.Row]:
    if today is None:
        today = date.today().isoformat()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM bookings
            WHERE move_date >= ?
            ORDER BY move_date ASC, id ASC
            """,
            (today,),
        ).fetchall()
    return list(rows)


def list_all() -> List[sqlite3.Row]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM bookings ORDER BY move_date DESC, id DESC"
        ).fetchall()
    return list(rows)


def _dashboard_payment_is_paid(row: sqlite3.Row) -> bool:
    """True when Payment status is Paid (not Unpaid / Part Paid / Overdue)."""
    return str(row["payment_status"] or "").strip() == "Paid"


def _dashboard_move_date_iso(row: sqlite3.Row) -> str:
    raw = row["move_date"]
    if raw is None:
        return ""
    if hasattr(raw, "isoformat"):
        return str(raw.isoformat())[:10]
    return str(raw).strip()[:10]


def _dashboard_section_group(row: sqlite3.Row, today_iso: str) -> int:
    """-1 = CHECK TO CONFIRM, 0 = TODAY & UPCOMING, 1 = past REGULAR UNPAID, 2 = past WG unpaid, 3 = PAID."""
    if _dashboard_payment_is_paid(row):
        return 3
    if str(row["status"] or "").strip() == job_status.CHECK_TO_CONFIRM:
        return -1
    boundary = (today_iso or "")[:10]
    if boundary and _dashboard_move_date_iso(row) >= boundary:
        return 0
    if wg_jobs.is_wg_outdoor_life(row):
        return 2
    return 1


def _dashboard_sort_key(row: sqlite3.Row, today_iso: str) -> tuple:
    group = _dashboard_section_group(row, today_iso)
    if group in (1, 2):
        # Unpaid groups: oldest job first so long-outstanding jobs stand out.
        return (
            group,
            0,
            _dashboard_move_date_iso(row),
            booking_times.job_start_minutes(dict(row)),
            int(row["id"]),
        )
    if group == 3:
        # PAID: newest job first — move date descending, then start time descending (no start
        # time last within its day), then newest booking id. Only this section is reversed.
        move_date = _dashboard_move_date_iso(row)
        try:
            day = -date.fromisoformat(move_date).toordinal()
            no_date = 0
        except ValueError:
            day, no_date = 0, 1  # no / bad date: after every dated paid job
        minutes = booking_times.job_start_minutes(dict(row))
        no_start = 1 if minutes >= 24 * 60 else 0
        return (group, no_date, day, no_start, -minutes, -int(row["id"]))
    # CHECK TO CONFIRM and TODAY & UPCOMING: earliest job first — move date, then true start
    # time (no / TBC start last within its day), then id (2026-12-05; was status priority first).
    move_date = _dashboard_move_date_iso(row)
    return (
        group,
        0 if move_date else 1,
        move_date,
        booking_times.job_start_minutes(dict(row)),
        int(row["id"]),
    )


def list_for_dashboard(filter_name: str, today_iso: str) -> List[sqlite3.Row]:
    """Filtered booking list with dashboard status sort order."""
    filter_name = (filter_name or "all").strip().lower()
    sql = "SELECT * FROM bookings"
    params: List[Any] = []
    clauses: List[str] = []

    if filter_name == "today":
        clauses.append("move_date = ?")
        params.append(today_iso)
    elif filter_name == "upcoming":
        clauses.append("move_date >= ?")
        params.append(today_iso)
        clauses.append(
            "COALESCE(status, ?) NOT IN ('Completed', 'Paid', 'Cancelled')"
        )
        params.append(job_status.DEFAULT_STATUS)
    elif filter_name == "completed":
        clauses.append("COALESCE(status, ?) = 'Completed'")
        params.append(job_status.DEFAULT_STATUS)
    elif filter_name == "paid":
        clauses.append("COALESCE(status, ?) = 'Paid'")
        params.append(job_status.DEFAULT_STATUS)
    elif filter_name == "cancelled":
        clauses.append("COALESCE(status, ?) = 'Cancelled'")
        params.append(job_status.DEFAULT_STATUS)

    if clauses:
        sql += " WHERE " + " AND ".join(clauses)

    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()

    return sorted(list(rows), key=lambda row: _dashboard_sort_key(row, today_iso))


def get_booking(booking_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM bookings WHERE id = ?", (booking_id,)
        ).fetchone()


def get_booking_by_stripe_session(session_id: str) -> Optional[sqlite3.Row]:
    sid = (session_id or "").strip()
    if not sid:
        return None
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM bookings WHERE stripe_checkout_session_id = ? LIMIT 1",
            (sid,),
        ).fetchone()


def get_booking_by_payment_token(token: str) -> Optional[sqlite3.Row]:
    raw = (token or "").strip()
    if not raw:
        return None
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM bookings WHERE payment_token = ? LIMIT 1",
            (raw,),
        ).fetchone()


def ensure_payment_token(booking_id: int) -> str:
    row = get_booking(booking_id)
    if not row:
        return ""
    existing = (row["payment_token"] or "").strip()
    if existing:
        return existing
    token = secrets.token_urlsafe(16)
    with get_connection() as conn:
        conn.execute(
            "UPDATE bookings SET payment_token = ? WHERE id = ?",
            (token, booking_id),
        )
        conn.commit()
    return token


def search_bookings(query: str) -> List[sqlite3.Row]:
    q = (query or "").strip()
    if not q:
        return list_all()

    import invoice_numbering

    safe = q.replace("%", "").replace("_", "")
    pattern = "%" + safe.lower() + "%"
    clauses = [
        "LOWER(customer_name) LIKE ?",
        "LOWER(phone) LIKE ?",
        "LOWER(email) LIKE ?",
        "LOWER(pickup_address) LIKE ?",
        "LOWER(COALESCE(pickup_address_2, '')) LIKE ?",
        "LOWER(COALESCE(wg_reference, '')) LIKE ?",
        "LOWER(COALESCE(wg_products, '')) LIKE ?",
        "LOWER(delivery_address) LIKE ?",
        "LOWER(move_date) LIKE ?",
        "LOWER(notes) LIKE ?",
        "LOWER(CAST(id AS TEXT)) LIKE ?",
    ]
    # WG Day stops (customer, address, REX, products) find their WG Day booking.
    clauses.append(
        "id IN (SELECT booking_id FROM wg_stops WHERE LOWER(customer) LIKE ? OR LOWER(address) LIKE ?"
        " OR LOWER(reference) LIKE ? OR LOWER(products) LIKE ? OR LOWER(phone) LIKE ?)"
    )
    params = [pattern] * (len(clauses) - 1) + [pattern] * 5

    inv_clauses, inv_params = invoice_numbering.invoice_search_sql_clauses(q)
    clauses.extend(inv_clauses)
    params.extend(inv_params)

    if q.isdigit():
        clauses.insert(0, "id = ?")
        params.insert(0, int(q))

    where_sql = " OR ".join(clauses)
    sql = (
        "SELECT * FROM bookings WHERE "
        + where_sql
        + " ORDER BY move_date DESC, id DESC"
    )

    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return list(rows)


def list_extra_charges(booking_id: int) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, booking_id, description, quantity, unit_price, sort_order
            FROM booking_extra_charges
            WHERE booking_id = ?
            ORDER BY sort_order ASC, id ASC
            """,
            (booking_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def list_extra_charges_for_bookings(
    booking_ids: List[int],
) -> Dict[int, List[Dict[str, Any]]]:
    ids = sorted({int(bid) for bid in booking_ids if bid})
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, booking_id, description, quantity, unit_price, sort_order
            FROM booking_extra_charges
            WHERE booking_id IN ({0})
            ORDER BY booking_id ASC, sort_order ASC, id ASC
            """.format(
                placeholders
            ),
            ids,
        ).fetchall()
    grouped: Dict[int, List[Dict[str, Any]]] = {bid: [] for bid in ids}
    for row in rows:
        item = dict(row)
        grouped[int(item["booking_id"])].append(item)
    return grouped


def get_booking_crew_hours(booking_id: int, crew_id: int) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT booking_id, crew_id, start_time, finish_time,
                   actual_start_time, actual_finish_time, extra_paid_minutes
            FROM booking_crew_hours
            WHERE booking_id = ? AND crew_id = ?
            """,
            (booking_id, crew_id),
        ).fetchone()
    return dict(row) if row else None


def delete_booking_crew_hours(booking_id: int, crew_id: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "DELETE FROM booking_crew_hours WHERE booking_id = ? AND crew_id = ?",
            (booking_id, crew_id),
        )
        conn.commit()


def upsert_booking_crew_hours(
    booking_id: int,
    crew_id: int,
    *,
    start_time: str = "",
    finish_time: str = "",
    actual_start_time: str = "",
    actual_finish_time: str = "",
    extra_paid_minutes: int = 0,
) -> None:
    try:
        extra_minutes = int(extra_paid_minutes or 0)
    except (TypeError, ValueError):
        extra_minutes = 0
    if extra_minutes < 0:
        extra_minutes = 0
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO booking_crew_hours (
                booking_id, crew_id, start_time, finish_time,
                actual_start_time, actual_finish_time, extra_paid_minutes
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(booking_id, crew_id) DO UPDATE SET
                start_time = excluded.start_time,
                finish_time = excluded.finish_time,
                actual_start_time = excluded.actual_start_time,
                actual_finish_time = excluded.actual_finish_time,
                extra_paid_minutes = excluded.extra_paid_minutes
            """,
            (
                booking_id,
                crew_id,
                str(start_time or "").strip(),
                str(finish_time or "").strip(),
                str(actual_start_time or "").strip(),
                str(actual_finish_time or "").strip(),
                extra_minutes,
            ),
        )
        conn.commit()


def map_booking_crew_hours(
    booking_ids: List[int], crew_id: int
) -> Dict[int, Dict[str, Any]]:
    if not booking_ids or not crew_id:
        return {}
    placeholders = ",".join("?" for _ in booking_ids)
    params: List[Any] = list(booking_ids) + [crew_id]
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT booking_id, crew_id, start_time, finish_time,
                   actual_start_time, actual_finish_time, extra_paid_minutes
            FROM booking_crew_hours
            WHERE booking_id IN ({0}) AND crew_id = ?
            """.format(
                placeholders
            ),
            params,
        ).fetchall()
    return {int(row["booking_id"]): dict(row) for row in rows}


def attach_extra_charges(rows: List[Dict[str, Any]]) -> None:
    """Attach extra_charges lists to booking dicts in one batched query."""
    ids = [int(row["id"]) for row in rows if row.get("id")]
    charges_map = list_extra_charges_for_bookings(ids)
    for row in rows:
        bid = int(row["id"]) if row.get("id") else 0
        row["extra_charges"] = charges_map.get(bid, [])


def replace_extra_charges(booking_id: int, items: List[Dict[str, Any]]) -> None:
    with get_connection() as conn:
        conn.execute(
            "DELETE FROM booking_extra_charges WHERE booking_id = ?",
            (booking_id,),
        )
        for index, item in enumerate(items):
            conn.execute(
                """
                INSERT INTO booking_extra_charges (
                    booking_id, description, quantity, unit_price, sort_order
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    booking_id,
                    str(item.get("description") or "").strip(),
                    float(item.get("quantity") or 1),
                    float(item.get("unit_price") or 0),
                    index,
                ),
            )
        conn.commit()


def is_gmail_message_processed(message_id: str) -> bool:
    text = (message_id or "").strip()
    if not text:
        return False
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_gmail_messages WHERE message_id = ?",
            (text,),
        ).fetchone()
    return row is not None


def mark_gmail_message_processed(
    message_id: str,
    booking_id: Optional[int] = None,
    subject: str = "",
) -> None:
    text = (message_id or "").strip()
    if not text:
        return
    with get_connection() as conn:
        if db_backend.is_postgres():
            conn.execute(
                """
                INSERT INTO processed_gmail_messages (
                    message_id, booking_id, subject, processed_at
                ) VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (message_id) DO UPDATE SET
                    booking_id = EXCLUDED.booking_id,
                    subject = EXCLUDED.subject,
                    processed_at = CURRENT_TIMESTAMP
                """,
                (text, booking_id, (subject or "").strip()),
            )
        else:
            conn.execute(
                """
                INSERT OR REPLACE INTO processed_gmail_messages (
                    message_id, booking_id, subject, processed_at
                ) VALUES (?, ?, ?, datetime('now'))
                """,
                (text, booking_id, (subject or "").strip()),
            )
        conn.commit()


GMAIL_CONFIRMATION_FIELDS = (
    "message_id",
    "thread_id",
    "sent_at",
    "subject",
    "customer_email",
    "kind",
    "outcome",
    "summary",
    "booking_id",
    "related_booking_id",
    "details_json",
)


def gmail_confirmation_exists(message_id: str) -> bool:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM gmail_confirmations WHERE message_id = ?",
            ((message_id or "").strip(),),
        ).fetchone()
    return row is not None


def add_gmail_confirmation(data: Dict[str, Any]) -> int:
    """Record one sent "Confirmed" email (company_gmail.py). message_id is UNIQUE."""
    values = [data.get(key) for key in GMAIL_CONFIRMATION_FIELDS]
    values = [("" if v is None and key not in ("booking_id", "related_booking_id") else v)
              for key, v in zip(GMAIL_CONFIRMATION_FIELDS, values)]
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO gmail_confirmations ({0}, created_at, reviewed_at) VALUES ({1}, ?, '')".format(
                ", ".join(GMAIL_CONFIRMATION_FIELDS), ", ".join("?" for _ in GMAIL_CONFIRMATION_FIELDS)
            ),
            values + [datetime.utcnow().isoformat(timespec="seconds")],
        )
        conn.commit()
        return int(cursor.lastrowid)


def list_gmail_confirmations(limit: int = 50) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM gmail_confirmations ORDER BY sent_at DESC, id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(row) for row in rows]


def list_open_gmail_reviews() -> List[Dict[str, Any]]:
    """Amendments / cancellations / possible duplicates linked to a booking, not yet reviewed."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM gmail_confirmations
            WHERE related_booking_id IS NOT NULL AND reviewed_at = ''
            ORDER BY sent_at DESC, id DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def get_gmail_confirmation(confirmation_id: int) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM gmail_confirmations WHERE id = ?", (int(confirmation_id),)
        ).fetchone()
    return dict(row) if row else None


def clear_gmail_confirmation_details() -> int:
    """Remove what was read from emails; message ids stay so nothing is imported twice."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE gmail_confirmations SET summary = '', details_json = '', customer_email = '', subject = ''
            WHERE summary <> '' OR details_json <> '' OR customer_email <> '' OR subject <> ''
            """
        )
        conn.commit()
        return max(cursor.rowcount, 0)


def set_gmail_confirmation_booking(confirmation_id: int, booking_id: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE gmail_confirmations SET booking_id = ? WHERE id = ?",
            (int(booking_id), int(confirmation_id)),
        )
        conn.commit()


def mark_gmail_confirmation_reviewed(confirmation_id: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE gmail_confirmations SET reviewed_at = ? WHERE id = ?",
            (datetime.utcnow().isoformat(timespec="seconds"), int(confirmation_id)),
        )
        conn.commit()


def bookings_for_gmail_thread(thread_id: str) -> List[Dict[str, Any]]:
    text = (thread_id or "").strip()
    if not text:
        return []
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM bookings WHERE gmail_thread_id = ? ORDER BY id", (text,)
        ).fetchall()
    return [dict(row) for row in rows]


def bookings_for_customer_email(email: str) -> List[Dict[str, Any]]:
    text = (email or "").strip().lower()
    if not text:
        return []
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM bookings WHERE LOWER(TRIM(email)) = ? ORDER BY id", (text,)
        ).fetchall()
    return [dict(row) for row in rows]


def save_booking_gmail_fields(booking_id: int, thread_id: str, review_json: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE bookings SET gmail_thread_id = ?, gmail_review_json = ? WHERE id = ?",
            ((thread_id or "").strip(), review_json or "", int(booking_id)),
        )
        conn.commit()
    _link_website_lead(int(booking_id))


def list_check_to_confirm_bookings() -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM bookings WHERE status = ? ORDER BY move_date, id",
            ("Check to Confirm",),
        ).fetchall()
    return [dict(row) for row in rows]


def try_acquire_lease(key: str, seconds: int) -> bool:
    """Atomic "only one worker runs this" lease (job_leases).

    Gunicorn runs two workers; each polls, only the one whose UPDATE wins runs the job.
    """
    now = datetime.utcnow()
    until = (now + timedelta(seconds=int(seconds))).isoformat(timespec="seconds")
    with get_connection() as conn:
        exists = conn.execute("SELECT 1 FROM job_leases WHERE lease_key = ?", (key,)).fetchone()
    if exists is None:
        try:
            with get_connection() as conn:
                conn.execute("INSERT INTO job_leases (lease_key, expires_at) VALUES (?, ?)", (key, ""))
                conn.commit()
        except Exception:  # noqa: BLE001 — the other worker created it first
            pass
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE job_leases SET expires_at = ? WHERE lease_key = ? AND expires_at < ?",
            (until, key, now.isoformat(timespec="seconds")),
        )
        conn.commit()
        return cursor.rowcount == 1


def release_lease(key: str) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE job_leases SET expires_at = '' WHERE lease_key = ?", (key,))
        conn.commit()


def list_processed_gmail_messages(limit: int = 30) -> List[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT p.message_id, p.booking_id, p.subject, p.processed_at,
                   b.customer_name
            FROM processed_gmail_messages p
            LEFT JOIN bookings b ON b.id = p.booking_id
            ORDER BY p.processed_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def list_crew_members(active_only: bool = False) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        if active_only:
            rows = conn.execute(
                """
                SELECT id, name, phone, role, active, created_at
                FROM crew_members
                WHERE active = 1
                ORDER BY name ASC
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, name, phone, role, active, created_at
                FROM crew_members
                ORDER BY name ASC
                """
            ).fetchall()
    return [dict(row) for row in rows]


def get_crew_member(crew_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM crew_members WHERE id = ?",
            (crew_id,),
        ).fetchone()


def create_crew_member(
    name: str,
    phone: str = "",
    role: str = "",
    active: int = 1,
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO crew_members (name, phone, role, active)
            VALUES (?, ?, ?, ?)
            """,
            (name.strip(), (phone or "").strip(), (role or "").strip(), int(active)),
        )
        conn.commit()
        return int(cursor.lastrowid)


def update_crew_member(
    crew_id: int,
    name: str,
    phone: str = "",
    role: str = "",
    active: int = 1,
) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE crew_members
            SET name = ?, phone = ?, role = ?, active = ?
            WHERE id = ?
            """,
            (
                name.strip(),
                (phone or "").strip(),
                (role or "").strip(),
                int(active),
                crew_id,
            ),
        )
        conn.commit()
        return cursor.rowcount > 0


def get_crew_star_points(crew_id: int) -> int:
    """Small Stars (0–9) for a crew member."""
    import star_points

    member = get_crew_member(crew_id)
    if not member:
        return 0
    try:
        raw = member["star_points"]
    except (KeyError, IndexError, TypeError):
        raw = 0
    return star_points.clamp_small_stars(raw)


def _active_big_stars(conn, crew_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM crew_big_stars WHERE crew_id = ? AND revoked_at IS NULL",
        (crew_id,),
    ).fetchone()
    return int(dict(row)["n"] or 0)


def get_crew_big_stars(crew_id: int) -> int:
    """Big Stars currently held (earned and not revoked)."""
    with get_connection() as conn:
        return _active_big_stars(conn, crew_id)


def get_all_crew_star_rewards() -> Dict[int, Dict[str, int]]:
    """{crew_id: {"small": n, "big": n}} for every crew member (All Staff overview)."""
    out: Dict[int, Dict[str, int]] = {}
    with get_connection() as conn:
        for row in conn.execute("SELECT id, star_points FROM crew_members").fetchall():
            data = dict(row)
            out[int(data["id"])] = {"small": int(data["star_points"] or 0), "big": 0}
        for row in conn.execute(
            "SELECT crew_id, COUNT(*) AS n FROM crew_big_stars WHERE revoked_at IS NULL GROUP BY crew_id"
        ).fetchall():
            data = dict(row)
            out.setdefault(int(data["crew_id"]), {"small": 0, "big": 0})["big"] = int(data["n"] or 0)
    return out


def list_crew_big_stars(crew_id: int, include_revoked: bool = False) -> List[Dict[str, Any]]:
    sql = (
        "SELECT id, crew_id, earned_at, awarded_by_user_id, reason, source, revoked_at, "
        "revoked_by_user_id, revoke_reason FROM crew_big_stars WHERE crew_id = ?"
    )
    if not include_revoked:
        sql += " AND revoked_at IS NULL"
    with get_connection() as conn:
        rows = conn.execute(sql + " ORDER BY id", (crew_id,)).fetchall()
    return [dict(row) for row in rows]


def adjust_crew_star_points(
    crew_id: int,
    delta: int,
    reason: str = "",
    user_id: Optional[int] = None,
) -> Optional[int]:
    """Add or remove one Small Star. Returns the new Small Star count, or None if crew missing.

    The 10th Small Star is converted in the same transaction: Big Stars +1 (recorded
    with who gave the last star and why) and Small Stars back to 0. Removing a Small
    Star never touches Big Stars and never goes below 0.
    """
    import star_points

    if not get_crew_member(crew_id):
        return None
    if delta not in (-1, 1):
        return get_crew_star_points(crew_id)
    per_big = star_points.SMALL_STARS_PER_BIG
    for _ in range(5):  # compare-and-set, so two owners clicking at once can't lose a star
        current = get_crew_star_points(crew_id)
        target = current + delta
        if target < 0:
            return current
        milestone = target >= per_big
        stored = 0 if milestone else target
        with get_connection() as conn:
            cursor = conn.execute(
                "UPDATE crew_members SET star_points = ? WHERE id = ? AND star_points = ?",
                (stored, crew_id, current),
            )
            if int(cursor.rowcount or 0) != 1:
                continue  # someone else changed it first: nothing was written, re-read and retry
            if milestone:
                conn.execute(
                    "INSERT INTO crew_big_stars (crew_id, awarded_by_user_id, reason, source) "
                    "VALUES (?, ?, ?, 'milestone')",
                    (crew_id, user_id, str(reason or "").strip()[:500]),
                )
            big_after = _active_big_stars(conn, crew_id)
            _insert_star_point_event(
                conn,
                crew_id,
                "increment" if delta > 0 else "decrement",
                delta,
                target,
                reason,
                user_id,
                big_stars_after=big_after - (1 if milestone else 0),
            )
            if milestone:
                _insert_star_point_event(
                    conn,
                    crew_id,
                    "milestone",
                    -per_big,
                    0,
                    "Milestone reached: {0} Small Stars → 1 Big Star".format(per_big),
                    user_id,
                    big_stars_after=big_after,
                )
            conn.commit()
        return stored
    return get_crew_star_points(crew_id)


def remove_crew_big_star(
    crew_id: int,
    reason: str = "",
    user_id: Optional[int] = None,
) -> Optional[int]:
    """Owner-only: revoke the most recent Big Star. Returns Big Stars left, or None if none."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id FROM crew_big_stars WHERE crew_id = ? AND revoked_at IS NULL ORDER BY id DESC LIMIT 1",
            (crew_id,),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE crew_big_stars SET revoked_at = CURRENT_TIMESTAMP, revoked_by_user_id = ?, "
            "revoke_reason = ? WHERE id = ?",
            (user_id, str(reason or "").strip()[:500], int(dict(row)["id"])),
        )
        left = _active_big_stars(conn, crew_id)
        small = conn.execute("SELECT star_points FROM crew_members WHERE id = ?", (crew_id,)).fetchone()
        _insert_star_point_event(
            conn,
            crew_id,
            "big_star_removed",
            0,
            int(dict(small)["star_points"] or 0) if small else 0,
            reason,
            user_id,
            big_stars_after=left,
        )
        conn.commit()
    return left


def reset_crew_star_points(
    crew_id: int,
    reason: str = "",
    user_id: Optional[int] = None,
    scope: str = "all",
) -> bool:
    """Reset Small Stars (scope "small") or Small and Big Stars (scope "all")."""
    member = get_crew_member(crew_id)
    if not member:
        return False
    current = get_crew_star_points(crew_id)
    with get_connection() as conn:
        big_before = _active_big_stars(conn, crew_id)
        conn.execute("UPDATE crew_members SET star_points = 0 WHERE id = ?", (crew_id,))
        if scope == "all" and big_before:
            conn.execute(
                "UPDATE crew_big_stars SET revoked_at = CURRENT_TIMESTAMP, revoked_by_user_id = ?, "
                "revoke_reason = ? WHERE crew_id = ? AND revoked_at IS NULL",
                (user_id, "Reset all star rewards" + (": " + str(reason).strip() if str(reason or "").strip() else ""), crew_id),
            )
        if current > 0 or (scope == "all" and big_before):
            _insert_star_point_event(
                conn,
                crew_id,
                "reset_all" if scope == "all" else "reset_small",
                -current,
                0,
                reason,
                user_id,
                big_stars_after=0 if scope == "all" else big_before,
            )
        conn.commit()
    return True


def _insert_star_point_event(
    conn,
    crew_id: int,
    change_type: str,
    points_delta: int,
    points_after: int,
    reason: str = "",
    user_id: Optional[int] = None,
    big_stars_after: Optional[int] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO crew_star_point_events (
            crew_id, change_type, points_delta, points_after, reason, created_by_user_id,
            big_stars_after
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            crew_id,
            change_type,
            int(points_delta),
            int(points_after),
            str(reason or "").strip()[:500],
            user_id,
            big_stars_after,
        ),
    )


def list_crew_star_point_events(crew_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, crew_id, change_type, points_delta, points_after,
                   reason, created_at, created_by_user_id, big_stars_after
            FROM crew_star_point_events
            WHERE crew_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (crew_id, max(1, int(limit))),
        ).fetchall()
    return [dict(row) for row in rows]


def rename_crew_member(crew_id: int, new_name: str) -> bool:
    """Rename crew member by id and update bookings.crew CSV references."""
    from crew import crew_from_storage, crew_storage_value

    member = get_crew_member(crew_id)
    if member is None:
        return False
    old_name = str(member["name"] or "").strip()
    cleaned = str(new_name or "").strip()
    if not cleaned:
        return False
    if cleaned == old_name:
        return True
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, crew FROM bookings
            WHERE crew IS NOT NULL AND TRIM(crew) != ''
            """
        ).fetchall()
        for row in rows:
            names = crew_from_storage(row["crew"])
            if old_name not in names:
                continue
            updated = [cleaned if name == old_name else name for name in names]
            conn.execute(
                "UPDATE bookings SET crew = ? WHERE id = ?",
                (crew_storage_value(updated), int(row["id"])),
            )
        cursor = conn.execute(
            """
            UPDATE crew_members
            SET name = ?, phone = ?, role = ?, active = ?
            WHERE id = ?
            """,
            (
                cleaned,
                str(member["phone"] or "").strip(),
                str(member["role"] or "").strip(),
                int(member["active"] or 0),
                crew_id,
            ),
        )
        conn.commit()
        return cursor.rowcount > 0


def set_crew_member_active(crew_id: int, active: int) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE crew_members SET active = ? WHERE id = ?",
            (int(active), crew_id),
        )
        conn.commit()
        return cursor.rowcount > 0


def count_bookings_with_crew_name(name: str) -> int:
    needle = (name or "").strip()
    if not needle:
        return 0
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT crew FROM bookings
            WHERE crew IS NOT NULL AND TRIM(crew) != ''
            """
        ).fetchall()
    count = 0
    for row in rows:
        crew_csv = row["crew"] if hasattr(row, "keys") else row[0]
        names = [part.strip() for part in str(crew_csv).split(",") if part.strip()]
        if needle in names:
            count += 1
    return count


def delete_crew_member(crew_id: int) -> bool:
    """Delete a crew member (only allowed when no booking uses them) and their star records."""
    with get_connection() as conn:
        cursor = conn.execute(
            "DELETE FROM crew_members WHERE id = ?",
            (crew_id,),
        )
        deleted = cursor.rowcount > 0
        if deleted:
            conn.execute("DELETE FROM crew_star_point_events WHERE crew_id = ?", (crew_id,))
            conn.execute("DELETE FROM crew_big_stars WHERE crew_id = ?", (crew_id,))
        conn.commit()
        return deleted


def list_trucks(active_only: bool = False) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        if active_only:
            rows = conn.execute(
                """
                SELECT id, name, registration, truck_type, capacity, active, created_at
                FROM trucks
                WHERE active = 1
                ORDER BY name ASC
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, name, registration, truck_type, capacity, active, created_at
                FROM trucks
                ORDER BY name ASC
                """
            ).fetchall()
    return [dict(row) for row in rows]


def get_truck(truck_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM trucks WHERE id = ?",
            (truck_id,),
        ).fetchone()


def create_truck(
    name: str,
    registration: str = "",
    truck_type: str = "",
    capacity: str = "",
    active: int = 1,
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO trucks (name, registration, truck_type, capacity, active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                name.strip(),
                (registration or "").strip(),
                (truck_type or "").strip(),
                (capacity or "").strip(),
                int(active),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def update_truck(
    truck_id: int,
    name: str,
    registration: str = "",
    truck_type: str = "",
    capacity: str = "",
    active: int = 1,
) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE trucks
            SET name = ?, registration = ?, truck_type = ?, capacity = ?, active = ?
            WHERE id = ?
            """,
            (
                name.strip(),
                (registration or "").strip(),
                (truck_type or "").strip(),
                (capacity or "").strip(),
                int(active),
                truck_id,
            ),
        )
        conn.commit()
        return cursor.rowcount > 0


def record_quote_submission(ip_address: str) -> None:
    text = (ip_address or "").strip() or "unknown"
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO quote_rate_limit (ip_address) VALUES (?)",
            (text,),
        )
        conn.commit()


def quote_submission_count_recent(ip_address: str, minutes: int = 15) -> int:
    text = (ip_address or "").strip() or "unknown"
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c FROM quote_rate_limit
            WHERE ip_address = ?
              AND datetime(created_at) >= datetime('now', ?)
            """,
        ).fetchone()
    return int(row["c"]) if row else 0


def create_draft_lead(
    customer_name: str = "",
    phone: str = "",
    email: str = "",
    move_date: str = "",
    pickup_address: str = "",
    delivery_address: str = "",
    notes: str = "",
    source: str = "SMS",
    confidence: float = 0.0,
    raw_message: str = "",
) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO draft_leads (
                customer_name, phone, email, move_date,
                pickup_address, delivery_address, notes,
                source, confidence, raw_message, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft')
            """,
            (
                (customer_name or "").strip(),
                (phone or "").strip(),
                (email or "").strip(),
                (move_date or "").strip(),
                (pickup_address or "").strip(),
                (delivery_address or "").strip(),
                (notes or "").strip(),
                (source or "SMS").strip(),
                float(confidence),
                (raw_message or "").strip(),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def list_draft_leads(status: str = "draft", limit: int = 100) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, customer_name, phone, email, move_date,
                   pickup_address, delivery_address, notes, source,
                   confidence, raw_message, status, booking_id, created_at
            FROM draft_leads
            WHERE status = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            ((status or "draft").strip(), int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def get_draft_lead(lead_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM draft_leads WHERE id = ?",
            (lead_id,),
        ).fetchone()


def mark_lead_converted(lead_id: int, booking_id: int) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE draft_leads
            SET status = 'converted', booking_id = ?
            WHERE id = ?
            """,
            (booking_id, lead_id),
        )
        conn.commit()
        return cursor.rowcount > 0


def find_bookings_by_invoice_display(display: str) -> List[Dict[str, Any]]:
    """Find bookings whose displayed invoice number matches INV{n}. Read-only."""
    num = invoice_numbering.numeric_sequence_value(display)
    if num <= 0:
        return []
    variants = [
        str(num),
        "INV{0}".format(num),
        "INV-{0}".format(num),
        "inv{0}".format(num),
        "inv-{0}".format(num),
        "INV-{0:04d}".format(num),
        "INV{0:04d}".format(num),
    ]
    placeholders = ",".join("?" * len(variants))
    sql = (
        "SELECT * FROM bookings WHERE invoice_number IN ({0}) "
        "OR ((invoice_number IS NULL OR TRIM(COALESCE(invoice_number, '')) = '') "
        "AND id = ?)"
    ).format(placeholders)
    with get_connection() as conn:
        rows = conn.execute(sql, variants + [num]).fetchall()
    return [dict(row) for row in rows]


def bank_transaction_exists(fingerprint: str) -> bool:
    return get_bank_transaction_by_fingerprint(fingerprint) is not None


def get_bank_transaction_by_fingerprint(fingerprint: str) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM bank_transactions WHERE fingerprint = ?",
            ((fingerprint or "").strip(),),
        ).fetchone()
    return dict(row) if row else None


def insert_bank_transaction(fields: Dict[str, Any]) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO bank_transactions (
                fingerprint, transaction_date, description, reference, amount,
                match_status, matched_booking_id, invoice_total, invoice_token,
                message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                (fields.get("fingerprint") or "").strip(),
                (fields.get("transaction_date") or "").strip(),
                (fields.get("description") or "").strip(),
                (fields.get("reference") or "").strip(),
                float(fields.get("amount") or 0),
                (fields.get("match_status") or "unmatched").strip(),
                fields.get("matched_booking_id"),
                fields.get("invoice_total"),
                (fields.get("invoice_token") or "").strip(),
                (fields.get("message") or "").strip(),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def update_bank_transaction(txn_id: int, fields: Dict[str, Any]) -> bool:
    """Update match fields on an existing bank row. Never deletes the row."""
    allowed = {
        "match_status",
        "matched_booking_id",
        "invoice_total",
        "invoice_token",
        "message",
    }
    assignments = []
    params: List[Any] = []
    for key, value in fields.items():
        if key not in allowed:
            continue
        assignments.append("{0} = ?".format(key))
        params.append(value)
    if not assignments:
        return False
    params.append(int(txn_id))
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE bank_transactions SET {0} WHERE id = ?".format(
                ", ".join(assignments)
            ),
            params,
        )
        conn.commit()
        return cursor.rowcount > 0


def count_bank_transactions(match_status: str = "") -> int:
    sql = "SELECT COUNT(*) AS n FROM bank_transactions"
    params: List[Any] = []
    status = (match_status or "").strip()
    if status:
        sql += " WHERE match_status = ?"
        params.append(status)
    with get_connection() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row["n"] if row else 0)


def list_bank_transactions(
    match_status: str = "",
    limit: int = 50,
) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM bank_transactions"
    params: List[Any] = []
    status = (match_status or "").strip()
    if status:
        sql += " WHERE match_status = ?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]
