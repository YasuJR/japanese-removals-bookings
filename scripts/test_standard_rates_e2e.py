#!/usr/bin/env python3
"""E2E tests — standard hourly rate by day of the week × movers (standard_rates.py).

  A  all 9 patterns (weekday Mon–Fri / Saturday / Sunday × 1 / 2 / 3 men): rate, 30-min
     call-out, invoice total + GST (inclusive) for a 4-hour job
  B  New Booking: saved rate = the standard for the Move date × movers (server decides),
     call-out = rate × minutes (45 min too)
  C  Edit: Move date / movers change → rate follows while on the standard
  D  special rate typed (auto = 0) is kept through date / movers changes; call-out override kept
  E  existing bookings: old rate ($180) opens as "special" and is never changed by a save
  F  Settings: admin changes a rate → new bookings use it, saved ones keep theirs;
     non-admin 403; bad input refused
  G  website quote / WG Day / SMS-style creation use the table
  H  invoice preview, PDF and Xero payload carry the same rate and call-out
  I  Period 2 default rate uses the Move date; an old Period 2 without a rate is unchanged
  J  Perth: no date = Perth today; the browser script reads the weekday of the date itself
"""

import json
import os
import re
import subprocess
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED",
              "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ[_flag] = "false"

import fitz  # noqa: E402

import auth  # noqa: E402
import database as db  # noqa: E402
import invoice  # noqa: E402
import standard_rates  # noqa: E402
import work_periods  # noqa: E402
import wg_orders  # noqa: E402
from app import app  # noqa: E402
from integrations import invoice_pdf, website_quote, xero  # noqa: E402

# 2027-01-04 is a Monday.
WEEKDAYS = ["2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"]
SAT = "2027-01-09"
SUN = "2027-01-10"
EXPECTED = {
    "weekday": {1: 143.0, 2: 215.0, 3: 287.0},
    "saturday": {1: 163.0, 2: 235.0, 3: 307.0},
    "sunday": {1: 183.0, 2: 255.0, 3: 327.0},
}
_n = [0]


def _client(admin=True):
    _n[0] += 1
    label = "std-rate-{0}-{1}".format(os.getpid(), _n[0])
    uid = db.create_staff_user(label, auth.hash_password("test"), "Std Rate Test")
    with db.get_connection() as conn:
        conn.execute("UPDATE staff_users SET is_admin = ? WHERE id = ?", (1 if admin else 0, uid))
        conn.commit()
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _form(**overrides):
    _n[0] += 1
    base = {
        "customer_name": "Std Rate Customer {0}-{1}".format(os.getpid(), _n[0]),
        "phone": "0412 000 999",
        "email": "stdrate@example.com",
        "pickup_address": "1 Pickup St, Perth WA",
        "delivery_address": "2 Delivery Rd, Fremantle WA",
        "move_date": WEEKDAYS[0],
        "num_movers": "2",
        "start_time": "08:00",
        "finish_time": "12:00",
        "duration_hours": "",
        "hourly_rate": "999",
        "hourly_rate_auto": "1",
        "callout_minutes": "30",
        "gst_enabled": "on",
        "payment_status": "Unpaid",
        "invoice_status": "",
        "status": "Quote",
        "crew": "Yasu",
        "double_booking_override_confirm": "on",
        "action": "save",
    }
    base.update(overrides)
    return base


def _latest_id(name):
    with db.get_connection() as conn:
        row = conn.execute("SELECT id FROM bookings WHERE customer_name = ? ORDER BY id DESC", (name,)).fetchone()
    return int(row[0])


def _create(client, **overrides):
    form = _form(**overrides)
    resp = client.post("/bookings/new", data=form)
    assert resp.status_code in (200, 302), resp.status_code
    assert resp.status_code == 302, resp.get_data(as_text=True)[:2000]
    return _latest_id(form["customer_name"])


def _row(bid):
    row = dict(db.get_booking(bid))
    row["extra_charges"] = db.list_extra_charges(bid)
    return row


def _edit_form(bid, **overrides):
    row = dict(db.get_booking(bid))
    base = _form(customer_name=row["customer_name"], move_date=row["move_date"],
                 num_movers=str(row["num_movers"]), hourly_rate=str(row["hourly_rate"]),
                 callout_minutes=str(row["callout_minutes"] or 0), status=row["status"],
                 work_period_2_enabled="0")
    base.update(overrides)
    return base


def _edit(client, bid, **overrides):
    resp = client.post("/bookings/{0}/edit".format(bid), data=_edit_form(bid, **overrides))
    assert resp.status_code in (200, 302)
    return resp


def test_a_nine_patterns():
    for day_type, dates in (("weekday", WEEKDAYS), ("saturday", [SAT]), ("sunday", [SUN])):
        for d in dates:
            assert standard_rates.day_type(d) == day_type, (d, day_type)
            for movers in (1, 2, 3):
                rate = standard_rates.rate_for(d, movers)
                want = EXPECTED[day_type][movers]
                assert rate == want, (d, movers, rate, want)
                pricing = standard_rates.new_booking_pricing(d, movers)
                assert pricing["callout_fee"] == round(want / 2, 2), pricing
                totals = invoice.calculate_invoice_totals({
                    "hourly_rate": rate, "callout_fee": pricing["callout_fee"], "gst_enabled": 1,
                    "start_time": "08:00", "finish_time": "12:00", "extra_charges": [],
                    "move_date": d, "num_movers": movers,
                })
                total = round(want * 4 + want / 2, 2)
                assert round(totals["total"], 2) == total, (d, movers, totals["total"], total)
                assert round(totals["gst_amount"], 2) == round(total / 11, 2), totals["gst_amount"]
    assert standard_rates.rate_for(WEEKDAYS[0], 4) is None
    return True


def test_b_new_booking_uses_standard():
    client = _client()
    for d, movers in ((WEEKDAYS[2], 1), (SAT, 2), (SUN, 3)):
        bid = _create(client, move_date=d, num_movers=str(movers), hourly_rate="999")
        row = _row(bid)
        want = EXPECTED[standard_rates.day_type(d)][movers]
        assert float(row["hourly_rate"]) == want, (d, movers, row["hourly_rate"])
        assert float(row["callout_fee"]) == round(want / 2, 2)
    bid = _create(client, move_date=SAT, num_movers="3", callout_minutes="45")
    row = _row(bid)
    assert float(row["hourly_rate"]) == 307.0 and float(row["callout_fee"]) == round(307 * 0.75, 2)
    # Page defaults: standard for Perth today × 2 men, auto on, the table for the browser.
    html = client.get("/bookings/new?move_date=" + SUN).get_data(as_text=True)
    assert 'data-rate-auto="1"' in html and 'id="standard-rates-data"' in html
    assert re.search(r'name="hourly_rate"[^>]*value="255(\.0+)?"', html), "Sunday × 2 default"
    return True


def test_c_edit_follows_while_standard():
    client = _client()
    bid = _create(client, move_date=WEEKDAYS[0], num_movers="2")
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert 'data-rate-auto="1"' in html
    _edit(client, bid, move_date=SAT, hourly_rate="215", hourly_rate_auto="1")
    assert float(_row(bid)["hourly_rate"]) == 235.0
    _edit(client, bid, num_movers="3", hourly_rate="235", hourly_rate_auto="1")
    row = _row(bid)
    assert float(row["hourly_rate"]) == 307.0 and float(row["callout_fee"]) == 153.5
    return True


def test_d_special_rate_kept():
    client = _client()
    bid = _create(client, move_date=WEEKDAYS[1], num_movers="2", hourly_rate="199", hourly_rate_auto="0")
    assert float(_row(bid)["hourly_rate"]) == 199.0
    assert float(_row(bid)["callout_fee"]) == 99.5
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert 'data-rate-auto="0"' in html
    _edit(client, bid, move_date=SUN, num_movers="3", hourly_rate="199", hourly_rate_auto="0")
    assert float(_row(bid)["hourly_rate"]) == 199.0
    # A call-out override is kept as well.
    _edit(client, bid, hourly_rate="199", hourly_rate_auto="0", callout_fee_override="50")
    assert float(_row(bid)["callout_fee"]) == 50.0
    return True


def test_e_existing_booking_unchanged():
    client = _client()
    bid = db.create_booking("Legacy Std " + str(os.getpid()), "0412000111", "legacy@example.com",
                            "1 A St", "2 B St", SAT, 2, "", hourly_rate=180.0, callout_fee=90.0,
                            callout_minutes=30, gst_enabled=1, start_time="08:00", finish_time="12:00",
                            status="Completed")
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert 'data-rate-auto="0"' in html
    _edit(client, bid, hourly_rate="180", hourly_rate_auto="0", notes="edited")
    row = _row(bid)
    assert float(row["hourly_rate"]) == 180.0 and float(row["callout_fee"]) == 90.0
    # An issued invoice whose rate equals today's standard still opens as fixed.
    issued = db.create_booking("Issued Std " + str(os.getpid()), "0412000111", "legacy@example.com",
                               "1 A St", "2 B St", WEEKDAYS[2], 3, "", hourly_rate=287.0, callout_fee=143.5,
                               callout_minutes=30, gst_enabled=1, start_time="08:00", finish_time="12:00",
                               status="Invoiced")
    assert 'data-rate-auto="0"' in client.get("/bookings/{0}/edit".format(issued)).get_data(as_text=True)
    # A form without the flag (e.g. other forms) never re-prices.
    form = _edit_form(bid, hourly_rate="180")
    form.pop("hourly_rate_auto")
    client.post("/bookings/{0}/edit".format(bid), data=form)
    assert float(_row(bid)["hourly_rate"]) == 180.0
    return True


def test_f_settings():
    before = db.get_integration_settings(standard_rates.SETTINGS_KEY) or {}
    admin = _client(admin=True)
    try:
        old_sat = _create(admin, move_date=SAT, num_movers="2")
        assert float(_row(old_sat)["hourly_rate"]) == 235.0
        page = admin.get("/settings/company").get_data(as_text=True)
        assert 'name="rate_saturday_2"' in page and "Save standard rates" in page
        fields = {"action": "save_standard_rates"}
        for day in standard_rates.DAY_TYPES:
            for size in standard_rates.CREW_SIZES:
                fields["rate_{0}_{1}".format(day, size)] = str(EXPECTED[day][size])
        fields["rate_saturday_2"] = "240"
        resp = admin.post("/settings/company", data=fields)
        assert resp.status_code == 302
        assert standard_rates.rate_for(SAT, 2) == 240.0
        new_sat = _create(admin, move_date=SAT, num_movers="2")
        assert float(_row(new_sat)["hourly_rate"]) == 240.0
        assert float(_row(old_sat)["hourly_rate"]) == 235.0  # saved booking keeps its rate
        assert 'data-rate-auto="0"' in admin.get("/bookings/{0}/edit".format(old_sat)).get_data(as_text=True)
        # Browser table follows Settings.
        html = admin.get("/bookings/new").get_data(as_text=True)
        data = json.loads(re.search(r'id="standard-rates-data">([^<]*)<', html).group(1))
        assert data["saturday"]["2"] == 240.0
        # Bad input refused, nothing changed.
        bad = dict(fields, rate_sunday_1="abc")
        admin.post("/settings/company", data=bad)
        assert standard_rates.rate_for(SUN, 1) == 183.0 and standard_rates.rate_for(SAT, 2) == 240.0
        # Non-admin cannot change them.
        staff = _client(admin=False)
        assert staff.post("/settings/company", data=dict(fields, rate_saturday_2="999")).status_code == 403
        assert standard_rates.rate_for(SAT, 2) == 240.0
        assert "Only an admin can change these rates." in staff.get("/settings/company").get_data(as_text=True)
    finally:
        db.save_integration_settings(standard_rates.SETTINGS_KEY, before)
    return True


def test_g_other_creation_paths():
    ok, _msg, bid = website_quote.create_pending_booking_from_quote({
        "customer_name": "Std Quote " + str(os.getpid()), "phone": "0412000222", "email": "q@example.com",
        "pickup_address": "1 A St", "delivery_address": "2 B St", "move_date": SUN, "num_movers": "3",
    })
    row = _row(bid)
    assert ok and float(row["hourly_rate"]) == 327.0 and float(row["callout_fee"]) == 163.5
    assert int(row["callout_minutes"]) == 30
    rate, fee = wg_orders._new_day_rates(2, SAT)
    assert (rate, fee) == (235.0, 117.5)
    rate, fee = wg_orders._new_day_rates(1, WEEKDAYS[0])  # WG Days use at least the 2-men rate
    assert rate == 215.0
    p = standard_rates.new_booking_pricing(WEEKDAYS[0], 6)  # no standard → company default
    assert p["hourly_rate"] > 0
    return True


def test_h_invoice_pdf_xero_consistent():
    client = _client()
    bid = _create(client, move_date=SUN, num_movers="2")
    row = _row(bid)
    assert float(row["hourly_rate"]) == 255.0
    html = client.get("/bookings/{0}/invoice/preview".format(bid)).get_data(as_text=True)
    assert "$255.00/hr" in html, "preview labour line"
    pdf = client.get("/bookings/{0}/invoice.pdf".format(bid)).data
    text = re.sub(r"\s+", " ", "".join(p.get_text() for p in fitz.open(stream=pdf, filetype="pdf")))
    assert "$255.00/hr" in text and "$1,147.50" in text, text[:600]  # 4 h × 255 + 127.50
    payload = xero._draft_invoice_payload(row)[0]
    units = sorted(round(float(li["UnitAmount"]), 2) for li in payload["LineItems"])
    assert 255.0 in units, units
    totals = invoice.calculate_invoice_totals(invoice.resolve_booking_invoice(row))
    assert round(totals["total"], 2) == 1147.5
    return True


def test_i_period_two():
    period, errors = work_periods.parse_form(
        {"work_period_2_enabled": "1", "work_period_2_start": "12:00", "work_period_2_finish": "14:00",
         "work_period_2_movers": "3", "work_period_2_rate": "", "move_date": SAT},
        start_time="08:00", finish_time="12:00",
    )
    assert not errors, errors
    assert float(period["work_period_2_rate"]) == 307.0, period
    old = work_periods.period_two({"work_period_2_start": "12:00", "work_period_2_finish": "14:00",
                                   "work_period_2_movers": 3, "work_period_2_rate": None, "move_date": SUN})
    assert float(old["rate"]) == 235.0  # the old table, so an existing invoice never changes
    return True


def test_j_perth_and_browser_weekday():
    today = datetime.now(ZoneInfo("Australia/Perth")).date()
    want = {5: "saturday", 6: "sunday"}.get(today.weekday(), "weekday")
    assert standard_rates.day_type(None) == want and standard_rates.day_type("") == want
    node = shutil.which("node")
    if not node:
        print("  (node not found — browser weekday check skipped)")
        return True
    script = (ROOT / "static" / "mover_pricing.js").read_text()
    harness = (
        "globalThis.window = globalThis;"
        "globalThis.document = {readyState: 'complete', querySelector: () => null, getElementById: () => null};"
        + script +
        ";const out = {};"
        "for (const d of %s) out[d] = window.standardRateDayType(d);"
        "out.rate = window.moverHourlyRateFor(3);"
        "console.log(JSON.stringify(out));"
    ) % json.dumps(WEEKDAYS + [SAT, SUN])
    for tz in ("Australia/Perth", "America/Los_Angeles", "Pacific/Kiritimati"):
        res = subprocess.run([node, "-e", harness], capture_output=True, text=True, env=dict(os.environ, TZ=tz))
        out = json.loads(res.stdout.strip().splitlines()[-1])
        for d in WEEKDAYS:
            assert out[d] == "weekday", (tz, d, out[d])
        assert out[SAT] == "saturday" and out[SUN] == "sunday", (tz, out)
        assert out["rate"] == EXPECTED[want][3], (tz, out["rate"])  # no date input = Perth today
    return True


def main():
    db.init_db()
    tests = [
        test_a_nine_patterns,
        test_b_new_booking_uses_standard,
        test_c_edit_follows_while_standard,
        test_d_special_rate_kept,
        test_e_existing_booking_unchanged,
        test_f_settings,
        test_g_other_creation_paths,
        test_h_invoice_pdf_xero_consistent,
        test_i_period_two,
        test_j_perth_and_browser_weekday,
    ]
    passed = 0
    for test in tests:
        try:
            if test():
                print("PASS:", test.__name__)
                passed += 1
            else:
                print("FAIL:", test.__name__)
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print("FAIL:", test.__name__, "—", repr(exc))
    print("\n{0}/{1} passed".format(passed, len(tests)))
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
