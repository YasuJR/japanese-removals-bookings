#!/usr/bin/env python3
"""E2E tests — scripts/migrate_invoice_dates_to_move_date.py (past invoices → job date).

  A  plan: past Paid / Invoiced / Unpaid invoices with another date are listed with old → new
  B  hand-typed dates and Xero-linked invoices are listed separately, not changed
  C  apply: Invoice Date = job date; stored due date = job date + 7; blank due stays blank
  D  money, GST, Invoice Number, payment status / paid_at, Xero fields unchanged
  E  preview / PDF / Save as Image show the job date afterwards
  F  compare-and-set: a row changed after the plan is left alone; re-run = nothing to do
  G  rollback restores the old dates
"""

import os
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED",
              "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ[_flag] = "false"

import fitz  # noqa: E402

import auth  # noqa: E402
import database as db  # noqa: E402
import invoice  # noqa: E402
import migrate_invoice_dates_to_move_date as mig  # noqa: E402
from app import app  # noqa: E402

STATE = {}


def _client():
    label = "inv-mig-{0}".format(os.getpid())
    uid = db.create_staff_user(label + str(len(STATE)), auth.hash_password("test"), "Migration Test")
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _booking(move_date, issue, number, **fields):
    bid = db.create_booking(
        "Migration Customer {0}".format(number), "0412000888", "mig@example.com",
        "1 Pickup St, Perth WA 6000", "2 Delivery Rd, Fremantle WA 6160",
        move_date, 2, "migration test", hourly_rate=180.0, callout_fee=90.0, callout_minutes=30,
        gst_enabled=1, start_time="08:00", finish_time="12:00", duration_hours="4",
        payment_status=fields.pop("payment_status", invoice.PAYMENT_STATUS_UNPAID),
        status=fields.pop("status", "Completed"),
    )
    base = {"invoice_number": number, "invoice_issue_date": issue}
    base.update(fields)
    db.update_booking_invoice_fields(bid, base)
    return bid


def _row(bid):
    row = dict(db.get_booking(bid))
    row["extra_charges"] = db.list_extra_charges(bid)
    return row


def _mine(items):
    ids = set(STATE["ids"].values())
    return [i for i in items if i["id"] in ids]


def setup():
    tag = str(os.getpid())[-4:]
    STATE["ids"] = {
        "paid": _booking("2026-10-12", "2026-10-09", "M{0}1".format(tag), payment_status="Paid", paid_at="2026-10-14"),
        "invoiced": _booking("2026-12-04", "2026-12-06", "M{0}2".format(tag), status="Invoiced"),
        "unpaid_due": _booking("2026-11-20", "2026-11-22", "M{0}3".format(tag), invoice_due_date="2026-11-29"),
        "manual": _booking("2026-11-10", "2026-11-12", "M{0}4".format(tag), invoice_issue_date_manual=1),
        "xero": _booking("2026-11-05", "2026-11-07", "M{0}5".format(tag), xero_invoice_id="0f3c1e2a-1111-2222-3333-444455556666", invoice_status="AUTHORISED"),
        "same": _booking("2026-11-01", "2026-11-01", "M{0}6".format(tag)),
        "race": _booking("2026-10-20", "2026-10-18", "M{0}7".format(tag)),
    }
    STATE["before"] = {k: _row(v) for k, v in STATE["ids"].items()}


def test_a_plan_lists_changes():
    result = mig.plan()
    changes = {i["id"]: i for i in _mine(result["changes"])}
    ids = STATE["ids"]
    assert set(changes) == {ids["paid"], ids["invoiced"], ids["unpaid_due"], ids["race"]}, changes.keys()
    assert changes[ids["paid"]]["old_issue_date"] == "2026-10-09" and changes[ids["paid"]]["new_issue_date"] == "2026-10-12"
    assert changes[ids["unpaid_due"]]["new_due_date"] == "2026-11-27"
    assert changes[ids["paid"]]["new_due_date"] == ""  # blank due stays blank (derived)
    return True


def test_b_manual_and_xero_listed_separately():
    result = mig.plan()
    assert [i["id"] for i in _mine(result["skipped_manual"])] == [STATE["ids"]["manual"]]
    xero_items = _mine(result["skipped_xero"])
    assert [i["id"] for i in xero_items] == [STATE["ids"]["xero"]]
    assert xero_items[0]["invoice_status"] == "AUTHORISED"
    included = mig.plan(include_manual=True, include_xero=True)
    ids = {i["id"] for i in _mine(included["changes"])}
    assert STATE["ids"]["manual"] in ids and STATE["ids"]["xero"] in ids
    return True


def test_c_to_f_apply():
    changes = _mine(mig.plan()["changes"])
    # Someone edits the "race" booking after the plan was made → left alone.
    db.update_booking_invoice_fields(STATE["ids"]["race"], {"invoice_issue_date": "2026-10-19"})
    done = mig.apply(changes)
    mig.save_record({"mode": "apply", "at": "test", "changes": changes, "applied_ids": done})
    ids = STATE["ids"]
    assert set(done) == {ids["paid"], ids["invoiced"], ids["unpaid_due"]}, done
    assert _row(ids["race"])["invoice_issue_date"] == "2026-10-19"
    for key in ("paid", "invoiced", "unpaid_due"):
        row, before = _row(ids[key]), STATE["before"][key]
        assert row["invoice_issue_date"] == row["move_date"], key
        for col in ("invoice_number", "hourly_rate", "callout_fee", "callout_minutes", "gst_enabled",
                    "payment_status", "paid_at", "status", "xero_invoice_id", "invoice_status",
                    "receipt_number", "invoice_issue_date_manual"):
            assert row.get(col) == before.get(col), (key, col)
        t0 = invoice.calculate_invoice_totals(invoice.resolve_booking_invoice(before))
        t1 = invoice.calculate_invoice_totals(invoice.resolve_booking_invoice(row))
        assert t0 == t1, key
    assert _row(ids["unpaid_due"])["invoice_due_date"] == "2026-11-27"
    assert not (_row(ids["paid"])["invoice_due_date"] or "")
    assert _row(ids["manual"])["invoice_issue_date"] == "2026-11-12"
    assert _row(ids["xero"])["invoice_issue_date"] == "2026-11-07"
    # Re-run: none of mine left except the raced / skipped ones.
    again = {i["id"] for i in _mine(mig.plan()["changes"])}
    assert again == {ids["race"]}, again
    # Outputs.
    client = _client()
    want = "12 October 2026"
    html = client.get("/bookings/{0}/invoice/preview".format(ids["paid"])).get_data(as_text=True)
    assert "<td>Invoice Date</td><td>{0}</td>".format(want) in html
    pdf = client.get("/bookings/{0}/invoice.pdf".format(ids["paid"])).data
    text = re.sub(r"\s+", " ", "".join(p.get_text() for p in fitz.open(stream=pdf, filetype="pdf")))
    assert want in text and "09 October 2026" not in text
    png = client.get("/bookings/{0}/invoice.png".format(ids["paid"]))
    assert png.status_code == 200 and png.data[:4] == b"\x89PNG"
    return True


def test_g_rollback():
    reverse = [i for i in mig.rollback_changes() if i["id"] in set(STATE["ids"].values())]
    done = mig.apply(reverse)
    mig.save_record({"mode": "rollback", "at": "test", "changes": reverse, "applied_ids": done})
    ids = STATE["ids"]
    assert _row(ids["paid"])["invoice_issue_date"] == "2026-10-09"
    assert _row(ids["unpaid_due"])["invoice_due_date"] == "2026-11-29"
    assert _row(ids["invoiced"])["invoice_issue_date"] == "2026-12-06"
    return True


def main():
    db.init_db()
    setup()
    tests = [test_a_plan_lists_changes, test_b_manual_and_xero_listed_separately, test_c_to_f_apply, test_g_rollback]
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
