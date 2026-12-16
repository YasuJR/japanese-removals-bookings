#!/usr/bin/env python3
"""E2E tests — compact invoice preview, Screenshot Mode, Save as Image, one-page A4 PDF.

  A  preview: compact page, Screenshot Mode / Save as Image buttons, one combined
     payment box that still has every bank detail + Payment Reference
  B  PDF: one A4 page up to 30 lines; more lines continue on page 2, nothing dropped
  C  PDF numbers: Invoice Number, lines, Subtotal, GST, Total, bank details, reference
  D  Save as Image: login required, PNG (high resolution), same numbers as the PDF
  E  unsaved preview: Save as Image re-posts the form, image follows the form, DB unchanged
  F  nothing written: preview / PDF / PNG never change the invoice number, totals or Xero fields
  G  receipt preview keeps its own (non-compact) layout
  H  Screenshot Mode fit maths (node, static/invoice_screenshot.js)
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")

import fitz  # noqa: E402

import auth  # noqa: E402
import database as db  # noqa: E402
import invoice  # noqa: E402
from app import app  # noqa: E402
from integrations import invoice_pdf  # noqa: E402

_counter = 0
LONG_DESC = "Extra item {0}: piano stairs / long carry over 25m, wrapped and protected"


def _login_client():
    global _counter
    _counter += 1
    label = "inv-shot-{0}-{1}".format(os.getpid(), _counter)
    uid = db.create_staff_user(label, auth.hash_password("test"), "Invoice Screenshot Test")
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _booking(lines=0, name="Screenshot Customer", number="7701"):
    bid = db.create_booking(
        name,
        "0412000555",
        "shot@example.com",
        "12 Some Long Street Name, Applecross WA 6153",
        "3/45 Another Avenue, Fremantle WA 6160",
        "2026-12-20",
        2,
        "screenshot test",
        hourly_rate=215.0,
        callout_fee=107.5,
        gst_enabled=1,
        start_time="08:00",
        finish_time="12:00",
        duration_hours="4",
        payment_status=invoice.PAYMENT_STATUS_UNPAID,
    )
    db.update_booking_invoice_fields(bid, {"invoice_number": number, "invoice_status": "AUTHORISED"})
    if lines:
        db.replace_extra_charges(
            bid,
            [{"description": LONG_DESC.format(i + 1), "quantity": 1, "unit_price": 25.0} for i in range(lines)],
        )
    return bid


def _row(bid):
    row = dict(db.get_booking(bid))
    row["extra_charges"] = db.list_extra_charges(bid)
    return row


def _pdf_pages_and_text(pdf_bytes):
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        pages = doc.page_count
        size = (round(doc[0].rect.width), round(doc[0].rect.height))
        text = "\n".join(page.get_text() for page in doc)
    finally:
        doc.close()
    return pages, size, re.sub(r"\s+", " ", text)


def _png_size(png):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    return int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")


def test_a_preview_compact_and_buttons():
    bid = _booking(lines=2)
    html = _login_client().get("/bookings/{0}/invoice/preview".format(bid)).get_data(as_text=True)
    assert 'class="invoice-preview-page invoice-compact"' in html
    assert "data-screenshot-mode-toggle" in html and ">Screenshot Mode<" in html
    assert 'data-save-invoice-image="/bookings/{0}/invoice.png"'.format(bid) in html
    assert ">Save as Image<" in html
    assert "data-screenshot-mode-exit" in html
    assert "invoice_screenshot.js" in html
    # Existing actions kept.
    for kept in ("data-download-invoice-pdf", "data-share-invoice-pdf", "window.print()", "Back to booking"):
        assert kept in html, kept
    # One payment box (Method + Details merged) with every bank detail and the reference.
    assert html.count("invoice-payment-box") == 1
    assert "PAYMENT METHOD" not in html and "PAYMENT DETAILS" not in html
    assert "PAYMENT — BANK TRANSFER" in html
    for label in ("Bank Name:", "Account Name:", "BSB:", "Account Number:", "Payment Reference:"):
        assert label in html, label
    assert "<strong>INV7701</strong>" in html
    assert "Please use the Invoice Number as your bank transfer payment reference." in html
    # Totals.
    for text in ("Subtotal (ex GST)", "GST (10%)", "TOTAL AUD (incl. GST)", "$1,017.50"):
        assert text in html, text
    assert "invoice-image-form" not in html  # GET preview = saved booking, nothing to re-post
    return True


def test_b_pdf_one_page_until_crowded_then_nothing_dropped():
    for lines in (0, 6, 12, 20, 30):
        pages, size, text = _pdf_pages_and_text(invoice_pdf.generate_invoice_pdf(_row(_booking(lines=lines))))
        assert pages == 1, "{0} lines -> {1} pages".format(lines, pages)
        assert size == (595, 842), size  # A4 portrait
    pages, _size, text = _pdf_pages_and_text(invoice_pdf.generate_invoice_pdf(_row(_booking(lines=60))))
    assert pages >= 2
    for i in range(60):
        assert "Extra item {0}:".format(i + 1) in text, i + 1
    assert "Payment Reference" in text and "TOTAL AUD" in text
    return True


def test_c_pdf_numbers_and_bank_details():
    bid = _booking(lines=3, number="7702")
    row = _row(bid)
    doc = invoice_pdf.build_invoice_document(row)
    _pages, _size, text = _pdf_pages_and_text(invoice_pdf.generate_invoice_pdf(row))
    assert "TAX INVOICE" in text
    assert "INV7702" in text
    totals = doc["totals"]
    for value in (totals["subtotal"], totals["gst_amount"], totals["total"]):
        assert invoice.format_aud(value) in text, value
    assert invoice.format_aud(totals["total"]) == "$1,042.50"
    for key in ("bank_name", "account_name", "bsb", "account_number"):
        assert doc["bank"][key] and doc["bank"][key] in text, key
    assert "Payment Reference" in text
    assert "Please use the Invoice Number as your bank transfer payment reference." in text
    assert "Moving Labour" in text and "Callout fee (30 min)" in text
    return True


def test_d_save_as_image_png():
    bid = _booking(lines=4, number="7703")
    anon = app.test_client().get("/bookings/{0}/invoice.png".format(bid))
    assert anon.status_code in (301, 302) and "/login" in anon.headers.get("Location", "")
    resp = _login_client().get("/bookings/{0}/invoice.png".format(bid))
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert "invoice-INV7703.png" in resp.headers.get("Content-Disposition", "")
    assert "no-store" in resp.headers.get("Cache-Control", "")
    width, height = _png_size(resp.data)
    assert width >= 1700, width  # 3x A4 width = 1785 px: sharp enough to zoom on a phone
    assert 400 < height <= 2526, height  # trimmed below the footer, never taller than A4
    assert _login_client().get("/bookings/99999999/invoice.png").status_code in (301, 302)
    return True


def _edit_form(bid, **overrides):
    row = dict(db.get_booking(bid))
    form = {
        "customer_name": row["customer_name"],
        "phone": row["phone"],
        "email": row["email"],
        "pickup_address": row["pickup_address"],
        "delivery_address": row["delivery_address"],
        "move_date": row["move_date"],
        "num_movers": str(row["num_movers"]),
        "notes": row["notes"] or "",
        "start_time": "08:00",
        "finish_time": "12:00",
        "duration_hours": "4",
        "hourly_rate": "215",
        "callout_minutes": "30",
        "callout_fee": "107.5",
        "gst_enabled": "on",
        "payment_status": row["payment_status"] or "Unpaid",
        "invoice_status": row["invoice_status"] or "",
        "status": "Confirmed",
        "crew": "Yasu",
    }
    form.update(overrides)
    return form


def test_e_unsaved_preview_image_follows_form():
    bid = _booking(lines=0, number="7704", name="Saved Image Customer")
    before = dict(db.get_booking(bid))
    client = _login_client()
    form = _edit_form(bid, customer_name="Unsaved Image Customer", hourly_rate="300")
    html = client.post("/bookings/{0}/invoice/preview".format(bid), data=form).get_data(as_text=True)
    assert "Unsaved Image Customer" in html
    assert 'id="invoice-image-form"' in html
    assert '<input type="hidden" name="customer_name" value="Unsaved Image Customer">' in html
    assert '<input type="hidden" name="hourly_rate" value="300">' in html
    posted = client.post("/bookings/{0}/invoice.png".format(bid), data=form)
    saved = client.get("/bookings/{0}/invoice.png".format(bid))
    assert posted.status_code == 200 and posted.mimetype == "image/png"
    assert posted.data != saved.data  # the image shows the unsaved form, not the saved booking
    after = dict(db.get_booking(bid))
    for key in ("customer_name", "hourly_rate", "invoice_number", "callout_fee"):
        assert after[key] == before[key], key
    return True


def test_f_views_never_change_invoice_data():
    bid = _booking(lines=2, number="7705")
    keys = (
        "invoice_number", "invoice_status", "hourly_rate", "callout_fee", "callout_minutes",
        "gst_enabled", "payment_status", "xero_invoice_id", "xero_payment_id",
        "invoice_bank_account_name", "invoice_bank_bsb", "invoice_bank_account",
    )
    client = _login_client()
    client.get("/bookings/{0}/invoice/preview".format(bid))  # first view prepares the pay link (as before)
    before = dict(db.get_booking(bid))
    charges_before = db.list_extra_charges(bid)
    for path in ("/bookings/{0}/invoice/preview", "/bookings/{0}/invoice.pdf", "/bookings/{0}/invoice.png"):
        assert client.get(path.format(bid)).status_code == 200, path
    after = dict(db.get_booking(bid))
    for key in keys:
        assert after.get(key) == before.get(key), key
    assert db.list_extra_charges(bid) == charges_before
    return True


def test_g_receipt_keeps_its_layout():
    from datetime import date

    import receipts

    bid = _booking(lines=1, number="7706")
    client = _login_client()
    resp = client.post("/bookings/{0}/edit".format(bid), data={"action": "mark_paid", "payment_method": "Bank Transfer"})
    assert resp.status_code == 302
    ok, msg = receipts.issue(bid, method="Bank Transfer", paid_on=date.today().isoformat())
    assert ok, msg
    html = client.get("/bookings/{0}/receipt/preview".format(bid)).get_data(as_text=True)
    assert "RECEIPT" in html
    assert "invoice-compact" not in html
    assert "Screenshot Mode" not in html
    return True


def test_h_screenshot_fit_maths():
    node = shutil.which("node")
    if not node:
        print("  (node not installed — fit maths skipped)")
        return True
    script = r"""
const s = require(process.argv[1]);
// iPhone 14 (390 x 664): a short invoice uses the screen width; a long one picks
// the layout width that gives the biggest text, never cut.
const shortFit = s.bestFit(390, 664, (w) => w === 390 ? 600 : 520);
if (shortFit.width !== 390 || shortFit.scale !== 1) throw new Error('short ' + JSON.stringify(shortFit));
const tall = (w) => ({390: 1500, 430: 1380, 520: 1180, 640: 1000, 794: 900}[w]);
const longFit = s.bestFit(390, 664, tall);
const expect = Math.min(390 / 640, 664 / 1000);
if (longFit.width !== 640 || Math.abs(longFit.scale - expect) > 1e-9) throw new Error('long ' + JSON.stringify(longFit));
if (longFit.height * longFit.scale > 664 + 0.01 || longFit.width * longFit.scale > 390 + 0.01) throw new Error('overflow');
// Desktop: never enlarged beyond 100%.
const pc = s.bestFit(1366, 900, () => 600);
if (pc.scale !== 1) throw new Error('pc ' + JSON.stringify(pc));
console.log('ok');
"""
    out = subprocess.run(
        [node, "-e", script, str(ROOT / "static" / "invoice_screenshot.js")],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0 and "ok" in out.stdout, out.stderr or out.stdout
    return True


def main():
    db.init_db()
    tests = [
        test_a_preview_compact_and_buttons,
        test_b_pdf_one_page_until_crowded_then_nothing_dropped,
        test_c_pdf_numbers_and_bank_details,
        test_d_save_as_image_png,
        test_e_unsaved_preview_image_follows_form,
        test_f_views_never_change_invoice_data,
        test_g_receipt_keeps_its_layout,
        test_h_screenshot_fit_maths,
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
            print("FAIL:", test.__name__, "—", repr(exc))
    print("\n{0}/{1} passed".format(passed, len(tests)))
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
