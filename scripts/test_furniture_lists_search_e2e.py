#!/usr/bin/env python3
"""E2E — Admin Furniture Lists live search (2026-12-06).

  A  FL reference: start / middle / end, any case, with or without "FL-"
  B  customer name (list contact or linked booking), email — partial, any case, several words
  C  phone: spaces, hyphens, +61 vs 04, partial digits
  D  booking ID ("123" / "#123")
  E  empty query → every saved list (not only the first page), newest update first; results keep that order
  F  read only: searching never writes, never runs the auto-match sweep, never links
  G  page markup: big search box, count, × clear, no "FL-XXXXXX" box; ?q= works without JS
  H  office login required (search endpoint and page)
Unique names / numbers per run, so it works on the cluttered local bookings.db.
"""

import os
import random
import string
import sys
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
from app import app

_rng = random.Random(os.getpid() * 104729)


def _word(n=8):
    return "".join(_rng.choice(string.ascii_lowercase) for _ in range(n)).capitalize()


def _digits(n):
    return "".join(_rng.choice(string.digits) for _ in range(n))


def _office():
    db.init_db()
    label = "fl-search-{0}-{1}".format(os.getpid(), _word(5).lower())
    uid = db.create_staff_user(label, auth.hash_password("test"), "Search Test", is_admin=1)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    return client


def _list(name="", phone="", email="", booking_id=None, updated_at=None):
    """Test fixture: a list with contact details (set directly, so no matching runs)."""
    row = furniture_lists.create_list(source="website" if booking_id is None else "booking", booking_id=booking_id)
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE furniture_lists SET contact_name = ?, contact_phone = ?, contact_email = ?, status = 'submitted', "
            "updated_at = COALESCE(?, updated_at) WHERE id = ?",
            (name, phone, email, updated_at, row["id"]),
        )
        conn.commit()
    return furniture_lists.get_by_id(row["id"])


def _ids(client, q):
    res = client.get("/furniture-lists/search", query_string={"q": q})
    assert res.status_code == 200, res.status_code
    assert "no-store" in res.headers.get("Cache-Control", "")
    data = res.get_json()
    assert data["count"] == data["html"].count('class="customer-link"'), "count matches the rows sent"
    return data, [int(x) for x in __import__("re").findall(r'href="/furniture-lists/(\d+)"', data["html"])]


def test_case_a_fl_reference_partial():
    office = _office()
    row = _list(name=_word() + " " + _word())
    ref = row["public_id"]            # e.g. FL-3HSFJ2
    code = ref.split("-", 1)[1]
    for q in (code[:1], code[:3], code[2:5], code[-3:], code.lower(), ref.lower(), "fl-" + code[:2], "Fl" + code, " " + code + " "):
        _data, ids = _ids(office, q)
        assert row["id"] in ids, q
    # Wrong characters → not found; results only contain lists whose reference contains the query (for a ref-like query).
    _data, ids = _ids(office, code + "ZZQ")
    assert row["id"] not in ids
    # The fixed "FL-" prefix itself is not matched by single letters ("f" must not return every list).
    fields = furniture_lists._search_fields({"public_id": "FL-ABC123", "contact_name": "John Smith", "booking_id": None})
    assert not furniture_lists._matches_token(fields, "f") and not furniture_lists._matches_token(fields, "l")
    for q in ("fl", "fl-", "fl-ab", "flabc", "c12", "123", "abc123", "smi"):
        assert furniture_lists._matches_token(fields, q), q
    assert not furniture_lists._matches_token(fields, "fl-c3")
    return True


def test_case_b_name_email_partial():
    office = _office()
    first, last = _word(), _word(9)
    email = "{0}.{1}@example.com".format(first.lower(), last.lower())
    row = _list(name="{0} {1}".format(first, last), email=email)
    for q in (first[:1] + first[1:3].upper(), last[2:7], last.upper(), "{0} {1}".format(last[:4], first[:3]),
              email[:6], email.upper(), "{0}@example".format(last.lower()[-4:])):
        _data, ids = _ids(office, q)
        assert row["id"] in ids, q
    _data, ids = _ids(office, last + " nomatchword")
    assert row["id"] not in ids, "all words must match"
    # Linked booking's customer name, phone and email are searchable too.
    bname = "{0} {1}".format(_word(), _word(10))
    bphone = "04" + _digits(8)
    booking_id = db.create_booking(bname, bphone, bname.split()[1].lower() + "@example.org",
                                   "1 Test St, Perth", "2 Test Ave, Perth", "2030-01-15", 2, "")
    linked = _list(booking_id=booking_id)
    for q in (bname.split()[1][3:8].lower(), bname.split()[1].lower() + "@example.o", bphone[-5:]):
        _data, ids = _ids(office, q)
        assert linked["id"] in ids, q
    return True


def test_case_c_phone_formats():
    office = _office()
    mobile = "04" + _digits(8)                 # 04XXXXXXXX
    stored = "+61 {0} {1} {2}".format(mobile[1:4], mobile[4:7], mobile[7:])   # +61 4XX XXX XXX
    row = _list(name=_word(), phone=stored)
    for q in (mobile, "{0} {1} {2}".format(mobile[:4], mobile[4:7], mobile[7:]), "{0}-{1}-{2}".format(mobile[:4], mobile[4:7], mobile[7:]),
              "+61" + mobile[1:], "+61 {0} {1} {2}".format(mobile[1:4], mobile[4:7], mobile[7:]), "61" + mobile[1:],
              mobile[4:9], "{0} {1}".format(mobile[4:7], mobile[7:]), "(" + mobile[:4] + ") " + mobile[4:]):
        _data, ids = _ids(office, q)
        assert row["id"] in ids, q
    # Stored as 04… and searched as +61… also matches.
    mobile2 = "04" + _digits(8)
    row2 = _list(name=_word(), phone="{0}-{1}-{2}".format(mobile2[:4], mobile2[4:7], mobile2[7:]))
    _data, ids = _ids(office, "+61 " + mobile2[1:])
    assert row2["id"] in ids and row["id"] not in ids
    return True


def test_case_d_booking_id():
    office = _office()
    booking_id = db.create_booking(_word() + " " + _word(), "04" + _digits(8), "", "1 Test St, Perth",
                                   "2 Test Ave, Perth", "2030-02-01", 2, "")
    row = _list(booking_id=booking_id)
    for q in (str(booking_id), "#" + str(booking_id)):
        _data, ids = _ids(office, q)
        assert row["id"] in ids, q
    return True


def test_case_e_empty_shows_all_newest_first():
    office = _office()
    tag = _word(10)
    old = _list(name=tag + " Old", updated_at="2000-01-01T00:00:00+00:00")
    new = _list(name=tag + " New", updated_at="2099-01-01T00:00:00+00:00")
    data, ids = _ids(office, "")
    total = furniture_lists.count_lists()
    assert data["count"] == data["total"] == total == len(ids), (data["count"], total)
    assert old["id"] in ids and new["id"] in ids, "every saved list, not only the first page"
    assert ids.index(new["id"]) < ids.index(old["id"])
    _data, ids = _ids(office, tag)
    assert ids == [new["id"], old["id"]], ids
    page = office.get("/furniture-lists").get_data(as_text=True)
    assert "{0} lists".format(total) in page or "{0} list<".format(total) in page
    return True


def _snapshot():
    with db.get_connection() as conn:
        lists = [tuple(dict(r).values()) for r in conn.execute("SELECT * FROM furniture_lists ORDER BY id").fetchall()]
        sugg = [tuple(dict(r).values()) for r in conn.execute("SELECT * FROM furniture_link_suggestions ORDER BY id").fetchall()]
        log = conn.execute("SELECT COUNT(*) AS n FROM furniture_link_log").fetchone()
    return lists, sugg, dict(log)["n"]


def test_case_f_search_is_read_only():
    office = _office()
    name = "{0} {1}".format(_word(), _word())
    mobile = "04" + _digits(8)
    # An unlinked list whose contact matches a booking: a search must NOT link it.
    db.create_booking(name, mobile, "", "1 Test St, Perth", "2 Test Ave, Perth", "2030-03-01", 2, "")
    row = _list(name=name, phone=mobile)
    calls = []
    real_sweep, real_rematch = fm.maybe_sweep, fm.rematch_all
    fm.maybe_sweep = lambda *a, **k: calls.append("sweep")
    fm.rematch_all = lambda *a, **k: calls.append("rematch")
    try:
        before = _snapshot()
        for q in ("", name, mobile, row["public_id"], "a", "#1", "+61 4"):
            _ids(office, q)
            assert office.get("/furniture-lists", query_string={"q": q or "x"}).status_code == 200
        after = _snapshot()
    finally:
        fm.maybe_sweep, fm.rematch_all = real_sweep, real_rematch
    assert calls == [], calls
    assert before == after, "search changed stored data"
    assert furniture_lists.get_by_id(row["id"])["booking_id"] is None
    return True


def test_case_g_page_markup_and_no_js_fallback():
    office = _office()
    row = _list(name=_word(11))
    page = office.get("/furniture-lists").get_data(as_text=True)
    for needle in ('class="fl-search-input"', 'type="search" name="q"', "data-fl-search-clear", "data-fl-search-count",
                   'data-search-url="/furniture-lists/search"', "data-fl-search-rows", 'addEventListener("input"'):
        assert needle in page, needle
    assert "FL-XXXXXX" not in page and ">Open</button>" not in page
    code = row["public_id"].split("-", 1)[1]
    res = office.get("/furniture-lists", query_string={"q": code.lower()})
    html = res.get_data(as_text=True)
    assert res.status_code == 200 and row["public_id"] in html and 'value="{0}"'.format(code.lower()) in html
    assert " match “{0}”".format(code.lower()) in html
    none = office.get("/furniture-lists", query_string={"q": "zzqqxxnomatch"}).get_data(as_text=True)
    assert "No furniture lists match." in none and "0 of " in none
    css = (ROOT / "static" / "style.css").read_text()
    assert "min-height: 52px" in css and ".fl-search-clear" in css
    return True


def test_case_h_login_required():
    anon = app.test_client()
    for path in ("/furniture-lists/search?q=fl", "/furniture-lists?q=fl"):
        res = anon.get(path)
        assert res.status_code == 302 and "/login" in res.headers["Location"], path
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
