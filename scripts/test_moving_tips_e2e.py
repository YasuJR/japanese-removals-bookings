#!/usr/bin/env python3
"""E2E — Moving Tips question box (moving_tips.py, 2026-12-06). Test data only; WordPress is faked
(an in-process fake and a real local HTTP server that checks the HMAC signature like the theme does).
  A  admin only: anonymous → login, non-admin office user → 403 (page, save, publish, import)
  B  opens on 確認待ち; shows English question / answer, Japanese summary, sources; no-store + noindex
  C  import: plain text only, duplicates (same / reworded question, also inside one batch) skipped
  D  drafts never leave the app: import / 下書き保存 / 保留 send nothing to WordPress
  E  OK・公開 sends exactly the edited on-screen text; published URL shown on 公開済み
  F  a stale screen (version changed elsewhere) is refused, nothing sent, typed text kept on the page
  G  publish failure keeps the draft (status, text, error shown); retry publishes once
  H  double press / lost response: one WordPress post only (fake WP keyed by tip_id)
  I  published tip: edit + 下書き保存 = "unpublished changes"; OK・公開 updates the same post; no 保留
  J  real HTTP: signature = HMAC(derived key, ts + "\\n" + body); old theme / firewall messages;
     /wp-json/ refused by the host firewall → same signed request to admin-post.php
  K  navigation: admins see Moving Tips (desktop + phone header + More); others don't
  L  the question is a wrapping box on iPhone but always saved / sent as one line
Unique questions per run, so it works on the cluttered local bookings.db and on Postgres.
"""
import hashlib
import hmac
import json
import os
import random
import string
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-local-tests-only")
for _flag in ("GOOGLE_CALENDAR_ENABLED", "GMAIL_INBOX_ENABLED", "XERO_ENABLED", "SMS_ENABLED", "STRIPE_ENABLED", "EMAIL_ENABLED"):
    os.environ.setdefault(_flag, "false")
os.environ["COMPANY_GMAIL_POLLING"] = "false"
KEY = "test-tips-key-not-real"
os.environ["FURNITURE_ENQUIRY_KEY"] = KEY

import auth  # noqa: E402
import database as db  # noqa: E402
import moving_tips as mt  # noqa: E402
from app import app  # noqa: E402

_rng = random.Random(os.getpid() * 7919)


def _w(n=7):
    return "".join(_rng.choice(string.ascii_lowercase) for _ in range(n))


def _client(admin=True):
    db.init_db()
    uid = db.create_staff_user("tips-test-" + _w(6), auth.hash_password("t"), "Tips Test", is_admin=1 if admin else 0)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return client


def _item(question=None, answer="Short answer. Second sentence.", **extra):
    item = {"question": question or "How do I move a {0} {1} safely in Perth?".format(_w(), _w()), "answer": answer,
            "summary_ja": "要約テスト", "notes_ja": "", "topic": "furniture",
            "sources": [{"type": "local_faq", "title": "Example FAQ", "url": "https://example.com/faq", "retrieved_on": "2026-12-06"}]}
    item.update(extra)
    return item


class FakeWordPress:
    """Keeps one post per tip_id, like the theme's upsert."""

    def __init__(self):
        self.posts = {}
        self.calls = []
        self.fail_next = None          # Exception to raise on the next call
        self.lose_response = False     # store the post, then fail (response lost)

    def __call__(self, tip):
        self.calls.append(dict(tip))
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        post = self.posts.get(tip["id"]) or {"post_id": 5000 + len(self.posts),
                                            "url": "https://japaneseremovals.com.au/moving-tips/t-{0}/".format(tip["id"])}
        post.update(question=tip["question"], answer=tip["answer"], version=tip["version"])
        self.posts[tip["id"]] = post
        if self.lose_response:
            self.lose_response = False
            raise mt.TipError("WordPressに接続できませんでした（ReadTimeout）。原稿はそのまま残っています。もう一度押してください。")
        return {"ok": True, "post_id": post["post_id"], "url": post["url"]}


def _new_tip(client, **extra):
    res = client.post("/moving-tips/import", json={"batch": "test", "items": [_item(**extra)]})
    assert res.status_code == 200, res.get_data(as_text=True)
    added = res.get_json()["added"]
    assert len(added) == 1, res.get_json()
    return mt.get_tip(added[0])


def _post(client, tip, action, question=None, answer=None, version=None):
    return client.post("/moving-tips/{0}".format(tip["id"]), data={
        "action": action, "question": tip["question"] if question is None else question,
        "answer": tip["answer"] if answer is None else answer,
        "version": tip["version"] if version is None else version, "return_status": "review"})


def test_a_admin_only():
    anon = app.test_client()
    assert anon.get("/moving-tips").status_code == 302
    assert anon.post("/moving-tips/import", json={"items": [_item()]}).status_code == 302
    staff = _client(admin=False)
    assert staff.get("/moving-tips").status_code == 403
    assert staff.post("/moving-tips/import", json={"items": [_item()]}).status_code == 403
    tip = _new_tip(_client())
    assert staff.post("/moving-tips/{0}".format(tip["id"]), data={"action": "publish", "question": "x", "answer": "y",
                                                                  "version": tip["version"]}).status_code == 403
    assert anon.post("/moving-tips/{0}".format(tip["id"]), data={"action": "save"}).status_code == 302
    assert mt.get_tip(tip["id"])["version"] == tip["version"], "nothing changed"


def test_b_review_list_first():
    client = _client()
    tip = _new_tip(client, summary_ja="冷蔵庫の運び方の要約", notes_ja="料金の記載を確認してください")
    res = client.get("/moving-tips")
    page = res.get_data(as_text=True)
    assert res.status_code == 200
    assert res.headers.get("Cache-Control") == "no-store" and "noindex" in res.headers.get("X-Robots-Tag", "")
    assert 'class="tips-tab active"' in page and "確認待ち" in page.split('class="tips-tab active"')[1][:80]
    for text in (tip["question"], "Short answer. Second sentence.", "冷蔵庫の運び方の要約", "料金の記載を確認してください",
                 "Example FAQ", "取得 2026-12-06", "下書き保存", "保留", "OK・公開"):
        assert text in page, text
    assert 'rel="noopener noreferrer"' in page


def test_c_import_plain_text_and_duplicates():
    client = _client()
    base = "Can I leave {0} {1} clothes in my {2} {3} chest of drawers when moving?".format(_w(), _w(), _w(), _w())
    res = client.post("/moving-tips/import", json={"items": [
        _item(base, answer="<b>Yes</b> for light clothes.<script>x</script>"),
        _item(base.replace("Can I leave", "Can you leave").replace("when moving", "during a move")),   # reworded
        _item(base.upper()),                                                                           # same words
    ]}).get_json()
    assert len(res["added"]) == 1 and len(res["duplicates"]) == 2, res
    tip = mt.get_tip(res["added"][0])
    assert "<" not in tip["answer"] and tip["answer"].startswith("Yes for light clothes."), tip["answer"]
    assert tip["status"] == mt.REVIEW and tip["sources"][0]["url"] == "https://example.com/faq"
    again = client.post("/moving-tips/import", json={"items": [_item(base)]}).get_json()
    assert again["added"] == [] and again["duplicates"][0]["matches_id"] == tip["id"], "never added twice"
    bad = client.post("/moving-tips/import", json={"items": [_item(answer="")]}).get_json()
    assert bad["invalid"] and not bad["added"]


def test_d_drafts_never_sent():
    import requests
    calls = []
    original = requests.post
    requests.post = lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("must not be called"))
    try:
        client = _client()
        tip = _new_tip(client)
        assert _post(client, tip, "save", answer="Edited draft text.").status_code == 302
        tip = mt.get_tip(tip["id"])
        assert _post(client, tip, "hold").status_code == 302
        assert mt.get_tip(tip["id"])["status"] == mt.HOLD
    finally:
        requests.post = original
    assert calls == [], "nothing goes to WordPress before OK・公開"


def test_e_publish_sends_edited_text():
    client = _client()
    wp = FakeWordPress()
    original, mt._send = mt._send, wp
    try:
        tip = _new_tip(client)
        q = tip["question"] + " (edited)"
        a = "Edited answer on screen.\n\n- First tip\n- Second tip"
        res = _post(client, tip, "publish", question=q, answer=a)
        assert res.status_code == 302, res.get_data(as_text=True)[:300]
    finally:
        mt._send = original
    assert len(wp.calls) == 1 and wp.calls[0]["question"] == q and wp.calls[0]["answer"] == a
    saved = mt.get_tip(tip["id"])
    assert saved["status"] == mt.PUBLISHED and saved["published_question"] == q and saved["published_answer"] == a
    assert saved["wp_url"].startswith("https://japaneseremovals.com.au/moving-tips/")
    page = client.get("/moving-tips?status=published").get_data(as_text=True)
    assert saved["wp_url"] in page and "公開URL" in page


def test_f_stale_screen_refused():
    client = _client()
    wp = FakeWordPress()
    original, mt._send = mt._send, wp
    try:
        tip = _new_tip(client)
        assert _post(client, tip, "save", answer="Saved in another tab.").status_code == 302
        res = _post(client, tip, "publish", answer="Typed on the old screen.")   # old version number
        page = res.get_data(as_text=True)
    finally:
        mt._send = original
    assert res.status_code == 409 and wp.calls == []
    assert "別の画面で変更されています" in page and "Typed on the old screen." in page, "typed text kept"
    assert mt.get_tip(tip["id"])["answer"] == "Saved in another tab."


def test_g_failure_keeps_draft_then_retry():
    client = _client()
    wp = FakeWordPress()
    wp.fail_next = mt.TipError("WordPress側の受け口がまだありません（テーマ v1.5.19 以降が必要です）。原稿はそのまま残っています。")
    original, mt._send = mt._send, wp
    try:
        tip = _new_tip(client)
        res = _post(client, tip, "publish", answer="Final approved text.")
        failed = mt.get_tip(tip["id"])
        assert res.status_code == 409 and failed["status"] == mt.REVIEW and failed["publish_state"] == mt.FAILED
        assert failed["answer"] == "Final approved text.", "approved text kept"
        assert "テーマ v1.5.19" in client.get("/moving-tips").get_data(as_text=True)
        assert _post(client, failed, "publish").status_code == 302
    finally:
        mt._send = original
    done = mt.get_tip(tip["id"])
    assert done["status"] == mt.PUBLISHED and done["publish_state"] == "" and done["publish_error"] == ""
    assert len(wp.posts) == 1 and wp.calls[-1]["answer"] == "Final approved text."


def test_h_double_press_and_lost_response():
    client = _client()
    wp = FakeWordPress()
    original, mt._send = mt._send, wp
    try:
        tip = _new_tip(client)
        # Lost response: WordPress saved it, the app saw an error → retry → same post.
        wp.lose_response = True
        assert _post(client, tip, "publish").status_code == 409
        tip = mt.get_tip(tip["id"])
        assert tip["status"] == mt.REVIEW and len(wp.posts) == 1
        assert _post(client, tip, "publish").status_code == 302
        assert len(wp.posts) == 1, "retry after a lost response does not duplicate"
        # Double press while the first request is still running: the second is refused, nothing sent.
        tip = mt.get_tip(tip["id"])
        claimed = mt._claim_for_publish(tip["id"], tip["question"], tip["answer"], tip["version"], "first-press")
        sent_before = len(wp.calls)
        res = _post(client, claimed, "publish")
        assert res.status_code == 409 and "公開処理中" in res.get_data(as_text=True)
        assert len(wp.calls) == sent_before
        # A crashed publish frees itself after PUBLISH_LOCK_SECONDS.
        with db.get_connection() as conn:
            conn.execute("UPDATE moving_tips SET publish_started_at = ? WHERE id = ?", ("2000-01-01T00:00:00Z", tip["id"]))
            conn.commit()
        assert _post(client, mt.get_tip(tip["id"]), "publish").status_code == 302
    finally:
        mt._send = original
    assert len(wp.posts) == 1


def test_i_edit_published_tip():
    client = _client()
    wp = FakeWordPress()
    original, mt._send = mt._send, wp
    try:
        tip = _new_tip(client)
        assert _post(client, tip, "publish").status_code == 302
        tip = mt.get_tip(tip["id"])
        first_post = wp.posts[tip["id"]]["post_id"]
        assert _post(client, tip, "save", answer="A better answer.").status_code == 302
        tip = mt.get_tip(tip["id"])
        assert tip["status"] == mt.PUBLISHED and tip["unpublished_changes"]
        assert "公開中の記事とは違う編集" in client.get("/moving-tips?status=published").get_data(as_text=True)
        assert _post(client, tip, "hold").status_code == 409, "published tips cannot be put on hold"
        assert _post(client, mt.get_tip(tip["id"]), "publish").status_code == 302
    finally:
        mt._send = original
    tip = mt.get_tip(tip["id"])
    assert not tip["unpublished_changes"] and wp.posts[tip["id"]]["post_id"] == first_post
    assert wp.posts[tip["id"]]["answer"] == "A better answer." and len(wp.posts) == 1


def test_j_real_http_signature():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            ts, sig = self.headers.get("X-JR-Timestamp"), self.headers.get("X-JR-Signature")
            derived = hmac.new(KEY.encode(), b"jr-moving-tips-publish-v1", hashlib.sha256).hexdigest()
            good = hmac.compare_digest(hmac.new(derived.encode(), ts.encode() + b"\n" + body, hashlib.sha256).hexdigest(), sig)
            seen.update(path=self.path, good=good, body=json.loads(body))
            seen.setdefault("paths", []).append(self.path)
            mode, rest = seen.get("mode"), self.path.startswith("/wp-json/")
            if mode == "old-theme":                       # v1.5.18: no REST route, admin-post has no handler
                status = 404 if rest else 400
            elif mode == "firewall-rest" and rest:        # GITS ModSecurity refuses /wp-json/ POSTs
                status = 412
            elif mode == "firewall-both":
                status = 412
            else:
                status = 401 if not good else 200
            if status == 412:
                out = b"denied by modsecurity"
            else:
                out = json.dumps({"ok": True, "post_id": 77, "url": "http://wp.test/moving-tips/x/"} if status == 200 else {"code": "x"}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["MOVING_TIPS_SITE_URL"] = "http://127.0.0.1:{0}".format(server.server_port)
    try:
        client = _client()
        tip = _new_tip(client)
        seen["mode"] = "old-theme"
        res = _post(client, tip, "publish", answer="Text with ‘curly’ quotes and – dash.")
        assert res.status_code == 409 and "テーマ v1.5.19" in res.get_data(as_text=True)
        seen["mode"] = "firewall-both"
        res = _post(client, mt.get_tip(tip["id"]), "publish")
        assert res.status_code == 409 and "ModSecurity" in res.get_data(as_text=True) and mt.get_tip(tip["id"])["status"] == mt.REVIEW
        seen["mode"], seen["paths"] = "firewall-rest", []
        assert _post(client, mt.get_tip(tip["id"]), "publish").status_code == 302
        assert seen["paths"] == ["/wp-json/jr/v1/tips", "/wp-admin/admin-post.php?action=jr_tip_publish"], seen["paths"]
        assert seen["good"], "the fallback carries the same valid signature"
        seen["mode"], seen["paths"] = "ok", []
        assert _post(client, mt.get_tip(tip["id"]), "publish").status_code == 302
        assert seen["paths"] == ["/wp-json/jr/v1/tips"], "no fallback when REST works"
        assert seen["path"] == "/wp-json/jr/v1/tips" and seen["good"], "signature verifies with the derived key"
        assert seen["body"]["answer"] == "Text with ‘curly’ quotes and – dash." and seen["body"]["tip_id"] == tip["id"]
        assert set(seen["body"]) == {"tip_id", "version", "question", "answer"}, "only the article text is sent"
        assert mt.get_tip(tip["id"])["wp_url"] == "http://wp.test/moving-tips/x/"
    finally:
        os.environ.pop("MOVING_TIPS_SITE_URL", None)
        server.shutdown()


def test_l_question_is_one_line():
    client = _client()
    wp = FakeWordPress()
    original, mt._send = mt._send, wp
    try:
        tip = _new_tip(client)
        assert _post(client, tip, "publish", question="Can I move\r\n  my   fridge myself?").status_code == 302
    finally:
        mt._send = original
    assert wp.calls[0]["question"] == "Can I move my fridge myself?" == mt.get_tip(tip["id"])["question"]
    page = client.get("/moving-tips?status=published").get_data(as_text=True)
    assert '<textarea id="q-{0}" class="tip-question"'.format(tip["id"]) in page, "question wraps on iPhone"


def test_k_navigation():
    admin_page = _client().get("/dashboard").get_data(as_text=True)
    assert admin_page.count('href="/moving-tips"') >= 3, "desktop menu + phone header + More"
    staff_page = _client(admin=False).get("/dashboard").get_data(as_text=True)
    assert 'href="/moving-tips"' not in staff_page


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
