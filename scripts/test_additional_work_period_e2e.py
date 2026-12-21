#!/usr/bin/env python3
"""E2E — Additional Work Period: its own Call out fee and its own Crew (2026-12-01).

Call out (billing only):
  * duration presets incl. 15 min, default 0 → no line, totals unchanged
  * fee = Period 2 rate × minutes / 60, override wins, separate "Additional Call out fee" line
    on invoice preview / PDF / receipt / Xero, in totals → profit revenue
  * main call-out unchanged; overlapping periods still save; older bookings unchanged
Additional Crew (staff hours only):
  * main-only staff keep the main time; Additional-only staff get Period 2's time (no main
    call-out, no Period 1 breaks, no booking-level actual times); staff on both get the merged
    span with overlap counted once (also with a gap between the periods)
  * call-out per person (2026-12-16): main crew = main call-out, Additional-only = the
    Additional call-out, on both = the larger one once (never both)
  * Staff Portal Today / Weekly / All Staff / Calendar / weekly PDF, personal overrides and
    Extra Pay still work, staff cost adds the Additional Crew's person-hours
  * bookings without Additional Crew: staff hours exactly as before
"""

import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED", "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ.setdefault(_flag, "false")

import auth
import booking_profit
import database as db
import invoice
import services
import staff_job_times
import staff_portal
import staff_portal_owner
import work_periods
from app import app
from dashboard_data import perth_today
from integrations import invoice_pdf
from integrations import xero as xero_mod

_counter = 0


def _tag():
    global _counter
    _counter += 1
    return "{0}-{1}".format(os.getpid(), _counter)


def _client():
    db.init_db()
    label = "awp-{0}".format(_tag())
    uid = db.create_staff_user(label, auth.hash_password("test"), "AWP Test", is_admin=1)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _crew(prefix):
    name = "{0}-{1}".format(prefix, _tag())
    crew_id = db.create_crew_member(name, role="Driver", active=1)
    return name, int(crew_id)


def _booking(crew_csv, *, move_date=None, start="08:00", finish="12:00", movers=2, rate=180.0,
             callout_minutes=30, status="Confirmed"):
    db.init_db()
    return db.create_booking(
        "AWP Customer {0}".format(_tag()), "0412000999", "awp@example.com",
        "1 AWP St, Perth WA", "2 AWP Ave, Fremantle WA",
        move_date or (perth_today() + timedelta(days=40)).isoformat(), movers, "awp test",
        hourly_rate=rate, callout_fee=round(rate * callout_minutes / 60, 2), callout_minutes=callout_minutes,
        gst_enabled=1, start_time=start, finish_time=finish, duration_hours="",
        payment_status=invoice.PAYMENT_STATUS_UNPAID, crew=crew_csv, status=status,
    )


def _form(booking_id, crew, **overrides):
    row = dict(db.get_booking(booking_id))
    base = {
        "customer_name": row["customer_name"], "phone": row["phone"], "email": row["email"],
        "pickup_address": row["pickup_address"], "delivery_address": row["delivery_address"],
        "move_date": row["move_date"], "num_movers": str(row["num_movers"]), "notes": row["notes"] or "",
        "start_time": row["start_time"], "finish_time": row["finish_time"], "duration_hours": "",
        "hourly_rate": str(row["hourly_rate"]), "callout_minutes": str(row["callout_minutes"] or 0),
        "gst_enabled": "on", "payment_status": row["payment_status"] or "Unpaid",
        "invoice_status": row["invoice_status"] or "", "status": row["status"] or "Confirmed",
        "crew": crew, "work_period_2_enabled": "0", "action": "save",
        "double_booking_override_confirm": "on",
    }
    base.update(overrides)
    return base


def _p2(start="12:00", finish="15:00", movers="2", rate="", callout="0", override="", crew=()):
    return {
        "work_period_2_enabled": "1", "work_period_2_start": start, "work_period_2_finish": finish,
        "work_period_2_movers": movers, "work_period_2_rate": rate,
        "work_period_2_callout_minutes": callout, "work_period_2_callout_override": override,
        "work_period_2_crew": list(crew),
    }


def _save(client, booking_id, form):
    res = client.post("/bookings/{0}/edit".format(booking_id), data=form, follow_redirects=False)
    assert res.status_code in (302, 303), (res.status_code, res.get_data(as_text=True)[:600])


def _totals(booking_id):
    return invoice.calculate_invoice_totals(services.booking_to_dict(db.get_booking(booking_id)))


def _booking_dict(booking_id):
    return services.booking_to_dict(db.get_booking(booking_id))


def _staff_paid(booking_id, name, crew_id, today=None):
    booking = _booking_dict(booking_id)
    booking["extra_charges"] = db.list_extra_charges(booking_id)
    times = staff_job_times.get_staff_job_times(
        booking, crew_id=crew_id, crew_hours=db.get_booking_crew_hours(booking_id, crew_id), crew_name=name
    )
    return staff_job_times.paid_hours(times["effective_row"], today, pricing_booking=booking), times


# ----------------------------------------------------------------- call out (billing)


def test_callout_default_zero_changes_nothing():
    client = _client()
    a, _ = _crew("AwpA")
    bid = _booking(a)
    _save(client, bid, _form(bid, a, **_p2()))
    before = _totals(bid)
    assert before["additional_callout_fee"] == 0
    # 4h × 180 + 30 min main call-out 90 + 3h × 180 = 1350
    assert before["total"] == 1350.0, before["total"]
    lines = [i["description_html"] for i in invoice_pdf._line_items(_booking_dict(bid), before)]
    assert not any("Additional Call out" in l for l in lines), lines
    return True


def test_callout_auto_fee_line_and_totals():
    client = _client()
    a, _ = _crew("AwpA")
    bid = _booking(a)
    # Overlapping periods still save (11:00–15:00 overlaps 08:00–12:00).
    _save(client, bid, _form(bid, a, **_p2(start="11:00", finish="15:00", movers="3", callout="45")))
    row = _booking_dict(bid)
    assert int(row["work_period_2_callout_minutes"]) == 45
    totals = _totals(bid)
    p2_rate = work_periods.period_two(row)["rate"]
    expected_fee = round(p2_rate * 45 / 60, 2)
    assert totals["additional_callout_fee"] == expected_fee, (totals["additional_callout_fee"], expected_fee)
    assert totals["callout_fee"] == 90.0  # main call-out untouched
    assert totals["total"] == round(4 * 180 + 90 + 4 * p2_rate + expected_fee, 2), totals["total"]
    line = invoice.additional_callout_line_parts(row, totals)
    assert line["description"] == "Additional Call out fee (45 min)" and line["amount"] == expected_fee
    pdf_lines = [i["description_html"] for i in invoice_pdf._line_items(row, totals)]
    assert "Callout fee (30 min)" in pdf_lines and "Additional Call out fee (45 min)" in pdf_lines, pdf_lines
    xero_lines = xero_mod._build_line_items(row, totals)
    xero_sum = round(sum(round(l["Quantity"] * l["UnitAmount"], 2) for l in xero_lines), 2)
    assert any(l["Description"] == "Additional Call out fee (45 min)" for l in xero_lines)
    assert xero_sum == totals["total"], (xero_sum, totals["total"])
    # Profit revenue follows the invoice total.
    assert booking_profit.calculate_booking_profit(row)["revenue"] == totals["total"]
    # Preview page shows the line.
    html = client.get("/bookings/{0}/invoice/preview".format(bid)).get_data(as_text=True)
    assert "Additional Call out fee (45 min)" in html
    return True


def test_callout_override_and_15_minutes():
    client = _client()
    a, _ = _crew("AwpA")
    bid = _booking(a)
    assert 15 in work_periods.CALLOUT_MINUTE_PRESETS and 120 in work_periods.CALLOUT_MINUTE_PRESETS
    _save(client, bid, _form(bid, a, **_p2(callout="15")))
    assert _totals(bid)["additional_callout_fee"] == 45.0
    _save(client, bid, _form(bid, a, **_p2(callout="15", override="55.5")))
    totals = _totals(bid)
    assert totals["additional_callout_fee"] == 55.5
    line = invoice.additional_callout_line_parts(_booking_dict(bid), totals)
    assert line["quantity"] == 1.0 and line["unit_amount"] == 55.5
    # Edit page re-shows the saved values.
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert re.search(r'<option value="15" selected>', html)
    assert 'id="work_period_2_callout_override"' in html and 'value="55.50"' in html
    # Live calculation returns it too.
    res = client.post("/bookings/{0}/invoice/calculate".format(bid), data=_form(bid, a, **_p2(callout="60")))
    assert res.get_json()["additional_callout_fee"] == 180.0, res.get_json()
    # Removing Period 2 removes the additional call-out.
    _save(client, bid, _form(bid, a))
    assert _totals(bid)["additional_callout_fee"] == 0 and _totals(bid)["total"] == 810.0
    return True


def test_callout_validation_and_receipt():
    client = _client()
    a, _ = _crew("AwpA")
    bid = _booking(a)
    res = client.post("/bookings/{0}/edit".format(bid), data=_form(bid, a, **_p2(override="-5")))
    assert "override call out fee must be a non-negative" in res.get_data(as_text=True)
    _save(client, bid, _form(bid, a, **_p2(callout="30")))
    doc = invoice_pdf.build_invoice_document(_booking_dict(bid))
    assert any("Additional Call out fee (30 min)" in (i.get("description_html") or "") for i in doc["line_items"])
    return True


def test_existing_bookings_unchanged():
    a, _ = _crew("AwpA")
    bid = _booking(a)
    db.save_booking_work_period_2(bid, {"work_period_2_start": "12:00", "work_period_2_finish": "15:00",
                                        "work_period_2_movers": 2, "work_period_2_rate": 180.0})
    # A Period 2 saved before this change: NULL call-out columns → no extra fee, no Additional Crew.
    with db.get_connection() as conn:
        conn.execute("UPDATE bookings SET work_period_2_callout_minutes = NULL, work_period_2_callout_override = NULL, "
                     "work_period_2_crew = NULL WHERE id = ?", (bid,))
        conn.commit()
    totals = _totals(bid)
    assert totals["additional_callout_fee"] == 0 and totals["total"] == 1350.0
    assert work_periods.additional_crew(_booking_dict(bid)) == []
    return True


# ----------------------------------------------------------------- Additional Crew (staff hours)


def test_crew_hours_per_period():
    client = _client()
    a, a_id = _crew("AwpMain")
    b, b_id = _crew("AwpExtra")
    c, c_id = _crew("AwpBoth")
    past = (perth_today() - timedelta(days=3)).isoformat()
    bid = _booking("{0},{1}".format(a, c), move_date=past, status="Completed")
    _save(client, bid, _form(bid, [a, c], status="Completed",
                             **_p2(start="11:00", finish="15:00", callout="60", crew=[b, c])))
    row = _booking_dict(bid)
    assert work_periods.additional_crew(row) == [b, c]
    assert work_periods.staff_assignment(row, a) == "main"
    assert work_periods.staff_assignment(row, b) == "additional"
    assert work_periods.staff_assignment(row, c) == "both"
    paid_a, _ = _staff_paid(bid, a, a_id)
    paid_b, times_b = _staff_paid(bid, b, b_id)
    paid_c, times_c = _staff_paid(bid, c, c_id)
    assert paid_a == 4.5, paid_a          # 08–12 + 30 min main call-out
    assert times_b["effective_start"] == "11:00" and times_b["effective_finish"] == "15:00"
    assert paid_b == 5.0, paid_b          # 11–15 + 60 min Additional call-out (no main call-out)
    assert paid_c == 8.0, paid_c          # 08–15 merged (overlap once) + the larger call-out (60 min) once
    return True


def test_both_with_gap_counts_each_period_once():
    client = _client()
    c, c_id = _crew("AwpBoth")
    past = (perth_today() - timedelta(days=2)).isoformat()
    bid = _booking(c, move_date=past, status="Completed")
    _save(client, bid, _form(bid, [c], status="Completed", **_p2(start="13:00", finish="15:00", crew=[c])))
    paid, times = _staff_paid(bid, c, c_id)
    assert paid == 6.5, paid  # 4h + 2h (the 12–13 gap not paid) + 0.5 call-out
    assert staff_job_times.scheduled_hours(times["effective_row"]) == 6.0
    return True


def test_breaks_by_period():
    client = _client()
    a, a_id = _crew("AwpMain")
    b, b_id = _crew("AwpExtra")
    past = (perth_today() - timedelta(days=4)).isoformat()
    bid = _booking(a, move_date=past, status="Completed")
    form = _form(bid, [a], status="Completed", **_p2(crew=[b]))
    form.update({
        "extra_description": ["30 min break deduction (Period 2)", "15 min break deduction"],
        "extra_quantity": ["1", "1"],
        "extra_unit_price": ["-90", "-45"],
    })
    _save(client, bid, form)
    assert len(db.list_extra_charges(bid)) == 2, db.list_extra_charges(bid)
    paid_a, _ = _staff_paid(bid, a, a_id)
    paid_b, _ = _staff_paid(bid, b, b_id)
    assert paid_a == round(4 + 0.5 - 0.25, 2), paid_a
    assert paid_b == round(3 - 0.5, 2), paid_b
    return True


def test_overrides_and_extra_pay_still_work():
    client = _client()
    a, a_id = _crew("AwpMain")
    b, b_id = _crew("AwpExtra")
    past = (perth_today() - timedelta(days=5)).isoformat()
    bid = _booking(a, move_date=past, status="Completed")
    _save(client, bid, _form(bid, [a], status="Completed", **_p2(crew=[b])))
    # Personal time for b, then Extra Pay.
    ok, errors = staff_portal_owner.save_staff_crew_job_edit(
        bid, b_id, {"start_time": "12:30", "finish_time": "15:00"}, db.get_booking(bid))
    assert ok, errors
    paid_b, times_b = _staff_paid(bid, b, b_id)
    assert times_b["effective_start"] == "12:30" and paid_b == 2.5, (times_b["effective_start"], paid_b)
    staff_portal_owner.set_staff_extra_pay(bid, b_id, True)
    assert _staff_paid(bid, b, b_id)[0] == 3.0
    # Saving b's own period times again is "the job's time" → personal times cleared, Extra Pay kept.
    staff_portal_owner.save_staff_crew_job_edit(
        bid, b_id, {"start_time": "12:00", "finish_time": "15:00", "extra_pay": "1"}, db.get_booking(bid))
    row = db.get_booking_crew_hours(bid, b_id)
    assert row and not (row.get("start_time") or "") and int(row.get("extra_paid_minutes") or 0) == 30, row
    assert _staff_paid(bid, b, b_id)[0] == 3.5
    # Main staff untouched by any of this.
    assert _staff_paid(bid, a, a_id)[0] == 4.5
    return True


def test_staff_portal_views_and_pdf():
    client = _client()
    a, a_id = _crew("AwpMain")
    b, b_id = _crew("AwpExtra")
    today = perth_today()
    bid = _booking(a, move_date=today.isoformat(), status="Completed")
    _save(client, bid, _form(bid, [a], status="Completed", **_p2(start="13:00", finish="16:00", crew=[b])))
    # Individual Today for the Additional-only person: the job, at Period 2's time.
    portal = staff_portal.build_staff_portal(b, "today", today, view_staff_id=b_id)
    jobs = [j for j in portal["jobs"] if j["id"] == bid]
    assert jobs and jobs[0]["start_hm"] == "13:00" and jobs[0]["paid_hours"] == 3.0, jobs
    assert not jobs[0]["callout_hours_label"]
    # Main person keeps the main time.
    portal_a = staff_portal.build_staff_portal(a, "today", today, view_staff_id=a_id)
    job_a = [j for j in portal_a["jobs"] if j["id"] == bid][0]
    assert job_a["start_hm"] == "08:00" and job_a["paid_hours"] == 4.5
    # Weekly for b counts the job and 3 hours.
    weekly = staff_portal.build_staff_portal(b, "week", today, view_staff_id=b_id)
    assert any(j["id"] == bid for j in weekly["jobs"])
    # All Staff Today: per-person paid blocks.
    all_today = staff_portal.build_staff_portal("", "today", today, view_staff_id="all")
    blocks = {blk["staff"]: blk for blk in all_today["today_by_staff"]}
    assert b in blocks and blocks[b]["job_count"] >= 1 and blocks[b]["paid_display"] == "3hr", blocks.get(b)
    job_all = [j for j in all_today["jobs"] if j["id"] == bid][0]
    assert "Additional: {0}".format(b) in job_all["crew_display"], job_all["crew_display"]
    # Calendar (month) and weekly PDF builder include the job for b.
    cal = staff_portal.build_staff_portal(b, "calendar", today, view_staff_id=b_id,
                                          calendar_year=today.year, calendar_month=today.month)
    assert any(j["id"] == bid for j in cal["jobs"])
    pdf = staff_portal.build_staff_weekly_pdf_schedule(b_id, 0, today)
    assert "1:00 PM" in str(pdf) or "13:00" in str(pdf), "weekly PDF data misses Period 2 time"
    res = client.get("/staff/weekly/schedule.pdf?staff_id={0}".format(b_id))
    assert res.status_code == 200 and res.data[:4] == b"%PDF"
    # Office calendar: the Additional-only person is in the job's crew list (crew filter).
    import calendar_data
    events = calendar_data.build_calendar_context(year=today.year, month=today.month, crew_filter=b)
    assert str(bid) in str(events), "office calendar crew filter misses Additional Crew"
    return True


def test_staff_cost_adds_additional_crew_hours():
    client = _client()
    a, _ = _crew("AwpMain")
    b, _ = _crew("AwpExtra")
    bid = _booking(a)
    form = _form(bid, [a], staff_cost="288.00", staff_cost_manual="0", fuel_cost="30.00")
    _save(client, bid, form)
    assert float(dict(db.get_booking(bid))["staff_cost"]) == 288.0  # 4h × $72
    form = _form(bid, [a], staff_cost="288.00", staff_cost_manual="0", fuel_cost="30.00", **_p2(crew=[b]))
    _save(client, bid, form)
    assert float(dict(db.get_booking(bid))["staff_cost"]) == 288.0 + 3 * 36.0  # + b's 3h × $36
    # Manual staff cost is never overwritten.
    form = _form(bid, [a], staff_cost="500.00", staff_cost_manual="1", fuel_cost="30.00", **_p2(crew=[b, a]))
    _save(client, bid, form)
    assert float(dict(db.get_booking(bid))["staff_cost"]) == 500.0
    return True


def test_no_additional_crew_keeps_old_hours():
    client = _client()
    a, a_id = _crew("AwpMain")
    past = (perth_today() - timedelta(days=6)).isoformat()
    bid = _booking(a, move_date=past, status="Completed")
    before, _ = _staff_paid(bid, a, a_id)
    _save(client, bid, _form(bid, [a], status="Completed", **_p2(callout="30")))  # Period 2, no crew
    after, times = _staff_paid(bid, a, a_id)
    assert before == after == 4.5, (before, after)
    assert work_periods.STAFF_PERIOD_KEY not in times["effective_row"]
    return True


def test_edit_page_renders_fields():
    client = _client()
    a, _ = _crew("AwpMain")
    b, _ = _crew("AwpExtra")
    bid = _booking(a)
    _save(client, bid, _form(bid, [a], **_p2(callout="30", crew=[b])))
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert 'name="work_period_2_callout_minutes"' in html and 'id="work_period_2_callout_fee"' in html
    assert re.search(r'name="work_period_2_crew" value="{0}"\s+checked'.format(re.escape(b)), html), "crew not checked"
    assert "Additional Crew" in html
    detail = client.get("/bookings/{0}".format(bid)).get_data(as_text=True)
    assert "Additional Call out fee" in detail and "Additional: {0}".format(b) in detail
    return True


def main():
    tests = [
        test_callout_default_zero_changes_nothing,
        test_callout_auto_fee_line_and_totals,
        test_callout_override_and_15_minutes,
        test_callout_validation_and_receipt,
        test_existing_bookings_unchanged,
        test_crew_hours_per_period,
        test_both_with_gap_counts_each_period_once,
        test_breaks_by_period,
        test_overrides_and_extra_pay_still_work,
        test_staff_portal_views_and_pdf,
        test_staff_cost_adds_additional_crew_hours,
        test_no_additional_crew_keeps_old_hours,
        test_edit_page_renders_fields,
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print("PASS:", test.__name__)
        except Exception as exc:  # noqa: BLE001
            import traceback

            failed += 1
            print("FAIL:", test.__name__, "—", repr(exc)[:600])
            traceback.print_exc(limit=3)
    print("{0}/{1} passed".format(len(tests) - failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _flat_rate_fixture import run_with_flat_rates

    raise SystemExit(run_with_flat_rates(main))
