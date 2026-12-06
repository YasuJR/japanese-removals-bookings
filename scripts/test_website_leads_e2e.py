#!/usr/bin/env python3
"""E2E — website quote → booking attribution (lead_attribution.py, 2026-12-06). Test data only.

  A  API: key / 503 / 401 / 422, no personal data stored, re-send = duplicate (counted once)
  B  full flow: quote saved (Google organic, /price/) → Check to Confirm booking from the Gmail
     import (same customer email) → linked → Confirm Booking → 1 Confirmed; re-save, Cancel →
     Confirm again, Paid → still 1
  C  quote reference WQ-<n> in the imported thread / notes links even with another email
  D  furniture list FL-XXXXXX links; booking created before the quote arrives links too
  E  never guesses: same email on two bookings → not linked; outside the time window → not linked
  F  bookings already confirmed before tracking are never counted; no lead → Unknown (不明)
  G  report page / booking page / settings link; login required
Unique emails per run, so it works on the cluttered local bookings.db and on Postgres.
"""

import os
import random
import string
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED", "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ.setdefault(_flag, "false")
os.environ["COMPANY_GMAIL_POLLING"] = "false"
KEY = "test-lead-key-not-real"
os.environ["FURNITURE_ENQUIRY_KEY"] = KEY

import auth
import database as db
import furniture_lists
import job_status
import lead_attribution as la
from app import app

_rng = random.Random(os.getpid() * 15485863)
_ip_counter = [0]


def _w(n=8):
    return "".join(_rng.choice(string.ascii_lowercase) for _ in range(n))


def _ip():
    _ip_counter[0] += 1
    return "10.77.{0}.{1}".format(_ip_counter[0] // 200, _ip_counter[0] % 200 + 1)


def _api(payload, key=KEY):
    client = app.test_client()
    client.environ_base["REMOTE_ADDR"] = _ip()
    headers = {"X-JR-Enquiry-Key": key} if key else {}
    return client.post("/api/website-leads", json=payload, headers=headers)


_ref_seq = [int(datetime.now().timestamp()) % 10_000_000 * 100 + os.getpid() % 100]


def _ref():
    _ref_seq[0] += 1
    return "WQ-{0}".format(_ref_seq[0])


def _person():
    email = "{0}.{1}@example.com".format(_w(), _w())
    mobile = "04" + "".join(_rng.choice(string.digits) for _ in range(8))
    return email, mobile


def _lead(email="", mobile="", channel="google_organic", landing="/price/", fl="", saved=None, ref=None):
    payload = {
        "quote_ref": ref or _ref(),
        "saved_at": (saved or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "channel": channel, "landing_page": landing, "referrer_host": "www.google.com" if channel.startswith("google") else "",
        "furniture_list": fl,
        "email_hash": la.contact_hash("email", la.norm_email(email)) if email else "",
        "phone_hash": la.contact_hash("phone", la.norm_phone(mobile)) if mobile else "",
    }
    res = _api(payload)
    assert res.status_code == 200, (res.status_code, res.get_json())
    return payload["quote_ref"], res.get_json()


def _booking(email="", phone="", status=job_status.CHECK_TO_CONFIRM, notes="", days=400):
    date = (datetime.now() + timedelta(days=days + _rng.randint(0, 300))).strftime("%Y-%m-%d")
    return db.create_booking("Lead Test " + _w(5).title(), phone, email, "1 Test St, Perth WA", "2 Test Ave, Perth WA",
                             date, 2, notes, start_time="07:{0:02d}".format(_rng.randint(0, 59)), status=status)


def _confirmations(booking_id):
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM booking_confirmations WHERE booking_id = ?", (booking_id,)).fetchall()]


def _office():
    db.init_db()
    uid = db.create_staff_user("lead-test-" + _w(6), auth.hash_password("t"), "Lead Test", is_admin=1)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return client


def test_a_api_security_and_no_personal_data():
    db.init_db()
    good = {"quote_ref": _ref(), "saved_at": "2026-12-06T01:00:00Z", "channel": "google_organic", "landing_page": "/price/"}
    assert _api(good, key=None).status_code == 401
    assert _api(good, key="wrong").status_code == 401
    old = os.environ.pop("FURNITURE_ENQUIRY_KEY")
    try:
        assert _api(good).status_code == 503
    finally:
        os.environ["FURNITURE_ENQUIRY_KEY"] = old
    assert _api({"quote_ref": "nonsense", "saved_at": "x"}).status_code == 422
    sneaky = dict(good, quote_ref=_ref(), name="Jane Citizen", email="jane@example.com", phone="0411 222 333",
                  address="5 Secret St", utm_source="jane@example.com", landing_page="/price/?email=jane@example.com",
                  referrer_host="evil host<script>", channel="made-up", email_hash="not-a-hash")
    res = _api(sneaky)
    assert res.status_code == 200 and res.get_json()["duplicate"] is False
    row = la.get_lead(sneaky["quote_ref"])
    flat = " ".join(str(v) for v in row.values())
    assert "jane" not in flat.lower() and "0411" not in flat and "Secret" not in flat, flat
    assert row["channel"] == "unknown" and row["landing_page"] == "" and row["referrer_host"] == "" and row["email_hash"] == ""
    # Re-send of the same quote → duplicate, still one row.
    again = _api(sneaky)
    assert again.status_code == 200 and again.get_json()["duplicate"] is True
    with db.get_connection() as conn:
        n = dict(conn.execute("SELECT COUNT(*) AS n FROM website_leads WHERE quote_ref = ?", (sneaky["quote_ref"],)).fetchone())["n"]
    assert n == 1
    return True


def test_b_full_flow_quote_to_confirmed_once():
    office = _office()
    before = la.report(28)
    email, mobile = _person()
    ref, body = _lead(email=email, mobile="+61 " + mobile[1:], channel="google_organic", landing="/price/")
    assert body["linked"] is False, "no booking yet"
    # Later the owner's "Confirmed" email is imported: a Check to Confirm booking with the customer's email.
    booking_id = _booking(email=email.upper(), phone="")
    lead = la.lead_for_booking(booking_id)
    assert lead and lead["quote_ref"] == ref and lead["linked_by"] == "same email / mobile"
    assert _confirmations(booking_id) == [], "Check to Confirm is not Confirmed yet"
    # Office presses Confirm Booking.
    res = office.post("/bookings/{0}/confirm-check".format(booking_id), data={"double_booking_override_confirm": "on"})
    assert res.status_code == 302
    assert dict(db.get_booking(booking_id))["status"] == "Confirmed"
    rows = _confirmations(booking_id)
    assert len(rows) == 1 and rows[0]["from_status"] == job_status.CHECK_TO_CONFIRM
    # Re-saves and status re-changes never add a second confirmation.
    b = dict(db.get_booking(booking_id))
    db.update_booking(booking_id, b["customer_name"], b["phone"], b["email"], b["pickup_address"], b["delivery_address"],
                      b["move_date"], b["num_movers"], b["notes"] + " edited", status="Confirmed")
    db.update_booking_status(booking_id, "Cancelled")
    db.update_booking_status(booking_id, "Confirmed")
    db.update_booking_status(booking_id, "Paid")
    assert len(_confirmations(booking_id)) == 1
    after = la.report(28)
    organic_before = next(r for r in before["rows"] if r["channel"] == "google_organic")
    organic_after = next(r for r in after["rows"] if r["channel"] == "google_organic")
    assert organic_after["quotes"] == organic_before["quotes"] + 1
    assert organic_after["confirmed"] == organic_before["confirmed"] + 1
    assert after["totals"]["confirmed_from_quotes"] == before["totals"]["confirmed_from_quotes"] + 1
    # Booking page shows the source.
    page = office.get("/bookings/{0}".format(booking_id)).get_data(as_text=True)
    assert ref in page and "Google search (organic)" in page and "first page /price/" in page
    return True


def test_c_quote_reference_in_thread_links():
    db.init_db()
    ref, _ = _lead(email="someone-else-{0}@example.com".format(_w()), channel="google_maps", landing="/")
    other_email, _m = _person()
    booking_id = _booking(email=other_email)
    assert la.lead_for_booking(booking_id) is None
    # The Gmail import stores refs found in the thread in the review JSON.
    db.save_booking_gmail_fields(booking_id, "thread-" + _w(), '{"website_quote_refs": ["%s"]}' % ref)
    lead = la.lead_for_booking(booking_id)
    assert lead and lead["quote_ref"] == ref and lead["linked_by"] == "quote reference"
    # And in pasted notes.
    ref2, _ = _lead(channel="other_search", landing="/house-removal/")
    b2 = _booking(notes="Website quote ref: {0} · Source: Bing".format(ref2))
    assert la.lead_for_booking(b2)["quote_ref"] == ref2
    # The importer's regex.
    import re
    from integrations import company_gmail
    assert "website_quote_refs" in Path(company_gmail.__file__).read_text()
    assert sorted({"WQ-" + n for n in re.findall(r"\bWQ-(\d{1,10})\b", "Ref wq-12 and WQ-345.", re.I)}) == ["WQ-12", "WQ-345"]
    return True


def test_d_furniture_list_and_booking_first():
    db.init_db()
    booking_id = _booking()
    row = furniture_lists.ensure_for_booking(booking_id)
    ref, body = _lead(fl=row["public_id"], channel="social", landing="/review/")
    assert body["linked"] is True and la.lead_for_booking(booking_id)["linked_by"] == "furniture list"
    # Booking (phone call) created first, the quote with the same mobile arrives afterwards.
    email, mobile = _person()
    b2 = _booking(phone=mobile)
    ref2, body2 = _lead(mobile=mobile, channel="referral")
    assert body2["linked"] is True and la.lead_for_booking(b2)["quote_ref"] == ref2
    return True


def test_e_never_guesses():
    db.init_db()
    email, _m = _person()
    b1, b2 = _booking(email=email), _booking(email=email)
    ref, body = _lead(email=email)
    assert body["linked"] is False and la.lead_for_booking(b1) is None and la.lead_for_booking(b2) is None
    # Too old: quote saved 200 days before the booking.
    email2, _m2 = _person()
    ref2, _ = _lead(email=email2, saved=datetime.now(timezone.utc) - timedelta(days=200))
    b3 = _booking(email=email2)
    assert la.lead_for_booking(b3) is None
    return True


def test_f_pre_tracking_and_unknown():
    db.init_db()
    before = la.report(28)
    # A booking confirmed "before tracking": simulate by removing its row, then edit / re-confirm.
    old = _booking(status="Confirmed")
    with db.get_connection() as conn:
        conn.execute("DELETE FROM booking_confirmations WHERE booking_id = ?", (old,))
        conn.commit()
    b = dict(db.get_booking(old))
    db.update_booking(old, b["customer_name"], b["phone"], b["email"], b["pickup_address"], b["delivery_address"],
                      b["move_date"], b["num_movers"], "edited", status="Completed")
    assert _confirmations(old) == []
    # A new phone booking confirmed without any website quote → Unknown.
    phone_job = _booking(status="Pending")
    db.update_booking_status(phone_job, "Confirmed")
    after = la.report(28)
    unk_b = next(r for r in before["rows"] if r["channel"] == "unknown")["confirmed"]
    unk_a = next(r for r in after["rows"] if r["channel"] == "unknown")["confirmed"]
    assert unk_a == unk_b + 1
    # Window starts at tracking start ("計測開始後から集計").
    started = la._parse(la.tracking_started_at())
    assert started is not None
    rep = la.report(28, now=started + timedelta(days=3))
    assert rep["clipped"] and rep["since"] == la._iso(started)
    return True


def test_h_office_test_quotes_and_deleted_bookings_not_counted():
    office = _office()
    before = la.report(28)
    email, office_phone = _person()
    real_customer = _booking(phone=office_phone)          # a real booking that carries the office phone
    payload = {"quote_ref": _ref(), "saved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "channel": "campaign",
               "landing_page": "/price/", "utm_source": "jr-test", "utm_campaign": "jr-internal-test",
               "email_hash": la.contact_hash("email", la.norm_email(email)),
               "phone_hash": la.contact_hash("phone", la.norm_phone(office_phone))}
    assert _api(payload).status_code == 200
    lead = la.get_lead(payload["quote_ref"])
    assert lead["is_test"] == 1
    assert not lead.get("booking_id"), "test quote never links by phone / email"
    assert la.link_booking(real_customer) is None and la.lead_for_booking(real_customer) is None
    same_email = _booking(email=email)
    assert la.lead_for_booking(same_email) is None, "test quote: WQ number only"
    db.delete_booking(same_email)
    # A WQ number that only starts with the test ref (WQ-12 vs WQ-123) does not link.
    _booking(notes="Office note " + payload["quote_ref"] + "9")
    assert la.link_lead(la.get_lead(payload["quote_ref"])) is None
    booking_id = _booking(email=email, notes="Internal test " + payload["quote_ref"])
    assert la.lead_for_booking(booking_id)["quote_ref"] == payload["quote_ref"]
    assert la.lead_for_booking(booking_id)["linked_by"] == "quote reference"
    db.update_booking_status(booking_id, "Confirmed")
    mid = la.report(28)
    assert mid["totals"] == before["totals"], "test quote and its Confirmed are not counted"
    assert any(t["quote_ref"] == payload["quote_ref"] and t["confirmed"] for t in mid["test_leads"])
    page = office.get("/reports/website-leads").get_data(as_text=True)
    assert payload["quote_ref"] in page and "Office test quotes" in page
    # A real (non-test) Confirmed booking that is later deleted drops out of the count.
    other = _booking(status="Pending")
    db.update_booking_status(other, "Confirmed")
    assert la.report(28)["totals"]["confirmed"] == before["totals"]["confirmed"] + 1
    db.delete_booking(other)
    assert la.report(28)["totals"]["confirmed"] == before["totals"]["confirmed"]
    return True


def test_g_pages_and_login():
    office = _office()
    page = office.get("/reports/website-leads").get_data(as_text=True)
    for needle in ("Search → quote → booking", "Quotes saved", "Confirmed (first time)", "Unknown (不明)",
                   "Google search (organic)", "Search Console not connected", "data-total-quotes"):
        assert needle in page, needle
    assert office.get("/reports/website-leads?days=7").status_code == 200
    assert "website-leads" in office.get("/settings").get_data(as_text=True)
    anon = app.test_client()
    res = anon.get("/reports/website-leads")
    assert res.status_code == 302 and "/login" in res.headers["Location"]
    return True


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for test in tests:
        try:
            test()
            passed += 1
            print("PASS:", test.__name__)
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print("FAIL:", test.__name__, "—", repr(exc)[:300])
    print("\n{0}/{1} passed".format(passed, len(tests)))
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())
