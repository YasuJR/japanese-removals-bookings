#!/usr/bin/env python3
"""E2E tests — furniture list ↔ booking matching (2026-12-02, furniture_matching.py).

Real-world patterns from the production review: phone written 04… / +61 / with spaces, names in a
different order / case / nickname / typo, move date a few days off, the office's own email on the
booking, a repeat customer, the list sent before or after the booking, old lists repaired by the
re-check, name-only matches kept as "Possible Match", office reject / unlink never undone, Find &
Link, booking page states (green / yellow / grey), Staff Portal only ever showing the linked list.
Unique letter-only names per run, so it works on the cluttered local bookings.db.
"""

import os
import random
import string
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED", "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ.setdefault(_flag, "false")
os.environ["COMPANY_GMAIL_POLLING"] = "false"

import auth
import database as db
import furniture_lists
import furniture_matching as fm
import services
from app import app
from dashboard_data import perth_today

KEY = "test-matching-key"
_rng = random.Random(os.getpid() * 7919)
_counter = 0


def _word(n=7):
    return "".join(_rng.choice(string.ascii_lowercase) for _ in range(n)).capitalize()


def _digits(n):
    return "".join(_rng.choice(string.digits) for _ in range(n))


def _person():
    first, last = _word(), _word(8)
    mobile = "04" + _digits(8)
    return {"first": first, "last": last, "name": "{0} {1}".format(first, last), "mobile": mobile,
            "email": "{0}.{1}@example.com".format(first.lower(), last.lower())}


def _ip():
    global _counter
    _counter += 1
    return "10.88.{0}.{1}".format((_counter // 200) % 200, _counter % 200 + 1)


def _office():
    db.init_db()
    label = "fl-match-{0}-{1}".format(os.getpid(), _word(5).lower())
    uid = db.create_staff_user(label, auth.hash_password("test"), "Match Test", is_admin=1)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


FUTURE_SHIFT = 700  # upcoming jobs far from the fixed dates other tests use (e.g. 2026-12-23)


def _day(offset):
    return (perth_today() + timedelta(days=offset + (FUTURE_SHIFT if offset > 0 else 0))).isoformat()


def _booking(name, phone, email, days=10, pickup="1 Test St, Perth WA 6000", delivery="2 Test Ave, Subiaco WA 6008",
             notes="", status="Confirmed", hook=True):
    db.init_db()
    booking_id = db.create_booking(name, phone, email, pickup, delivery, _day(days), 2, notes, status=status)
    if hook:
        services.after_booking_created(booking_id)
    return booking_id


def _content(boxes=10):
    return {"rooms": [{"id": "r1", "type": "living", "label": "Living room",
                       "items": {"sofa_3": 1, "box_medium": boxes}}], "custom_items": [], "notes": "Fragile mirror"}


def _website_list(contact=None, boxes=10):
    customer = app.test_client()
    customer.environ_base["REMOTE_ADDR"] = _ip()
    start = customer.post("/furniture/start")
    token = start.headers["Location"].rstrip("/").split("/furniture/")[-1]
    body = {"content": _content(boxes)}
    if contact:
        body["contact"] = contact
    customer.post("/furniture/{0}/save".format(token), json=body)
    return furniture_lists.get_by_token(token)


def _send(public_id, headers=None):
    api = app.test_client()
    api.environ_base["REMOTE_ADDR"] = _ip()
    h = {"X-JR-Enquiry-Key": KEY}
    h.update(headers or {})
    return api.get("/api/enquiry-list/{0}.pdf".format(public_id), headers=h)


def _list(list_id):
    return furniture_lists.get_by_id(list_id)


def _staff_card(booking_id):
    jobs = [{"id": booking_id}]
    furniture_lists.attach_staff_links(jobs)
    return jobs[0]["furniture"]


# ------------------------------------------------------------------------------------------ unit


def test_normalisers():
    phones = ["0412 345 678", "+61 412 345 678", "+61412345678", "61412345678", "0061 412 345 678",
              "‪+61 412 345 678‬", "(04) 1234-5678", "0412345678"]
    assert len({fm.norm_phone(p) for p in phones}) == 1, {p: fm.norm_phone(p) for p in phones}
    assert fm.norm_phone("08 9221 1234") == fm.norm_phone("+61 8 9221 1234")
    assert fm.norm_phone("123") == ""
    assert fm.norm_email("  John.Smith@Example.COM ") == "john.smith@example.com"
    assert fm.norm_email("j.o.h.n+moving@googlemail.com") == fm.norm_email("John@Gmail.com")
    assert fm.norm_email("not an email") == ""
    cases = [
        ("Kim Jiwoong", "Jiwoong Kim", fm.SCORE_NAME_FULL),           # order
        ("EDWARD TAN", "edward  tan", fm.SCORE_NAME_FULL),           # case / spaces
        ("José Núñez", "Jose Nunez", fm.SCORE_NAME_FULL),            # accents
        ("Mike Johnson", "Michael Johnson", fm.SCORE_NAME_FULL),     # nickname
        ("Cassie Reed", "Cassandra Reed", fm.SCORE_NAME_FULL),
        ("Jonathon Smith", "Jonathan Smith", fm.SCORE_NAME_FULL),    # typo
        ("Dave O'Sullivan", "David OSullivan", fm.SCORE_NAME_FULL),
        ("Mary Ann Lee", "Mary Lee", fm.SCORE_NAME_STRONG),          # middle name
        ("Mrs Sarah Brown", "Sarah Brown", fm.SCORE_NAME_FULL),      # title
        ("S Brown", "Sarah Brown", fm.SCORE_NAME_SURNAME),
        ("Ben", "Ben Carter", fm.SCORE_NAME_FIRST),
        ("Ben Smith", "Tom Jones", 0),
    ]
    for a, b, want in cases:
        got = fm.name_score(a, b)[0]
        assert got == want, (a, b, got, want)
    a = fm.address_parts("Unit 5, 12 Smith Street, Subiaco WA 6008")
    b = fm.address_parts("5/12 Smith St Subiaco 6008")
    assert a["street"] == b["street"] == "5/12 smith st", (a, b)
    assert fm.address_parts("12 Beach Road, Cottesloe")["street"] == fm.address_parts("12 beach rd cottesloe")["street"]
    assert fm.address_score("Subiaco", ["9 Hay St, Subiaco WA 6008"])[0] == fm.SCORE_SUBURB
    assert fm.address_score("12 Smith Street Subiaco", ["12 Smith St, Subiaco WA"])[0] == fm.SCORE_STREET
    return True


# ------------------------------------------------------------------------------------------ order


def test_enquiry_first_then_booking_with_different_phone_format_and_date():
    p = _person()
    row = _website_list({"name": p["name"].upper(), "phone": "+61 " + p["mobile"][1:4] + " " + p["mobile"][4:7] + " " + p["mobile"][7:],
                         "email": "", "move_date": _day(12)})
    assert _send(row["public_id"]).status_code == 200
    assert _list(row["id"])["booking_id"] is None, "no booking yet"
    assert "No booking" in (_list(row["id"])["match_reason"] or "")
    # Office types the booking later: mobile with spaces, name in another order, date 2 days later.
    booking_id = _booking("{0} {1}".format(p["last"], p["first"]), p["mobile"][:4] + " " + p["mobile"][4:7] + " " + p["mobile"][7:],
                          "", days=14)
    linked = furniture_lists.get_for_booking(booking_id)
    assert linked and linked["id"] == row["id"], "booking created after the enquiry must link"
    assert linked["link_method"] == fm.METHOD_CONTACT
    log = fm.recent_log(limit=5, list_id=row["id"])
    assert log and log[0]["event"] == "linked" and log[0]["trigger_name"] == "booking created", log[:1]
    return True


def test_booking_first_then_enquiry_by_email_case_and_name_typo():
    p = _person()
    booking_id = _booking(p["name"], "", p["email"], days=20)
    row = _website_list()
    res = _send(row["public_id"], {"X-JR-Customer-Email": "  " + p["email"].upper(), "X-JR-Customer-Name": p["name"],
                                   "X-JR-Move-Date": _day(17)})
    assert res.status_code == 200 and res.data[:4] == b"%PDF"
    assert _list(row["id"])["booking_id"] == booking_id, "3 days apart must still link (old rule needed the same date)"
    assert _staff_card(booking_id)["item_count"] == 11
    return True


def test_office_placeholder_contacts_are_ignored():
    p = _person()
    office_phone = "0481 089 573"
    # Booking typed with the office email + office phone, customer's mobile only on the list.
    booking_id = _booking(p["name"], office_phone, "info@japaneseremovals.com.au", days=9)
    row = _website_list({"name": p["name"], "phone": office_phone, "email": "bookings@japaneseremovals.com.au"})
    _send(row["public_id"])
    assert _list(row["id"])["booking_id"] is None, "office email / phone are not the customer's"
    sugg = fm.suggestions_for_booking(booking_id)
    assert [s["list_id"] for s in sugg] == [row["id"]], "same name → shown as Possible Match"
    assert "same email" not in sugg[0]["reasons"] and "same mobile" not in sugg[0]["reasons"]
    # A phone typed into bookings of 4+ different customers is a placeholder too.
    shared = "04" + _digits(8)
    for _ in range(4):
        _booking(_person()["name"], shared, "", days=30, hook=False)
    q = _person()
    target = _booking(q["name"], shared, "", days=31)
    row2 = _website_list({"name": "Someone Else", "phone": shared})
    _send(row2["public_id"])
    assert _list(row2["id"])["booking_id"] is None and furniture_lists.get_for_booking(target) is None
    return True


def test_name_only_is_possible_match_not_linked():
    p = _person()
    booking_id = _booking(p["name"], "04" + _digits(8), "", days=6)
    row = _website_list({"name": p["name"].lower(), "move_date": _day(6)})
    _send(row["public_id"])
    assert _list(row["id"])["booking_id"] is None, "name + date is not enough"
    assert _list(row["id"])["match_status"] == fm.STATUS_POSSIBLE
    assert furniture_lists.get_for_booking(booking_id) is None and _staff_card(booking_id) is None, \
        "a possible match is never shown to staff"
    office = _office()
    page = office.get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    assert "furniture-link-possible" in page and "Possible Match" in page and row["public_id"] in page
    assert "Not this customer" in page and "Find &amp; Link Furniture List" in page
    # Office confirms with one click.
    res = office.post("/bookings/{0}/furniture/link-list".format(booking_id), data={"list_id": row["id"]})
    assert res.status_code == 302
    assert furniture_lists.get_for_booking(booking_id)["id"] == row["id"]
    page = office.get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    for needle in ("furniture-link-linked", "Furniture List Linked", "View Furniture List", "Download PDF",
                   "Change Furniture List", "Unlink", "Linked by the office"):
        assert needle in page, needle
    assert _staff_card(booking_id)["item_count"] == 11
    return True


def test_similar_name_with_different_contact_is_not_suggested():
    """Production case FL-3HSFJ2: another 'Ben' with a different email and mobile."""
    p = _person()
    booking_id = _booking(p["first"] + " " + _word(), "04" + _digits(8), _word().lower() + "@example.com", days=8)
    row = _website_list({"name": p["first"], "phone": "04" + _digits(8), "email": _word().lower() + "@example.org",
                         "move_date": _day(19)})
    _send(row["public_id"])
    assert _list(row["id"])["booking_id"] is None
    assert not fm.suggestions_for_booking(booking_id)
    return True


def test_repeat_customer_links_the_upcoming_job_not_the_finished_one():
    p = _person()
    past = _booking(p["name"], p["mobile"], p["email"], days=-60, status="Completed")
    future = _booking(p["name"], p["mobile"], p["email"], days=25)
    row = _website_list()
    _send(row["public_id"], {"X-JR-Customer-Phone": p["mobile"]})
    assert _list(row["id"])["booking_id"] == future
    assert furniture_lists.get_for_booking(past) is None
    return True


def test_two_upcoming_bookings_need_the_date_or_the_office():
    p = _person()
    first = _booking(p["name"], p["mobile"], "", days=5)
    second = _booking(p["name"], p["mobile"], "", days=40)
    row = _website_list()
    _send(row["public_id"], {"X-JR-Customer-Phone": p["mobile"]})
    assert _list(row["id"])["booking_id"] is None, "two jobs fit: office decides"
    assert {s["booking_id"] for s in fm.suggestions_for_list(row["id"])} == {first, second}
    assert "2 bookings" in _list(row["id"])["match_reason"]
    dated = _website_list()
    _send(dated["public_id"], {"X-JR-Customer-Phone": p["mobile"], "X-JR-Move-Date": _day(38)})
    assert _list(dated["id"])["booking_id"] == second, "the date picks the right job"
    return True


def test_edit_and_confirm_trigger_matching():
    p = _person()
    row = _website_list()
    _send(row["public_id"], {"X-JR-Customer-Phone": p["mobile"], "X-JR-Customer-Name": p["name"]})
    booking_id = _booking("Pending " + _word(), "", "", days=15, status="Pending")
    assert furniture_lists.get_for_booking(booking_id) is None
    office = _office()
    # Office adds the phone (edit + save) → linked.
    booking = dict(db.get_booking(booking_id))
    with db.get_connection() as conn:
        conn.execute("UPDATE bookings SET phone = ? WHERE id = ?", ("+61 " + p["mobile"][1:], booking_id))
        conn.commit()
    services.after_booking_updated(booking_id, previous_status=booking["status"])
    assert _list(row["id"])["booking_id"] == booking_id
    # Confirm (Dashboard status change) also re-checks.
    q = _person()
    row2 = _website_list()
    _send(row2["public_id"], {"X-JR-Customer-Email": q["email"]})
    pending = _booking(q["name"], "", "", days=16, status="Pending")
    with db.get_connection() as conn:
        conn.execute("UPDATE bookings SET email = ? WHERE id = ?", (q["email"], pending))
        conn.commit()
    res = office.post("/bookings/{0}/status".format(pending), json={"status": "Confirmed"},
                      headers={"X-Requested-With": "XMLHttpRequest"})
    assert res.status_code == 200, res.get_data(as_text=True)[:200]
    assert _list(row2["id"])["booking_id"] == pending
    assert any(e["trigger_name"] == "booking confirmed" for e in fm.recent_log(limit=5, list_id=row2["id"]))
    return True


def test_pasted_enquiry_keeps_fl_number_and_links():
    p = _person()
    row = _website_list({"name": "Different Name", "email": p["email"]})
    _send(row["public_id"])
    office = _office()
    paste = "Hi, this is {0}\n{1}\n{2}\n10 Hay St, Subiaco\nmoving to 5 Beach Rd, Cottesloe\n{3}\nFurniture list: {4}".format(
        p["name"], p["mobile"], p["email"], (perth_today() + timedelta(days=30 + FUTURE_SHIFT)).strftime("%d/%m/%Y"), row["public_id"].lower())
    analysed = office.post("/bookings/new", data={"action": "analyse_paste", "paste_text": paste}).get_data(as_text=True)
    assert "Furniture list: {0}".format(row["public_id"]) in analysed, "FL number kept in Notes"
    # The office saves the form (the FL number is also in the pasted text sent with it).
    form = {"customer_name": p["name"], "phone": p["mobile"], "email": "", "pickup_address": "10 Hay St, Subiaco",
            "delivery_address": "5 Beach Rd, Cottesloe", "move_date": _day(30), "num_movers": "2", "notes": "",
            "status": "Confirmed", "paste_text": paste, "start_time": "08:00", "double_booking_override_confirm": "on"}
    saved = office.post("/bookings/new", data=form)
    assert saved.status_code == 302, [m for m in saved.get_data(as_text=True).split("flash") if "error" in m][:3]
    with db.get_connection() as conn:
        bid = int(dict(conn.execute("SELECT MAX(id) AS m FROM bookings WHERE customer_name = ?", (p["name"],)).fetchone())["m"])
    assert _list(row["id"])["booking_id"] == bid
    assert _list(row["id"])["link_method"] == fm.METHOD_FL
    return True


def test_name_address_and_date_without_contact_links():
    p = _person()
    booking_id = _booking(p["name"], "", "", days=11, pickup="Unit 3, 45 Railway Parade, Bayswater WA 6053")
    row = _website_list({"name": p["name"], "pickup": "3/45 Railway Pde Bayswater", "move_date": _day(12)})
    assert row["contact_pickup"] == "3/45 Railway Pde Bayswater"
    _send(row["public_id"])
    assert _list(row["id"])["booking_id"] == booking_id
    assert _list(row["id"])["link_method"] == fm.METHOD_DETAILS
    return True


def test_customer_draft_only_suggests_while_editing():
    p = _person()
    booking_id = _booking(p["name"], p["mobile"], "", days=13)
    row = _website_list({"name": p["name"], "phone": p["mobile"]})
    assert row["status"] == "in_progress"
    assert _list(row["id"])["booking_id"] is None, "the customer is still typing — no link yet"
    assert [s["list_id"] for s in fm.suggestions_for_booking(booking_id)] == [row["id"]]
    # The periodic re-check links a draft with the customer's own mobile.
    fm.rematch_all("test sweep")
    assert _list(row["id"])["booking_id"] == booking_id
    return True


# ------------------------------------------------------------------------------------------ repair


def _legacy_list(contact, created_days_ago=20):
    row = _website_list()
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE furniture_lists SET status = 'submitted', contact_name = ?, contact_email = ?, contact_phone = ?, "
            "contact_move_date = ?, created_at = ?, enquiry_received_at = ?, match_status = '', match_reason = '' WHERE id = ?",
            (contact.get("name", ""), contact.get("email", ""), contact.get("phone", ""), contact.get("move_date", ""),
             "{0}T01:00:00Z".format(_day(-created_days_ago)), "{0}T01:00:00Z".format(_day(-created_days_ago)), row["id"]),
        )
        conn.commit()
    return _list(row["id"])


def test_repair_relinks_old_lists_and_is_idempotent():
    p = _person()
    # Job already done (5 days ago); list sent 20 days ago with a date one day off — the old rule missed it.
    done = _booking(p["name"], "‪+61 " + p["mobile"][1:4] + " " + p["mobile"][4:7] + " " + p["mobile"][7:] + "‬",
                    "info@japaneseremovals.com.au", days=-5, status="Completed", hook=False)
    with db.get_connection() as conn:
        conn.execute("UPDATE bookings SET payment_status = 'Paid', invoice_number = ? WHERE id = ?", ("INV-T" + _digits(5), done))
        conn.commit()
    before = dict(db.get_booking(done))
    old = _legacy_list({"name": p["first"], "phone": p["mobile"], "move_date": _day(-6)})
    q = _person()
    unsure = _booking(q["name"], "", "", days=-3, status="Completed", hook=False)
    old2 = _legacy_list({"name": q["name"], "move_date": _day(-3)})
    nothing = _legacy_list({"name": _person()["name"], "email": "x" + _digits(6) + "@example.net"})
    counts = fm.rematch_all("repair test")
    assert _list(old["id"])["booking_id"] == done, "repaired"
    assert _list(old2["id"])["booking_id"] is None and _list(old2["id"])["match_status"] == fm.STATUS_POSSIBLE
    assert [s["list_id"] for s in fm.suggestions_for_booking(unsure)] == [old2["id"]]
    assert _list(nothing["id"])["booking_id"] is None and _list(nothing["id"])["match_status"] == fm.STATUS_NONE
    assert counts["linked"] >= 1
    after = dict(db.get_booking(done))
    for key in ("payment_status", "invoice_number", "status", "move_date", "hourly_rate", "callout_fee", "estimated_profit"):
        assert before.get(key) == after.get(key), key
    with db.get_connection() as conn:
        n_log = int(dict(conn.execute("SELECT COUNT(*) AS n FROM furniture_link_log WHERE list_id IN (?, ?, ?)",
                                      (old["id"], old2["id"], nothing["id"])).fetchone())["n"])
    fm.rematch_all("repair test again")
    with db.get_connection() as conn:
        n_log2 = int(dict(conn.execute("SELECT COUNT(*) AS n FROM furniture_link_log WHERE list_id IN (?, ?, ?)",
                                       (old["id"], old2["id"], nothing["id"])).fetchone())["n"])
    assert n_log == n_log2, "a second run changes nothing and logs nothing"
    assert _list(old["id"])["booking_id"] == done
    return True


def test_reject_and_unlink_are_never_undone():
    p = _person()
    booking_id = _booking(p["name"], "", "", days=18)
    row = _website_list({"name": p["name"], "move_date": _day(18)})
    _send(row["public_id"])
    office = _office()
    assert fm.suggestions_for_booking(booking_id)
    office.post("/bookings/{0}/furniture/reject".format(booking_id), data={"list_id": row["id"]})
    fm.rematch_all("after reject")
    assert not fm.suggestions_for_booking(booking_id), "rejected pair is not suggested again"
    assert any(e["event"] == "rejected" for e in fm.recent_log(limit=5, list_id=row["id"]))
    # Strong match + FL number in the booking: office unlinks → never re-linked automatically.
    q = _person()
    row2 = _website_list()
    _send(row2["public_id"], {"X-JR-Customer-Phone": q["mobile"]})
    bid2 = _booking(q["name"], q["mobile"], "", days=19, notes="Furniture list: " + row2["public_id"])
    assert _list(row2["id"])["booking_id"] == bid2
    office.post("/bookings/{0}/furniture/unlink".format(bid2))
    assert _list(row2["id"])["booking_id"] is None
    services.after_booking_updated(bid2, previous_status="Confirmed")
    fm.rematch_all("after unlink")
    office.get("/bookings/{0}".format(bid2))
    assert _list(row2["id"])["booking_id"] is None, "office unlink wins over automatic matching"
    assert _staff_card(bid2) is None
    return True


def test_find_link_and_change():
    p = _person()
    booking_id = _booking(p["name"], p["mobile"][:4] + " " + p["mobile"][4:], "", days=21)
    first = _website_list({"name": "Other " + _word(), "email": _word().lower() + "@example.com"})
    _send(first["public_id"])
    second = _website_list({"name": p["name"], "phone": "+61" + p["mobile"][1:], "email": "x" + _digits(5) + "@example.org"})
    office = _office()
    # Search by mobile written with +61, by name in lower case, and by FL number.
    for q in ("+61" + p["mobile"][1:], p["last"].lower(), second["public_id"].lower()):
        html = office.get("/bookings/{0}/furniture/find?q={1}".format(booking_id, q)).get_data(as_text=True)
        assert second["public_id"] in html, q
    html = office.get("/bookings/{0}/furniture/find?q={1}".format(booking_id, first["public_id"])).get_data(as_text=True)
    assert first["public_id"] in html
    office.post("/bookings/{0}/furniture/link-list".format(booking_id), data={"list_id": first["id"]})
    assert furniture_lists.get_for_booking(booking_id)["id"] == first["id"]
    # Change: second replaces first; first is unlinked (kept) and not re-linked.
    office.post("/bookings/{0}/furniture/link-list".format(booking_id), data={"list_id": second["id"], "replace": "1"})
    assert furniture_lists.get_for_booking(booking_id)["id"] == second["id"]
    assert _list(first["id"])["booking_id"] is None and _list(first["id"]) is not None
    # Without "replace" a second list is refused (no silent overwrite).
    third = _website_list({"name": "Third " + _word()})
    res = office.post("/bookings/{0}/furniture/link-list".format(booking_id), data={"list_id": third["id"]}, follow_redirects=True)
    assert "already has furniture list" in res.get_data(as_text=True)
    pdf = office.get("/furniture-lists/{0}/list.pdf?download=1".format(second["id"]))
    assert pdf.status_code == 200 and pdf.headers["Content-Disposition"].startswith("attachment")
    return True


def test_grey_state_and_index_page():
    p = _person()
    booking_id = _booking(p["name"], "04" + _digits(8), "", days=22)
    office = _office()
    page = office.get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    assert "furniture-link-none" in page and "Not Linked" in page and "Find &amp; Link Furniture List" in page
    index = office.get("/furniture-lists").get_data(as_text=True)
    assert "Re-check all now" in index and "possible match" in index and "Link log" in index
    res = office.post("/furniture-lists", data={"action": "recheck"}, follow_redirects=True)
    assert "Re-checked" in res.get_data(as_text=True)
    return True


def test_staff_portal_shows_only_the_linked_list_with_download():
    p = _person()
    q = _person()
    mine = _booking(p["name"], p["mobile"], "", days=2)
    other = _booking(q["name"], q["mobile"], "", days=2)
    row = _website_list(boxes=33)
    _send(row["public_id"], {"X-JR-Customer-Phone": p["mobile"]})
    assert _staff_card(mine)["item_count"] == 34
    assert _staff_card(other) is None, "another customer's list never shows on this job"
    token = furniture_lists.staff_link_token(mine)
    staff = app.test_client()  # Staff Portal is open access in local tests (staff_portal_open_access)
    pdf = staff.get("/staff/furniture/{0}/list.pdf?download=1".format(token))
    assert pdf.status_code == 200 and pdf.headers["Content-Disposition"].startswith("attachment"), pdf.status_code
    panel = staff.get("/staff/furniture/{0}/panel".format(token)).get_data(as_text=True)
    assert "Medium box" in panel and "Fragile mirror" in panel
    other_token = furniture_lists.staff_link_token(other)
    assert staff.get("/staff/furniture/{0}/panel".format(other_token)).status_code == 404
    return True


def main():
    os.environ["FURNITURE_ENQUIRY_KEY"] = KEY
    tests = [
        test_normalisers,
        test_enquiry_first_then_booking_with_different_phone_format_and_date,
        test_booking_first_then_enquiry_by_email_case_and_name_typo,
        test_office_placeholder_contacts_are_ignored,
        test_name_only_is_possible_match_not_linked,
        test_similar_name_with_different_contact_is_not_suggested,
        test_repeat_customer_links_the_upcoming_job_not_the_finished_one,
        test_two_upcoming_bookings_need_the_date_or_the_office,
        test_edit_and_confirm_trigger_matching,
        test_pasted_enquiry_keeps_fl_number_and_links,
        test_name_address_and_date_without_contact_links,
        test_customer_draft_only_suggests_while_editing,
        test_repair_relinks_old_lists_and_is_idempotent,
        test_reject_and_unlink_are_never_undone,
        test_find_link_and_change,
        test_grey_state_and_index_page,
        test_staff_portal_shows_only_the_linked_list_with_download,
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print("PASS:", test.__name__)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback

            traceback.print_exc()
            print("FAIL:", test.__name__, "—", repr(exc)[:400])
    print("{0}/{1} passed".format(len(tests) - failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
