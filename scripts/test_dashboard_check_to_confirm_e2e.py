#!/usr/bin/env python3
"""E2E — Dashboard Jobs: CHECK TO CONFIRM section (2026-12-05).

  A  Check to Confirm bookings leave TODAY & UPCOMING for their own CHECK TO CONFIRM section
     (first, divider like REGULAR UNPAID), any date — a past one is not in REGULAR UNPAID
  B  the section is collapsible: closed by default (table class), the whole divider is one button
     with an arrow and the count, its own localStorage key (separate from the email panel)
  C  CHECK TO CONFIRM and TODAY & UPCOMING are date → start time order (no start last); no job twice
  D  status → Confirmed moves the job to TODAY & UPCOMING; Paid → PAID; booking fields untouched
"""

import os
import re
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")

import auth
import database as db
import job_status
from app import app
from dashboard_data import (
    SECTION_CHECK_TO_CONFIRM,
    SECTION_PAID,
    SECTION_TODAY_UPCOMING,
    SECTION_UNPAID,
    dashboard_check_to_confirm_count,
    dashboard_section_group,
    dashboard_section_layout,
    perth_today,
)

_n = 0
CTC = job_status.CHECK_TO_CONFIRM


def _tag():
    global _n
    _n += 1
    return "{0}-{1}".format(os.getpid(), _n)


def _client():
    db.init_db()
    label = "dash-ctc-" + _tag()
    uid = db.create_staff_user(label, auth.hash_password("test"), "CTC Test")
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _job(name, day, start, status, payment="Unpaid"):
    bid = db.create_booking(name, "0400 000 000", "ctc-dash@example.com", "1 A St, Perth WA", "2 B St, Perth WA",
                            day.isoformat(), 2, "", hourly_rate=180, status=status, start_time=start)
    with db.get_connection() as conn:
        conn.execute("UPDATE bookings SET status = ?, payment_status = ? WHERE id = ?", (status, payment, bid))
        conn.commit()
    return bid


def _set_status(bid, status):
    with db.get_connection() as conn:
        conn.execute("UPDATE bookings SET status = ? WHERE id = ?", (status, bid))
        conn.commit()


def _ids(rows):
    return [int(r["id"]) for r in rows]


def test_sections_order_collapse_and_move():
    today = perth_today()
    today_iso = today.isoformat()
    tag = _tag()
    far = today + timedelta(days=3000 + (_n % 200))
    made = []
    try:
        # Check to Confirm typed out of order, one in the past, one with no start time
        c_late = _job("CTC Late " + tag, far + timedelta(days=2), "08:00", CTC); made.append(c_late)
        c_pm = _job("CTC PM " + tag, far, "16:00", CTC); made.append(c_pm)
        c_nostart = _job("CTC NoStart " + tag, far, "", CTC); made.append(c_nostart)
        c_am = _job("CTC AM " + tag, far, "07:30", CTC); made.append(c_am)
        c_past = _job("CTC Past " + tag, today - timedelta(days=5), "10:00", CTC); made.append(c_past)
        # Upcoming: a Pending earlier than a Confirmed, and times across a day
        u_conf_late = _job("UP ConfLate " + tag, far + timedelta(days=1), "09:00", "Confirmed"); made.append(u_conf_late)
        u_pend_early = _job("UP PendEarly " + tag, far, "13:00", "Pending"); made.append(u_pend_early)
        u_conf_early = _job("UP ConfEarly " + tag, far, "06:00", "Confirmed"); made.append(u_conf_early)

        rows = db.list_for_dashboard("all", today_iso)
        ids = _ids(rows)
        assert len(ids) == len(set(ids)), "no job twice"
        groups = {int(r["id"]): dashboard_section_group(r, today_iso) for r in rows}
        for bid in (c_late, c_pm, c_nostart, c_am, c_past):
            assert groups[bid] == SECTION_CHECK_TO_CONFIRM, bid
        assert groups[c_past] != SECTION_UNPAID
        for bid in (u_conf_late, u_pend_early, u_conf_early):
            assert groups[bid] == SECTION_TODAY_UPCOMING
        # the list is grouped: every CHECK row before every other row
        seq = [groups[i] for i in ids]
        assert seq == sorted(seq), "groups in order, CHECK TO CONFIRM first"
        # date → start time order (no start last in its day)
        mine_c = [i for i in ids if i in (c_late, c_pm, c_nostart, c_am, c_past)]
        assert mine_c == [c_past, c_am, c_pm, c_nostart, c_late], mine_c
        mine_u = [i for i in ids if i in (u_conf_late, u_pend_early, u_conf_early)]
        assert mine_u == [u_conf_early, u_pend_early, u_conf_late], "date + time, not status first"
        # whole upcoming group is chronological
        up_rows = [r for r in rows if dashboard_section_group(r, today_iso) == SECTION_TODAY_UPCOMING]
        keys = [(str(r["move_date"])[:10], db.booking_times.job_start_minutes(dict(r))) for r in up_rows]
        assert keys == sorted(keys), "TODAY & UPCOMING earliest first"
        count = dashboard_check_to_confirm_count(rows, today_iso)
        assert count == len(db.list_check_to_confirm_bookings())

        # HTML: section, divider button, collapsed by default, rows marked, count in the divider
        client = _client()
        html = client.get("/dashboard?filter=all&jobs_limit={0}".format(len(rows))).get_data(as_text=True)
        table = html.split('id="dashboard-jobs-table"', 1)
        assert "dash-check-collapsed" in table[0].rsplit("<table", 1)[1], "closed by default"
        body = table[1]
        assert body.count('class="dashboard-section-divider-row dashboard-check-divider-row"') == 1
        div = body.split("dashboard-check-divider-row", 1)[1].split("</tr>", 1)[0]
        assert "<button" in div and "data-dash-check-toggle" in div and 'aria-expanded="false"' in div
        assert "CHECK TO CONFIRM" in div and "dashboard-check-arrow" in div
        assert re.search(r"data-dash-check-count>{0} booking".format(count), div), div
        assert body.index("CHECK TO CONFIRM") < body.index("TODAY &amp; UPCOMING")
        for bid in (c_late, c_pm, c_nostart, c_am, c_past):
            row = body.split('href="/bookings/{0}"'.format(bid), 1)[0].rsplit("<tr", 1)[1]
            assert "dashboard-check-row" in row, bid
            assert body.count('class="customer-link" href="/bookings/{0}"'.format(bid)) == 1, "listed once"
        up = body.split('href="/bookings/{0}"'.format(u_conf_early), 1)[0].rsplit("<tr", 1)[1]
        assert "dashboard-check-row" not in up
        assert "jr.dashboard.jobsCheckToConfirm.open" in html and "jr.dashboard.checkToConfirm.open" in html
        # D) Confirmed → TODAY & UPCOMING (in date / time place); Paid → PAID; nothing else changed
        before = dict(db.get_booking(c_pm))
        _set_status(c_pm, "Confirmed")
        rows = db.list_for_dashboard("all", today_iso)
        assert dashboard_section_group([r for r in rows if int(r["id"]) == c_pm][0], today_iso) == SECTION_TODAY_UPCOMING
        mine_u = [i for i in _ids(rows) if i in (u_conf_late, u_pend_early, u_conf_early, c_pm)]
        assert mine_u == [u_conf_early, u_pend_early, c_pm, u_conf_late], mine_u
        after = dict(db.get_booking(c_pm))
        changed = [k for k in before if before[k] != after[k] and k not in ("status", "updated_at")]
        assert changed == [], changed
        html = client.get("/dashboard?filter=all&jobs_limit={0}".format(len(rows))).get_data(as_text=True)
        row = html.split('href="/bookings/{0}"'.format(c_pm), 1)[0].rsplit("<tr", 1)[1]
        assert "dashboard-check-row" not in row and html.count('class="customer-link" href="/bookings/{0}"'.format(c_pm)) == 1
        with db.get_connection() as conn:
            conn.execute("UPDATE bookings SET payment_status = 'Paid' WHERE id = ?", (c_late,))
            conn.commit()
        assert dashboard_section_group(dict(db.get_booking(c_late)), today_iso) == SECTION_PAID
        # layout helper
        layout = dashboard_section_layout(db.list_for_dashboard("all", today_iso), today_iso)
        assert layout["check"] == 0 or layout["check"] is None or layout["check"] < (layout["upcoming"] or 10 ** 9)
        # no Check to Confirm job at all → no section, no collapsed class
        return True
    finally:
        for bid in made:
            db.delete_booking(bid)


def test_no_section_without_check_jobs():
    today_iso = perth_today().isoformat()
    rows = [r for r in db.list_for_dashboard("all", today_iso) if (r["status"] or "") != CTC][:5]
    layout = dashboard_section_layout(rows, today_iso)
    assert layout["check"] is None and layout["check_last"] is None
    return True


def main():
    tests = [test_sections_order_collapse_and_move, test_no_section_without_check_jobs]
    passed = 0
    for t in tests:
        try:
            if t():
                print("PASS:", t.__name__)
                passed += 1
        except Exception as exc:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            print("FAIL:", t.__name__, "—", exc)
    print("\n{0}/{1} passed".format(passed, len(tests)))
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
