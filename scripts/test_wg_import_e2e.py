#!/usr/bin/env python3
"""E2E — WG Day form + photo / PDF import (wg_import.py → one WG Day with stops).

  A  one manual stop → one WG Day saved
  B  four manual stops → one WG Day booking with 4 stops
  C  ten stops → page and Save WG Day handle them (one booking)
  D  crew: set once for the day; one <label for> per person, checkbox + name together
  E  image with 4 orders → Analyse gives one WG Day: date, crew, 4 stops (Claude vision mocked)
  F  multi-page PDF with several orders per page → every stop read (text PDF, no AI)
  G  products keep their line breaks (import → form → stop)
  H  unclear fields → yellow warnings (time, address, phone, crew, payment, date)
  I  Analyse never creates a booking
  J  Save after Analyse → WG Day on Calendar / Staff Portal / WG Outstanding
Plus: upload checks (type, signature, size, executable), shared day heading → the day's
date, "YASU $320" → 320 + YASU, REX lists kept, duplicate warning on import.
"""

import io
import json
import os
import random
import re
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED", "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ.setdefault(_flag, "false")

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from werkzeug.datastructures import MultiDict

import auth
import calendar_data
import dashboard_data
import database as db
import wg_import
import wg_jobs
import wg_orders
from app import app
from dashboard_data import perth_today

_n = 0
_rng = random.Random()
PRODUCTS = ["1 x Atlantis Skorpio 720", "1 x Atlantis Lotus 800", "1 x Landare Correa 760", "1 x Litestone Table Grove"]


def _tag():
    global _n
    _n += 1
    return "{0}-{1}".format(os.getpid(), _n)


def _client():
    db.init_db()
    label = "wgimp-{0}".format(_tag())
    uid = db.create_staff_user(label, auth.hash_password("t"), "WG Import", is_admin=1)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _crew(prefix):
    db.init_db()
    name = prefix + "".join(_rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(6))
    return db.create_crew_member(name, role="Mover", active=1), name


def _truck():
    name = "WGImpTruck-{0}".format(_tag())
    db.create_truck(name)
    return name


def _rex():
    return "REX {0}".format(_rng.randint(100000, 999999))


def _wg_day_rows(day_iso):
    return [dict(r) for r in db.list_by_date(day_iso) if wg_jobs.is_wg_day(dict(r))]


def _stops_named(prefix):
    with db.get_connection() as conn:
        rows = conn.execute("SELECT * FROM wg_stops WHERE customer LIKE ?", (prefix + "%",)).fetchall()
    return [dict(r) for r in rows]


def _free_day(near=False):
    """A date without a WG Day yet; near = within a few weeks (headings without a year)."""
    while True:
        day = perth_today() + timedelta(days=_rng.randint(1, 25) if near else _rng.randint(400, 4000))
        if wg_orders.find_day(day.isoformat()) is None:
            return day


def _post_day(client, day_iso, stops, crew=(), truck="", **extra):
    payload = [("day", day_iso), ("move_date", day_iso), ("truck", truck)] + [("crew", c) for c in crew]
    payload += list(extra.items())
    for n, stop in enumerate(stops):
        payload += [("stops-{0}-{1}".format(n, k), v) for k, v in stop.items()]
    return client.post("/wg-orders", data=MultiDict(payload), follow_redirects=True)


def _manual(name, start, finish):
    return {"customer": name, "start_time": start, "finish_time": finish,
            "address": "{0} Test Rd, Duncraig".format(_rng.randint(1, 99999)), "phone": "0488 998 688",
            "payment_amount": "320", "payment_type": "COD", "reference": _rex(), "products": "1 x Chair", "notes": ""}


def _wg_pdf(pages):
    """A text PDF; pages = list of lists of lines."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    for lines in pages:
        y = 800
        for line in lines:
            pdf.drawString(40, y, line)
            y -= 14
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


def _order_lines(label, name, time, address, phone, payment, ready, products=PRODUCTS, notes="Parking at front"):
    lines = [label, "Name: " + name, "Products:"] + list(products)
    lines += ["Date/Time: " + time, "Address: " + address, "Phone: " + phone, "Payment: " + payment, "Ready: " + ready, "Notes: " + notes, ""]
    return lines


def _upload(client, filename, data, day_iso=""):
    return client.post(
        "/wg-orders/import",
        data={"day": day_iso, "file": (io.BytesIO(data), filename)},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def _cards(html, imported_only=True):
    cls = r"wg-order wg-stop wg-order-imported" if imported_only else r"wg-order wg-stop[^\"]*"
    form = html.split('id="wg-stop-template"')[0]
    return re.findall(r'<fieldset class="{0}" data-wg-stop>(.*?)</fieldset>'.format(cls), form, re.S)


def _value(card, field):
    m = re.search(r'name="stops-\d+-{0}"[^>]*value="([^"]*)"'.format(field), card)
    if m:
        return m.group(1)
    m = re.search(r'name="stops-\d+-{0}"[^>]*>(.*?)</textarea>'.format(field), card, re.S)
    return m.group(1) if m else None


def _day_value(html, field):
    m = re.search(r'name="{0}" value="([^"]*)"'.format(field), html)
    return m.group(1) if m else None


def _checked_crew(html):
    return re.findall(r'name="crew" value="([^"]+)" checked', html)


STOP_FIELDS = ("customer", "start_time", "finish_time", "address", "phone", "payment_amount", "payment_type",
               "reference", "products", "notes")


class _FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _mock_ai(orders, date_text="", unreadable=""):
    """Replace the Claude call with a canned answer; returns the list of captured requests."""
    captured = []

    def fake_urlopen(req, timeout=None):
        captured.append(json.loads(req.data.decode("utf-8")))
        text = json.dumps({"date_text": date_text, "orders": orders, "unreadable": unreadable})
        return _FakeResponse({"content": [{"type": "text", "text": "```json\n" + text + "\n```"}]})

    wg_import.urllib.request.urlopen = fake_urlopen
    os.environ["ANTHROPIC_API_KEY"] = "test-key-not-real"
    return captured


def _unmock_ai():
    wg_import.urllib.request.urlopen = _REAL_URLOPEN
    os.environ.pop("ANTHROPIC_API_KEY", None)


import urllib.request as _ur  # noqa: E402

_REAL_URLOPEN = _ur.urlopen
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_case_a_one_manual_stop():
    client = _client()
    day = _free_day().isoformat()
    name = "ImpA " + _tag()
    resp = _post_day(client, day, [_manual(name, "10:00", "11:30")], truck=_truck())
    assert "Saved the WG Day" in resp.get_data(as_text=True)
    assert len(_wg_day_rows(day)) == 1 and len(_stops_named(name)) == 1
    return True


def test_case_b_four_manual_stops_one_booking():
    client = _client()
    day = _free_day().isoformat()
    tag = _tag()
    stops = [_manual("ImpB{0} {1}".format(i, tag), s, f)
             for i, (s, f) in enumerate([("10:00", "11:30"), ("11:30", "13:30"), ("12:00", "13:30"), ("13:00", "15:00")], 1)]
    resp = _post_day(client, day, stops, truck=_truck())
    assert "Saved the WG Day" in resp.get_data(as_text=True) and "4 stops" in resp.get_data(as_text=True)
    rows = _wg_day_rows(day)
    assert len(rows) == 1 and int(rows[0]["wg_stop_count"]) == 4
    assert [s["customer"] for s in db.list_wg_stops(rows[0]["id"])] == ["ImpB{0} {1}".format(i, tag) for i in range(1, 5)]
    return True


def test_case_c_ten_stops():
    client = _client()
    day = _free_day().isoformat()
    tag = _tag()
    stops = [_manual("ImpC{0:02d} {1}".format(i, tag), "{0:02d}:00".format(7 + i), "{0:02d}:30".format(7 + i)) for i in range(10)]
    resp = _post_day(client, day, stops, truck=_truck())
    assert "10 stops" in resp.get_data(as_text=True)
    rows = _wg_day_rows(day)
    assert len(rows) == 1
    assert [s["customer"] for s in db.list_wg_stops(rows[0]["id"])] == ["ImpC{0:02d} {1}".format(i, tag) for i in range(10)]
    page = client.get("/wg-orders?date=" + day).get_data(as_text=True)
    assert 'id="wg-stop-add"' in page and 'id="wg-stop-template"' in page and 'id="wg-stop-count"' in page
    assert len(_cards(page, imported_only=False)) == 10
    assert "Remove Order" not in page and "Copy previous" not in page
    return True


def test_case_d_crew_labels():
    client = _client()
    _crew("Katsu")
    html = client.get("/wg-orders?date=" + _free_day().isoformat()).get_data(as_text=True)
    options = re.findall(r'<label class="wg-crew-option" for="([^"]+)">\s*<input type="checkbox" id="([^"]+)" name="crew" value="([^"]+)"[^>]*>\s*<span>([^<]+)</span>', html)
    assert options, "crew options missing"
    for label_for, input_id, value, text in options:
        assert label_for == input_id and value == text
    assert html.count('data-wg-crew') == 1, "one crew block for the whole day"
    css = (ROOT / "static" / "style.css").read_text()
    assert '.wg-order-grid input:not([type="checkbox"])' in css
    assert re.search(r"\.wg-crew-option \{[^}]*flex-direction: row;[^}]*align-items: center;", css, re.S)
    return True


def test_case_e_image_four_orders_ai_mocked():
    client = _client()
    _, yasu = _crew("Yasu")
    day = _free_day(near=True)
    heading = day.strftime("%A ") + str(day.day) + "th " + day.strftime("%B")
    tag = _tag()
    rex = [_rex() for _ in range(4)]
    orders = [
        {"crew_hint": yasu, "customer": "Jacob Carmody " + tag, "products": "\n".join(PRODUCTS[:3]), "time": "10–11:30",
         "address": "15 Cassinia Rd, Duncraig", "phone": "0488 998 688", "payment": "YASU $320", "reference": rex[0], "notes": "Deliver, install and RR.", "uncertain": []},
        {"crew_hint": yasu, "customer": "Paul Dever " + tag, "products": "1 x Chair", "time": "11:30–1:30",
         "address": "7 Canning Hwy, East Fremantle", "phone": "0400 111 222", "payment": "$330 CONFIRMED", "reference": rex[1], "notes": "", "uncertain": []},
        {"crew_hint": yasu, "customer": "John Webb " + tag, "products": "1 x Table", "time": "12:00–1:30",
         "address": "3 Webb St, Perth", "phone": "0400 333 444", "payment": "$220 COD", "reference": rex[2] + " AND " + rex[3], "notes": "", "uncertain": []},
        {"crew_hint": yasu, "customer": "Jamie Dodd " + tag, "products": "1 x Bench", "time": "1:00–3:00",
         "address": "9 Dodd Ave, Wembley", "phone": "0400 555 666", "payment": "$440 COD", "reference": _rex(), "notes": "", "uncertain": []},
    ]
    captured = _mock_ai(orders, date_text=heading)
    try:
        before = len(db.list_by_date(day.isoformat()))
        resp = _upload(client, "wg-run.png", PNG)
    finally:
        _unmock_ai()
    html = resp.get_data(as_text=True)
    assert "4 stops found" in html, re.findall(r"stops? found[^<]*|No WG[^<]*", html)[:3]
    assert captured and captured[0]["messages"][0]["content"][0]["type"] == "image"
    assert captured[0]["messages"][0]["content"][0]["source"]["media_type"] == "image/png"
    # One WG Day: the heading's date, Yasu once for the day, 4 stops
    assert _day_value(html, "move_date") == day.isoformat(), "day heading → the WG Day's date"
    assert _checked_crew(html) == [yasu]
    cards = _cards(html)
    assert len(cards) == 4
    assert [_value(c, "customer") for c in cards] == [o["customer"] for o in orders]
    assert [(_value(c, "start_time"), _value(c, "finish_time")) for c in cards] == [
        ("10:00", "11:30"), ("11:30", "13:30"), ("12:00", "13:30"), ("13:00", "15:00")]
    assert [(_value(c, "payment_amount"), _value(c, "payment_type")) for c in cards] == [
        ("320", "YASU"), ("330", "Confirmed"), ("220", "COD"), ("440", "COD")]
    assert _value(cards[2], "reference") == rex[2] + " AND " + rex[3]
    assert "Time read as PM" in cards[3]
    assert len(db.list_by_date(day.isoformat())) == before, "Analyse never saves"
    return True


def test_case_f_multi_page_pdf_text():
    client = _client()
    _, yasu = _crew("Yasu")
    day = _free_day(near=True)
    heading = day.strftime("%A ") + str(day.day) + "th " + day.strftime("%B")
    tag = _tag()
    page1 = [heading, yasu.upper(), ""]
    page1 += _order_lines(yasu + " 1", "PdfOne " + tag, "10-11:30", "15 Cassinia Rd, Duncraig", "0488 998 688", "YASU $320", _rex())
    page1 += _order_lines(yasu + " 2", "PdfTwo " + tag, "11:30-1:30", "7 Canning Hwy, East Fremantle", "0400 111 222", "$330 CONFIRMED", _rex())
    page2 = _order_lines(yasu + " 3", "PdfThree " + tag, "12:00-1:30", "3 Webb St, Perth", "0400 333 444", "$220 COD", "REX 1649 AND REX 2359")
    page2 += _order_lines(yasu + " 4", "PdfFour " + tag, "1:00-3:00", "9 Dodd Ave, Wembley", "0400 555 666", "$440 COD", _rex())
    page3 = _order_lines(yasu + " 5", "PdfFive " + tag, "2-4", "21 Five St, Hillarys", "0400 777 888", "$100 COD", _rex())
    os.environ.pop("ANTHROPIC_API_KEY", None)
    resp = _upload(client, "WG orders.pdf", _wg_pdf([page1, page2, page3]))
    html = resp.get_data(as_text=True)
    assert "5 stops found" in html, re.findall(r"No WG[^<]*|stops? found[^<]*|not set up[^<]*", html)
    assert "3 pages" in html and "WG_orders.pdf" in html, "filename sanitised"
    cards = _cards(html)
    assert [_value(c, "customer") for c in cards] == ["Pdf{0} {1}".format(w, tag) for w in ("One", "Two", "Three", "Four", "Five")]
    assert _day_value(html, "move_date") == day.isoformat() and _checked_crew(html) == [yasu]
    assert _value(cards[2], "reference") == "REX 1649 AND REX 2359"
    assert _value(cards[0], "products") == "\n".join(PRODUCTS)
    return True


def _form_stops(html):
    return [{k: _value(c, k) or "" for k in STOP_FIELDS} for c in _cards(html, imported_only=False)]


def test_case_g_products_line_breaks_through_save():
    client = _client()
    day = _free_day()
    tag = _tag()
    lines = _order_lines("Order 1", "Lines " + tag, "9-10", "5 Line St, Perth", "0400 000 111", "$50 COD", _rex())
    lines = [day.strftime("%A ") + str(day.day) + " " + day.strftime("%B %Y")] + lines
    html = _upload(client, "lines.pdf", _wg_pdf([lines])).get_data(as_text=True)
    assert _value(_cards(html)[0], "products") == "\n".join(PRODUCTS)
    resp = _post_day(client, _day_value(html, "move_date"), _form_stops(html), truck=_truck())
    assert "Saved the WG Day" in resp.get_data(as_text=True)
    saved = _stops_named("Lines " + tag)[0]
    assert saved["products"] == "\n".join(PRODUCTS) and saved["payment_type"] == "COD"
    return True


def test_case_h_unclear_fields_warn():
    client = _client()
    orders = [{"crew_hint": "Someone", "customer": "Blurry " + _tag(), "products": "1 x ???", "time": "about lunch",
               "address": "Duncraig", "phone": "0488 99", "payment": "COD", "reference": "", "notes": "",
               "uncertain": ["address", "products"]}]
    day_iso = _free_day().isoformat()
    _mock_ai(orders, date_text="")
    try:
        html = _upload(client, "photo.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 64, day_iso=day_iso).get_data(as_text=True)
    finally:
        _unmock_ai()
    card = _cards(html)[0]
    for msg in ("Time unclear", "Address may need review", "Phone number uncertain", "Payment unclear", "Products may need review"):
        assert msg in card, msg
    head = html.split('id="wg-stop-rows"')[0]
    assert "Crew “Someone” not found" in head and "Date unclear" in head
    assert card.count("wg-field-warn") >= 4
    assert _value(card, "start_time") == "" and _day_value(html, "move_date") == day_iso
    assert "need checking (yellow)" in html
    return True


def test_case_i_analyse_does_not_create_bookings():
    client = _client()
    tag = _tag()
    before = len(_stops_named("NoSave"))
    pdf = _wg_pdf([_order_lines("Order 1", "NoSave " + tag, "9-10", "5 Save St, Perth", "0400 000 111", "$50 COD", _rex())])
    html = _upload(client, "nosave.pdf", pdf, day_iso=_free_day().isoformat()).get_data(as_text=True)
    assert "NoSave " + tag in html and "Not saved yet" in html
    assert len(_stops_named("NoSave")) == before
    return True


def test_case_j_save_after_import_everywhere():
    client = _client()
    crew_id, yasu = _crew("Yasu")
    day = _free_day()
    tag = _tag()
    truck = _truck()
    pdf = _wg_pdf([[day.strftime("%A ") + str(day.day) + " " + day.strftime("%B %Y"), yasu.upper()]
                   + _order_lines(yasu + " 1", "Flow " + tag, "8-9", "{0} Flow St, Perth".format(_rng.randint(1, 99999)), "0400 000 111", "YASU $320", _rex())])
    html = _upload(client, "flow.pdf", pdf).get_data(as_text=True)
    resp = _post_day(client, _day_value(html, "move_date"), _form_stops(html), crew=_checked_crew(html), truck=truck)
    assert "Saved the WG Day" in resp.get_data(as_text=True)
    saved = _wg_day_rows(day.isoformat())[0]
    stop = db.list_wg_stops(saved["id"])[0]
    assert stop["payment_type"] == "YASU" and float(stop["payment_amount"]) == 320 and saved["crew"] == yasu
    assert calendar_data.calendar_event(saved)["is_wg_day"]
    url = "/staff?staff_id={0}&range=calendar&cal_view=month&year={1}&month={2}".format(crew_id, day.year, day.month)
    staff = app.test_client().get(url).get_data(as_text=True)
    assert '/staff/wg/{0}"'.format(saved["id"]) in staff and "Flow " + tag not in staff
    sheet = app.test_client().get("/staff/wg/{0}".format(saved["id"])).get_data(as_text=True)
    assert "Flow " + tag in sheet and "$320 · YASU" in sheet
    # WG Outstanding: once the date has passed and it is unpaid → WG section, not REGULAR UNPAID
    after = (day + timedelta(days=1)).isoformat()
    assert dashboard_data.dashboard_section_group(saved, after) == dashboard_data.SECTION_WG_UNPAID
    return True


def test_upload_checks_and_duplicates():
    client = _client()
    bad = [
        ("run.exe", b"MZ\x90\x00" + b"\x00" * 32, "Only JPG, JPEG, PNG or PDF"),
        ("fake.png", b"%PDF-1.4 not a png", "doesn't match its type"),
        ("empty.pdf", b"", "The file is empty"),
        ("script.pdf.sh", b"#!/bin/sh", "Only JPG, JPEG, PNG or PDF"),
    ]
    for name, data, msg in bad:
        import html as html_mod

        page = html_mod.unescape(_upload(client, name, data).get_data(as_text=True))
        assert msg in page, (name, msg)
    try:
        wg_import.check_upload("big.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * (wg_import.MAX_UPLOAD_BYTES + 1))
        raise AssertionError("size limit not enforced")
    except wg_import.ImportError_ as exc:
        assert "too large" in str(exc)
    # Image without an API key → clear message, nothing saved
    os.environ.pop("ANTHROPIC_API_KEY", None)
    html = _upload(client, "photo.png", PNG).get_data(as_text=True)
    assert "not set up yet" in html
    # A stop already on that date's WG Day → the imported copy is flagged; saved stops come first
    future = _free_day()
    day = future.isoformat()
    rex = _rex()
    existing = _manual("DupImp " + _tag(), "10:00", "11:00")
    existing["reference"] = rex
    _post_day(client, day, [existing], truck=_truck())
    heading = future.strftime("%A ") + str(future.day) + future.strftime(" %B %Y")
    pdf = _wg_pdf([[heading] + _order_lines("Order 1", "Someone Else " + _tag(), "12-1", "1 Other St, Perth", "0400 000 111", "$50 COD", rex)])
    html = _upload(client, "dup.pdf", pdf).get_data(as_text=True)
    assert "Possible duplicate" in html and "same REX" in html and "added after the 1 saved stop" in html
    assert len(_cards(html, imported_only=False)) == 2 and _value(_cards(html, imported_only=False)[0], "customer") == existing["customer"]
    return True


def test_case_k_analyse_without_times_saves_blank():
    """A WG sheet with no times (TBC) → Analyse leaves the times blank (no made-up time), warns,
    and "Save WG Day" saves every stop with blank times."""
    client = _client()
    tag = _tag()
    orders = [{"crew_hint": "", "customer": "No Time {0} {1}".format(i, tag), "products": "1 x Table", "time": "",
               "address": "{0} Tbc St, Duncraig WA".format(i), "phone": "0400 000 11{0}".format(i), "payment": "$50 COD",
               "reference": _rex(), "notes": "Time TBC by WG", "uncertain": []} for i in range(1, 4)]
    orders.insert(1, {"crew_hint": "", "customer": "Has Time " + tag, "products": "1 x Chair", "time": "9-10",
                      "address": "8 Timed St, Duncraig WA", "phone": "0400 000 120", "payment": "$40 COD",
                      "reference": _rex(), "notes": "", "uncertain": []})
    day_iso = _free_day().isoformat()
    _mock_ai(orders)
    try:
        html = _upload(client, "sheet.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 64, day_iso=day_iso).get_data(as_text=True)
    finally:
        _unmock_ai()
    cards = _cards(html)
    assert len(cards) == 4, len(cards)
    blank = [c for c in cards if "No Time" in c]
    assert all(_value(c, "start_time") in ("", None) and _value(c, "finish_time") in ("", None) for c in blank)
    assert all("No time on the sheet" in c for c in blank)
    resp = _post_day(client, _day_value(html, "move_date"), _form_stops(html), truck=_truck())
    page = resp.get_data(as_text=True)
    assert "Saved the WG Day" in page and "4 stops" in page, re.findall(r'flash[^>]*>([^<]*)', page)[:5]
    saved = _stops_named("No Time ")
    mine = [s for s in saved if s["customer"].endswith(tag)]
    assert len(mine) == 3 and all(not s["start_time"] and not s["finish_time"] for s in mine)
    return True


# The 4 Dec 2026 WG sheet ("FRIDAYS DELIVERIES YASU.png"), anonymised: same 6 boxes, same layout
# (top row left → right, then bottom row) and the same traps, but no real customer data (the repo is
# public). Box 1's notes mention box 3's REX; box 2 has no time and no payment; box 3 has a time
# *request* ("prefer morning" + "before 2pm") and $380 COD.
DEC4_BOXES = [
    {"crew_hint": "Yasu", "customer": "WG SHOW ROOM",
     "products": "1 x Amara Table on showroom floor for Testvic delivery, and bring up a Circa Table 1500 weathered cement to replace it",
     "time": "START AT WAREHOUSE 9AM", "address": "", "phone": "", "payment": "", "reference": "",
     "notes": "BRING CIRCA TABLE TO SHOWROOM AND COLLECT AMARA FROM SHOWROOM FOR YOUR DELIVERY REX 9513 TESTVIC"},
    {"crew_hint": "YASU", "customer": "GPT TESTGROUP",
     "products": "8 X Aqua Mix Sealers Choice\n1 X Pietro Pebble 760x640x380mm H Raw Slate\n12 X Dune Side Chair Brique\n3 x Litestone Grove Table 1200dia x 750mm H 70mm Top Tapered Base White",
     "time": "", "address": "West Deck Testfield Shopping Centre", "phone": "0400 725 001 Maintenance Team",
     "payment": "", "reference": "REX 9300", "notes": "Deliver to West Deck - team will meet you"},
    {"crew_hint": "YASU", "customer": "ALEXANDRA TESTVIC",
     "products": "1 x Litestone Amara Table 1500dia x 750mm H 70mm Weathered Cement\n1 x Aqua Mix Sealers Choice Gold 473mm S/S\n6 x Dune Side Moss 310\n6 x Cushion Dune Side CANVAS ASH S/S",
     "time": "PREFER MORNING HAS TO BE BEFORE 2PM", "address": "35 Testhouse Pde Mindarie", "phone": "0400 910 002",
     "payment": "$380 COD", "reference": "REX 9513", "notes": "No steps good access through to rear courtyard, install and RR"},
    {"crew_hint": "Yasu", "customer": "VERONICA TESTWARDS",
     "products": "1 x Litestone Mason Dining Table 2400x1000x750mm H Weathered Cement 143kg - 310\n3 x Dune Side chair White - 310",
     "time": "", "address": "126 Testson rd Subiaco", "phone": "0400 416 003", "payment": "$ 330.00 COD",
     "reference": "REX 9874", "notes": "Laneway parking, straight through garage onto deck area\nInstall and RR"},
    {"crew_hint": "YASU", "customer": "MARK TESTMER",
     "products": "1 x Serralunga Pine Beach Sofa 1800x800x760mm H White 36Kgs - Matts Office",
     "time": "", "address": "37 Testina Way City Beach", "phone": "0400 976 004", "payment": "$220 COD",
     "reference": "REX 9530", "notes": "Just deliver to front no install"},
    {"crew_hint": "YASU", "customer": "CBC TESTMANTLE",
     "products": "4 x Litestone Bench Rhodes 2000 x 400 x 450 W/C - 310",
     "time": "", "address": "Test School - 51 Testen St Fremantle", "phone": "9336 0005 - Mark Testchini",
     "payment": "YASU QUOTING $330", "reference": "REX 9299", "notes": "Deliver, install RR. Customer advising of placement"},
]
DEC4_ORDER = ["WG SHOW ROOM", "GPT TESTGROUP", "ALEXANDRA TESTVIC", "VERONICA TESTWARDS", "MARK TESTMER", "CBC TESTMANTLE"]


def test_case_l_dec4_sheet_boxes_through_run_sheet():
    """4 Dec sheet: Analyse → form → save → Run Sheet → PDF keep all 6 boxes in sheet order, box 2 stays
    blank (no time / payment borrowed from box 3), box 3's time request is kept word for word and does
    not become a 2:00 PM start, box 1 keeps its REX note (not merged with box 3)."""
    import fitz

    client = _client()
    tag = _tag()
    boxes = [dict(b, customer=b["customer"] + " " + tag) for b in DEC4_BOXES]
    free = _free_day()
    day_iso = free.isoformat()
    # Same heading style as the sheet ("Friday 4TH DECEMBER") but a free date, so runs never collide.
    _mock_ai(boxes, date_text=free.strftime("%A ") + str(free.day) + "TH " + free.strftime("%B %Y").upper())
    try:
        html = _upload(client, "FRIDAYS DELIVERIES.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, day_iso=day_iso).get_data(as_text=True)
    finally:
        _unmock_ai()
    cards = _cards(html)
    names = [n + " " + tag for n in DEC4_ORDER]
    assert _day_value(html, "move_date") == day_iso, _day_value(html, "move_date")
    # 1) Analyse result (what the office sees before saving)
    assert [_value(c, "customer") for c in cards] == names, [_value(c, "customer") for c in cards]
    c1, c2, c3 = cards[0], cards[1], cards[2]
    assert _value(c1, "start_time") == "09:00" and not _value(c1, "reference")
    assert "REX 9513 TESTVIC" in (_value(c1, "notes") or "")
    for field in ("start_time", "finish_time", "payment_amount"):
        assert not _value(c2, field), (field, _value(c2, field))
    assert _value(c2, "reference") == "REX 9300" and _value(c2, "phone") == "0400 725 001 Maintenance Team"
    assert not _value(c3, "start_time") and not _value(c3, "finish_time"), "a time request is not a start time"
    notes3 = _value(c3, "notes") or ""
    assert notes3.startswith("Time request (not a fixed start time): PREFER MORNING HAS TO BE BEFORE 2PM"), notes3
    assert "Preferred: MORNING · Deadline: BEFORE 2PM" in notes3, notes3
    assert "PREFER MORNING" in notes3 and "BEFORE 2PM" in notes3 and "rear courtyard" in notes3
    assert "time request" in c3
    assert "No payment on the sheet" in c2, "unknown payment is flagged for checking, not filled in"
    assert _value(c3, "payment_amount") == "380" and _value(c3, "reference") == "REX 9513"
    # 2) Save (the form as analysed; address 1 typed as on #220)
    stops = _form_stops(html)
    stops[0]["address"] = "WG"
    resp = _post_day(client, _day_value(html, "move_date"), stops, truck=_truck(), day_start="09:00", day_finish="16:00")
    page = resp.get_data(as_text=True)
    assert "Saved the WG Day" in page and "6 stops" in page, re.findall(r'flash[^>]*>([^<]*)', page)[:5]
    day = wg_orders.find_day(_day_value(html, "move_date"))
    saved = db.list_wg_stops(day["id"])
    assert [s["customer"] for s in saved] == names, [s["customer"] for s in saved]
    g, a = saved[1], saved[2]
    assert not g["start_time"] and not g["finish_time"] and g["payment_amount"] in (None, "") and g["payment_type"] != "COD"
    assert g["reference"] == "REX 9300" and g["address"] == "West Deck Testfield Shopping Centre"
    assert "8 X Aqua Mix Sealers Choice" in g["products"] and g["notes"] == "Deliver to West Deck - team will meet you"
    assert not a["start_time"] and float(a["payment_amount"]) == 380 and a["payment_type"] == "COD"
    assert a["reference"] == "REX 9513" and a["notes"].startswith("Time request (not a fixed start time): PREFER MORNING HAS TO BE BEFORE 2PM")
    assert "REX 9513 TESTVIC" in saved[0]["notes"] and not saved[0]["reference"]
    booking = dict(db.get_booking(day["id"]))
    assert (booking["start_time"], booking["finish_time"]) == ("09:00", "16:00")
    # 3) Run Sheet and PDF: same order, box 2 blank, box 3 request shown
    sheet = app.test_client().get("/staff/wg/{0}".format(day["id"])).get_data(as_text=True)
    pos = [sheet.index(n) for n in names]
    assert pos == sorted(pos), "run sheet order = sheet order"
    block2 = sheet[pos[1]:pos[2]]
    assert "Time TBC" in block2 and "$380" not in block2 and "COD" not in block2 and "REX 9300" in block2
    block3 = sheet[pos[2]:pos[3]]
    assert "Time TBC" in block3 and "PREFER MORNING HAS TO BE BEFORE 2PM" in block3 and "$380 · COD" in block3
    assert "2:00 PM" not in sheet
    # Every box's own phone / REX / payment stays in its own block (nothing borrowed or merged).
    own = [("REX 9513 TESTVIC", None), ("0400 725 001", "REX 9300"), ("0400 910 002", "REX 9513"),
           ("0400 416 003", "REX 9874"), ("0400 976 004", "REX 9530"), ("9336 0005", "REX 9299")]
    ends = pos[1:] + [len(sheet)]
    for i, (phone, rex) in enumerate(own):
        block = sheet[pos[i]:ends[i]]
        assert phone in block, (i, phone)
        if rex:
            assert rex in block, (i, rex)
        others = [o for j, (o, _r) in enumerate(own) if j != i and o != "REX 9513 TESTVIC"]
        assert not any(o in block for o in others), (i, "another box's phone")
    assert sheet[pos[0]:pos[1]].count("REX 9513") == 1 and "9:00 AM" in sheet[:pos[0]].rsplit("STOP 1", 1)[-1]
    pdf = app.test_client().get("/staff/wg/{0}/run-sheet.pdf".format(day["id"]))
    text = " ".join(" ".join(p.get_text().split()) for p in fitz.open(stream=pdf.data, filetype="pdf"))
    ppos = [text.index(n) for n in names]
    assert ppos == sorted(ppos) and "PREFER MORNING HAS TO BE BEFORE 2PM" in text and "2:00 PM" not in text
    assert "Deadline: BEFORE 2PM" in text and "$380 · COD" in text
    # Staff Portal: one WG job for the day with 6 stops and the run sheet link.
    portal = app.test_client().get("/staff?staff_id=all&range=calendar&cal_view=month&year={0}&month={1}".format(
        int(booking["move_date"][:4]), int(booking["move_date"][5:7]))).get_data(as_text=True)
    assert "/staff/wg/{0}".format(day["id"]) in portal and "6 STOPS" in portal.upper()
    assert names[1] not in portal, "customer names stay on the run sheet"
    # Edit form shows the stops in the same order; a later stop given a fixed time is NOT moved up.
    form = client.get("/wg-orders?date=" + booking["move_date"]).get_data(as_text=True)
    fpos = [form.index(n) for n in names]
    assert fpos == sorted(fpos) and form.count("data-wg-move-stop=\"up\"") >= 6
    stops = _form_stops(form)[:6]
    stops[4]["start_time"] = "08:00"
    page = _post_day(client, booking["move_date"], stops, truck=booking["truck_assigned"], booking_id=day["id"],
                     day_start="09:00", day_finish="16:00").get_data(as_text=True)
    assert "Saved the WG Day" in page, re.findall(r'flash[^>]*>([^<]*)', page)[:5]
    again = db.list_wg_stops(day["id"])
    assert [s["customer"] for s in again] == names and len(again) == 6, "no time sort, no duplicates"
    assert again[4]["start_time"] == "08:00" and not again[2]["start_time"]
    # Moving a stop (↑ / ↓ posts the stops in the new order) saves that order.
    moved = [stops[0], stops[2], stops[1]] + stops[3:]
    _post_day(client, booking["move_date"], moved, truck=booking["truck_assigned"], booking_id=day["id"],
              day_start="09:00", day_finish="16:00")
    assert [s["customer"] for s in db.list_wg_stops(day["id"])] == [names[0], names[2], names[1]] + names[3:]
    return True


def main():
    tests = [
        test_case_a_one_manual_stop,
        test_case_b_four_manual_stops_one_booking,
        test_case_c_ten_stops,
        test_case_d_crew_labels,
        test_case_e_image_four_orders_ai_mocked,
        test_case_f_multi_page_pdf_text,
        test_case_g_products_line_breaks_through_save,
        test_case_h_unclear_fields_warn,
        test_case_i_analyse_does_not_create_bookings,
        test_case_j_save_after_import_everywhere,
        test_upload_checks_and_duplicates,
        test_case_k_analyse_without_times_saves_blank,
        test_case_l_dec4_sheet_boxes_through_run_sheet,
    ]
    passed = 0
    for test in tests:
        try:
            if test():
                print("PASS:", test.__name__)
                passed += 1
        except Exception as exc:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            print("FAIL:", test.__name__, "—", exc)
        finally:
            wg_import.urllib.request.urlopen = _REAL_URLOPEN
    print("\n{0}/{1} passed".format(passed, len(tests)))
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
