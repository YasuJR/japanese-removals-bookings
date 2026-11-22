#!/usr/bin/env python3
"""Call-out minutes, fee auto-calc, staff paid hours, and invoice line items."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "test-callout-minutes")

import callout_pricing
import database as db
import extra_charges
import invoice
import staff_job_times
from validators import parse_booking_form


class _Form(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def _booking(**fields):
    base = {
        "hourly_rate": 180.0,
        "callout_fee": 0.0,
        "callout_minutes": 0,
        "duration_hours": "6",
        "gst_enabled": 0,
        "extra_charges": [],
    }
    base.update(fields)
    return base


def test_fee_amount_presets():
    assert callout_pricing.fee_amount(180, 30) == 90.0
    assert callout_pricing.fee_amount(180, 45) == 135.0
    assert callout_pricing.fee_amount(180, 60) == 180.0
    assert callout_pricing.fee_amount(180, 90) == 270.0
    assert callout_pricing.fee_amount(235, 30) == 117.5
    assert callout_pricing.fee_amount(235, 45) == 176.25
    return True


def test_staff_callout_hours_from_minutes():
    for minutes, hours in ((30, 0.5), (45, 0.75), (60, 1.0)):
        booking = _booking(callout_minutes=minutes, callout_fee=callout_pricing.fee_amount(180, minutes))
        assert staff_job_times.callout_hours(booking) == hours
    return True


def test_paid_hours_actual_break_callout():
    booking = _booking(
        callout_minutes=45,
        callout_fee=135.0,
        actual_start_time="08:00",
        actual_finish_time="14:00",
        status="Completed",
    )
    booking["extra_charges"] = [
        {"description": "Unpaid Break", "quantity": 1, "unit_price": 0, "sort_order": 0}
    ]
    # break via extra_charges helper — use realistic break row
    booking = _booking(
        callout_minutes=45,
        callout_fee=135.0,
        actual_start_time="08:00",
        actual_finish_time="14:00",
        status="Invoiced",
    )
    db.init_db()
    bid = db.create_booking(
        "Callout Paid Test",
        "0400000000",
        "t@example.com",
        "1 A St",
        "2 B St",
        "2099-01-01",
        2,
        "",
        hourly_rate=180.0,
        callout_fee=135.0,
        callout_minutes=45,
    )
    db.save_booking_actual_times(bid, "08:00", "14:00", 360)
    db.replace_extra_charges(
        bid,
        [
            {
                "description": extra_charges.break_deduction_description(30),
                "quantity": 1,
                "unit_price": extra_charges.break_deduction_unit_price(180.0, 30),
            }
        ],
    )
    row = dict(db.get_booking(bid))
    row["extra_charges"] = db.list_extra_charges(bid)
    assert staff_job_times.callout_hours(row) == 0.75
    paid = staff_job_times.paid_hours(row)
    assert paid == 6.25
    return True


def test_validator_auto_fee_and_minutes():
    form = _Form(
        {
            "customer_name": "A",
            "pickup_address": "P",
            "delivery_address": "D",
            "move_date": "2099-02-01",
            "num_movers": "2",
            "hourly_rate": "180",
            "callout_minutes": "45",
            "callout_fee": "999",
            "crew": ["Yasu"],
        }
    )
    data, errors = parse_booking_form(form)
    assert not errors
    assert data["callout_minutes"] == 45
    assert data["callout_fee"] == 135.0
    return True


def test_legacy_infer_and_backfill():
    assert callout_pricing.infer_minutes_from_legacy(180, 90) == 30
    assert callout_pricing.infer_minutes_from_legacy(180, 135) == 45
    assert callout_pricing.infer_minutes_from_legacy(180, 100) is None
    booking = {"hourly_rate": 180.0, "callout_fee": 90.0}
    assert callout_pricing.minutes_for_booking(booking) == 30
    assert staff_job_times.callout_hours(booking) == 0.5
    return True


def test_invoice_callout_line_qty():
    booking = _booking(callout_minutes=45, callout_fee=135.0)
    totals = invoice.calculate_invoice_totals(booking)
    line = invoice.callout_line_parts(booking, totals)
    assert line is not None
    assert line["quantity"] == 0.75
    assert line["unit_amount"] == 180.0
    assert line["amount"] == 135.0
    assert "45 min" in line["description"]
    return True


def test_extended_presets_and_fees():
    assert callout_pricing.CALLOUT_MINUTE_PRESETS == (
        0, 30, 45, 60, 90, 120, 150, 180, 210, 240, 270, 300,
    )
    expected = {120: 360.0, 150: 450.0, 180: 540.0, 210: 630.0, 240: 720.0, 270: 810.0, 300: 900.0}
    for minutes, fee in expected.items():
        assert callout_pricing.fee_amount(180, minutes) == fee, minutes
    assert callout_pricing.fee_amount(235, 150) == 587.5
    assert callout_pricing.callout_minute_options(120) == list(callout_pricing.CALLOUT_MINUTE_PRESETS)
    # an older booking with a time outside the list keeps it as a choice
    assert 20 in callout_pricing.callout_minute_options(20)
    assert callout_pricing.callout_minute_options(None) == list(callout_pricing.CALLOUT_MINUTE_PRESETS)
    return True


def _pricing_form(**extra):
    base = {
        "customer_name": "A", "pickup_address": "P", "delivery_address": "D",
        "move_date": "2099-02-01", "num_movers": "2", "hourly_rate": "180",
        "crew": ["Yasu"],
    }
    base.update(extra)
    return _Form(base)


def test_validator_long_callout_and_override():
    data, errors = parse_booking_form(_pricing_form(callout_minutes="180", callout_fee="1"))
    assert not errors and data["callout_minutes"] == 180 and data["callout_fee"] == 540.0
    data, errors = parse_booking_form(_pricing_form(callout_minutes="300"))
    assert not errors and data["callout_fee"] == 900.0
    data, errors = parse_booking_form(_pricing_form(callout_minutes="120", callout_fee_override="250"))
    assert not errors and data["callout_minutes"] == 120 and data["callout_fee"] == 250.0
    return True


def test_invoice_line_long_callout():
    booking = _booking(callout_minutes=120, callout_fee=360.0)
    totals = invoice.calculate_invoice_totals(booking)
    line = invoice.callout_line_parts(booking, totals)
    assert line["quantity"] == 2.0 and line["unit_amount"] == 180.0 and line["amount"] == 360.0
    assert "120 min" in line["description"]
    # labour 6 h × 180 + 360 call out
    assert round(totals["total"], 2) == 1440.0, totals["total"]
    # override: flat line with the overridden amount
    booking = _booking(callout_minutes=120, callout_fee=250.0)
    totals = invoice.calculate_invoice_totals(booking)
    line = invoice.callout_line_parts(booking, totals)
    assert line["amount"] == 250.0
    return True


def _admin_client():
    import auth
    from app import app

    db.init_db()
    label = "callout-admin-{0}-{1}".format(os.getpid(), id(object()))
    uid = db.create_staff_user(label, auth.hash_password("test"), "Callout Admin", is_admin=1)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _new_booking(name, minutes, fee):
    db.init_db()
    return db.create_booking(
        name, "0400000000", "t@example.com", "1 A St", "2 B St", "2099-03-01", 2, "",
        hourly_rate=180.0, callout_fee=fee, callout_minutes=minutes,
    )


def test_pages_show_long_callout():
    import fitz

    client = _admin_client()
    bid = _new_booking("Callout Long {0}".format(os.getpid()), 180, 540.0)
    edit = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    for m in (120, 150, 180, 210, 240, 270, 300):
        assert '<option value="{0}"'.format(m) in edit, m
    assert '<option value="180" selected>' in edit
    detail = client.get("/bookings/{0}".format(bid)).get_data(as_text=True)
    assert "180 min" in detail and "$540.00" in detail
    preview = client.get("/bookings/{0}/invoice/preview".format(bid)).get_data(as_text=True)
    assert "180 min" in preview and "540.00" in preview
    pdf = client.get("/bookings/{0}/invoice.pdf".format(bid))
    assert pdf.status_code == 200
    text = "".join(page.get_text() for page in fitz.open(stream=pdf.data, filetype="pdf"))
    assert "180 min" in text and "540.00" in text, text[:400]
    return True


def test_existing_booking_unchanged():
    client = _admin_client()
    # legacy time outside the list (e.g. 20 min = $60) and a manual override fee
    odd = _new_booking("Callout Odd {0}".format(os.getpid()), 20, 60.0)
    manual = _new_booking("Callout Manual {0}".format(os.getpid()), 90, 200.0)
    for bid in (odd, manual):
        client.get("/bookings/{0}/edit".format(bid))
        client.get("/bookings/{0}".format(bid))
    assert float(db.get_booking(odd)["callout_fee"]) == 60.0
    assert int(db.get_booking(odd)["callout_minutes"]) == 20
    assert float(db.get_booking(manual)["callout_fee"]) == 200.0
    edit = client.get("/bookings/{0}/edit".format(odd)).get_data(as_text=True)
    assert '<option value="20" selected>' in edit
    return True


def main() -> int:
    tests = [
        test_fee_amount_presets,
        test_staff_callout_hours_from_minutes,
        test_paid_hours_actual_break_callout,
        test_validator_auto_fee_and_minutes,
        test_legacy_infer_and_backfill,
        test_invoice_callout_line_qty,
        test_extended_presets_and_fees,
        test_validator_long_callout_and_override,
        test_invoice_line_long_callout,
        test_pages_show_long_callout,
        test_existing_booking_unchanged,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print("PASS:", fn.__name__)
        except Exception as exc:
            failed += 1
            print("FAIL:", fn.__name__, exc)
    print("{0}/{1} passed".format(len(tests) - failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
