#!/usr/bin/env python3
"""E2E tests — Invoice Date defaults to the job date (invoice_dates.py).

  A  invoice created after the job: Invoice Date = job date (not today), due = +7 days
  B  Edit page shows the field; re-save / re-open never goes back to the creation date
  C  typed date is kept (manual), survives re-saves and job date changes
  D  clearing the field / typing the job date = follow the job date again
  E  unissued + not typed: a job date change moves the Invoice Date with it
  F  issued (sent / paid / Invoiced / authorised): never changed automatically; typing still works
  G  same date on preview, PDF, Save as Image (PNG = PDF), Screenshot Mode page, Xero payload
  H  unsaved preview shows the typed date without writing it
  I  price, GST, Invoice Number and payment fields unchanged by a date change
  J  boot sync: upcoming unissued old "created on" dates → job date; past / issued / typed untouched
  K  invalid date → error, nothing saved; other forms (no field) never change the date
  L  Perth timezone for the no-job-date fallback
"""

import os
import re
import sys
from datetime import datetime, timedelta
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
import invoice_dates  # noqa: E402
import services  # noqa: E402
from app import app  # noqa: E402
from integrations import invoice_pdf, xero  # noqa: E402

_counter = 0
PERTH = ZoneInfo("Australia/Perth")


def _today():
    return datetime.now(PERTH).date()


def _iso(days):
    return (_today() + timedelta(days=days)).isoformat()


def _long(iso):
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d %B %Y")


def _client():
    global _counter
    _counter += 1
    label = "inv-date-{0}-{1}".format(os.getpid(), _counter)
    uid = db.create_staff_user(label, auth.hash_password("test"), "Invoice Date Test")
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _booking(move_date, name="Invoice Date Customer"):
    return db.create_booking(
        "{0} {1}".format(name, _counter),
        "0412000777",
        "invdate@example.com",
        "1 Pickup St, Perth WA 6000",
        "2 Delivery Rd, Fremantle WA 6160",
        move_date,
        2,
        "invoice date test",
        hourly_rate=180.0,
        callout_fee=90.0,
        callout_minutes=30,
        gst_enabled=1,
        start_time="08:00",
        finish_time="12:00",
        duration_hours="4",
        payment_status=invoice.PAYMENT_STATUS_UNPAID,
        status="Confirmed",
    )


def _row(bid):
    row = dict(db.get_booking(bid))
    row["extra_charges"] = db.list_extra_charges(bid)
    return row


def _form(bid, **overrides):
    row = dict(db.get_booking(bid))
    shown = invoice_dates.display_issue_date(row)
    base = {
        "customer_name": row["customer_name"],
        "phone": row["phone"],
        "email": row["email"],
        "pickup_address": row["pickup_address"],
        "delivery_address": row["delivery_address"],
        "move_date": row["move_date"],
        "num_movers": str(row["num_movers"]),
        "notes": row["notes"] or "",
        "start_time": row["start_time"],
        "finish_time": row["finish_time"],
        "duration_hours": "",
        "hourly_rate": str(row["hourly_rate"]),
        "callout_minutes": str(row["callout_minutes"] or 0),
        "gst_enabled": "on",
        "payment_status": row["payment_status"] or "Unpaid",
        "invoice_status": row["invoice_status"] or "",
        "status": row["status"] or "Confirmed",
        "crew": "Yasu",
        "work_period_2_enabled": "0",
        "invoice_issue_date": shown,
        "invoice_issue_date_original": shown,
        "action": "save",
        "double_booking_override_confirm": "on",
    }
    base.update(overrides)
    return base


def _save(client, bid, **overrides):
    resp = client.post("/bookings/{0}/edit".format(bid), data=_form(bid, **overrides))
    assert resp.status_code in (200, 302), resp.status_code
    return resp


def _pdf_text(pdf_bytes):
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        return re.sub(r"\s+", " ", "\n".join(page.get_text() for page in doc))
    finally:
        doc.close()


def test_a_created_after_job_uses_job_date():
    client = _client()
    job = _iso(-20)
    bid = _booking(job)
    _save(client, bid)
    row = _row(bid)
    assert (row["invoice_number"] or "").strip(), "number assigned"
    assert row["invoice_issue_date"] == job, row["invoice_issue_date"]
    assert row["invoice_issue_date"] != _today().isoformat()
    assert row["invoice_due_date"] == _iso(-13), row["invoice_due_date"]
    return True


def test_b_edit_page_field_and_resave_keep_date():
    client = _client()
    job = _iso(-15)
    bid = _booking(job)
    _save(client, bid)
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert 'name="invoice_issue_date"' in html and 'value="{0}"'.format(job) in html
    assert "Invoice Date" in html
    for _ in range(2):
        _save(client, bid)
        assert _row(bid)["invoice_issue_date"] == job
    return True


def test_c_typed_date_kept():
    client = _client()
    job = _iso(-10)
    typed = _iso(-3)
    bid = _booking(job)
    _save(client, bid)
    _save(client, bid, invoice_issue_date=typed)
    row = _row(bid)
    assert row["invoice_issue_date"] == typed and int(row["invoice_issue_date_manual"] or 0) == 1
    assert row["invoice_due_date"] == _iso(4)
    _save(client, bid)  # re-save, field unchanged
    assert _row(bid)["invoice_issue_date"] == typed
    _save(client, bid, move_date=_iso(-9))  # job date moves, typed date stays
    assert _row(bid)["invoice_issue_date"] == typed
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert 'value="{0}"'.format(typed) in html
    assert 'data-follow-job-date="0"' in html
    return True


def test_d_clear_or_job_date_follows_again():
    client = _client()
    job = _iso(-8)
    bid = _booking(job)
    _save(client, bid)
    _save(client, bid, invoice_issue_date=_iso(-2))
    _save(client, bid, invoice_issue_date="")
    row = _row(bid)
    assert row["invoice_issue_date"] == job and int(row["invoice_issue_date_manual"] or 0) == 0
    _save(client, bid, invoice_issue_date=_iso(-2))
    _save(client, bid, invoice_issue_date=job)
    row = _row(bid)
    assert row["invoice_issue_date"] == job and int(row["invoice_issue_date_manual"] or 0) == 0
    _save(client, bid, move_date=_iso(-7))  # follows again
    assert _row(bid)["invoice_issue_date"] == _iso(-7)
    return True


def test_e_unissued_follows_job_date_change():
    client = _client()
    bid = _booking(_iso(5))
    _save(client, bid)
    assert _row(bid)["invoice_issue_date"] == _iso(5)
    _save(client, bid, move_date=_iso(9))
    row = _row(bid)
    assert row["invoice_issue_date"] == _iso(9) and row["invoice_due_date"] == _iso(16)
    html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
    assert 'data-follow-job-date="1"' in html
    return True


def test_f_issued_never_auto_changed():
    client = _client()
    old_created = _iso(-1)
    for label, fields in (
        ("sent", {"invoice_sent_at": "2026-12-01T01:00:00Z"}),
        ("authorised", {"invoice_status": "AUTHORISED"}),
        ("paid", {"payment_status": "Paid", "paid_at": "2026-12-01"}),
    ):
        bid = _booking(_iso(10), name="Issued " + label)
        _save(client, bid)
        db.update_booking_invoice_fields(bid, {"invoice_issue_date": old_created})
        if "invoice_sent_at" in fields:
            with db.get_connection() as conn:
                conn.execute("UPDATE bookings SET invoice_sent_at = ? WHERE id = ?", (fields["invoice_sent_at"], bid))
                conn.commit()
        else:
            db.update_booking_invoice_fields(bid, fields)
        _save(client, bid, move_date=_iso(12),
              payment_status=fields.get("payment_status", "Unpaid"),
              invoice_status=fields.get("invoice_status", ""))
        assert _row(bid)["invoice_issue_date"] == old_created, (label, _row(bid)["invoice_issue_date"])
        services.refresh_invoice_after_booking_save(bid)
        assert _row(bid)["invoice_issue_date"] == old_created, label
        html = client.get("/bookings/{0}/edit".format(bid)).get_data(as_text=True)
        assert 'data-follow-job-date="0"' in html, label
    # Typing a date on an issued invoice still works.
    _save(client, bid, invoice_issue_date=_iso(2), payment_status="Paid")
    assert _row(bid)["invoice_issue_date"] == _iso(2)
    return True


def test_g_same_date_everywhere():
    client = _client()
    job = _iso(-12)
    bid = _booking(job)
    _save(client, bid)
    want = _long(job)
    preview = client.get("/bookings/{0}/invoice/preview".format(bid)).get_data(as_text=True)
    assert want in preview, "preview"
    assert "data-screenshot-mode-toggle" in preview  # Screenshot Mode is this same page
    pdf = client.get("/bookings/{0}/invoice.pdf".format(bid))
    assert pdf.status_code == 200 and want in _pdf_text(pdf.data), "pdf"
    row = _row(bid)
    assert invoice_pdf.build_invoice_document(row)["issue_date"] == want
    png = client.get("/bookings/{0}/invoice.png".format(bid))
    assert png.status_code == 200 and png.data[:8] == b"\x89PNG\r\n\x1a\n"
    payload, _totals, _bid, issue, due = xero._draft_invoice_payload(row)
    assert payload["Date"] == job == issue and payload["DueDate"] == _iso(-5) == due
    # Typed date flows the same way.
    _save(client, bid, invoice_issue_date=_iso(-4))
    row = _row(bid)
    preview = client.get("/bookings/{0}/invoice/preview".format(bid)).get_data(as_text=True)
    assert _long(_iso(-4)) in preview and want not in preview
    assert _long(_iso(-4)) in _pdf_text(client.get("/bookings/{0}/invoice.pdf".format(bid)).data)
    assert xero._draft_invoice_payload(row)[0]["Date"] == _iso(-4)
    return True


def test_h_unsaved_preview_shows_typed_date():
    client = _client()
    job = _iso(-6)
    bid = _booking(job)
    _save(client, bid)
    typed = _iso(-1)
    resp = client.post("/bookings/{0}/invoice/preview".format(bid), data=_form(bid, invoice_issue_date=typed))
    html = resp.get_data(as_text=True)
    assert _long(typed) in html
    assert _row(bid)["invoice_issue_date"] == job, "preview must not save"
    png = client.post("/bookings/{0}/invoice.png".format(bid), data=_form(bid, invoice_issue_date=typed))
    assert png.status_code == 200
    assert _row(bid)["invoice_issue_date"] == job
    return True


def test_i_money_and_number_unchanged():
    client = _client()
    bid = _booking(_iso(-30))
    _save(client, bid)
    before = _row(bid)
    totals_before = invoice.calculate_invoice_totals(invoice.resolve_booking_invoice(before))
    _save(client, bid, invoice_issue_date=_iso(-25))
    after = _row(bid)
    totals_after = invoice.calculate_invoice_totals(invoice.resolve_booking_invoice(after))
    for key in ("invoice_number", "hourly_rate", "callout_fee", "callout_minutes", "gst_enabled",
                "payment_status", "paid_at", "payment_method", "xero_invoice_id"):
        assert before.get(key) == after.get(key), key
    for key in ("total", "gst_amount", "subtotal"):
        if key in totals_before:
            assert totals_before[key] == totals_after[key], key
    return True


def test_j_boot_sync():
    client = _client()
    up = _booking(_iso(14), name="Sync upcoming")
    past = _booking(_iso(-14), name="Sync past")
    issued = _booking(_iso(14), name="Sync issued")
    typed = _booking(_iso(14), name="Sync typed")
    for bid in (up, past, issued, typed):
        _save(client, bid)
    created = _iso(-40)
    for bid in (up, past, issued):
        db.update_booking_invoice_fields(bid, {"invoice_issue_date": created, "invoice_due_date": ""})
    db.update_booking_invoice_fields(issued, {"invoice_status": "AUTHORISED"})
    db.update_booking_invoice_fields(typed, {"invoice_issue_date": _iso(3), "invoice_issue_date_manual": 1})
    with db.get_connection() as conn:
        db._sync_upcoming_invoice_issue_dates(conn)
        conn.commit()
        db._sync_upcoming_invoice_issue_dates(conn)  # idempotent
        conn.commit()
    assert _row(up)["invoice_issue_date"] == _iso(14) and _row(up)["invoice_due_date"] == _iso(21)
    assert _row(past)["invoice_issue_date"] == created
    assert _row(issued)["invoice_issue_date"] == created
    assert _row(typed)["invoice_issue_date"] == _iso(3)
    return True


def test_k_invalid_and_other_forms():
    client = _client()
    job = _iso(-5)
    bid = _booking(job)
    _save(client, bid)
    resp = client.post("/bookings/{0}/edit".format(bid), data=_form(bid, invoice_issue_date="2026-02-31", notes="x"))
    assert "Invoice Date must be a valid date" in resp.get_data(as_text=True)
    assert _row(bid)["invoice_issue_date"] == job
    # A form without the Invoice Date field (e.g. update_booking_invoice) keeps a typed date.
    _save(client, bid, invoice_issue_date=_iso(-2))
    form = _form(bid)
    form.pop("invoice_issue_date")
    form.pop("invoice_issue_date_original")
    ok, errors, _msg = services.update_booking_invoice(bid, form)
    assert ok, errors
    assert _row(bid)["invoice_issue_date"] == _iso(-2)
    return True


def test_l_perth_fallback():
    assert invoice_dates.perth_today() == datetime.now(PERTH).date()
    assert invoice_dates.default_issue_date({"move_date": ""}) == datetime.now(PERTH).date().isoformat()
    assert invoice_dates.default_issue_date({"move_date": "2026-11-02"}) == "2026-11-02"
    from datetime import date
    assert invoice_dates.iso_date(date(2026, 11, 2)) == "2026-11-02"  # Postgres date objects
    return True


def main():
    db.init_db()
    tests = [
        test_a_created_after_job_uses_job_date,
        test_b_edit_page_field_and_resave_keep_date,
        test_c_typed_date_kept,
        test_d_clear_or_job_date_follows_again,
        test_e_unissued_follows_job_date_change,
        test_f_issued_never_auto_changed,
        test_g_same_date_everywhere,
        test_h_unsaved_preview_shows_typed_date,
        test_i_money_and_number_unchanged,
        test_j_boot_sync,
        test_k_invalid_and_other_forms,
        test_l_perth_fallback,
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
