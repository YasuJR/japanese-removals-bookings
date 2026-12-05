#!/usr/bin/env python3
"""E2E tests — Dashboard PAID section: newest job first (2026-11-30).

PAID = move date descending, then start time descending (no start time last in its day). Every
other section keeps its order. Checks the relative order of this test's own bookings, so it works
on the cluttered local bookings.db as well as a fresh one.
"""

import os
import re
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED", "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ.setdefault(_flag, "false")

import auth
import booking_times
import database as db
import job_status
from app import app
from dashboard_data import perth_today

_counter = 0


def _tag():
    global _counter
    _counter += 1
    return "{0}-{1}".format(os.getpid(), _counter)


def _client():
    db.init_db()
    label = "dash-paid-{0}".format(_tag())
    uid = db.create_staff_user(label, auth.hash_password("test"), "Paid Order Test")
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _job(name, days, start="", status="Completed", payment="Paid"):
    db.init_db()
    return db.create_booking(
        name, "0412555777", "paid-order@example.com", "1 Paid St, Perth WA", "2 Paid Ave, Fremantle WA",
        (perth_today() + timedelta(days=days)).isoformat(), 2, "paid order test",
        status=status, payment_status=payment, start_time=start,
    )


def _order(ids):
    wanted = set(ids)
    return [int(r["id"]) for r in db.list_for_dashboard("all", perth_today().isoformat()) if int(r["id"]) in wanted]


def _old_key(row, today_iso):
    """The order of the sections other than PAID: unpaid oldest first; TODAY & UPCOMING (and
    CHECK TO CONFIRM) by date then true start time since 2026-12-05 (was status priority first)."""
    group = db._dashboard_section_group(row, today_iso)
    move_date = db._dashboard_move_date_iso(row)
    if group in (1, 2):
        return (group, 0, move_date, booking_times.job_start_minutes(dict(row)), int(row["id"]))
    return (group, 0 if move_date else 1, move_date, booking_times.job_start_minutes(dict(row)), int(row["id"]))


def test_paid_newest_date_first_then_latest_start():
    t = _tag()
    old = _job("Paid Old " + t, -40, "09:00")
    morning = _job("Paid Morning " + t, -3, "08:00")
    afternoon = _job("Paid Afternoon " + t, -3, "13:30", status="Paid")  # job status must not matter
    no_start = _job("Paid No Start " + t, -3, "")
    future = _job("Paid Future " + t, 6, "10:00", status="Confirmed")
    order = _order([old, morning, afternoon, no_start, future])
    assert order == [future, afternoon, morning, no_start, old], order
    return True


def test_other_sections_keep_their_order():
    t = _tag()
    ids = [
        _job("Up Confirmed " + t, 2, "09:00", status="Confirmed", payment="Unpaid"),
        _job("Up Pending " + t, 1, "07:00", status="Pending", payment="Unpaid"),
        _job("Up Today " + t, 0, "15:00", status="Confirmed", payment="Unpaid"),
        _job("Unpaid Old " + t, -20, "09:00", payment="Unpaid"),
        _job("Unpaid Recent " + t, -2, "09:00", payment="Unpaid"),
        _job("Unpaid Overdue " + t, -9, "", payment="Overdue"),
        _job("WG Outdoor Life " + t, -15, "08:00", payment="Unpaid"),
        _job("WG Outdoor Life " + t + " b", -4, "08:00", payment="Part Paid"),
    ]
    today_iso = perth_today().isoformat()
    rows = [db.get_booking(i) for i in ids]
    expected = [int(r["id"]) for r in sorted(rows, key=lambda r: _old_key(r, today_iso))]
    assert _order(ids) == expected, (_order(ids), expected)
    # And the sections themselves still come in the same order, PAID last.
    paid = _job("Paid Mixed " + t, 30, "08:00")
    assert _order(ids + [paid])[-1] == paid
    return True


def test_newly_paid_job_moves_into_paid_by_date():
    t = _tag()
    newest = _job("Paid Newest " + t, -1, "10:00")
    oldest = _job("Paid Oldest " + t, -30, "10:00")
    middle = _job("Just Paid " + t, -10, "10:00", payment="Unpaid")
    assert _order([newest, oldest, middle]) == [middle, newest, oldest], "unpaid first, before PAID"
    client = _client()
    res = client.post("/bookings/{0}/payment".format(middle), json={"payment_status": "Paid"},
                      headers={"X-Requested-With": "XMLHttpRequest"})
    assert res.status_code == 200, res.get_data(as_text=True)
    assert _order([newest, oldest, middle]) == [newest, middle, oldest]
    # Dashboard page (what the office sees after the refresh) shows the same order.
    html = client.get("/dashboard?filter=all&jobs_limit=100000").get_data(as_text=True)
    names = [n for n in re.findall(r'class="customer-link"[^>]*>\s*<strong>([^<]+)</strong>', html) if t in n]
    assert names.index("Paid Newest " + t) < names.index("Just Paid " + t) < names.index("Paid Oldest " + t), names
    return True


def test_booking_payment_and_invoice_fields_untouched():
    t = _tag()
    bid = _job("Paid Untouched " + t, -5, "11:00")
    before = dict(db.get_booking(bid))
    _order([bid])
    _client().get("/dashboard?filter=all")
    after = dict(db.get_booking(bid))
    for key in ("payment_status", "status", "move_date", "start_time", "invoice_number", "invoice_status", "paid_at",
                "hourly_rate", "callout_fee", "estimated_profit"):
        assert before.get(key) == after.get(key), key
    return True


def main():
    tests = [
        test_paid_newest_date_first_then_latest_start,
        test_other_sections_keep_their_order,
        test_newly_paid_job_moves_into_paid_by_date,
        test_booking_payment_and_invoice_fields_untouched,
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print("PASS:", test.__name__)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print("FAIL:", test.__name__, "—", repr(exc)[:400])
    print("{0}/{1} passed".format(len(tests) - failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
