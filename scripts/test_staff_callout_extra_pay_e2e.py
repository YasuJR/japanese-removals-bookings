#!/usr/bin/env python3
"""E2E — Additional Work Period call-out in staff hours + Staff Portal Extra Pay editing (2026-12-16).

Call out per person
  A  main crew = main call-out, Additional-only = the Additional call-out, on both = the larger once
  B  Staff Portal Today / Weekly totals / All Staff per-person / weekly PDF show it ("Additional")
  C  existing bookings (saved before the fix, columns written directly) count without a re-save
  D  no Additional Crew → nothing changes; the invoice (call-out lines, totals) never changes
Extra Pay
  E  presets 0/15/30/45/60/90/120 + typed minutes; replaces (never adds to) the saved value;
     0 / Remove deletes it; Actual Hours, the booking, the invoice and other staff unchanged
  F  Paid Hours, weekly totals and the weekly PDF follow at once
  G  bad input (negative, text, decimals, > 600) → error, nothing saved
  H  All Staff Edit: one Extra Pay field per person (main + Additional), only changed values
     written, an error saves nothing (not even the booking fields)
  I  owner only (non-admin office user 403); Additional-only staff can be edited; old
     +0.5hr buttons still work; Star Points untouched
  J  Edit panel markup (individual + All Staff), saved non-preset minutes kept as an option
"""

import os
import re
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED", "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ.setdefault(_flag, "false")

import fitz  # noqa: E402

import auth  # noqa: E402
import database as db  # noqa: E402
import invoice  # noqa: E402
import staff_job_times  # noqa: E402
import staff_portal  # noqa: E402
from app import app  # noqa: E402
from dashboard_data import perth_today  # noqa: E402
from test_additional_work_period_e2e import (  # noqa: E402
    _booking,
    _booking_dict,
    _client,
    _crew,
    _form,
    _p2,
    _save,
    _staff_paid,
    _tag,
    _totals,
)

TODAY = perth_today()


def _completed_job(main_names, extra_names=(), *, p2_callout="45", main_callout=30, when=None,
                   p2_start="11:00", p2_finish="15:00"):
    client = _client()
    when = when or TODAY
    bid = _booking(",".join(main_names), move_date=when.isoformat(), status="Completed",
                   callout_minutes=main_callout)
    form = _form(bid, list(main_names), status="Completed")
    if extra_names or p2_callout:
        form.update(_p2(start=p2_start, finish=p2_finish, callout=p2_callout, crew=list(extra_names)))
    _save(client, bid, form)
    return client, bid


def _portal_job(name, crew_id, bid, range_key="today"):
    portal = staff_portal.build_staff_portal(name, range_key, TODAY, view_staff_id=crew_id)
    jobs = [j for j in portal["jobs"] if j["id"] == bid]
    assert jobs, (name, range_key, bid)
    return jobs[0], portal


def _pdf_text(data):
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return " ".join(" ".join(page.get_text().split()) for page in doc)
    finally:
        doc.close()


def _post_edit(client, bid, staff_id, **fields):
    data = {"range": "week", "week": "0", "staff_id": str(staff_id)}
    data.update(fields)
    return client.post("/staff/bookings/{0}/edit".format(bid), data=data)


def _flash_errors(client):
    with client.session_transaction() as sess:
        flashes = sess.pop("_flashes", [])
        return [m for cat, m in flashes if cat == "error"]


# ---------------------------------------------------------------- call out


def test_a_callout_per_person():
    a, a_id = _crew("CoMain")
    b, b_id = _crew("CoExtra")
    c, c_id = _crew("CoBoth")
    _client_, bid = _completed_job([a, c], [b, c], p2_callout="45")
    paid_a, times_a = _staff_paid(bid, a, a_id)
    paid_b, times_b = _staff_paid(bid, b, b_id)
    paid_c, times_c = _staff_paid(bid, c, c_id)
    assert paid_a == 4.5, paid_a                    # 08–12 + main 30 min
    assert paid_b == round(4 + 0.75, 2), paid_b     # 11–15 + Additional 45 min (no main call-out)
    assert paid_c == round(7 + 0.75, 2), paid_c     # 08–15 merged + the larger (45) once, never 30+45
    booking = _booking_dict(bid)
    parts = staff_job_times.staff_callout_parts
    assert parts(booking, times_a["effective_row"])[2] == "main"
    assert parts(booking, times_b["effective_row"])[1:] == (45, "additional")
    assert parts(booking, times_c["effective_row"])[1:] == (45, "additional")
    # Main call-out larger than the Additional one → someone on both keeps the main one.
    d, d_id = _crew("CoBoth2")
    _c2, bid2 = _completed_job([d], [d], p2_callout="15", main_callout=60)
    paid_d, times_d = _staff_paid(bid2, d, d_id)
    assert staff_job_times.staff_callout_parts(_booking_dict(bid2), times_d["effective_row"])[1:] == (60, "main")
    assert paid_d == round(7 + 1.0, 2), paid_d
    # Additional call-out 0 → Additional-only staff get no call-out.
    e, e_id = _crew("CoExtra0")
    f, _f_id = _crew("CoMain0")
    _c3, bid3 = _completed_job([f], [e], p2_callout="0")
    assert _staff_paid(bid3, e, e_id)[0] == 4.0
    return True


def test_b_staff_portal_views_and_pdf():
    a, a_id = _crew("CoMain")
    b, b_id = _crew("CoExtra")
    client, bid = _completed_job([a], [b], p2_callout="45")
    job_b, _ = _portal_job(b, b_id, bid)
    assert job_b["callout_hours"] == 0.75 and job_b["paid_hours"] == 4.75, job_b
    assert job_b["callout_hours_label"] == "+ 0.75hr (45 min, Additional)", job_b["callout_hours_label"]
    job_a, _ = _portal_job(a, a_id, bid)
    assert job_a["callout_hours"] == 0.5 and job_a["callout_hours_label"] == "+ 0.5hr (30 min)"
    weekly_job, weekly = _portal_job(b, b_id, bid, "week")
    assert weekly_job["paid_hours"] == 4.75
    totals = weekly["summary"]
    assert totals["callout_hours"] >= 0.75 and totals["paid_hours"] >= 4.75, totals
    all_today = staff_portal.build_staff_portal("", "today", TODAY, view_staff_id="all")
    blocks = {blk["staff"]: blk for blk in all_today["today_by_staff"]}
    assert blocks[b]["paid_display"] == "4.75hr", blocks[b]
    res = client.get("/staff/weekly/schedule.pdf?staff_id={0}".format(b_id))
    assert res.status_code == 200 and res.data[:4] == b"%PDF"
    text = _pdf_text(res.data)
    assert "45 min, Additional" in text, text[:800]
    assert "4.75hr" in text, text[:800]
    return True


def test_c_existing_booking_without_resave():
    a, a_id = _crew("CoOldMain")
    b, b_id = _crew("CoOldExtra")
    bid = _booking(a, move_date=(TODAY - timedelta(days=1)).isoformat(), status="Completed")
    # As saved before this fix (written straight to the DB, no app save afterwards).
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE bookings SET work_period_2_start = ?, work_period_2_finish = ?, work_period_2_movers = ?, "
            "work_period_2_rate = ?, work_period_2_callout_minutes = ?, work_period_2_crew = ? WHERE id = ?",
            ("12:00", "15:00", 2, 180.0, 60, b, bid),
        )
        conn.commit()
    assert _staff_paid(bid, b, b_id)[0] == 4.0   # 3h + 60 min Additional call-out
    assert _staff_paid(bid, a, a_id)[0] == 4.5   # main unchanged
    return True


def test_d_no_additional_crew_and_invoice_unchanged():
    a, a_id = _crew("CoSolo")
    client, bid = _completed_job([a], [], p2_callout="45")   # Period 2 + call-out but no Additional Crew
    assert _staff_paid(bid, a, a_id)[0] == 4.5               # Additional call-out stays billing only
    b, _b_id = _crew("CoExtraInv")
    client2, bid2 = _completed_job([a], [b], p2_callout="45")
    totals = _totals(bid2)
    # Invoice: main call-out once ($90) + Additional call-out line (45 min × $180/h = $135).
    assert totals["callout_fee"] == 90.0 and totals["additional_callout_fee"] == 135.0, totals
    before = dict(db.get_booking(bid2))
    _staff_paid(bid2, b, _b_id)
    staff_portal.build_staff_portal(b, "week", TODAY, view_staff_id=_b_id)
    after = dict(db.get_booking(bid2))
    assert before == after
    assert _totals(bid2) == totals
    return True


# ---------------------------------------------------------------- Extra Pay


def test_e_extra_pay_minutes_replace_and_remove():
    a, a_id = _crew("EpMain")
    b, b_id = _crew("EpOther")
    client, bid = _completed_job([a, b], [], p2_callout="")
    booking_before = dict(db.get_booking(bid))
    base_paid, base_times = _staff_paid(bid, a, a_id)
    base_actual = staff_job_times.actual_hours(base_times["effective_row"])
    for minutes in (15, 30, 45, 60, 90, 120):
        res = _post_edit(client, bid, a_id, action="save_extra_pay", extra_pay_minutes=str(minutes))
        assert res.status_code == 302
        row = db.get_booking_crew_hours(bid, a_id)
        assert int(row["extra_paid_minutes"]) == minutes, row     # replaced, never added
        paid, times = _staff_paid(bid, a, a_id)
        assert paid == round(base_paid + minutes / 60.0, 2), (minutes, paid)
        assert staff_job_times.actual_hours(times["effective_row"]) == base_actual
    # Typed minutes win over the select.
    _post_edit(client, bid, a_id, action="save_extra_pay", extra_pay_minutes="30", extra_pay_custom="20")
    assert int(db.get_booking_crew_hours(bid, a_id)["extra_paid_minutes"]) == 20
    assert _staff_paid(bid, a, a_id)[0] == round(base_paid + 20 / 60.0, 2)
    # Other staff, the booking and the invoice untouched.
    assert db.get_booking_crew_hours(bid, b_id) is None
    assert dict(db.get_booking(bid)) == booking_before
    # 0 removes it; an Extra-Pay-only row is deleted.
    _post_edit(client, bid, a_id, action="save_extra_pay", extra_pay_minutes="0")
    assert db.get_booking_crew_hours(bid, a_id) is None
    assert _staff_paid(bid, a, a_id)[0] == base_paid
    # Remove keeps personal times.
    _post_edit(client, bid, a_id, start_time="09:00", finish_time="12:00", extra_pay_minutes="45")
    row = db.get_booking_crew_hours(bid, a_id)
    assert row["start_time"] == "09:00" and int(row["extra_paid_minutes"]) == 45, row
    _post_edit(client, bid, a_id, action="clear_extra_pay")
    row = db.get_booking_crew_hours(bid, a_id)
    assert row["start_time"] == "09:00" and int(row["extra_paid_minutes"] or 0) == 0, row
    return True


def test_f_weekly_totals_and_pdf_follow():
    a, a_id = _crew("EpWeek")
    client, bid = _completed_job([a], [], p2_callout="")
    before = staff_portal.build_staff_portal(a, "week", TODAY, view_staff_id=a_id)["summary"]["paid_hours"]
    _post_edit(client, bid, a_id, action="save_extra_pay", extra_pay_minutes="90")
    job, weekly = _portal_job(a, a_id, bid, "week")
    assert job["extra_pay_hours_label"] == "+1.5hr" and job["extra_paid_minutes"] == 90
    assert weekly["summary"]["paid_hours"] == round(before + 1.5, 2), (before, weekly["summary"])
    text = _pdf_text(client.get("/staff/weekly/schedule.pdf?staff_id={0}".format(a_id)).data)
    assert "+1.5hr" in text, text[:800]
    return True


def test_g_bad_input_saves_nothing():
    a, a_id = _crew("EpBad")
    client, bid = _completed_job([a], [], p2_callout="")
    _post_edit(client, bid, a_id, action="save_extra_pay", extra_pay_minutes="30")
    for bad in ("-5", "abc", "12.5", "601"):
        _post_edit(client, bid, a_id, action="save_extra_pay", extra_pay_custom=bad)
        assert _flash_errors(client), bad
        assert int(db.get_booking_crew_hours(bid, a_id)["extra_paid_minutes"]) == 30, bad
        # The times form refuses it too, without touching the saved row.
        _post_edit(client, bid, a_id, start_time="09:30", finish_time="12:00", extra_pay_custom=bad)
        row = db.get_booking_crew_hours(bid, a_id)
        assert not (row.get("start_time") or "") and int(row["extra_paid_minutes"]) == 30, (bad, row)
    return True


def test_h_all_staff_edit_per_person():
    a, a_id = _crew("EpAllA")
    b, b_id = _crew("EpAllB")
    x, x_id = _crew("EpAllX")
    client, bid = _completed_job([a, b], [x], p2_callout="30")
    row = dict(db.get_booking(bid))
    base = {
        "start_time": "08:00", "finish_time": "12:00", "callout_minutes": "30", "status": "Completed",
        "crew": [a, b], "notes": "all staff edit",
    }
    # One error → nothing saved (booking notes unchanged, no Extra Pay).
    data = dict(base)
    data["extra_pay__{0}__extra_pay_minutes".format(a_id)] = "45"
    data["extra_pay__{0}__extra_pay_custom".format(b_id)] = "-1"
    res = _post_edit(client, bid, "all", **data)
    assert res.status_code == 302 and _flash_errors(client)
    assert dict(db.get_booking(bid))["notes"] == row["notes"]
    assert db.get_booking_crew_hours(bid, a_id) is None
    # Valid: a 45, b unchanged (0 → 0), x (Additional) typed 20.
    data = dict(base)
    data["extra_pay__{0}__extra_pay_minutes".format(a_id)] = "45"
    data["extra_pay__{0}__extra_pay_minutes".format(b_id)] = "0"
    data["extra_pay__{0}__extra_pay_minutes".format(x_id)] = "0"
    data["extra_pay__{0}__extra_pay_custom".format(x_id)] = "20"
    res = _post_edit(client, bid, "all", **data)
    assert res.status_code == 302 and not _flash_errors(client)
    assert int(db.get_booking_crew_hours(bid, a_id)["extra_paid_minutes"]) == 45
    assert db.get_booking_crew_hours(bid, b_id) is None
    assert int(db.get_booking_crew_hours(bid, x_id)["extra_paid_minutes"]) == 20
    assert dict(db.get_booking(bid))["notes"] == "all staff edit"
    assert _staff_paid(bid, x, x_id)[0] == round(4 + 0.5 + 20 / 60.0, 2)  # 11–15 + Additional 30 + 20 min
    return True


def test_i_permissions_old_buttons_star_points():
    a, a_id = _crew("EpPerm")
    x, x_id = _crew("EpPermExtra")
    client, bid = _completed_job([a], [x], p2_callout="0")
    # Non-admin office user: refused, nothing saved.
    label = "ep-staff-{0}".format(_tag())
    uid = db.create_staff_user(label, auth.hash_password("test"), "Not Owner", is_admin=0)
    other = app.test_client()
    with other.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = label
    res = _post_edit(other, bid, a_id, action="save_extra_pay", extra_pay_minutes="60")
    assert res.status_code == 403, res.status_code
    assert db.get_booking_crew_hours(bid, a_id) is None
    anon = _post_edit(app.test_client(), bid, a_id, action="save_extra_pay", extra_pay_minutes="60")
    assert anon.status_code in (302, 401, 403) and db.get_booking_crew_hours(bid, a_id) is None
    # Additional-only staff can now be edited by the owner.
    _post_edit(client, bid, x_id, action="save_extra_pay", extra_pay_minutes="15")
    assert int(db.get_booking_crew_hours(bid, x_id)["extra_paid_minutes"]) == 15
    # Old +0.5hr buttons.
    stars_before = dict(db.get_crew_member(a_id)).get("star_points")
    _post_edit(client, bid, a_id, action="add_extra_pay")
    assert int(db.get_booking_crew_hours(bid, a_id)["extra_paid_minutes"]) == 30
    _post_edit(client, bid, a_id, action="add_extra_pay")      # pressing again never doubles it
    assert int(db.get_booking_crew_hours(bid, a_id)["extra_paid_minutes"]) == 30
    _post_edit(client, bid, a_id, action="clear_extra_pay")
    assert db.get_booking_crew_hours(bid, a_id) is None
    assert dict(db.get_crew_member(a_id)).get("star_points") == stars_before
    return True


def test_j_edit_panel_markup():
    a, a_id = _crew("EpUi")
    x, x_id = _crew("EpUiExtra")
    client, bid = _completed_job([a], [x], p2_callout="30")
    _post_edit(client, bid, a_id, action="save_extra_pay", extra_pay_custom="20")
    html = client.get("/staff?staff_id={0}&range=week".format(a_id)).get_data(as_text=True)
    assert 'name="extra_pay_minutes"' in html and 'name="extra_pay_custom"' in html
    assert 'value="save_extra_pay"' in html and "Remove Extra Pay" in html
    for minutes in (0, 15, 30, 45, 60, 90, 120):
        assert '<option value="{0}"'.format(minutes) in html, minutes
    assert '<option value="20" selected>' in html  # saved non-preset value kept and selected
    html_all = client.get("/staff?staff_id=all&range=today").get_data(as_text=True)
    assert "Extra Pay per staff" in html_all
    # Crew checkboxes = main crew only, so saving All Staff Edit never moves Additional Crew
    # into the main crew.
    assert re.search(r'name="crew" value="{0}" checked'.format(re.escape(a)), html_all)
    assert re.search(r'name="crew" value="{0}">'.format(re.escape(x)), html_all), "Additional crew ticked as main"
    assert 'name="extra_pay__{0}__extra_pay_minutes"'.format(a_id) in html_all
    assert 'name="extra_pay__{0}__extra_pay_minutes"'.format(x_id) in html_all
    # Viewers who can't edit never get the panel.
    anon = app.test_client().get("/staff?staff_id=all&range=today")
    if anon.status_code == 200:
        assert "extra_pay__" not in anon.get_data(as_text=True)
    return True


def main():
    db.init_db()
    tests = [
        test_a_callout_per_person,
        test_b_staff_portal_views_and_pdf,
        test_c_existing_booking_without_resave,
        test_d_no_additional_crew_and_invoice_unchanged,
        test_e_extra_pay_minutes_replace_and_remove,
        test_f_weekly_totals_and_pdf_follow,
        test_g_bad_input_saves_nothing,
        test_h_all_staff_edit_per_person,
        test_i_permissions_old_buttons_star_points,
        test_j_edit_panel_markup,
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

            print("FAIL:", test.__name__, "—", repr(exc)[:400])
            traceback.print_exc(limit=2)
    print("\n{0}/{1} passed".format(passed, len(tests)))
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _flat_rate_fixture import run_with_flat_rates

    sys.exit(run_with_flat_rates(main))
