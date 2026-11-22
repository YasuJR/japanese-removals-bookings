#!/usr/bin/env python3
"""E2E tests — furniture lists reach the booking automatically, re-sends update it with history.

Covers (2026-11-22): auto-link on booking save (no page visit), Gmail import, website enquiry with
the customer's contact, wrong-customer guards, re-submission of the same list after 24 h, a new list
from the same customer replacing the old one (kept as history), "Furniture List Updated" + item
diff on the booking, Staff Portal and PDF, no duplicate versions, nothing deleted, history backfill.
"""

import json
import os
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
import services
from app import app
from dashboard_data import perth_today
from integrations import company_gmail

KEY = "test-auto-sync-key"
_counter = 0


def _tag():
    global _counter
    _counter += 1
    return "{0}-{1}".format(os.getpid(), _counter)


def _ip():
    return "10.77.{0}.{1}".format((_counter // 200) % 200, _counter % 200 + 1)


def _office():
    db.init_db()
    label = "fl-sync-{0}".format(_tag())
    uid = db.create_staff_user(label, auth.hash_password("test"), "Sync Test", is_admin=1)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _customer():
    client = app.test_client()
    client.environ_base["REMOTE_ADDR"] = _ip()
    _tag()
    return client


def _contact(tag):
    digits = "".join(ch for ch in tag if ch.isdigit())[-8:].rjust(8, "0")
    return {"email": "sync-{0}@example.com".format(tag), "phone": "04" + digits}


def _booking(tag, contact, notes="", days=7, status="Confirmed", crew=""):
    db.init_db()
    booking_id = db.create_booking(
        "Sync Customer {0}".format(tag), contact["phone"], contact["email"], "1 Test St, Perth", "2 Test Ave, Subiaco",
        (perth_today() + timedelta(days=days)).isoformat(), 2, notes, crew=crew, status=status,
    )
    return booking_id


def _content(sofa=1, table=1, boxes=10):
    items = {"sofa_3": sofa, "box_medium": boxes}
    if table:
        items["dining_table_6"] = table
    return {"rooms": [{"id": "r1", "type": "living", "label": "Living room", "items": items}], "custom_items": [], "notes": "Stairs"}


def _website_list(customer, content, contact=None):
    start = customer.post("/furniture/start")
    token = start.headers["Location"].rstrip("/").split("/furniture/")[-1]
    body = {"content": content}
    if contact:
        body["contact"] = {"name": "Sync", "email": contact["email"], "phone": contact["phone"]}
    customer.post("/furniture/{0}/save".format(token), json=body)
    return token, furniture_lists.get_by_token(token)


def _send_enquiry(public_id, contact=None, move_date=""):
    api = app.test_client()
    api.environ_base["REMOTE_ADDR"] = _ip()
    _tag()
    headers = {"X-JR-Enquiry-Key": KEY}
    if contact:
        headers.update({"X-JR-Customer-Email": contact["email"], "X-JR-Customer-Phone": contact["phone"],
                        "X-JR-Customer-Name": "Sync Customer"})
    if move_date:
        headers["X-JR-Move-Date"] = move_date
    return api.get("/api/enquiry-list/{0}.pdf".format(public_id), headers=headers)


def _age_enquiry(list_id, days=3):
    with db.get_connection() as conn:
        conn.execute("UPDATE furniture_lists SET enquiry_received_at = ? WHERE id = ?", ("2026-01-01T00:00:00Z", int(list_id)))
        conn.commit()


def _staff_card(booking_id):
    jobs = [{"id": booking_id}]
    furniture_lists.attach_staff_links(jobs)
    return jobs[0]["furniture"]


def _pdf_text(data):
    import pymupdf

    return "\n".join(page.get_text() for page in pymupdf.open(stream=data, filetype="pdf"))


def _count(sql, args=()):
    with db.get_connection() as conn:
        return int(dict(conn.execute(sql, args).fetchone())["n"])


# ------------------------------------------------------------------------------------------ tests


def test_booking_save_links_without_opening_the_page():
    tag = _tag()
    contact = _contact(tag)
    _token, row = _website_list(_customer(), _content(), contact)
    assert _send_enquiry(row["public_id"]).status_code == 200
    booking_id = _booking(tag, contact, notes="Quote request.\nFurniture list: {0}".format(row["public_id"]))
    services.after_booking_created(booking_id)  # what New Booking does after saving
    linked = furniture_lists.get_for_booking(booking_id)
    assert linked and linked["id"] == row["id"] and linked["link_method"] == "FL number in booking"
    card = _staff_card(booking_id)
    assert card and card["item_count"] == 12 and not card["updated"], card
    return True


def test_edit_adding_reference_links_on_save():
    tag = _tag()
    contact = _contact(tag)
    _token, row = _website_list(_customer(), _content(), contact)
    _send_enquiry(row["public_id"])
    booking_id = _booking(tag, {"email": "", "phone": ""})
    services.after_booking_created(booking_id)
    assert furniture_lists.get_for_booking(booking_id) is None
    with db.get_connection() as conn:
        conn.execute("UPDATE bookings SET notes = ? WHERE id = ?", ("Furniture list: {0}".format(row["public_id"]), booking_id))
        conn.commit()
    services.after_booking_updated(booking_id, previous_status="Confirmed")
    assert furniture_lists.get_for_booking(booking_id)["id"] == row["id"]
    return True


def test_enquiry_with_contact_links_to_the_only_booking():
    tag = _tag()
    contact = _contact(tag)
    booking_id = _booking(tag, contact)
    _token, row = _website_list(_customer(), _content())  # no contact typed in the list
    res = _send_enquiry(row["public_id"], contact=contact)
    assert res.status_code == 200 and res.data[:4] == b"%PDF"
    linked = furniture_lists.get_for_booking(booking_id)
    assert linked and linked["id"] == row["id"] and linked["link_method"] == "customer contact"
    assert linked["contact_email"] == contact["email"]
    # Immediately on the Staff Portal card and the booking page.
    assert _staff_card(booking_id)["item_count"] == 12
    page = _office().get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    assert row["public_id"] in page and "Linked automatically" in page
    return True


def test_contact_match_needs_one_booking_and_same_date():
    tag = _tag()
    contact = _contact(tag)
    first = _booking(tag, contact, days=5)
    second = _booking(tag + "b", contact, days=40)
    _token, row = _website_list(_customer(), _content())
    _send_enquiry(row["public_id"], contact=contact)
    assert furniture_lists.get_by_id(row["id"])["booking_id"] is None, "two bookings for this customer: office decides"
    assert furniture_lists.get_for_booking(first) is None and furniture_lists.get_for_booking(second) is None
    # With the move date the website sends, only one booking fits → linked.
    _token, dated = _website_list(_customer(), _content(sofa=2))
    _send_enquiry(dated["public_id"], contact=contact, move_date=(perth_today() + timedelta(days=40)).isoformat())
    assert furniture_lists.get_by_id(dated["id"])["booking_id"] == second
    # Name only never links; cancelled / past bookings are ignored.
    tag2 = _tag()
    contact2 = _contact(tag2)
    _booking(tag2, contact2, status="Cancelled")
    _booking(tag2 + "p", contact2, days=-10)
    _token, lonely = _website_list(_customer(), _content())
    _send_enquiry(lonely["public_id"], contact=contact2)
    assert furniture_lists.get_by_id(lonely["id"])["booking_id"] is None
    return True


def test_wrong_customer_is_never_linked():
    tag = _tag()
    contact = _contact(tag)
    stranger = {"email": "stranger-{0}@example.com".format(tag), "phone": "0499 000 111"}
    _token, row = _website_list(_customer(), _content(), contact)
    _send_enquiry(row["public_id"])
    # FL number typed into someone else's booking: email AND mobile differ → refused.
    other = _booking(tag + "x", stranger, notes="Furniture list: {0}".format(row["public_id"]))
    services.after_booking_created(other)
    assert furniture_lists.get_for_booking(other) is None
    # The right booking links; afterwards nothing can move it to another booking automatically.
    mine = _booking(tag, contact, notes="FL-{0}".format(row["public_id"][3:]))
    services.after_booking_created(mine)
    assert furniture_lists.get_for_booking(mine)["id"] == row["id"]
    third = _booking(tag + "y", contact, notes="Furniture list: {0}".format(row["public_id"]))
    services.after_booking_created(third)
    assert furniture_lists.get_by_id(row["id"])["booking_id"] == mine
    # Existing-booking lists (flow B) are never linked from text.
    flow_b = furniture_lists.ensure_for_booking(mine)
    assert flow_b["id"] == row["id"], "booking already has its list"
    return True


def test_resubmitted_same_list_updates_booking_with_diff_and_history():
    tag = _tag()
    contact = _contact(tag)
    booking_id = _booking(tag, contact, crew="")
    customer = _customer()
    token, row = _website_list(customer, _content(sofa=1, table=1, boxes=10), contact)
    assert _send_enquiry(row["public_id"]).status_code == 200
    assert furniture_lists.get_for_booking(booking_id)["id"] == row["id"]
    assert len(furniture_lists.versions_for(booking_id=booking_id)) == 1
    # Same enquiry retried: no duplicate version. After 24 h the unchanged list is refused (409).
    assert _send_enquiry(row["public_id"]).status_code == 200
    assert len(furniture_lists.versions_for(booking_id=booking_id)) == 1
    _age_enquiry(row["id"])
    assert _send_enquiry(row["public_id"]).status_code == 409
    # Days later the customer changes the same list and sends a new enquiry: accepted, booking updated.
    customer.post("/furniture/{0}/save".format(token), json={"content": _content(sofa=2, table=0, boxes=15)})
    res = _send_enquiry(row["public_id"])
    assert res.status_code == 200, res.status_code
    pdf_text = _pdf_text(res.data)
    assert "Furniture List Updated" in pdf_text and "3-seater sofa: 1 → 2 (+1)" in pdf_text, pdf_text[:600]
    current = furniture_lists.get_for_booking(booking_id)
    texts = current["diff"]["texts"]
    assert "3-seater sofa: 1 → 2 (+1)" in texts, texts
    assert "Dining table (6 seats): 1 → 0 (removed)" in texts, texts
    assert "Medium box (standard carton): 10 → 15 (+5)" in texts, texts
    assert current["version_count"] == 2 and current["previous_version"]
    card = _staff_card(booking_id)
    assert card["updated"] and "3-seater sofa: 1 → 2 (+1)" in card["diff_texts"] and card["last_sent_display"]
    office = _office()
    page = office.get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    for needle in ("Furniture List Updated", "3-seater sofa: 1 → 2 (+1)", "Dining table (6 seats): 1 → 0 (removed)",
                   "Medium box (standard carton): 10 → 15 (+5)", "List history (2 versions"):
        assert needle in page, needle
    # Staff Portal card (All Staff, the job's week) and the phone PDF.
    token_staff = furniture_lists.staff_link_token(booking_id)
    pdf = app.test_client().get("/staff/furniture/{0}/list.pdf".format(token_staff))
    assert pdf.status_code == 200 and pdf.headers["Content-Type"] == "application/pdf"
    assert "inline" in pdf.headers.get("Content-Disposition", "")
    assert "Dining table (6 seats): 1 → 0 (removed)" in _pdf_text(pdf.data)
    panel = app.test_client().get("/staff/furniture/{0}/panel".format(token_staff)).get_data(as_text=True)
    assert "Furniture List Updated" in panel and "Medium box (standard carton): 10 → 15 (+5)" in panel
    # Same content sent again: still two versions.
    _age_enquiry(row["id"])
    assert _send_enquiry(row["public_id"]).status_code == 409
    assert len(furniture_lists.versions_for(booking_id=booking_id)) == 2
    return True


def test_new_list_from_same_customer_replaces_old_and_keeps_history():
    tag = _tag()
    contact = _contact(tag)
    booking_id = _booking(tag, contact)
    _t1, first = _website_list(_customer(), _content(sofa=1, table=1, boxes=10), contact)
    _send_enquiry(first["public_id"])
    assert furniture_lists.get_for_booking(booking_id)["id"] == first["id"]
    # Another device: a brand-new list (new FL number), sent with a new enquiry.
    _t2, second = _website_list(_customer(), _content(sofa=1, table=1, boxes=20), contact)
    _send_enquiry(second["public_id"])
    current = furniture_lists.get_for_booking(booking_id)
    assert current["id"] == second["id"], "the newest list is shown"
    assert current["diff"]["texts"] == ["Medium box (standard carton): 10 → 20 (+10)"], current["diff"]
    old = furniture_lists.get_by_id(first["id"])
    assert old["booking_id"] == booking_id and old["superseded_by_id"] == second["id"], "old list kept as history"
    history = furniture_lists.history_lists_for_booking(booking_id)
    assert [h["public_id"] for h in history] == [first["public_id"]]
    page = _office().get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    assert "1 earlier list" in page and first["public_id"] in page
    # A third list identical to the current one: linked, but no duplicate version / no fake update.
    _t3, third = _website_list(_customer(), _content(sofa=1, table=1, boxes=20), contact)
    _send_enquiry(third["public_id"])
    versions = furniture_lists.versions_for(booking_id=booking_id)
    assert [v["item_count"] for v in versions] == [12, 22], [v["item_count"] for v in versions]
    assert not _staff_card(booking_id)["updated"] or _staff_card(booking_id)["diff_texts"] == [
        "Medium box (standard carton): 10 → 20 (+10)"
    ]
    # Nothing was deleted.
    assert _count("SELECT COUNT(*) AS n FROM furniture_lists WHERE booking_id = ?", (booking_id,)) == 3
    assert _count("SELECT COUNT(*) AS n FROM furniture_list_versions WHERE list_id IN (?, ?, ?)",
                  (first["id"], second["id"], third["id"])) == 3
    # Office unlinks the newest by mistake → the previous list is current again, history intact.
    furniture_lists.unlink(third["id"])
    assert furniture_lists.get_for_booking(booking_id)["id"] == second["id"]
    return True


def test_existing_booking_link_send_list_versions():
    tag = _tag()
    contact = _contact(tag)
    booking_id = _booking(tag, contact)
    row = furniture_lists.ensure_for_booking(booking_id)
    customer = _customer()
    url = "/furniture/{0}/save".format(row["access_token"])
    customer.post(url, json={"content": _content(boxes=5), "submit": True})
    customer.post(url, json={"content": _content(boxes=5), "submit": True})  # double tap: one version
    assert len(furniture_lists.versions_for(booking_id=booking_id)) == 1
    customer.post(url, json={"content": _content(boxes=8), "submit": True})
    current = furniture_lists.get_for_booking(booking_id)
    assert current["diff"]["texts"] == ["Medium box (standard carton): 5 → 8 (+3)"]
    assert _staff_card(booking_id)["updated"]
    return True


def test_gmail_import_carries_the_reference_and_links():
    tag = _tag()
    contact = _contact(tag)
    _token, row = _website_list(_customer(), _content(), contact)
    _send_enquiry(row["public_id"])
    thread = "Customer: Hi, here is my list.\n家具リスト / Furniture list: {0} — PDFを添付しました".format(row["public_id"])
    fields = {
        "customer_name": "Sync Gmail", "email": contact["email"], "phone": contact["phone"],
        "pickup_address": "1 A St", "delivery_address": "2 B St",
        "move_date": (perth_today() + timedelta(days=9)).isoformat(), "num_movers": 2,
        "furniture_list_ids": furniture_lists.public_ids_in(thread), "kind": "booking",
    }
    msg = {"id": "msg-sync-{0}".format(tag), "threadId": "thr-sync-{0}".format(tag), "payload": {"headers": []}}
    booking_id = company_gmail.create_check_booking(msg, fields)
    booking = dict(db.get_booking(booking_id))
    assert "Furniture list: {0}".format(row["public_id"]) in booking["notes"]
    assert furniture_lists.get_for_booking(booking_id)["id"] == row["id"]
    return True


def test_backfill_for_lists_sent_before_history():
    tag = _tag()
    contact = _contact(tag)
    booking_id = _booking(tag, contact)
    row = furniture_lists.ensure_for_booking(booking_id)
    first, now = _content(boxes=4), _content(boxes=9)
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE furniture_lists SET status = 'submitted', content_json = ?, baseline_json = ?, "
            "baseline_at = '2026-10-01T00:00:00Z', updated_at = '2026-10-05T00:00:00Z' WHERE id = ?",
            (json.dumps(now), json.dumps(first), row["id"]),
        )
        conn.execute("DELETE FROM furniture_list_versions WHERE list_id = ?", (row["id"],))  # test setup only
        conn.commit()
    with db.get_connection() as conn:
        added = furniture_lists.backfill_versions(conn)
        conn.commit()
    assert added >= 2
    with db.get_connection() as conn:
        assert furniture_lists.backfill_versions(conn) == 0, "idempotent"
    current = furniture_lists.get_for_booking(booking_id)
    assert current["version_count"] == 2
    assert current["diff"]["texts"] == ["Medium box (standard carton): 4 → 9 (+5)"]
    return True


def test_no_fl_number_phone_written_differently_still_links():
    """Booking saved with '0411 270 966', the website sends '+61411270966': same customer."""
    tag = _tag()
    digits = "".join(ch for ch in tag if ch.isdigit())[-6:].rjust(6, "0")
    booking_id = _booking(tag, {"email": "", "phone": "0411 {0} {1}".format(digits[:3], digits[3:])})
    _token, row = _website_list(_customer(), _content())
    res = _send_enquiry(row["public_id"], contact={"email": "other-{0}@example.com".format(tag), "phone": "+61411" + digits})
    assert res.status_code == 200
    assert furniture_lists.get_for_booking(booking_id)["id"] == row["id"], "spaces / +61 must not block the match"
    return True


def test_second_booking_with_spaced_phone_blocks_the_match():
    """Safety: the customer has two upcoming bookings, one phone saved with spaces → office decides."""
    tag = _tag()
    digits = "".join(ch for ch in tag if ch.isdigit())[-6:].rjust(6, "0")
    plain = "0422" + digits
    spaced = "0422 {0} {1}".format(digits[:3], digits[3:])
    first = _booking(tag, {"email": "", "phone": plain}, days=4)
    second = _booking(tag + "s", {"email": "", "phone": spaced}, days=30)
    _token, row = _website_list(_customer(), _content())
    _send_enquiry(row["public_id"], contact={"email": "", "phone": plain})
    assert furniture_lists.get_by_id(row["id"])["booking_id"] is None
    assert furniture_lists.get_for_booking(first) is None and furniture_lists.get_for_booking(second) is None
    return True


def test_enquiry_first_booking_later_without_fl_number():
    """Website enquiry (contact headers) arrives before the office makes the booking; the booking
    notes have no FL number. Saving the booking links the list by email."""
    tag = _tag()
    contact = _contact(tag)
    _token, row = _website_list(_customer(), _content())
    assert _send_enquiry(row["public_id"], contact=contact).status_code == 200
    assert furniture_lists.get_by_id(row["id"])["booking_id"] is None, "no booking yet"
    booking_id = _booking(tag, {"email": contact["email"].upper(), "phone": ""}, notes="Quote from website")
    services.after_booking_created(booking_id)
    linked = furniture_lists.get_for_booking(booking_id)
    assert linked and linked["id"] == row["id"] and linked["link_method"] == "customer contact"
    # Then the customer re-sends a changed list: the booking (and Staff Portal) update automatically.
    customer = _customer()
    customer.post("/furniture/{0}/save".format(_token), json={"content": _content(boxes=25)})
    _age_enquiry(row["id"])
    assert _send_enquiry(row["public_id"], contact=contact).status_code == 200
    card = _staff_card(booking_id)
    assert card["updated"] and "Medium box (standard carton): 10 → 25 (+15)" in card["diff_texts"], card
    return True


def main():
    os.environ["FURNITURE_ENQUIRY_KEY"] = KEY
    tests = [
        test_booking_save_links_without_opening_the_page,
        test_edit_adding_reference_links_on_save,
        test_enquiry_with_contact_links_to_the_only_booking,
        test_contact_match_needs_one_booking_and_same_date,
        test_wrong_customer_is_never_linked,
        test_resubmitted_same_list_updates_booking_with_diff_and_history,
        test_new_list_from_same_customer_replaces_old_and_keeps_history,
        test_existing_booking_link_send_list_versions,
        test_gmail_import_carries_the_reference_and_links,
        test_backfill_for_lists_sent_before_history,
        test_no_fl_number_phone_written_differently_still_links,
        test_second_booking_with_spaced_phone_blocks_the_match,
        test_enquiry_first_booking_later_without_fl_number,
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
            print("FAIL:", test.__name__, "—", repr(exc)[:300])
    print("{0}/{1} passed".format(len(tests) - failed, len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
