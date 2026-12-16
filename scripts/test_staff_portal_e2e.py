#!/usr/bin/env python3
"""E2E tests — Staff Portal at /staff."""

import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")

# Independent from office/admin bootstrap password (STAFF_PASSWORD).
TEST_STAFF_PORTAL_PASSWORD = "jr-staff-portal-test-only"
os.environ["STAFF_PORTAL_PASSWORD"] = TEST_STAFF_PORTAL_PASSWORD

import auth
import database as db
import staff_auth
from app import app
from dashboard_data import perth_today, week_range
from integrations import weekly_schedule_pdf
from staff_portal import build_staff_weekly_pdf_schedule

DESKTOP_PRIMARY = [
    "Home",
    "Dashboard",
    "Calendar",
    "New",
    "Crew",
    "Search",
    "Furniture Lists",  # admins only (the test client is an admin)
    "WG Orders",  # admins only
    "Moving Tips",  # admins only
    "Settings",
    "Log out",
]
DESKTOP_REMOVED = [
    "Driver",
    "Invoices",
    "Executive",
    "Profit",
    "Automation",
    "Checklist",
    "Leads",
    "Upcoming",
    "All",
    "Export CSV",
]


_user_n = 0
_book_n = 0

FORBIDDEN_LABELS = (
    "Revenue",
    "Hourly Rate",
    "Hourly rate",
    "Call Out Fee",
    "Callout fee",
    "Invoice Amount",
    "Invoice #",
    "Staff Cost",
    "Fuel Cost",
    "Other Cost",
    "Profit Margin",
    "Estimated Profit",
    "Analyse",
    "Analyze",
)


def _unique(prefix):
    global _book_n
    _book_n += 1
    return "{0}-{1}-{2}".format(prefix, os.getpid(), _book_n)


def _admin_client():
    global _user_n
    _user_n += 1
    db.init_db()
    uid = db.create_staff_user(
        "staff-portal-admin-{0}-{1}".format(os.getpid(), _user_n),
        auth.hash_password("office-admin-test-password"),
        "Office Admin Test",
        is_admin=1,
    )
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return client


def _ensure_default_crew():
    db.init_db()
    existing = {row["name"] for row in db.list_crew_members(active_only=False)}
    for name in ("Yasu", "Tom", "Ken"):
        if name not in existing:
            db.create_crew_member(name, role="Driver", active=1)


def _staff_client(staff="Yasu"):
    _ensure_default_crew()
    client = app.test_client()
    response = client.post(
        "/staff/login",
        data={"password": TEST_STAFF_PORTAL_PASSWORD, "staff": staff},
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert "/staff" in (response.headers.get("Location") or "")
    return client


def _admin_staff_client(staff="Yasu"):
    """Office/admin session plus Staff Portal cookie — Owner editing Actual Time."""
    _ensure_default_crew()
    client = _admin_client()
    response = client.post(
        "/staff/login",
        data={"password": TEST_STAFF_PORTAL_PASSWORD, "staff": staff},
        follow_redirects=False,
    )
    assert response.status_code == 302
    return client


def _job_schedule_article(html, customer):
    marker = "Job: {0}".format(customer)
    start = html.index(marker)
    article_start = html.rfind("<article", 0, start)
    article_end = html.index("</article>", start) + len("</article>")
    return html[article_start:article_end]


def _add_break_deduction(booking_id, minutes=30, hourly_rate=185.0):
    import extra_charges

    items = db.list_extra_charges(booking_id)
    items.append(
        {
            "description": extra_charges.break_deduction_description(minutes),
            "quantity": 1,
            "unit_price": extra_charges.break_deduction_unit_price(
                hourly_rate, minutes
            ),
        }
    )
    db.replace_extra_charges(booking_id, items)


def _create_job(
    customer,
    move_date,
    *,
    start_time="08:00",
    finish_time="12:00",
    crew="Yasu",
    status="Confirmed",
    phone="0412000456",
    pickup="12 Test St, Cannington WA 6107",
    dropoff="8 River Ave, Como WA 6152",
    notes="Apartment level 3. Lift booked 8:00–12:00.",
    hourly_rate=185.0,
    callout_fee=90.0,
    duration_hours="4",
):
    db.init_db()
    _ensure_default_crew()
    booking_id = db.create_booking(
        customer,
        phone,
        "staff-portal@example.com",
        pickup,
        dropoff,
        move_date,
        2,
        notes,
        start_time=start_time,
        finish_time=finish_time,
        duration_hours=duration_hours,
        status=status,
        crew=crew,
        hourly_rate=hourly_rate,
        callout_fee=callout_fee,
        payment_status="Unpaid",
    )
    db.update_booking_invoice_fields(
        booking_id,
        {
            "invoice_number": "INV-LEAK-{0}".format(booking_id),
            "payment_status": "Unpaid",
        },
    )
    db.update_booking_profit_fields(
        booking_id,
        {
            "staff_cost": 9876.54,
            "fuel_cost": 5432.10,
            "other_costs": 1111.11,
            "estimated_profit": 2222.22,
            "profit_margin_percent": 77.7,
        },
    )
    return booking_id


def _later_this_week(today):
    monday, sunday = week_range(today)
    for offset in (3, 4, 5, 2, 6):
        candidate = today + timedelta(days=offset)
        if monday <= candidate <= sunday and candidate != today + timedelta(days=1):
            return candidate
    return sunday


def _isolated_monday():
    """Far-future Monday unique to this test so weekly hour totals stay isolated."""
    from datetime import date as date_cls

    monday = date_cls(2300, 1, 6)
    while monday.weekday() != 0:
        monday += timedelta(days=1)
    salt = (time.time_ns() + os.getpid() * 1_000_003 + _book_n * 97) % 90_000
    return monday + timedelta(weeks=int(salt) + 1)


def _crew_id(name):
    for row in db.list_crew_members(active_only=False):
        if str(row.get("name") or "").strip() == name:
            return row["id"]
    return None


def _pdf_page_count(pdf_bytes: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page[^s]", pdf_bytes))


def _pdf_plain_text(pdf_bytes: bytes) -> str:
    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    return "\n".join(page.get_text() for page in doc)


def _pdf_mediabox(pdf_bytes: bytes):
    match = re.search(
        rb"/MediaBox\s*\[\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s*\]",
        pdf_bytes,
    )
    assert match, "MediaBox missing from PDF"
    return tuple(float(match.group(i)) for i in range(1, 5))


def test_staff_open_access_without_login():
    client = app.test_client()
    response = client.get("/staff", follow_redirects=False)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Staff Portal" in html
    assert "All Staff" in html
    return True


def test_staff_page_defaults_to_today_and_shows_assigned_jobs():
    today = perth_today().isoformat()
    customer = _unique("StaffPortal Tanaka")
    _create_job(customer, today, crew="Yasu,Ken")
    client = _staff_client("Yasu")
    html = client.get("/staff").get_data(as_text=True)

    assert "Staff Portal" in html
    assert ">Today</a>" in html
    assert "range=today" in html
    assert "All Staff" in html
    assert "staff-staff-switcher" in html
    assert ">Calendar</a>" in html
    assert ">Weekly</a>" in html
    assert ">History</a>" in html
    assert ">Jobs</a>" not in html
    assert "Future" not in html
    assert "Past" not in html
    assert customer in html
    assert "8:00 AM" in html
    assert "Cannington" in html
    assert "Como" in html
    assert "Yasu / Ken" in html
    assert "0412000456" in html
    assert "Apartment level 3. Lift booked 8:00–12:00." in html
    assert "Call" in html
    assert "Text" in html
    assert "Map Pickup" in html
    assert "Map Delivery" in html
    assert 'href="tel:+61412000456"' in html
    assert 'href="sms:0412000456"' in html
    assert "https://maps.apple.com/?q=" in html
    assert quote("12 Test St, Cannington WA 6107") in html
    assert quote("8 River Ave, Como WA 6152") in html
    assert "Paid Hours" in html
    assert "START JOB" not in html
    assert "FINISH JOB" not in html
    assert "<select name=\"staff\"" not in html
    return True


def test_staff_filter_shows_only_selected_crew_jobs():
    today = perth_today().isoformat()
    yasu_customer = _unique("YasuOnly")
    ken_customer = _unique("KenOnly")
    both_customer = _unique("BothCrew")
    _create_job(yasu_customer, today, crew="Yasu", start_time="08:00")
    _create_job(ken_customer, today, crew="Ken", start_time="09:00")
    _create_job(both_customer, today, crew="Yasu,Ken", start_time="10:00")

    yasu_html = _staff_client("Yasu").get(
        "/staff?staff_id={0}&range=today".format(_crew_id("Yasu"))
    ).get_data(as_text=True)
    ken_html = _staff_client("Ken").get(
        "/staff?staff_id={0}&range=today".format(_crew_id("Ken"))
    ).get_data(as_text=True)

    assert yasu_customer in yasu_html
    assert both_customer in yasu_html
    assert ken_customer not in yasu_html

    assert ken_customer in ken_html
    assert both_customer in ken_html
    assert yasu_customer not in ken_html
    return True


def test_staff_id_param_switches_portal_view():
    today = perth_today().isoformat()
    yasu_customer = _unique("YasuSecret")
    ken_customer = _unique("KenSecret")
    _create_job(yasu_customer, today, crew="Yasu")
    _create_job(ken_customer, today, crew="Ken")
    yasu_id = _crew_id("Yasu")
    ken_id = _crew_id("Ken")
    yasu_html = _staff_client("Yasu").get(
        "/staff?staff_id={0}&range=today".format(yasu_id)
    ).get_data(as_text=True)
    ken_html = _staff_client("Yasu").get(
        "/staff?staff_id={0}&range=today".format(ken_id)
    ).get_data(as_text=True)
    assert yasu_customer in yasu_html
    assert ken_customer not in yasu_html
    assert ken_customer in ken_html
    assert yasu_customer not in ken_html
    return True


def test_today_shows_all_assigned_jobs_including_completed():
    """Today tab = logged-in staff in crew + today's calendar date; Cancelled only is excluded."""
    from datetime import date as date_cls
    from staff_portal import build_staff_portal

    _ensure_default_crew()
    today = date_cls(2099, 1, 1) + timedelta(
        days=(os.getpid() + int(time.time() * 1000)) % 3000
    )
    tomorrow = today + timedelta(days=1)
    yesterday = today - timedelta(days=1)
    first = _unique("Justin")
    second = _unique("Senna Yao")
    third = _unique("Another Customer")
    cancelled = _unique("CancelledToday")
    ken_only = _unique("KenOnlyToday")
    tomorrow_live = _unique("LiveTomorrow")
    past_paid = _unique("PastPaid")
    first_id = _create_job(first, today.isoformat(), crew="Yasu", start_time="08:00", status="Confirmed")
    completed_id = _create_job(
        second, today.isoformat(), crew="Yasu,Ken", start_time="15:00", status="Completed"
    )
    third_id = _create_job(third, today.isoformat(), crew="Yasu", start_time="17:00", status="Confirmed")
    _create_job(cancelled, today.isoformat(), crew="Yasu", start_time="09:00", status="Cancelled")
    _create_job(ken_only, today.isoformat(), crew="Ken", start_time="10:00", status="Confirmed")
    _create_job(tomorrow_live, tomorrow.isoformat(), crew="Yasu", start_time="08:00", status="Confirmed")
    _create_job(past_paid, yesterday.isoformat(), crew="Yasu", start_time="09:00", status="Paid")
    db.save_booking_actual_times(completed_id, "15:10", "18:00", 170)
    for booking_id in (first_id, third_id):
        db.update_booking_invoice_fields(
            booking_id, {"invoice_number": "", "invoice_status": ""}
        )

    portal = build_staff_portal("Yasu", "today", today)
    names = [job["customer_name"] for job in portal["jobs"]]
    assert names == [first, second, third]
    assert tomorrow_live not in names
    assert past_paid not in names
    assert cancelled not in names
    assert ken_only not in names
    assert [job["start_time"] for job in portal["jobs"]] == [
        "8:00 AM",
        "3:00 PM",
        "5:00 PM",
    ]
    assert portal["jobs"][1]["status_display"] == "COMPLETED"
    assert portal["jobs"][1]["has_actual"] is True
    assert portal["jobs"][1]["actual_range_display"] == "3:10 PM – 6:00 PM"
    assert portal["jobs"][1]["actual_hours_display"] == "2.83hr"
    assert portal["jobs"][0]["has_actual_hours"] is False
    assert portal["jobs"][2]["has_actual_hours"] is False

    real_today = perth_today()
    live = _unique("HttpLive")
    done = _unique("HttpDone")
    cancelled_today = _unique("HttpCancelled")
    _create_job(live, real_today.isoformat(), crew="Yasu", start_time="08:00", status="Confirmed")
    _create_job(done, real_today.isoformat(), crew="Yasu", start_time="15:00", status="Completed")
    _create_job(
        cancelled_today, real_today.isoformat(), crew="Yasu", start_time="09:00", status="Cancelled"
    )
    client = _staff_client("Yasu")
    today_html = client.get("/staff").get_data(as_text=True)
    assert live in today_html
    assert done in today_html
    assert cancelled_today not in today_html
    assert today_html.find(live) < today_html.find(done)
    assert "COMPLETED" in today_html
    return True


def test_today_tab_shows_only_today_jobs():
    today = perth_today()
    tomorrow = today + timedelta(days=1)
    yesterday = today - timedelta(days=1)
    live = _unique("LiveToday")
    done = _unique("CompletedToday")
    cancelled = _unique("CancelledToday")
    tomorrow_live = _unique("LiveTomorrow")
    tomorrow_done = _unique("CompletedTomorrow")
    past_invoiced = _unique("PastInvoiced")
    _create_job(live, today.isoformat(), crew="Yasu", status="Confirmed")
    _create_job(done, today.isoformat(), crew="Yasu", status="Completed")
    _create_job(cancelled, today.isoformat(), crew="Yasu", status="Cancelled")
    _create_job(tomorrow_live, tomorrow.isoformat(), crew="Yasu", status="Confirmed")
    _create_job(tomorrow_done, tomorrow.isoformat(), crew="Yasu", status="Completed")
    _create_job(past_invoiced, yesterday.isoformat(), crew="Yasu", status="Invoiced")

    html = _staff_client("Yasu").get("/staff").get_data(as_text=True)
    assert live in html
    assert done in html
    assert "COMPLETED" in html
    assert cancelled not in html
    assert tomorrow_live not in html
    assert tomorrow_done not in html
    assert past_invoiced not in html
    assert "No jobs today" not in html
    return True


def test_today_total_paid_hours_sums_recorded_jobs_only():
    from datetime import date as date_cls
    from staff_portal import build_staff_portal

    today = date_cls(2099, 3, 20) + timedelta(
        days=(os.getpid() + int(time.time() * 1000)) % 3000
    )
    first = _unique("PaidOne")
    second = _unique("PaidTwo")
    pending = _unique("PendingToday")
    first_id = _create_job(
        first,
        today.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="11:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(first_id, "08:00", "11:00", 180)
    second_id = _create_job(
        second,
        today.isoformat(),
        crew="Yasu",
        start_time="12:00",
        finish_time="15:30",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(second_id, "12:00", "15:30", 210)
    pending_id = _create_job(pending, today.isoformat(), crew="Yasu", status="Confirmed")
    db.update_booking_invoice_fields(
        pending_id, {"invoice_number": "", "invoice_status": ""}
    )

    portal = build_staff_portal("Yasu", "today", today)
    assert portal["today_summary"]["job_count"] == 3
    assert portal["today_summary"]["paid_job_count"] == 2
    assert portal["today_summary"]["paid_display"] == "7.5hr"

    real_today = perth_today().isoformat()
    live = _unique("LivePaidOne")
    live_id = _create_job(
        live,
        real_today,
        crew="Yasu",
        start_time="08:00",
        finish_time="11:30",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(live_id, "08:00", "11:30", 210)
    html = _staff_client("Yasu").get("/staff").get_data(as_text=True)
    assert "staff-today-summary" in html
    assert "Total Paid Hours" in html
    assert "staff-today-paid-value" in html
    assert live in html
    return True


def test_this_week_tab_includes_later_week_jobs():
    today = perth_today()
    later = _later_this_week(today)
    customer = _unique("WeekOnly")
    _create_job(customer, later.isoformat(), crew="Yasu", status="Confirmed")

    client = _staff_client("Yasu")
    today_html = client.get("/staff").get_data(as_text=True)
    week_html = client.get("/staff?range=week").get_data(as_text=True)

    assert customer not in today_html
    assert customer in week_html
    assert "staff-portal-tab active" in week_html
    assert ">Weekly</a>" in week_html
    assert "Previous Week" in week_html
    assert "This Week" in week_html
    assert "Next Week" in week_html
    for heading in (
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    ):
        assert heading in week_html
    assert "staff-week-schedule" in week_html
    return True


def test_all_staff_week_view_matches_owner_schedule():
    from staff_portal import build_staff_portal
    import weekly_schedule_data

    today = perth_today()
    later = _later_this_week(today)
    shared = _unique("AllStaffShared")
    _create_job(
        shared,
        later.isoformat(),
        crew="Yasu,Ken",
        start_time="08:00",
        finish_time="11:00",
    )
    portal = build_staff_portal(
        view_staff_id="all", range_key="week", today=today
    )
    owner = weekly_schedule_data.build_weekly_schedule(
        portal["start_date"], reference=today
    )
    assert portal["owner_weekly"] is not None
    assert portal["owner_weekly"]["total_jobs"] == owner["total_jobs"]
    assert portal["owner_weekly"]["total_jobs"] >= 1

    html = app.test_client().get("/staff?staff_id=all&range=week").get_data(as_text=True)
    assert "All Staff" in html
    assert shared in html
    assert html.count(shared) == 1
    assert "weekly-schedule-days" in html
    assert "Movers:" in html
    assert "Crew:" in html
    assert "staff-all-staff-block" not in html
    assert "staff-all-week" not in html
    assert "Job:" not in html
    return True


def test_staff_rename_keeps_booking_links():
    from staff_portal import build_staff_portal

    unique_name = _unique("RenameMe")
    crew_id = db.create_crew_member(unique_name, role="Driver", active=1)
    move_date = (perth_today() + timedelta(days=5)).isoformat()
    customer = _unique("RenameJob")
    booking_id = _create_job(customer, move_date, crew=unique_name)
    renamed = _unique("Will")
    assert db.rename_crew_member(crew_id, renamed) is True
    row = dict(db.get_booking(booking_id))
    assert renamed in row["crew"]
    assert unique_name not in row["crew"]
    portal = build_staff_portal(renamed, "week", perth_today() + timedelta(days=5))
    names = [job["customer_name"] for job in portal["jobs"]]
    assert customer in names
    return True


def test_staff_portal_hides_financial_data_and_booking_admin_links():
    today = perth_today().isoformat()
    customer = _unique("NoMoney")
    booking_id = _create_job(customer, today, crew="Yasu")
    client = _staff_client()
    html = client.get("/staff").get_data(as_text=True)

    assert customer in html
    for label in FORBIDDEN_LABELS:
        assert label not in html, label
    assert "INV-LEAK-{0}".format(booking_id) not in html
    assert "9876.54" not in html
    assert "5432.10" not in html
    assert "1111.11" not in html
    assert "2222.22" not in html
    assert "77.7" not in html
    assert "$185" not in html
    assert "$90" not in html
    assert 'href="/bookings/{0}"'.format(booking_id) not in html
    assert 'href="/dashboard"' not in html
    assert "Unpaid" not in html
    return True


def test_staff_portal_reflects_booking_updates():
    today = perth_today().isoformat()
    customer = _unique("UpdatedCrew")
    booking_id = _create_job(
        customer,
        today,
        crew="Yasu",
        pickup="1 Old Pickup Rd, Perth WA 6000",
        notes="Original notes",
    )
    yasu = _staff_client("Yasu")
    ken = _staff_client("Ken")
    before = ken.get("/staff").get_data(as_text=True)
    assert customer not in before

    row = dict(db.get_booking(booking_id))
    db.update_booking(
        booking_id,
        row["customer_name"],
        row["phone"],
        row["email"],
        "99 New Pickup St, Cannington WA 6107",
        row["delivery_address"],
        row["move_date"],
        row["num_movers"],
        "Updated lift window",
        start_time=row["start_time"],
        finish_time=row["finish_time"],
        duration_hours=row["duration_hours"],
        crew="Ken",
        hourly_rate=row["hourly_rate"],
        callout_fee=row["callout_fee"],
        gst_enabled=row["gst_enabled"],
        payment_status=row["payment_status"],
        invoice_status=row["invoice_status"],
        status=row["status"],
    )

    ken_html = ken.get(
        "/staff?staff_id={0}".format(_crew_id("Ken"))
    ).get_data(as_text=True)
    yasu_html = yasu.get(
        "/staff?staff_id={0}".format(_crew_id("Yasu"))
    ).get_data(as_text=True)
    assert customer in ken_html
    assert "99 New Pickup St, Cannington WA 6107" in ken_html
    assert "Updated lift window" in ken_html
    assert customer not in yasu_html
    return True


def test_admin_desktop_nav_unchanged():
    client = _admin_client()
    html = client.get("/dashboard").get_data(as_text=True)
    import re

    match = re.search(
        r'<nav class="main-nav main-nav-desktop"[^>]*>(.*?)</nav>', html, re.S
    )
    assert match, "Missing desktop nav"
    labels = [label.strip() for label in re.findall(r">([^<]+)</a>", match.group(1))]
    normalized = [
        "Log out" if label.startswith("Log out") else label for label in labels
    ]
    assert normalized == DESKTOP_PRIMARY, normalized
    for item in DESKTOP_REMOVED:
        assert item not in normalized, item
    assert "Staff" not in normalized
    return True


def test_staff_login_uses_portal_password_not_admin_session():
    client = _staff_client()
    with client.session_transaction() as sess:
        assert sess.get("user_id") is None
        assert sess.get("username") is None
    html = client.get("/staff").get_data(as_text=True)
    assert "Staff Portal" in html
    assert TEST_STAFF_PORTAL_PASSWORD not in html
    assert 'href="/staff/logout"' in html
    assert "/logout\"" not in html.replace("/staff/logout", "")
    login_html = app.test_client().get("/staff/login").get_data(as_text=True)
    assert TEST_STAFF_PORTAL_PASSWORD not in login_html
    assert 'name="password"' in login_html
    assert 'name="staff"' in login_html
    return True


def test_admin_session_can_open_staff_portal_when_open():
    client = _admin_client()
    response = client.get("/staff", follow_redirects=False)
    assert response.status_code == 200
    assert "Staff Portal" in response.get_data(as_text=True)
    return True


def test_staff_session_cannot_open_admin_pages():
    client = _staff_client()
    admin_paths = (
        "/",
        "/dashboard",
        "/calendar",
        "/invoices",
        "/profit",
        "/executive",
        "/bookings/new",
        "/bookings/all",
        "/bookings/search",
        "/driver",
        "/settings",
    )
    for path in admin_paths:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 302, path
        location = response.headers.get("Location") or ""
        assert "/login" in location, path
        assert "/staff/login" not in location, path
    return True


def test_staff_logout_is_separate_from_admin_logout():
    staff = _staff_client()
    logged_out = staff.get("/staff/logout", follow_redirects=False)
    assert logged_out.status_code == 302
    assert "/staff/login" in (logged_out.headers.get("Location") or "")
    still_open = staff.get("/staff", follow_redirects=False)
    assert still_open.status_code == 200
    assert "Staff Portal" in still_open.get_data(as_text=True)

    admin = _admin_client()
    admin_out = admin.get("/logout", follow_redirects=False)
    assert admin_out.status_code == 302
    location = admin_out.headers.get("Location") or ""
    assert location.endswith("/login") or location.rstrip("/").endswith("/login")
    assert "/staff/login" not in location
    return True


def test_wrong_password_and_admin_password_rejected():
    client = app.test_client()
    wrong = client.post(
        "/staff/login",
        data={"password": "office-admin-test-password", "staff": "Yasu"},
        follow_redirects=False,
    )
    assert wrong.status_code == 200
    html = wrong.get_data(as_text=True)
    assert "Invalid password." in html
    blocked = client.get("/staff", follow_redirects=False)
    assert blocked.status_code == 200
    assert "Staff Portal" in blocked.get_data(as_text=True)

    previous_admin = os.environ.get("STAFF_PASSWORD")
    os.environ["STAFF_PASSWORD"] = TEST_STAFF_PORTAL_PASSWORD
    try:
        assert staff_auth.verify_staff_password(TEST_STAFF_PORTAL_PASSWORD) is False
    finally:
        if previous_admin is None:
            os.environ.pop("STAFF_PASSWORD", None)
        else:
            os.environ["STAFF_PASSWORD"] = previous_admin
    assert staff_auth.verify_staff_password(TEST_STAFF_PORTAL_PASSWORD) is True
    return True


def test_login_requires_staff_name():
    _ensure_default_crew()
    client = app.test_client()
    missing = client.post(
        "/staff/login",
        data={"password": TEST_STAFF_PORTAL_PASSWORD},
        follow_redirects=False,
    )
    assert missing.status_code == 200
    assert "Select your name." in missing.get_data(as_text=True)
    blocked = client.get("/staff", follow_redirects=False)
    assert blocked.status_code == 200
    return True


def test_office_login_still_works_and_staff_portal_is_open():
    db.init_db()
    username = "office-login-{0}-{1}".format(os.getpid(), _user_n)
    password = "office-admin-test-password"
    db.create_staff_user(username, auth.hash_password(password), "Office Login Test")
    client = app.test_client()
    response = client.post(
        "/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert response.status_code == 302
    with client.session_transaction() as sess:
        assert sess.get("user_id")
        assert sess.get("username") == username
    dashboard = client.get("/dashboard", follow_redirects=False)
    assert dashboard.status_code == 200
    staff = client.get("/staff", follow_redirects=False)
    assert staff.status_code == 200
    assert "Staff Portal" in staff.get_data(as_text=True)
    return True


def _edit_form(booking_id, **overrides):
    row = dict(db.get_booking(booking_id))
    form = {
        "customer_name": row["customer_name"],
        "phone": row["phone"],
        "email": row["email"],
        "pickup_address": row["pickup_address"],
        "delivery_address": row["delivery_address"],
        "move_date": row["move_date"],
        "num_movers": str(row["num_movers"]),
        "notes": row["notes"] or "",
        "start_time": row["start_time"] or "08:00",
        "finish_time": row["finish_time"] or "12:00",
        "duration_hours": row["duration_hours"] or "4",
        "hourly_rate": str(row["hourly_rate"] or 185),
        "callout_fee": str(row["callout_fee"] or 90),
        "gst_enabled": "on",
        "payment_status": row["payment_status"] or "Unpaid",
        "invoice_status": row["invoice_status"] or "",
        "status": row["status"] or "Confirmed",
        "action": "save",
        "double_booking_override_confirm": "on",
    }
    form.update(overrides)
    return form


def test_admin_saves_actual_times_without_changing_scheduled_times():
    """Actual times left Booking Edit (2026-10-28, work periods). The owner sets them
    from the Staff Portal; Booking Edit saves keep them and never change them."""
    import staff_job_times

    today = perth_today().isoformat()
    customer = _unique("AdminActual")
    booking_id = _create_job(
        customer, today, crew="Yasu", start_time="08:00", finish_time="12:00"
    )
    client = _admin_client()
    html = client.get("/bookings/{0}/edit".format(booking_id)).get_data(as_text=True)
    assert 'name="actual_start_time"' not in html
    assert 'name="actual_finish_time"' not in html
    assert "Actual duration" not in html

    resp = client.post(
        "/bookings/{0}/actual-times".format(booking_id),
        data={"actual_start_time": "08:10", "actual_finish_time": "11:45"},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)
    row = dict(db.get_booking(booking_id))
    assert row["start_time"] in ("08:00", "8:00")
    assert row["finish_time"] in ("12:00",)
    assert staff_job_times.parse_actual_clock(row["actual_start_time"]) == "08:10"
    assert staff_job_times.parse_actual_clock(row["actual_finish_time"]) == "11:45"
    assert int(row["actual_duration"]) == 215

    # A Booking Edit save (no actual fields any more) keeps the recorded actual times.
    resp = client.post(
        "/bookings/{0}/edit".format(booking_id),
        data=_edit_form(booking_id),
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)
    row = dict(db.get_booking(booking_id))
    assert (row["actual_start_time"], row["actual_finish_time"], int(row["actual_duration"])) == ("08:10", "11:45", 215)
    assert row["duration_hours"] == "4"

    follow = client.get("/bookings/{0}/edit".format(booking_id)).get_data(as_text=True)
    assert "Recorded actual time 8:10 AM – 11:45 AM" in follow
    details = client.get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    assert "Actual start" in details
    assert "8:10 AM" in details
    assert "11:45 AM" in details
    return True


def test_staff_portal_shows_actual_times_read_only():
    today = perth_today().isoformat()
    customer = _unique("StaffSeesActual")
    booking_id = _create_job(customer, today, crew="Yasu")
    db.save_booking_actual_times(booking_id, "08:10", "11:45", 215)
    staff = _staff_client()
    html = staff.get("/staff").get_data(as_text=True)
    assert customer in html
    assert "Scheduled" in html
    assert "Actual: 8:10 AM – 11:45 AM" in html
    assert "Worked: 3hr 35min" in html
    assert "START JOB" not in html
    assert "FINISH JOB" not in html
    assert "Finish this job?" not in html
    assert 'name="actual_start_time"' not in html
    assert "/staff/jobs/" not in html

    week_html = staff.get("/staff?range=week").get_data(as_text=True)
    assert "Actual: 8:10 AM – 11:45 AM" in week_html
    assert customer in week_html

    blocked = staff.post(
        "/staff/jobs/{0}/start".format(booking_id),
        data={"staff": "Yasu", "actual_start_time": "09:00"},
        follow_redirects=False,
    )
    assert blocked.status_code == 404
    blocked_finish = staff.post(
        "/staff/jobs/{0}/finish".format(booking_id),
        data={"staff": "Yasu", "actual_finish_time": "10:00"},
        follow_redirects=False,
    )
    assert blocked_finish.status_code == 404
    row = dict(db.get_booking(booking_id))
    assert row["actual_start_time"] in ("08:10",)
    assert row["actual_finish_time"] in ("11:45",)
    assert int(row["actual_duration"]) == 215

    staff_edit = staff.post(
        "/bookings/{0}/edit".format(booking_id),
        data=_edit_form(
            booking_id,
            actual_start_time="09:99",
            actual_finish_time="18:00",
        ),
        follow_redirects=False,
    )
    assert staff_edit.status_code == 302
    assert "/login" in (staff_edit.headers.get("Location") or "")
    row = dict(db.get_booking(booking_id))
    assert row["actual_start_time"] in ("08:10",)
    return True


def test_staff_hides_actual_when_not_set():
    from staff_portal import build_staff_portal

    today = perth_today().isoformat()
    customer = _unique("NoActualYet")
    _create_job(customer, today, crew="Yasu")
    portal = build_staff_portal("Yasu", "today")
    job = [item for item in portal["jobs"] if item["customer_name"] == customer][0]
    assert job["has_actual"] is False
    assert not job["actual_range_display"]
    html = _staff_client().get("/staff").get_data(as_text=True)
    assert customer in html
    return True


def test_weekly_schedule_shows_completed_not_cancelled():
    today = perth_today()
    later = _later_this_week(today)
    live = _unique("WeekLive")
    done = _unique("WeekDone")
    cancelled = _unique("WeekCancelled")
    _create_job(live, later.isoformat(), crew="Yasu", status="Confirmed")
    _create_job(done, later.isoformat(), crew="Yasu", status="Completed")
    _create_job(cancelled, later.isoformat(), crew="Yasu", status="Cancelled")
    client = _staff_client()
    week_html = client.get("/staff?range=week").get_data(as_text=True)
    assert live in week_html
    assert done in week_html
    assert "COMPLETED" in week_html
    assert cancelled not in week_html
    assert "Job:" in week_html
    assert "START JOB" not in week_html
    for heading in (
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    ):
        assert heading in week_html
    return True


def test_weekly_schedule_shows_crew_on_job_cards():
    from staff_portal import build_staff_portal
    from dashboard_data import perth_today, week_range

    real_today = perth_today()
    monday, _ = week_range(real_today)
    yasu_id = _crew_id("Yasu")
    extra_name = _unique("ExtraCrew")
    extra_id = db.create_crew_member(extra_name, role="Driver", active=1)

    two_crew = _unique("CrewTwo")
    three_crew = _unique("CrewThree")
    four_crew = _unique("CrewFour")
    rename_customer = _unique("CrewRename")

    _create_job(
        two_crew,
        monday.isoformat(),
        crew="Yasu,Ken",
        start_time="07:00",
        finish_time="09:00",
    )
    _create_job(
        three_crew,
        monday.isoformat(),
        crew="Yasu,Ken,Tom",
        start_time="10:00",
        finish_time="12:00",
    )
    _create_job(
        four_crew,
        monday.isoformat(),
        crew="Yasu,Ken,Tom,{0}".format(extra_name),
        start_time="13:00",
        finish_time="15:00",
    )
    _create_job(
        rename_customer,
        monday.isoformat(),
        crew="Yasu,{0}".format(extra_name),
        start_time="16:00",
        finish_time="17:00",
    )

    portal = build_staff_portal("Yasu", "week", monday)
    monday_jobs = [
        day for day in portal["week_days"] if day["date_iso"] == monday.isoformat()
    ][0]["jobs"]
    by_customer = {job["customer_name"]: job for job in monday_jobs}

    assert by_customer[two_crew]["crew_display"] == "Yasu / Ken"
    assert by_customer[three_crew]["crew_display"] == "Yasu / Ken / Tom"
    assert "Yasu" in by_customer[four_crew]["crew_display"]
    assert extra_name in by_customer[four_crew]["crew_display"]
    assert "Yasu" in by_customer[rename_customer]["crew_display"]

    html = app.test_client().get(
        "/staff?staff_id={0}&range=week&week=0".format(yasu_id)
    ).get_data(as_text=True)
    assert "staff-schedule-crew" in html
    assert "Crew:" in html
    assert "Yasu / Ken" in html
    job_pos = html.index("Job: {0}".format(two_crew))
    crew_pos = html.index("Yasu / Ken", job_pos)
    meta_pos = html.index("Estimated", crew_pos)
    assert job_pos < crew_pos < meta_pos

    renamed = _unique("RenamedCrew")
    assert db.rename_crew_member(extra_id, renamed) is True
    portal_renamed = build_staff_portal("Yasu", "week", real_today)
    monday_jobs_renamed = [
        day
        for day in portal_renamed["week_days"]
        if day["date_iso"] == monday.isoformat()
    ][0]["jobs"]
    renamed_job = next(
        job for job in monday_jobs_renamed if job["customer_name"] == rename_customer
    )
    assert renamed in renamed_job["crew_display"]
    assert extra_name not in renamed_job["crew_display"]
    return True


def test_weekly_schedule_shows_pickup_delivery_on_job_cards():
    from staff_portal import build_staff_portal
    from dashboard_data import perth_today, week_range

    real_today = perth_today()
    monday, _ = week_range(real_today)
    yasu_id = _crew_id("Yasu")
    long_pickup = (
        "Unit 1801/659 Murray Street West Perth Western Australia 6005 "
        "Long Address Overflow Test Building Name"
    )
    both = _unique("AddrBoth")
    pickup_only = _unique("AddrPickupOnly")
    delivery_only = _unique("AddrDeliveryOnly")

    _create_job(
        both,
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="10:00",
        pickup="16 staples Street, North Fremantle",
        dropoff="16b John Street, North Fremantle",
    )
    _create_job(
        pickup_only,
        monday.isoformat(),
        crew="Yasu",
        start_time="11:00",
        finish_time="12:00",
        pickup=long_pickup,
        dropoff="",
    )
    _create_job(
        delivery_only,
        monday.isoformat(),
        crew="Yasu",
        start_time="13:00",
        finish_time="14:00",
        pickup="",
        dropoff="35 Bramley Way Bibra Lake",
    )

    portal = build_staff_portal("Yasu", "week", real_today)
    monday_jobs = [
        day for day in portal["week_days"] if day["date_iso"] == monday.isoformat()
    ][0]["jobs"]
    by_customer = {job["customer_name"]: job for job in monday_jobs}

    assert by_customer[both]["pickup_address"] == "16 staples Street, North Fremantle"
    assert by_customer[both]["delivery_address"] == "16b John Street, North Fremantle"
    assert by_customer[pickup_only]["pickup_address"] == long_pickup
    assert not by_customer[pickup_only]["delivery_address"]
    assert not by_customer[delivery_only]["pickup_address"]
    assert by_customer[delivery_only]["delivery_address"] == "35 Bramley Way Bibra Lake"
    assert by_customer[both]["pickup_map_url"].startswith("https://maps.apple.com/")
    assert by_customer[both]["delivery_map_url"].startswith("https://maps.apple.com/")

    html = app.test_client().get(
        "/staff?staff_id={0}&range=week&week=0".format(yasu_id)
    ).get_data(as_text=True)
    assert "staff-schedule-address" in html
    assert "Pickup:" in html
    assert "Delivery:" in html
    assert long_pickup in html
    assert "maps.apple.com" in html
    both_pos = html.index("Job: {0}".format(both))
    pickup_only_pos = html.index("Job: {0}".format(pickup_only))
    assert html.index("Pickup:", both_pos) < html.index("Estimated", both_pos)
    both_block = _job_schedule_article(html, both)
    assert "Pickup:" in both_block
    assert "Delivery:" in both_block
    pickup_only_block = _job_schedule_article(html, pickup_only)
    assert "Pickup:" in pickup_only_block
    assert "Delivery:" not in pickup_only_block
    delivery_only_block = _job_schedule_article(html, delivery_only)
    assert "Delivery:" in delivery_only_block
    assert "Pickup:" not in delivery_only_block
    return True


def test_weekly_hours_use_scheduled_actual_callout_paid():
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    wednesday = monday + timedelta(days=2)
    sunday = monday + timedelta(days=6)

    morning = _create_job(
        _unique("YasuMonActual"),
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="12:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(morning, "09:30", "12:30", 180)
    afternoon = _create_job(
        _unique("YasuMonActual2"),
        monday.isoformat(),
        crew="Yasu",
        start_time="13:00",
        finish_time="16:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(afternoon, "13:00", "15:45", 165)
    _create_job(
        _unique("YasuThuFuture"),
        (monday + timedelta(days=3)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="11:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Confirmed",
    )
    shared = _create_job(
        _unique("SharedFri"),
        (monday + timedelta(days=4)).isoformat(),
        crew="Yasu,Ken",
        start_time="08:00",
        finish_time="10:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(shared, "08:00", "10:00", 120)
    _create_job(
        _unique("KenOnly"),
        (monday + timedelta(days=4)).isoformat(),
        crew="Ken",
        start_time="11:00",
        finish_time="15:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    _create_job(
        _unique("Cancelled"),
        (monday + timedelta(days=1)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="12:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Cancelled",
    )
    _create_job(
        _unique("OutsidePrev"),
        (monday - timedelta(days=1)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="10:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )

    yasu = build_staff_portal("Yasu", "week", wednesday)
    ken = build_staff_portal("Ken", "week", wednesday)

    assert yasu["start_date"] == monday.isoformat()
    assert yasu["end_date"] == sunday.isoformat()
    assert yasu["weekly_worked"]["staff"] == "Yasu"
    assert yasu["weekly_worked"]["work_days"] == 3
    assert yasu["weekly_worked"]["scheduled_display"] == "12hr"
    assert yasu["weekly_worked"]["actual_display"] == "7.75hr"
    assert yasu["weekly_worked"]["callout_display"] == "2hr"
    assert yasu["weekly_worked"]["paid_display"] == "9.25hr"

    assert ken["weekly_worked"]["work_days"] == 1
    assert ken["weekly_worked"]["scheduled_display"] == "6hr"
    assert ken["weekly_worked"]["actual_display"] == "6hr"
    assert ken["weekly_worked"]["callout_display"] == "1hr"
    assert ken["weekly_worked"]["paid_display"] == "7hr"

    by_heading = {day["heading"]: day for day in yasu["week_days"]}
    assert by_heading["MONDAY"]["scheduled_display"] == "7hr"
    assert by_heading["MONDAY"]["actual_display"] == "5.75hr"
    assert by_heading["MONDAY"]["paid_display"] == "6.75hr"
    assert by_heading["THURSDAY"]["actual_display"] == "0hr"
    assert by_heading["THURSDAY"]["scheduled_display"] == "3hr"

    jobs_portal = build_staff_portal("Yasu", "today", wednesday)
    assert jobs_portal["weekly_worked"] is None

    live_week = _staff_client("Yasu").get("/staff?range=week").get_data(as_text=True)
    assert "Paid Hours" in live_week
    assert "Work Days" in live_week
    assert "Previous Week" in live_week
    assert "This Week" in live_week
    assert "Next Week" in live_week
    assert "WEEKLY ESTIMATED" not in live_week
    assert "staff-schedule-list" in live_week
    live_today = _staff_client("Yasu").get("/staff").get_data(as_text=True)
    assert "Previous Week" not in live_today
    return True


def test_weekly_worked_format_examples():
    import staff_job_times

    assert staff_job_times.format_weekly_worked(550) == "9hr 10min"
    assert staff_job_times.format_hours_short(2.75) == "2.75hr"
    assert staff_job_times.format_hours_short(3) == "3hr"
    assert staff_job_times.format_hours_short(3.25) == "3.25hr"
    assert staff_job_times.format_hours_short(0) == "0hr"
    assert staff_job_times.callout_hours(
        {"callout_fee": 92.5, "hourly_rate": 185}
    ) == 0.5
    assert staff_job_times.scheduled_hours(
        {"start_time": "09:30", "finish_time": "12:30"}
    ) == 3
    assert staff_job_times.actual_hours(
        {"start_time": "09:30", "finish_time": "12:30"}
    ) is None
    assert staff_job_times.actual_hours(
        {
            "status": "Completed",
            "start_time": "09:30",
            "finish_time": "12:30",
        }
    ) == 3
    assert staff_job_times.actual_hours(
        {"actual_start_time": "09:30", "actual_finish_time": "12:15"}
    ) == 2.75
    assert staff_job_times.paid_hours(
        {
            "actual_start_time": "09:30",
            "actual_finish_time": "12:15",
            "callout_fee": 92.5,
            "hourly_rate": 185,
        }
    ) == 3.25
    assert staff_job_times.actual_hours(
        {
            "actual_start_time": "09:00",
            "actual_finish_time": "11:15",
            "extra_paid_minutes": 30,
        }
    ) == 2.25
    assert staff_job_times.paid_hours(
        {
            "actual_start_time": "09:00",
            "actual_finish_time": "11:15",
            "callout_fee": 92.5,
            "hourly_rate": 185,
            "extra_paid_minutes": 30,
        }
    ) == 3.25
    assert staff_job_times.actual_hours(
        {
            "status": "Confirmed",
            "start_time": "13:15",
            "finish_time": "17:30",
            "invoice_number": "INV-99",
            "invoice_status": "AUTHORISED",
            "move_date": "2026-09-04",
        }
    ) == 4.25
    assert staff_job_times.paid_hours(
        {
            "status": "Confirmed",
            "start_time": "13:15",
            "finish_time": "17:30",
            "invoice_number": "INV-99",
            "invoice_status": "AUTHORISED",
            "move_date": "2026-09-04",
            "callout_fee": 92.5,
            "hourly_rate": 185,
        }
    ) == 4.75
    return True


def test_paid_hours_invoice_confirmed_when_status_still_confirmed():
    """Case B/C — invoiced labour times count even when status is Confirmed."""
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    andrew = _create_job(
        _unique("AndrewCarroll"),
        monday.isoformat(),
        crew="Yasu",
        start_time="13:15",
        finish_time="17:30",
        duration_hours="4.25",
        callout_fee=92.5,
        hourly_rate=185,
        status="Confirmed",
    )
    db.update_booking_invoice_fields(
        andrew,
        {
            "invoice_number": "INV-{0}".format(andrew),
            "invoice_status": "AUTHORISED",
        },
    )
    christine = _create_job(
        _unique("Christine"),
        monday.isoformat(),
        crew="Yasu",
        start_time="10:00",
        finish_time="12:30",
        duration_hours="2.5",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )

    portal = build_staff_portal("Yasu", "week", monday)
    by_name = {job["customer_name"]: job for job in portal["jobs"]}
    andrew_job = [job for job in portal["jobs"] if job["id"] == andrew][0]
    christine_job = [job for job in portal["jobs"] if job["id"] == christine][0]

    assert andrew_job["actual_hours_display"] == "4.25hr"
    assert andrew_job["paid_hours_display"] == "4.75hr"
    assert christine_job["actual_hours_display"] == "2.5hr"
    assert christine_job["paid_hours_display"] == "3hr"
    assert portal["weekly_worked"]["paid_display"] == "7.75hr"
    assert by_name[christine_job["customer_name"]]["paid_hours_display"] == "3hr"
    return True


def test_paid_hours_break_deduction_cases():
    """Paid = Actual - Break + Call Out; Actual unchanged."""
    import staff_job_times
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    callout_fee = 92.5
    hourly_rate = 185.0

    case_a = _create_job(
        _unique("BreakCaseA"),
        monday.isoformat(),
        crew="Yasu",
        start_time="09:00",
        finish_time="15:15",
        duration_hours="6.25",
        callout_fee=callout_fee,
        hourly_rate=hourly_rate,
        status="Completed",
    )
    _add_break_deduction(case_a, minutes=30, hourly_rate=hourly_rate)

    case_b = _create_job(
        _unique("BreakCaseB"),
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="12:00",
        duration_hours="4",
        callout_fee=callout_fee,
        hourly_rate=hourly_rate,
        status="Completed",
    )

    case_c = _create_job(
        _unique("BreakCaseC"),
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="16:00",
        duration_hours="8",
        callout_fee=callout_fee,
        hourly_rate=hourly_rate,
        status="Completed",
    )
    _add_break_deduction(case_c, minutes=60, hourly_rate=hourly_rate)

    case_d = _create_job(
        _unique("BreakCaseD"),
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="13:00",
        duration_hours="5",
        callout_fee=0,
        hourly_rate=hourly_rate,
        status="Completed",
    )
    _add_break_deduction(case_d, minutes=30, hourly_rate=hourly_rate)

    case_e = _create_job(
        _unique("BreakCaseE"),
        monday.isoformat(),
        crew="Yasu",
        start_time="10:00",
        finish_time="13:00",
        duration_hours="3",
        callout_fee=callout_fee,
        hourly_rate=hourly_rate,
        status="Completed",
    )

    portal = build_staff_portal("Yasu", "week", monday)
    by_id = {job["id"]: job for job in portal["jobs"]}

    assert by_id[case_a]["actual_hours_display"] == "6.25hr"
    assert by_id[case_a]["break_hours_label"] == "-0.5hr"
    assert by_id[case_a]["paid_hours_display"] == "6.25hr"
    assert by_id[case_b]["paid_hours_display"] == "4.5hr"
    assert "break_hours_label" not in by_id[case_b] or not by_id[case_b].get(
        "break_hours_label"
    )
    assert by_id[case_c]["paid_hours_display"] == "7.5hr"
    assert by_id[case_d]["paid_hours_display"] == "4.5hr"
    assert by_id[case_e]["paid_hours_display"] == "3.5hr"

    monday_day = [
        day for day in portal["week_days"] if day["date_iso"] == monday.isoformat()
    ][0]
    assert monday_day["paid_display"] == "26.25hr"

    row = dict(db.get_booking(case_a))
    row["extra_charges"] = db.list_extra_charges(case_a)
    assert staff_job_times.actual_hours(row, monday) == 6.25
    assert staff_job_times.break_hours(row) == 0.5
    assert staff_job_times.paid_hours(row, monday) == 6.25

    pdf = build_staff_weekly_pdf_schedule(_crew_id("Yasu"), 0, monday)
    pdf_bytes = weekly_schedule_pdf.render_staff_weekly_schedule_pdf(pdf)
    text = _pdf_plain_text(pdf_bytes)
    assert "Daily Paid: 26.25hr" in text
    return True


def test_paid_hours_regression_cases():
    """Cases A–G for Staff Portal paid hours rules."""
    import staff_job_times
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    wednesday = monday + timedelta(days=2)

    case_a = _create_job(
        _unique("CaseA"),
        monday.isoformat(),
        crew="Yasu",
        start_time="10:00",
        finish_time="12:30",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(case_a, "10:00", "12:30", 150)

    case_b = _create_job(
        _unique("CaseB"),
        monday.isoformat(),
        crew="Yasu",
        start_time="13:15",
        finish_time="17:30",
        duration_hours="4.25",
        callout_fee=92.5,
        hourly_rate=185,
        status="Confirmed",
    )
    db.update_booking_invoice_fields(
        case_b,
        {"invoice_number": "INV-{0}".format(case_b), "invoice_status": "AUTHORISED"},
    )

    case_c = _create_job(
        _unique("CaseC"),
        (monday + timedelta(days=1)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="12:00",
        duration_hours="4",
        callout_fee=0,
        hourly_rate=185,
        status="Confirmed",
    )
    db.update_booking_invoice_fields(
        case_c,
        {"invoice_number": "INV-{0}".format(case_c), "invoice_status": "AUTHORISED"},
    )

    case_d = _create_job(
        _unique("CaseD"),
        (monday + timedelta(days=3)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="16:00",
        duration_hours="8",
        callout_fee=92.5,
        hourly_rate=185,
        status="Confirmed",
    )
    db.update_booking_invoice_fields(
        case_d, {"invoice_number": "", "invoice_status": ""}
    )

    case_e = _create_job(
        _unique("CaseE"),
        monday.isoformat(),
        crew="Yasu",
        start_time="",
        finish_time="",
        duration_hours="5",
        callout_fee=92.5,
        hourly_rate=185,
        status="Confirmed",
    )
    db.update_booking_invoice_fields(
        case_e, {"invoice_number": "", "invoice_status": ""}
    )

    portal = build_staff_portal("Yasu", "week", wednesday)
    by_id = {job["id"]: job for job in portal["jobs"]}

    assert by_id[case_a]["paid_hours_display"] == "3hr"
    assert by_id[case_b]["actual_hours_display"] == "4.25hr"
    assert by_id[case_b]["paid_hours_display"] == "4.75hr"
    assert by_id[case_c]["actual_hours_display"] == "4hr"
    assert by_id[case_c]["paid_hours_display"] == "4hr"
    assert by_id[case_d]["actual_hours_display"] == "Not completed"
    assert by_id[case_d]["paid_hours_display"] == "—"
    assert by_id[case_e]["actual_hours_display"] == "—"
    assert by_id[case_e]["paid_hours_display"] == "—"

    monday_jobs = [job for job in portal["week_days"] if job["date_iso"] == monday.isoformat()][0]
    assert monday_jobs["paid_display"] == "7.75hr"
    assert portal["weekly_worked"]["paid_display"] == "11.75hr"

    pdf = build_staff_weekly_pdf_schedule(_crew_id("Yasu"), 0, wednesday)
    pdf_bytes = weekly_schedule_pdf.render_staff_weekly_schedule_pdf(pdf)
    text = _pdf_plain_text(pdf_bytes)
    assert "Daily Paid: 7.75hr" in text
    assert "Weekly Paid Hours: 11.75hr" in text
    assert staff_job_times.paid_hours(dict(db.get_booking(case_b)), wednesday) == 4.75
    return True


def test_extra_pay_is_staff_only_and_adds_to_paid_hours():
    """Extra Pay +0.5hr is per staff, Paid Hours only, never invoice/booking."""
    import invoice
    import staff_job_times
    from staff_portal import build_staff_portal, build_staff_weekly_pdf_schedule
    from integrations import weekly_schedule_pdf

    names = [row["name"] for row in db.list_crew_members(active_only=False)]
    if "Keiichi" not in names:
        db.create_crew_member("Keiichi", role="Driver", active=1)

    monday = _isolated_monday()
    customer = _unique("ExtraPayJob")
    booking_id = _create_job(
        customer,
        monday.isoformat(),
        crew="Keiichi,Yasu",
        start_time="09:00",
        finish_time="11:15",
        duration_hours="2.25",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(booking_id, "09:00", "11:15", 135)
    before_row = dict(db.get_booking(booking_id))
    before_invoice = invoice.calculate_invoice_totals(before_row)
    keiichi_id = _crew_id("Keiichi")
    yasu_id = _crew_id("Yasu")

    owner = _admin_staff_client("Keiichi")
    with app.test_request_context("/staff?range=week"):
        from flask import render_template
        import staff_portal_owner as owner_mod
        from crew import active_crew_names

        before_html = render_template(
            "staff_portal.html",
            portal=build_staff_portal("Keiichi", "week", monday),
            staff_portal_open=True,
            staff_logged_in=True,
            can_manage_staff_portal=True,
            crew_options=active_crew_names(),
            staff_portal_status_options=owner_mod.STAFF_PORTAL_STATUS_OPTIONS,
        )
    assert "Extra Pay" in before_html
    # Edit panel (2026-12-16): minutes select + typed minutes + Save Extra Pay; the old
    # add_extra_pay / clear_extra_pay actions still work.
    assert 'name="extra_pay_minutes"' in before_html
    assert 'value="save_extra_pay"' in before_html

    added = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": keiichi_id,
            "action": "add_extra_pay",
        },
        follow_redirects=False,
    )
    assert added.status_code in (302, 303)

    after_row = dict(db.get_booking(booking_id))
    assert after_row["start_time"] == before_row["start_time"]
    assert after_row["finish_time"] == before_row["finish_time"]
    assert after_row["hourly_rate"] == before_row["hourly_rate"]
    assert float(after_row["callout_fee"] or 0) == float(before_row["callout_fee"] or 0)
    assert after_row["actual_start_time"] == before_row["actual_start_time"]
    assert after_row["actual_finish_time"] == before_row["actual_finish_time"]
    assert "extra_paid_minutes" not in after_row or after_row.get(
        "extra_paid_minutes"
    ) in (None, "", 0)
    after_invoice = invoice.calculate_invoice_totals(after_row)
    assert after_invoice["total"] == before_invoice["total"]
    assert after_invoice["hours"] == before_invoice["hours"]
    assert after_invoice["callout_fee"] == before_invoice["callout_fee"]

    crew_row = db.get_booking_crew_hours(booking_id, keiichi_id)
    assert crew_row is not None
    assert int(crew_row["extra_paid_minutes"]) == 30
    assert db.get_booking_crew_hours(booking_id, yasu_id) is None

    keiichi = [
        job
        for job in build_staff_portal("Keiichi", "week", monday)["jobs"]
        if job["id"] == booking_id
    ][0]
    yasu = [
        job
        for job in build_staff_portal("Yasu", "week", monday)["jobs"]
        if job["id"] == booking_id
    ][0]
    all_job = [
        job
        for job in build_staff_portal(
            view_staff_id="all", range_key="week", today=monday
        )["jobs"]
        if job["id"] == booking_id
    ][0]
    assert keiichi["actual_hours_display"] == "2.25hr"
    assert keiichi["extra_pay_hours_label"] == "+0.5hr"
    assert keiichi["has_extra_pay"] is True
    assert keiichi["paid_hours_display"] == "3.25hr"
    assert yasu["actual_hours_display"] == "2.25hr"
    assert not yasu.get("extra_pay_hours_label")
    assert yasu["paid_hours_display"] == "2.75hr"
    assert not all_job.get("extra_pay_hours_label")
    assert all_job["paid_hours_display"] == "2.75hr"

    keiichi_week = build_staff_portal("Keiichi", "week", monday)
    yasu_week = build_staff_portal("Yasu", "week", monday)
    assert keiichi_week["weekly_worked"]["paid_display"] == "3.25hr"
    assert yasu_week["weekly_worked"]["actual_display"] == "2.25hr"
    assert yasu_week["weekly_worked"]["paid_display"] == "2.75hr"

    history = build_staff_portal("Keiichi", "history", monday + timedelta(days=14))
    hist_jobs = [
        job
        for week in history.get("history_weeks") or []
        for job in week.get("jobs") or []
        if job["id"] == booking_id
    ]
    assert hist_jobs
    assert hist_jobs[0]["paid_hours_display"] == "3.25hr"
    assert hist_jobs[0]["extra_pay_hours_label"] == "+0.5hr"

    pdf = build_staff_weekly_pdf_schedule(keiichi_id, 0, monday)
    pdf_bytes = weekly_schedule_pdf.render_staff_weekly_schedule_pdf(pdf)
    text = _pdf_plain_text(pdf_bytes)
    assert "3.25hr" in text

    with app.test_request_context("/staff?range=week"):
        from flask import render_template
        import staff_portal_owner as owner_mod
        from crew import active_crew_names

        owner_html = render_template(
            "staff_portal.html",
            portal=build_staff_portal("Keiichi", "week", monday),
            staff_portal_open=True,
            staff_logged_in=True,
            can_manage_staff_portal=True,
            crew_options=active_crew_names(),
            staff_portal_status_options=owner_mod.STAFF_PORTAL_STATUS_OPTIONS,
        )
        yasu_html = render_template(
            "staff_portal.html",
            portal=build_staff_portal("Yasu", "week", monday),
            staff_portal_open=True,
            staff_logged_in=True,
            can_manage_staff_portal=True,
            crew_options=active_crew_names(),
            staff_portal_status_options=owner_mod.STAFF_PORTAL_STATUS_OPTIONS,
        )
    assert "Extra Pay: +0.5hr" in owner_html
    assert customer in yasu_html
    assert "Extra Pay: +0.5hr" not in yasu_html

    removed = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": keiichi_id,
            "action": "clear_extra_pay",
        },
        follow_redirects=False,
    )
    assert removed.status_code in (302, 303)
    assert db.get_booking_crew_hours(booking_id, keiichi_id) is None
    keiichi_after = [
        job
        for job in build_staff_portal("Keiichi", "week", monday)["jobs"]
        if job["id"] == booking_id
    ][0]
    yasu_after = [
        job
        for job in build_staff_portal("Yasu", "week", monday)["jobs"]
        if job["id"] == booking_id
    ][0]
    assert keiichi_after["paid_hours_display"] == "2.75hr"
    assert not keiichi_after.get("extra_pay_hours_label")
    assert yasu_after["paid_hours_display"] == "2.75hr"
    return True


def test_scheduled_hours_from_start_finish_not_duration_hours():
    from staff_portal import build_staff_portal

    names = [row["name"] for row in db.list_crew_members(active_only=False)]
    if "Keiichi" not in names:
        db.create_crew_member("Keiichi", role="Driver", active=1)

    monday = _isolated_monday()
    booking_id = _create_job(
        "Rebecca Boyce",
        monday.isoformat(),
        crew="Keiichi,Yasu",
        start_time="08:00",
        finish_time="12:30",
        duration_hours="2.5",
        callout_fee=0,
        status="Completed",
    )
    unset = _create_job(
        _unique("NoFinishYet"),
        (monday + timedelta(days=4)).isoformat(),
        crew="Yasu",
        start_time="13:00",
        finish_time="",
        duration_hours="5.75",
        callout_fee=0,
        status="Confirmed",
    )
    portal = build_staff_portal("Yasu", "week", monday)
    job = [item for item in portal["jobs"] if item["id"] == booking_id][0]
    unset_job = [item for item in portal["jobs"] if item["id"] == unset][0]
    assert job["scheduled_hours_display"] == "4.5hr"
    assert job["scheduled_range_display"] == "8:00 AM – 12:30 PM"
    assert job["actual_hours_display"] == "4.5hr"
    assert job["paid_hours_display"] == "4.5hr"
    assert unset_job["scheduled_hours_display"] == "5.75hr"
    assert unset_job["actual_hours_display"] == "Not completed"
    assert portal["weekly_worked"]["scheduled_display"] == "10.25hr"
    assert portal["weekly_worked"]["actual_display"] == "4.5hr"

    keiichi = build_staff_portal("Keiichi", "week", monday)
    assert keiichi["weekly_worked"]["scheduled_display"] == "4.5hr"
    assert booking_id in [job["id"] for job in keiichi["jobs"]]
    assert booking_id not in [job["id"] for job in build_staff_portal("Ken", "week", monday)["jobs"]]
    return True


def test_future_actual_is_not_completed():
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    wednesday = monday + timedelta(days=2)
    _create_job(
        _unique("FutureThu"),
        (monday + timedelta(days=3)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="16:00",
        duration_hours="8",
        callout_fee=0,
        status="Confirmed",
    )
    past = _create_job(
        _unique("PastMon"),
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="16:00",
        duration_hours="8",
        callout_fee=0,
        status="Completed",
    )
    db.save_booking_actual_times(past, "08:15", "15:15", 420)
    yasu = build_staff_portal("Yasu", "week", wednesday)
    future = [job for job in yasu["jobs"] if job["date_iso"] == (monday + timedelta(days=3)).isoformat()][0]
    done = [job for job in yasu["jobs"] if job["id"] == past][0]
    assert future["actual_hours_display"] == "Not completed"
    assert future["paid_hours_display"] == "—"
    assert done["actual_hours_display"] == "7hr"
    assert done["paid_hours_display"] == "7hr"
    assert yasu["weekly_worked"]["actual_display"] == "7hr"
    assert yasu["weekly_worked"]["scheduled_display"] == "16hr"
    return True


def test_history_groups_past_weeks_with_paid_hours():
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    today = monday + timedelta(days=14)
    older = monday - timedelta(days=7)
    first = _create_job(
        _unique("HistOld"),
        older.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="11:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Paid",
    )
    db.save_booking_actual_times(first, "08:00", "10:30", 150)
    second = _create_job(
        _unique("HistNew"),
        monday.isoformat(),
        crew="Yasu",
        start_time="09:00",
        finish_time="13:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Invoiced",
    )
    db.save_booking_actual_times(second, "09:00", "12:45", 225)
    ken_only = _create_job(
        _unique("HistKen"),
        monday.isoformat(),
        crew="Ken",
        start_time="08:00",
        finish_time="12:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Paid",
    )
    db.save_booking_actual_times(ken_only, "08:00", "12:00", 240)

    portal = build_staff_portal("Yasu", "history", today)
    assert len(portal["history_weeks"]) >= 2
    names = [
        job["customer_name"]
        for week in portal["history_weeks"]
        for job in week["jobs"]
    ]
    assert any(item.startswith("HistOld") for item in names)
    assert any(item.startswith("HistNew") for item in names)
    assert not any(item.startswith("HistKen") for item in names)
    newest = portal["history_weeks"][0]
    assert newest["paid_display"] == "4.25hr"
    recent = _create_job(
        _unique("HistHttp"),
        (perth_today() - timedelta(days=3)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="11:00",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(recent, "08:00", "10:30", 150)
    html = _staff_client("Yasu").get("/staff?range=history").get_data(as_text=True)
    assert "History" in html
    assert "Total Paid Hours" in html
    return True


def test_completed_jobs_use_saved_booking_times_when_actual_columns_empty():
    """Completed / Invoiced / Paid jobs show Actual from start/finish or duration."""
    import staff_job_times
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    completed = _create_job(
        _unique("DoneNoActual"),
        monday.isoformat(),
        crew="Yasu",
        start_time="10:00",
        finish_time="13:00",
        duration_hours="3",
        callout_fee=92.5,
        hourly_rate=185,
        status="Completed",
    )
    invoiced = _create_job(
        _unique("InvoicedNoActual"),
        (monday + timedelta(days=1)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="12:00",
        duration_hours="4",
        callout_fee=0,
        hourly_rate=185,
        status="Invoiced",
    )
    paid = _create_job(
        _unique("PaidNoActual"),
        (monday + timedelta(days=2)).isoformat(),
        crew="Yasu",
        start_time="09:00",
        finish_time="11:00",
        duration_hours="2",
        callout_fee=185,
        hourly_rate=185,
        status="Paid",
    )
    duration_only = _create_job(
        _unique("DurationOnly"),
        (monday + timedelta(days=3)).isoformat(),
        crew="Yasu",
        start_time="",
        finish_time="",
        duration_hours="2.5",
        callout_fee=0,
        hourly_rate=185,
        status="Completed",
    )
    quoted = _create_job(
        _unique("QuotedSchedule"),
        (monday + timedelta(days=4)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="11:00",
        duration_hours="3",
        callout_fee=92.5,
        hourly_rate=185,
        status="Confirmed",
    )
    dedicated = _create_job(
        _unique("DedicatedActual"),
        (monday + timedelta(days=5)).isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="16:00",
        duration_hours="8",
        callout_fee=0,
        hourly_rate=185,
        status="Completed",
    )
    db.save_booking_actual_times(dedicated, "08:15", "11:15", 180)

    by_id = {
        job["id"]: job
        for job in build_staff_portal("Yasu", "week", monday)["jobs"]
    }
    done = by_id[completed]
    assert done["actual_hours_display"] == "3hr"
    assert "+ 0.5hr" in done["callout_hours_label"]
    assert "30 min" in done["callout_hours_label"]
    assert done["paid_hours_display"] == "3.5hr"
    assert done["has_actual_hours"] is True
    assert by_id[invoiced]["actual_hours_display"] == "4hr"
    assert by_id[invoiced]["paid_hours_display"] == "4hr"
    assert by_id[paid]["actual_hours_display"] == "2hr"
    assert by_id[paid]["paid_hours_display"] == "3hr"
    assert by_id[duration_only]["actual_hours_display"] == "2.5hr"
    assert by_id[quoted]["actual_hours_display"] == "Not completed"
    assert by_id[quoted]["paid_hours_display"] == "—"
    assert by_id[dedicated]["actual_hours_display"] == "3hr"

    live_name = _unique("LiveCompletedActual")
    live_id = _create_job(
        live_name,
        perth_today().isoformat(),
        crew="Yasu",
        start_time="10:00",
        finish_time="13:00",
        duration_hours="3",
        callout_fee=0,
        hourly_rate=185,
        status="Completed",
    )
    live_job = [
        job
        for job in build_staff_portal("Yasu", "today", perth_today())["jobs"]
        if job["id"] == live_id
    ][0]
    assert live_job["actual_hours_display"] == "3hr"
    assert live_job["paid_hours_display"] == "3hr"
    html = _staff_client("Yasu").get("/staff").get_data(as_text=True)
    assert live_name in html
    assert "Actual 3hr" in html
    assert staff_job_times.actual_hours(dict(db.get_booking(completed))) == 3
    assert staff_job_times.paid_hours(dict(db.get_booking(completed))) == 3.5
    return True


def test_calendar_jobs_sorted_by_clock_not_display_string():
    """1:00 PM must not sort before 9:30 AM when using 12-hour display strings."""
    from booking_times import job_start_sort_key
    from staff_portal import CAL_VIEW_MONTH, CAL_VIEW_WEEK, build_staff_portal

    day_iso = _isolated_monday().isoformat()
    specs = [
        ("CalSortMidnight", "00:00", "03:00"),
        ("CalSortMorning", "09:30", "11:30"),
        ("CalSortNoon", "12:00", "14:00"),
        ("CalSortAfternoon", "13:00", "15:00"),
        ("CalSortLate", "15:00", "17:00"),
    ]
    expected_order = []
    for prefix, start, finish in specs:
        name = _unique(prefix)
        _create_job(name, day_iso, start_time=start, finish_time=finish)
        expected_order.append(name)

    shuffled = [
        {"id": 5, "start_time": "13:00", "has_start_time": True},
        {"id": 2, "start_time": "09:30", "has_start_time": True},
        {"id": 1, "start_time": "00:00", "has_start_time": True},
        {"id": 4, "start_time": "15:00", "has_start_time": True},
        {"id": 3, "start_time": "12:00", "has_start_time": True},
    ]
    assert [j["id"] for j in sorted(shuffled, key=job_start_sort_key)] == [
        1,
        2,
        3,
        5,
        4,
    ]

    move_day = datetime.strptime(day_iso, "%Y-%m-%d").date()
    for cal_view in (CAL_VIEW_MONTH, CAL_VIEW_WEEK):
        portal = build_staff_portal(
            view_staff_id="all",
            range_key="calendar",
            today=move_day,
            calendar_year=move_day.year,
            calendar_month=move_day.month,
            calendar_day=day_iso,
            cal_view=cal_view,
        )
        cal = portal["calendar"]
        if cal_view == CAL_VIEW_WEEK:
            day_jobs = next(
                d["jobs"] for d in cal["days"] if d["date_iso"] == day_iso
            )
        else:
            day_jobs = cal.get("selected_jobs") or []
            if not day_jobs:
                day_jobs = next(
                    (
                        d["jobs"]
                        for d in cal.get("days") or []
                        if d.get("date_iso") == day_iso
                    ),
                    [],
                )
        expected_set = set(expected_order)
        ours = [j for j in day_jobs if j["customer_name"] in expected_set]
        assert len(ours) == len(specs), (cal_view, [j["customer_name"] for j in ours])
        names = [j["customer_name"] for j in ours]
        assert names == expected_order, (cal_view, names)

    from daily_jobs_data import build_daily_jobs

    daily_names = [
        j["customer_name"]
        for j in build_daily_jobs(day_iso)["jobs"]
        if j["customer_name"] in expected_order
    ]
    assert daily_names == expected_order
    return True


def test_all_staff_weekly_sorts_same_day_jobs_by_start_time():
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    early = _unique("WeekSortEarly")
    late = _unique("WeekSortLate")
    _create_job(
        late,
        monday.isoformat(),
        crew="Yasu,Ken",
        start_time="13:00",
        finish_time="16:30",
    )
    _create_job(
        early,
        monday.isoformat(),
        crew="Yasu,Ken",
        start_time="08:00",
        finish_time="12:00",
    )
    portal = build_staff_portal(view_staff_id="all", range_key="week", today=monday)
    day = next(
        item
        for item in portal["owner_weekly"]["days"]
        if item["date_iso"] == monday.isoformat()
    )
    names = [job["customer_name"] for job in day["jobs"]]
    assert names.index(early) < names.index(late)
    assert "8:00 AM" in day["jobs"][0]["time_range"]
    assert "1:00 PM" in day["jobs"][1]["time_range"]
    return True


def test_all_staff_calendar_shows_unique_jobs_in_month_grid():
    from staff_portal import build_staff_portal

    customer = _unique("AllCalJob")
    move_day = "2026-09-10"
    _create_job(
        customer,
        move_day,
        crew="Yasu,Ken",
        start_time="08:00",
        finish_time="10:00",
        status="Confirmed",
    )
    portal = build_staff_portal(
        view_staff_id="all",
        range_key="calendar",
        calendar_year=2026,
        calendar_month=9,
    )
    cal = portal["calendar"]
    assert cal is not None
    day = next(
        cell
        for week in cal["month_grid"]
        for cell in week
        if cell["date_iso"] == move_day
    )
    matches = [job for job in day["jobs"] if job["customer_name"] == customer]
    assert len(matches) == 1
    assert matches[0]["crew_display"] == "Yasu / Ken"
    assert matches[0]["start_display"] == "8:00 AM"
    assert matches[0]["status_display"] == "CONFIRMED"
    return True


def test_staff_calendar_week_view_shows_monday_first_seven_days():
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    monday = _isolated_monday()
    portal = build_staff_portal(
        "Yasu",
        "calendar",
        monday + timedelta(days=2),
        week_offset=0,
        cal_view=CAL_VIEW_WEEK,
    )
    cal = portal["calendar"]
    assert cal is not None
    assert cal["view"] == "week"
    assert len(cal["days"]) == 7
    assert [day["weekday_label"] for day in cal["days"]] == [
        "MON",
        "TUE",
        "WED",
        "THU",
        "FRI",
        "SAT",
        "SUN",
    ]
    assert portal["start_date"] == monday.isoformat()
    assert portal["end_date"] == (monday + timedelta(days=6)).isoformat()
    return True


def test_staff_calendar_week_dom_has_seven_columns_and_no_jobs_placeholder():
    html = _staff_client("Yasu").get(
        "/staff?range=calendar&cal_view=week"
    ).get_data(as_text=True)
    import re

    labels = re.findall(
        r'class="staff-cal-week-col-label">([A-Z]+)</span>', html
    )
    assert labels == ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
    cols = re.findall(
        r'<div class="staff-cal-week-col[^"]*"[^>]*data-date="[^"]+"',
        html,
    )
    assert len(cols) == 7
    assert "NO JOBS" in html
    assert "staff-cal-week-board" in html
    assert "staff-cal-week-layout" in html
    assert "staff-portal-calendar-week" in html
    assert "staff-cal-week-job-summary" in html
    css = _staff_client("Yasu").get("/static/staff_portal.css").get_data(as_text=True)
    assert "grid-template-columns: repeat(7, minmax(0, 1fr))" in css
    mobile_block = css.split("@media (max-width: 767px)")[1]
    assert "grid-template-columns: repeat(7, minmax(var(--staff-cal-col-min), 1fr))" in mobile_block
    assert "width: max-content" in mobile_block
    assert "flex-direction: column" not in mobile_block.split(".staff-cal-week-board")[1].split(
        ".staff-cal-week-col-head"
    )[0]
    return True


def test_calendar_tab_shows_month_week_views_in_browser():
    client = app.test_client()
    html = client.get("/staff?range=calendar&staff_id=all&cal_view=month").get_data(
        as_text=True
    )
    assert "staff-cal-view-tabs" in html
    assert ">MONTH</a>" in html
    assert ">WEEK</a>" in html
    assert "calendar-weekdays" in html
    assert "staff-cal-month-grid" in html
    assert "calendar.css" in html
    week_html = client.get(
        "/staff?range=calendar&staff_id=all&cal_view=week"
    ).get_data(as_text=True)
    assert "staff-cal-week-board" in week_html
    assert "Previous Week" in week_html
    assert "staff-portal-calendar-week" in week_html
    tab_html = client.get("/staff?range=today&staff_id=all").get_data(as_text=True)
    assert 'range=calendar&amp;cal_view=month' in tab_html or "cal_view=month" in tab_html
    assert "calendar-weekdays" not in tab_html
    return True


def _portal_week_job_ids(portal):
    from staff_portal import _calendar_week_job_ids

    return set(_calendar_week_job_ids(portal.get("calendar") or {}))


def _portal_month_job_ids_in_week(portal, start_iso, end_iso):
    from staff_portal import _calendar_month_job_ids_in_range

    return set(
        _calendar_month_job_ids_in_range(
            portal.get("calendar") or {}, start_iso, end_iso
        )
    )


def test_week_calendar_ignores_stale_day_query_for_date_range():
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    monday = _isolated_monday()
    this_week_day = monday + timedelta(days=2)
    other_week_day = monday + timedelta(days=9)
    this_customer = _unique("WeekThis")
    other_customer = _unique("WeekOther")
    _create_job(this_customer, this_week_day.isoformat(), start_time="08:00")
    _create_job(other_customer, other_week_day.isoformat(), start_time="09:00")

    portal = build_staff_portal(
        view_staff_id="all",
        range_key="calendar",
        today=this_week_day,
        week_offset=0,
        cal_view=CAL_VIEW_WEEK,
        calendar_year=other_week_day.year,
        calendar_month=other_week_day.month,
        calendar_day=other_week_day.isoformat(),
    )
    assert portal["start_date"] == monday.isoformat()
    names = {
        card["customer_name"]
        for day in portal["calendar"]["days"]
        for card in day["jobs"]
    }
    assert this_customer in names
    assert other_customer not in names
    return True


def test_week_calendar_matches_month_for_same_week_all_staff():
    from staff_portal import CAL_VIEW_MONTH, CAL_VIEW_WEEK, build_staff_portal

    monday = _isolated_monday()
    sunday = monday + timedelta(days=6)
    anchor = monday + timedelta(days=3)
    customers = []
    for offset, start in enumerate(("07:00", "08:00", "08:00")):
        name = _unique("WeekParity{0}".format(offset))
        customers.append(name)
        day = monday + timedelta(days=offset)
        _create_job(
            name,
            day.isoformat(),
            start_time=start,
            status=["Confirmed", "Invoiced", "Completed"][offset],
        )
    _create_job(
        _unique("WeekSunday"),
        sunday.isoformat(),
        start_time="10:00",
        status="Confirmed",
    )

    week_portal = build_staff_portal(
        view_staff_id="all",
        range_key="calendar",
        today=anchor,
        week_offset=0,
        cal_view=CAL_VIEW_WEEK,
    )
    month_portal = build_staff_portal(
        view_staff_id="all",
        range_key="calendar",
        today=anchor,
        cal_view=CAL_VIEW_MONTH,
        calendar_year=anchor.year,
        calendar_month=anchor.month,
    )
    week_ids = _portal_week_job_ids(week_portal)
    month_ids = _portal_month_job_ids_in_week(
        month_portal, monday.isoformat(), sunday.isoformat()
    )
    assert week_ids == month_ids
    assert len(week_ids) >= len(customers) + 1
    return True


def test_week_calendar_same_time_different_booking_ids_both_show():
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    monday = _isolated_monday()
    a = _unique("WeekDupA")
    b = _unique("WeekDupB")
    _create_job(a, monday.isoformat(), start_time="08:00")
    _create_job(b, monday.isoformat(), start_time="08:00")
    portal = build_staff_portal(
        "Yasu",
        "calendar",
        monday,
        week_offset=0,
        cal_view=CAL_VIEW_WEEK,
    )
    monday_jobs = portal["calendar"]["days"][0]["jobs"]
    names = [job["customer_name"] for job in monday_jobs]
    assert a in names and b in names
    assert len([job for job in monday_jobs if job["customer_name"] in (a, b)]) == 2
    return True


def test_week_calendar_shows_job_without_start_time():
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    monday = _isolated_monday()
    customer = _unique("WeekNoStart")
    booking_id = _create_job(
        customer, monday.isoformat(), start_time="", finish_time=""
    )
    portal = build_staff_portal(
        view_staff_id="all",
        range_key="calendar",
        today=monday,
        cal_view=CAL_VIEW_WEEK,
    )
    cards = [
        card
        for day in portal["calendar"]["days"]
        for card in day["jobs"]
        if card["customer_name"] == customer
    ]
    assert len(cards) == 1
    assert cards[0]["id"] == booking_id
    assert "TIME TBC" in cards[0]["time_range"]
    return True


def test_week_calendar_individual_staff_legacy_slash_crew():
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    monday = _isolated_monday()
    customer = _unique("WeekSlashCrew")
    _create_job(
        customer,
        monday.isoformat(),
        crew="Yasu/Ken",
        start_time="08:00",
    )
    portal = build_staff_portal(
        "Yasu",
        "calendar",
        monday,
        cal_view=CAL_VIEW_WEEK,
    )
    names = {
        card["customer_name"]
        for day in portal["calendar"]["days"]
        for card in day["jobs"]
    }
    assert customer in names
    return True


def test_staff_calendar_week_month_boundary_seven_days():
    from datetime import date as date_cls
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    anchor = date_cls(2026, 1, 30)
    portal = build_staff_portal(
        view_staff_id="all",
        range_key="calendar",
        today=anchor,
        week_offset=0,
        cal_view=CAL_VIEW_WEEK,
        calendar_year=2026,
        calendar_month=1,
        calendar_day=anchor.isoformat(),
    )
    days = portal["calendar"]["days"]
    assert len(days) == 7
    assert days[0]["date_iso"] == "2026-01-26"
    assert days[6]["date_iso"] == "2026-02-01"
    assert days[4]["weekday_label"] == "FRI"
    assert days[5]["weekday_label"] == "SAT"
    assert days[6]["weekday_label"] == "SUN"
    return True


def test_staff_calendar_week_navigation_offsets():
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    monday = _isolated_monday()
    previous = build_staff_portal(
        "Yasu", "calendar", monday, week_offset=-1, cal_view=CAL_VIEW_WEEK
    )
    nxt = build_staff_portal(
        "Yasu", "calendar", monday, week_offset=1, cal_view=CAL_VIEW_WEEK
    )
    assert previous["start_date"] == (monday - timedelta(days=7)).isoformat()
    assert nxt["start_date"] == (monday + timedelta(days=7)).isoformat()
    html = _staff_client("Yasu").get(
        "/staff?range=calendar&cal_view=week"
    ).get_data(as_text=True)
    assert "Previous Week" in html
    assert "This Week" in html
    assert "Next Week" in html
    assert "staff-cal-week-board" in html
    assert "staff-cal-view-tab active" in html
    assert ">WEEK</a>" in html
    return True


def test_individual_staff_calendar_week_shows_only_assigned_jobs():
    from datetime import date as date_cls
    from staff_portal import CAL_VIEW_WEEK, build_staff_portal

    anchor = date_cls(2099, 7, 7)
    yasu_customer = _unique("CalWeekYasu")
    ken_customer = _unique("CalWeekKen")
    _create_job(yasu_customer, anchor.isoformat(), crew="Yasu", start_time="08:00")
    _create_job(
        ken_customer,
        (anchor + timedelta(days=1)).isoformat(),
        crew="Ken",
        start_time="09:00",
    )
    portal = build_staff_portal(
        "Yasu",
        "calendar",
        anchor,
        week_offset=0,
        cal_view=CAL_VIEW_WEEK,
    )
    names = [
        job["customer_name"]
        for day in portal["calendar"]["days"]
        for job in day["jobs"]
    ]
    assert yasu_customer in names
    assert ken_customer not in names
    return True


def test_staff_calendar_grid_starts_on_monday():
    from staff_portal import build_staff_portal

    portal = build_staff_portal(
        "Yasu", "calendar", calendar_year=2026, calendar_month=11
    )
    cal = portal["calendar"]
    assert cal is not None
    assert cal["weekday_labels"] == [
        "Mon",
        "Tue",
        "Wed",
        "Thu",
        "Fri",
        "Sat",
        "Sun",
    ]
    assert cal["cells"][0]["date_iso"] == "2026-10-26"
    assert cal["cells"][6]["date_iso"] == "2026-11-01"
    assert cal["cells"][-1]["date_iso"] == "2026-12-06"
    return True


def test_calendar_shows_only_staff_jobs_and_day_detail():
    from datetime import date as date_cls
    from staff_portal import build_staff_portal

    anchor = date_cls(2099, 6, 15)
    yasu_day = anchor
    ken_day = anchor + timedelta(days=3)
    yasu_customer = _unique("CalYasu")
    ken_customer = _unique("CalKen")
    _create_job(yasu_customer, yasu_day.isoformat(), crew="Yasu", start_time="08:00")
    _create_job(ken_customer, ken_day.isoformat(), crew="Ken", start_time="09:00")

    yasu_portal = build_staff_portal(
        "Yasu",
        "calendar",
        perth_today(),
        calendar_year=yasu_day.year,
        calendar_month=yasu_day.month,
        calendar_day=yasu_day.isoformat(),
    )
    assert yasu_portal["calendar"] is not None
    assert yasu_customer in [
        job["customer_name"] for job in yasu_portal["calendar"]["selected_jobs"]
    ]
    assert ken_customer not in [job["customer_name"] for job in yasu_portal["jobs"]]

    yasu_html = _staff_client("Yasu").get(
        "/staff?range=calendar&year={0}&month={1}&day={2}".format(
            yasu_day.year, yasu_day.month, yasu_day.isoformat()
        )
    ).get_data(as_text=True)
    assert ">Calendar</a>" in yasu_html
    assert "MONTH" in yasu_html
    assert "WEEK" in yasu_html
    assert "Previous" in yasu_html
    assert "Today" in yasu_html
    assert "calendar-month" in yasu_html
    assert yasu_customer in yasu_html
    assert ken_customer not in yasu_html
    return True


def test_week_navigation_changes_week():
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    this_week = monday + timedelta(days=2)
    previous = build_staff_portal("Yasu", "week", this_week, week_offset=-1)
    current = build_staff_portal("Yasu", "week", this_week, week_offset=0)
    nxt = build_staff_portal("Yasu", "week", this_week, week_offset=1)
    assert previous["start_date"] == (monday - timedelta(days=7)).isoformat()
    assert current["start_date"] == monday.isoformat()
    assert nxt["start_date"] == (monday + timedelta(days=7)).isoformat()
    html = _staff_client("Yasu").get("/staff?range=week&week=-1").get_data(as_text=True)
    assert "Previous Week" in html
    return True


def test_three_crew_scheduled_times_isolated_yasu_will_katsu():
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    customer = _unique("TriCrewTime")
    booking_id = _create_job(
        customer,
        monday.isoformat(),
        crew="Yasu,Ken,Tom",
        start_time="08:00",
        finish_time="15:00",
        duration_hours="7",
        status="Confirmed",
    )
    yasu_id = _crew_id("Yasu")
    will_id = _crew_id("Tom")
    katsu_id = _crew_id("Ken")
    owner = _admin_staff_client("Ken")

    def _portal(staff_name):
        return build_staff_portal(staff_name, "week", monday)

    def _job_for(staff_name):
        portal = _portal(staff_name)
        matches = [j for j in portal["jobs"] if j["id"] == booking_id]
        assert len(matches) == 1, (staff_name, [j["id"] for j in portal["jobs"]])
        return matches[0]

    saved = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": will_id,
            "start_time": "08:00",
            "finish_time": "13:00",
            "actual_start_time": "",
            "actual_finish_time": "",
        },
        follow_redirects=False,
    )
    assert saved.status_code in (302, 303)
    row = dict(db.get_booking(booking_id))
    assert row["start_time"] in ("08:00", "8:00")
    assert row["finish_time"] in ("15:00",)

    def _range(job):
        return job["scheduled_range_display"]

    all_portal = build_staff_portal(view_staff_id="all", range_key="week", today=monday)
    all_job = [j for j in all_portal["jobs"] if j["id"] == booking_id][0]
    assert _range(all_job) == "8:00 AM – 3:00 PM"

    yasu_job = _job_for("Yasu")
    will_job = _job_for("Tom")
    katsu_job = _job_for("Ken")
    assert _range(yasu_job) == "8:00 AM – 3:00 PM"
    assert _range(will_job) == "8:00 AM – 1:00 PM"
    assert _range(katsu_job) == "8:00 AM – 3:00 PM"

    owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": will_id,
            "start_time": "09:00",
            "finish_time": "12:00",
        },
        follow_redirects=False,
    )
    yasu_job = _job_for("Yasu")
    will_job = _job_for("Tom")
    assert _range(yasu_job) == "8:00 AM – 3:00 PM"
    assert _range(will_job) == "9:00 AM – 12:00 PM"

    owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": yasu_id,
            "start_time": "07:30",
            "finish_time": "15:00",
        },
        follow_redirects=False,
    )
    yasu_job = _job_for("Yasu")
    will_job = _job_for("Tom")
    katsu_job = _job_for("Ken")
    assert _range(yasu_job) == "7:30 AM – 3:00 PM"
    assert _range(will_job) == "9:00 AM – 12:00 PM"
    assert _range(katsu_job) == "8:00 AM – 3:00 PM"
    assert dict(db.get_booking(booking_id))["finish_time"] in ("15:00",)
    return True


def test_individual_staff_edit_does_not_change_booking_or_other_crew_times():
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    customer = _unique("CrewSplit")
    booking_id = _create_job(
        customer,
        monday.isoformat(),
        crew="Yasu,Ken",
        start_time="08:00",
        finish_time="15:00",
        duration_hours="7",
        status="Completed",
    )
    ken_id = _crew_id("Ken")
    yasu_id = _crew_id("Yasu")
    owner = _admin_staff_client("Ken")
    saved = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": ken_id,
            "start_time": "08:00",
            "finish_time": "13:00",
            "actual_start_time": "",
            "actual_finish_time": "",
        },
        follow_redirects=False,
    )
    assert saved.status_code in (302, 303)
    row = dict(db.get_booking(booking_id))
    assert row["start_time"] == "08:00"
    assert row["finish_time"] == "15:00"

    yasu_portal = build_staff_portal("Yasu", "week", monday)
    ken_portal = build_staff_portal("Ken", "week", monday)
    yasu_job = [j for j in yasu_portal["jobs"] if j["id"] == booking_id][0]
    ken_job = [j for j in ken_portal["jobs"] if j["id"] == booking_id][0]
    assert yasu_job["scheduled_hours_display"] == "7hr"
    assert ken_job["scheduled_hours_display"] == "5hr"
    assert yasu_job["booking_scheduled_range_display"] == "8:00 AM – 3:00 PM"
    assert "1:00 PM" in ken_job["scheduled_range_display"]

    reset = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={"range": "week", "staff_id": ken_id, "action": "reset_staff_times"},
        follow_redirects=False,
    )
    assert reset.status_code in (302, 303)
    ken_portal_after = build_staff_portal("Ken", "week", monday)
    ken_after = [j for j in ken_portal_after["jobs"] if j["id"] == booking_id][0]
    assert ken_after["scheduled_hours_display"] == "7hr"
    assert db.get_booking_crew_hours(booking_id, ken_id) is None
    return True


def test_owner_can_edit_and_clear_actual_times_from_staff_portal():
    import staff_job_times
    from staff_portal import build_staff_portal

    monday = _isolated_monday()
    customer = _unique("WrongActual")
    booking_id = _create_job(
        customer,
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="16:00",
        duration_hours="8",
        callout_fee=0,
        status="Completed",
    )
    db.save_booking_actual_times(booking_id, "21:18", "21:18", 0)
    row = dict(db.get_booking(booking_id))
    assert staff_job_times.parse_actual_clock(row["actual_start_time"]) == "21:18"
    assert staff_job_times.recorded_actual_minutes(row) == 0

    portal = build_staff_portal("Yasu", "week", monday)
    job = [item for item in portal["jobs"] if item["id"] == booking_id][0]
    assert job["actual_range_display"] == "9:18 PM – 9:18 PM"
    assert job["worked_display"] == "0min"
    assert job["actual_hours_display"] == "0hr"
    assert job["scheduled_hours_display"] == "8hr"
    assert portal["weekly_worked"]["actual_display"] == "0hr"
    assert portal["weekly_worked"]["scheduled_display"] == "8hr"

    staff = _staff_client()
    live_today = _unique("OwnerEditToday")
    live_id = _create_job(live_today, perth_today().isoformat(), crew="Yasu")
    staff_html = staff.get("/staff").get_data(as_text=True)
    assert "staff-job-edit-btn" not in staff_html
    assert "Edit</summary>" not in staff_html
    assert "/staff/bookings/{0}/edit".format(booking_id) not in staff_html
    assert "/staff/bookings/{0}/edit".format(live_id) not in staff_html
    blocked = staff.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": _crew_id("Yasu"),
            "start_time": "08:00",
            "finish_time": "16:00",
            "actual_start_time": "07:00",
            "actual_finish_time": "15:30",
            "status": "Completed",
            "crew": "Yasu",
        },
        follow_redirects=False,
    )
    assert blocked.status_code == 302
    assert "/login" in (blocked.headers.get("Location") or "")
    blocked_legacy = staff.post(
        "/bookings/{0}/actual-times".format(booking_id),
        data={
            "range": "week",
            "action": "save",
            "actual_start_time": "07:00",
            "actual_finish_time": "15:30",
        },
        follow_redirects=False,
    )
    assert blocked_legacy.status_code == 302
    assert "/login" in (blocked_legacy.headers.get("Location") or "")
    row = dict(db.get_booking(booking_id))
    assert staff_job_times.parse_actual_clock(row["actual_start_time"]) == "21:18"

    owner = _admin_staff_client()
    owner_html = owner.get("/staff").get_data(as_text=True)
    assert "staff-job-edit-btn" in owner_html
    assert "> Edit</summary>" in owner_html or "Edit</summary>" in owner_html
    assert 'name="actual_start_time"' in owner_html
    assert "/staff/bookings/{0}/edit".format(live_id) in owner_html
    saved = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": _crew_id("Yasu"),
            "start_time": "08:00",
            "finish_time": "16:00",
            "actual_start_time": "07:00",
            "actual_finish_time": "15:30",
            "status": "Completed",
            "crew": ["Yasu"],
            "notes": "Owner portal edit",
        },
        follow_redirects=False,
    )
    assert saved.status_code in (302, 303)
    row = dict(db.get_booking(booking_id))
    assert staff_job_times.parse_actual_clock(row["actual_start_time"]) == "21:18"
    assert row["start_time"] in ("08:00", "8:00")
    assert row["finish_time"] in ("16:00",)
    yasu_hours = db.get_booking_crew_hours(booking_id, _crew_id("Yasu"))
    assert staff_job_times.parse_actual_clock(yasu_hours["actual_start_time"]) == "07:00"
    assert staff_job_times.parse_actual_clock(yasu_hours["actual_finish_time"]) == "15:30"

    portal = build_staff_portal("Yasu", "week", monday)
    job = [item for item in portal["jobs"] if item["id"] == booking_id][0]
    assert job["actual_hours_display"] == "8.5hr"
    assert job["worked_display"] == "8hr 30min"
    assert portal["weekly_worked"]["actual_display"] == "8.5hr"
    assert portal["weekly_worked"]["paid_display"] in ("8.5hr", "8hr 30min")

    cleared = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": _crew_id("Yasu"),
            "action": "clear_actual",
        },
        follow_redirects=False,
    )
    assert cleared.status_code in (302, 303)
    row = dict(db.get_booking(booking_id))
    assert staff_job_times.parse_actual_clock(row["actual_start_time"]) == "21:18"
    portal = build_staff_portal("Yasu", "week", monday)
    job = [item for item in portal["jobs"] if item["id"] == booking_id][0]
    assert job["actual_hours_display"] == "8hr"
    assert job["paid_hours_display"] == "8hr"
    assert portal["weekly_worked"]["actual_display"] == "8hr"
    assert portal["weekly_worked"]["scheduled_display"] == "8hr"
    return True


def test_staff_weekly_pdf_button_on_week_tab():
    client = app.test_client()
    html = client.get("/staff?range=week").get_data(as_text=True)
    assert "Download Weekly PDF" in html
    assert "/staff/weekly/schedule.pdf" in html
    assert "week=" in html
    return True


def test_staff_weekly_pdf_individual_one_page():
    monday = _isolated_monday()
    wednesday = monday + timedelta(days=2)
    customer = _unique("PdfYasuJob")
    _create_job(
        customer,
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="12:00",
        status="Completed",
    )
    yasu_id = _crew_id("Yasu")
    assert yasu_id is not None
    schedule = build_staff_weekly_pdf_schedule(yasu_id, 0, wednesday)
    pdf_bytes = weekly_schedule_pdf.render_staff_weekly_schedule_pdf(schedule)
    assert _pdf_page_count(pdf_bytes) == 1
    width, height = _pdf_mediabox(pdf_bytes)[2], _pdf_mediabox(pdf_bytes)[3]
    assert width > height
    text = _pdf_plain_text(pdf_bytes)
    assert "WEEKLY STAFF SCHEDULE" in text
    assert "Staff: Yasu" in text
    assert customer in text
    assert "Daily Paid:" in text
    assert "Weekly Paid Hours:" in text
    assert "NO JOBS" in text
    assert "Ph:" in text  # individual PDF now lists the phone like the screen
    assert "Movers:" not in text

    client = app.test_client()
    response = client.get(
        "/staff/weekly/schedule.pdf?staff_id={0}&week=0".format(yasu_id)
    )
    assert response.status_code == 200
    assert response.mimetype == "application/pdf"
    # Real current week: page count depends on local leftover bookings.
    assert _pdf_page_count(response.data) >= 1
    return True


def test_staff_weekly_pdf_all_staff_one_page():
    monday = _isolated_monday()
    wednesday = monday + timedelta(days=2)
    shared = _unique("PdfAllShared")
    _create_job(
        shared,
        monday.isoformat(),
        crew="Yasu,Ken",
        start_time="08:00",
        finish_time="11:00",
        status="Completed",
    )
    schedule = build_staff_weekly_pdf_schedule("all", 0, wednesday)
    assert schedule.get("mode") == "all"
    pdf_bytes = weekly_schedule_pdf.render_staff_weekly_schedule_pdf(schedule)
    assert _pdf_page_count(pdf_bytes) == 1
    text = _pdf_plain_text(pdf_bytes)
    assert "WEEKLY SCHEDULE" in text
    assert "WEEKLY STAFF SCHEDULE" not in text
    assert shared in text
    assert text.count(shared) == 1
    assert "Movers:" in text
    assert "Ph:" in text
    assert "Weekly Paid Hours:" not in text
    assert "Yasu:" not in text
    assert "Ken:" not in text

    response = app.test_client().get(
        "/staff/weekly/schedule.pdf?staff_id=all&week=0"
    )
    assert response.status_code == 200
    # Real current week: page count depends on local leftover bookings.
    assert _pdf_page_count(response.data) >= 1
    return True


def test_staff_weekly_pdf_week_offset():
    monday = _isolated_monday()
    next_monday = monday + timedelta(days=7)
    customer = _unique("PdfNextWeek")
    _create_job(
        customer,
        next_monday.isoformat(),
        crew="Yasu",
        start_time="09:00",
        finish_time="13:00",
    )
    yasu_id = _crew_id("Yasu")
    this_week = build_staff_weekly_pdf_schedule(yasu_id, 0, monday + timedelta(days=1))
    next_week = build_staff_weekly_pdf_schedule(yasu_id, 1, monday + timedelta(days=1))
    assert this_week["week_start"] != next_week["week_start"]
    assert next_week["week_start"] == next_monday.isoformat()
    pdf_bytes = weekly_schedule_pdf.render_staff_weekly_schedule_pdf(next_week)
    assert customer in _pdf_plain_text(pdf_bytes)
    assert customer not in _pdf_plain_text(
        weekly_schedule_pdf.render_staff_weekly_schedule_pdf(this_week)
    )
    return True


def _star_nav(crew_id, week=0):
    return {
        "staff_id": crew_id,
        "range": "week",
        "week": week,
    }


def _post_star_adjust(client, crew_id, action, **extra):
    data = dict(_star_nav(crew_id))
    data["action"] = action
    data.update(extra)
    return client.post(
        "/staff/crew/{0}/star-points/adjust".format(crew_id),
        data=data,
        follow_redirects=True,
    )


def _post_star_reset(client, crew_id, confirm=True, **extra):
    data = dict(_star_nav(crew_id))
    data["confirm"] = "1" if confirm else "0"
    data.update(extra)
    return client.post(
        "/staff/crew/{0}/star-points/reset".format(crew_id),
        data=data,
        follow_redirects=True,
    )


def test_star_points_adjust_bounds_and_isolation():
    import star_points
    from staff_portal import build_staff_portal

    _ensure_default_crew()
    yasu_id = _crew_id("Yasu")
    ken_id = _crew_id("Ken")
    assert yasu_id and ken_id

    db.reset_crew_star_points(yasu_id)
    db.reset_crew_star_points(ken_id)
    owner = _admin_client()

    assert db.get_crew_star_points(yasu_id) == 0
    _post_star_adjust(owner, yasu_id, "increment")
    assert db.get_crew_star_points(yasu_id) == 1
    _post_star_adjust(owner, yasu_id, "increment")
    assert db.get_crew_star_points(yasu_id) == 2
    assert db.get_crew_star_points(ken_id) == 0

    for _ in range(7):
        _post_star_adjust(owner, yasu_id, "increment")
    assert db.get_crew_star_points(yasu_id) == 9
    # 10th Small Star → 1 Big Star, Small Stars back to 0 (Star Rewards, 2026-10-30)
    _post_star_adjust(owner, yasu_id, "increment")
    assert db.get_crew_star_points(yasu_id) == 0
    assert db.get_crew_big_stars(yasu_id) == 1

    _post_star_adjust(owner, yasu_id, "decrement")
    assert db.get_crew_star_points(yasu_id) == 0
    assert db.get_crew_big_stars(yasu_id) == 1

    _post_star_adjust(owner, ken_id, "increment")
    assert db.get_crew_star_points(ken_id) == 1
    assert db.get_crew_star_points(yasu_id) == 0

    view = star_points.build_star_points_view(5)
    assert view["stars_display"] == "★★★★★☆☆☆☆☆"
    assert view["count_display"] == "5 / 10"

    wednesday = perth_today()
    db.reset_crew_star_points(yasu_id)
    for _ in range(3):
        db.adjust_crew_star_points(yasu_id, 1)
    week0 = build_staff_portal("Yasu", "week", wednesday, week_offset=0)
    week1 = build_staff_portal("Yasu", "week", wednesday, week_offset=1)
    assert week0["star_points"]["points"] == 3
    assert week1["star_points"]["points"] == 3
    return True


def test_star_points_persist_after_reload_and_rename():
    from staff_portal import build_staff_portal

    _ensure_default_crew()
    unique = _unique("StarCrew")
    crew_id = db.create_crew_member(unique, role="Driver", active=1)
    db.reset_crew_star_points(crew_id)
    owner = _admin_client()

    for _ in range(4):
        _post_star_adjust(owner, crew_id, "increment")
    assert db.get_crew_star_points(crew_id) == 4

    db.init_db()
    assert db.get_crew_star_points(crew_id) == 4

    html = owner.get(
        "/staff?staff_id={0}&range=week".format(crew_id)
    ).get_data(as_text=True)
    assert "STAR REWARDS" in html
    assert "4 / 10" in html
    assert "★★★★☆" in html

    renamed = _unique("StarRenamed")
    assert db.rename_crew_member(crew_id, renamed) is True
    assert db.get_crew_star_points(crew_id) == 4
    portal = build_staff_portal(renamed, "week", perth_today())
    assert portal["star_points"]["points"] == 4

    owner.get("/staff?staff_id={0}&range=week".format(crew_id))
    _post_star_adjust(owner, crew_id, "increment")
    for _ in range(5):
        _post_star_adjust(owner, crew_id, "increment")
    assert db.get_crew_star_points(crew_id) == 0
    assert db.get_crew_big_stars(crew_id) == 1
    big_html = owner.get(
        "/staff?staff_id={0}&range=week".format(crew_id)
    ).get_data(as_text=True)
    assert "BIG STARS" in big_html and "staff-star-big-icons" in big_html
    assert "0 / 10" in big_html
    assert "data-reset-message" in big_html

    _post_star_adjust(owner, crew_id, "increment")
    _post_star_adjust(owner, crew_id, "increment")
    cancelled = _post_star_reset(owner, crew_id, confirm=False)
    assert cancelled.status_code == 200
    assert db.get_crew_star_points(crew_id) == 2

    _post_star_reset(owner, crew_id, confirm=True)  # Reset Small Stars
    assert db.get_crew_star_points(crew_id) == 0
    assert db.get_crew_big_stars(crew_id) == 1
    reset_html = owner.get(
        "/staff?staff_id={0}&range=week".format(crew_id)
    ).get_data(as_text=True)
    assert "0 / 10" in reset_html
    assert "Reset Small Stars" in reset_html and "Reset All Star Rewards" in reset_html
    assert "disabled" in reset_html
    return True


def test_star_points_admin_only_and_viewer_sees_display():
    _ensure_default_crew()
    yasu_id = _crew_id("Yasu")
    db.reset_crew_star_points(yasu_id)
    db.adjust_crew_star_points(yasu_id, 1)
    db.adjust_crew_star_points(yasu_id, 1)
    db.adjust_crew_star_points(yasu_id, 1)

    viewer = app.test_client()
    viewer_html = viewer.get(
        "/staff?staff_id={0}&range=week".format(yasu_id)
    ).get_data(as_text=True)
    assert "STAR REWARDS" in viewer_html
    assert "3 / 10" in viewer_html
    assert "Edit name for" not in viewer_html
    assert "staff-star-admin-btn" not in viewer_html
    assert "Reset Small Stars" not in viewer_html and "Remove 1 Big Star" not in viewer_html

    blocked = viewer.post(
        "/staff/crew/{0}/star-points/adjust".format(yasu_id),
        data={"action": "increment", **_star_nav(yasu_id)},
        follow_redirects=False,
    )
    assert blocked.status_code == 302
    assert "/login" in (blocked.headers.get("Location") or "")
    assert db.get_crew_star_points(yasu_id) == 3

    office_user = _office_non_admin_client()
    blocked_office = office_user.post(
        "/staff/crew/{0}/star-points/adjust".format(yasu_id),
        data={"action": "increment", **_star_nav(yasu_id)},
        follow_redirects=False,
    )
    assert blocked_office.status_code == 403
    assert db.get_crew_star_points(yasu_id) == 3

    owner = _admin_client()
    admin_html = owner.get(
        "/staff?staff_id={0}&range=week".format(yasu_id)
    ).get_data(as_text=True)
    assert "Edit name for" in admin_html
    assert "staff-star-admin-btn" in admin_html
    assert "Reset Small Stars" in admin_html and "Reset All Star Rewards" in admin_html
    assert admin_html.index("staff-star-admin") < admin_html.index("staff-portal-tabs")
    return True


def test_star_points_history_logs_reason_and_survives_reset():
    from staff_portal import build_staff_portal

    _ensure_default_crew()
    yasu_id = _crew_id("Yasu")
    db.reset_crew_star_points(yasu_id)
    owner = _admin_client()
    reason = "Great customer feedback"
    _post_star_adjust(owner, yasu_id, "increment", reason=reason)
    events = db.list_crew_star_point_events(yasu_id)
    assert events
    assert events[0]["points_delta"] == 1
    assert events[0]["reason"] == reason

    portal = build_staff_portal("Yasu", "week", perth_today())
    history = portal.get("star_points_history") or []
    assert history
    assert history[0]["delta_label"] == "+1"
    assert reason in history[0]["reason"]

    viewer_html = app.test_client().get(
        "/staff?staff_id={0}&range=week".format(yasu_id)
    ).get_data(as_text=True)
    assert "STAR POINTS HISTORY" in viewer_html
    assert reason in viewer_html

    _post_star_reset(owner, yasu_id, confirm=True, reason="Quarter reset")
    assert db.get_crew_star_points(yasu_id) == 0
    after_reset = db.list_crew_star_point_events(yasu_id)
    assert len(after_reset) >= 2
    assert any(event["change_type"] == "reset_small" for event in after_reset)
    return True


def _office_non_admin_client():
    global _user_n
    _user_n += 1
    db.init_db()
    uid = db.create_staff_user(
        "staff-portal-user-{0}-{1}".format(os.getpid(), _user_n),
        auth.hash_password("office-user-test-password"),
        "Office User Test",
        is_admin=0,
    )
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return client


def test_staff_portal_owner_edit_job_fields():
    import staff_job_times

    monday = _isolated_monday()
    customer = _unique("OwnerEditFields")
    booking_id = _create_job(
        customer,
        monday.isoformat(),
        crew="Yasu",
        start_time="08:00",
        finish_time="12:00",
        callout_fee=92.5,
        hourly_rate=185.0,
        status="Confirmed",
        notes="Before edit",
    )
    owner = _admin_staff_client()
    yasu_id = _crew_id("Yasu")
    ken_id = _crew_id("Ken")
    response = owner.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "week",
            "staff_id": "all",
            "start_time": "09:00",
            "finish_time": "13:00",
            "actual_start_time": "09:15",
            "actual_finish_time": "12:45",
            "callout_minutes": "30",
            "status": "Completed",
            "crew": ["Yasu", "Ken"],
            "notes": "After owner edit",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    row = dict(db.get_booking(booking_id))
    assert row["start_time"] in ("09:00", "9:00")
    assert row["finish_time"] in ("13:00",)
    assert row["status"] == "Completed"
    assert "Ken" in row["crew"]
    assert row["notes"] == "After owner edit"
    assert float(row["callout_fee"]) == 92.5
    assert staff_job_times.parse_actual_clock(row["actual_start_time"]) == "09:15"

    html = owner.get("/staff?staff_id={0}&range=week".format(yasu_id)).get_data(as_text=True)
    assert "staff-job-edit-btn" in html
    assert "staff-star-admin-btn" in html
    assert ken_id != yasu_id
    return True


def test_staff_portal_owner_edit_forbidden_for_non_admin():
    booking_id = _create_job(
        _unique("ForbiddenEdit"),
        perth_today().isoformat(),
        crew="Yasu",
    )
    viewer = app.test_client()
    viewer_html = viewer.get("/staff").get_data(as_text=True)
    assert "staff-job-edit-btn" not in viewer_html

    blocked_viewer = viewer.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "today",
            "staff_id": _crew_id("Yasu"),
            "start_time": "08:00",
            "finish_time": "12:00",
            "status": "Confirmed",
            "crew": "Yasu",
        },
        follow_redirects=False,
    )
    assert blocked_viewer.status_code == 302
    assert "/login" in (blocked_viewer.headers.get("Location") or "")

    office_user = _office_non_admin_client()
    office_html = office_user.get("/staff").get_data(as_text=True)
    assert "staff-job-edit-btn" not in office_html
    blocked_office = office_user.post(
        "/staff/bookings/{0}/edit".format(booking_id),
        data={
            "range": "today",
            "staff_id": _crew_id("Yasu"),
            "start_time": "10:00",
            "finish_time": "14:00",
            "status": "Confirmed",
            "crew": "Yasu",
        },
        follow_redirects=False,
    )
    assert blocked_office.status_code == 403
    row = dict(db.get_booking(booking_id))
    assert row["start_time"] not in ("10:00",)
    return True


def main():
    tests = [
        test_staff_open_access_without_login,
        test_staff_page_defaults_to_today_and_shows_assigned_jobs,
        test_staff_filter_shows_only_selected_crew_jobs,
        test_staff_id_param_switches_portal_view,
        test_today_shows_all_assigned_jobs_including_completed,
        test_today_tab_shows_only_today_jobs,
        test_today_total_paid_hours_sums_recorded_jobs_only,
        test_this_week_tab_includes_later_week_jobs,
        test_all_staff_week_view_matches_owner_schedule,
        test_calendar_jobs_sorted_by_clock_not_display_string,
        test_all_staff_weekly_sorts_same_day_jobs_by_start_time,
        test_all_staff_calendar_shows_unique_jobs_in_month_grid,
        test_staff_calendar_week_view_shows_monday_first_seven_days,
        test_week_calendar_ignores_stale_day_query_for_date_range,
        test_week_calendar_matches_month_for_same_week_all_staff,
        test_week_calendar_same_time_different_booking_ids_both_show,
        test_week_calendar_shows_job_without_start_time,
        test_week_calendar_individual_staff_legacy_slash_crew,
        test_staff_calendar_week_dom_has_seven_columns_and_no_jobs_placeholder,
        test_calendar_tab_shows_month_week_views_in_browser,
        test_staff_calendar_week_month_boundary_seven_days,
        test_staff_calendar_week_navigation_offsets,
        test_individual_staff_calendar_week_shows_only_assigned_jobs,
        test_staff_rename_keeps_booking_links,
        test_staff_portal_hides_financial_data_and_booking_admin_links,
        test_staff_portal_reflects_booking_updates,
        test_admin_desktop_nav_unchanged,
        test_staff_login_uses_portal_password_not_admin_session,
        test_admin_session_can_open_staff_portal_when_open,
        test_staff_session_cannot_open_admin_pages,
        test_staff_logout_is_separate_from_admin_logout,
        test_wrong_password_and_admin_password_rejected,
        test_login_requires_staff_name,
        test_office_login_still_works_and_staff_portal_is_open,
        test_admin_saves_actual_times_without_changing_scheduled_times,
        test_staff_portal_shows_actual_times_read_only,
        test_staff_hides_actual_when_not_set,
        test_weekly_schedule_shows_completed_not_cancelled,
        test_weekly_schedule_shows_crew_on_job_cards,
        test_weekly_schedule_shows_pickup_delivery_on_job_cards,
        test_weekly_hours_use_scheduled_actual_callout_paid,
        test_weekly_worked_format_examples,
        test_scheduled_hours_from_start_finish_not_duration_hours,
        test_future_actual_is_not_completed,
        test_history_groups_past_weeks_with_paid_hours,
        test_completed_jobs_use_saved_booking_times_when_actual_columns_empty,
        test_staff_calendar_grid_starts_on_monday,
        test_calendar_shows_only_staff_jobs_and_day_detail,
        test_week_navigation_changes_week,
        test_three_crew_scheduled_times_isolated_yasu_will_katsu,
        test_individual_staff_edit_does_not_change_booking_or_other_crew_times,
        test_owner_can_edit_and_clear_actual_times_from_staff_portal,
        test_staff_weekly_pdf_button_on_week_tab,
        test_staff_weekly_pdf_individual_one_page,
        test_staff_weekly_pdf_all_staff_one_page,
        test_staff_weekly_pdf_week_offset,
        test_paid_hours_invoice_confirmed_when_status_still_confirmed,
        test_paid_hours_break_deduction_cases,
        test_paid_hours_regression_cases,
        test_extra_pay_is_staff_only_and_adds_to_paid_hours,
        test_star_points_adjust_bounds_and_isolation,
        test_star_points_persist_after_reload_and_rename,
        test_star_points_admin_only_and_viewer_sees_display,
        test_star_points_history_logs_reason_and_survives_reset,
        test_staff_portal_owner_edit_job_fields,
        test_staff_portal_owner_edit_forbidden_for_non_admin,
    ]
    passed = 0
    for test in tests:
        try:
            if test():
                print("PASS:", test.__name__)
                passed += 1
            else:
                print("FAIL:", test.__name__)
        except Exception as exc:
            print("FAIL:", test.__name__, "—", exc)
    print("\n{0}/{1} passed".format(passed, len(tests)))
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
