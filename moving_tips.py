"""Moving Tips question box (admin only): research → draft → owner approval → publish to WordPress.

Each tip = one English question + a short English answer, a Japanese summary for the owner, the sources the
question came from (with retrieval date) and the points the owner must check (Japanese).

Statuses (what the owner sees):
    review     確認待ち — every new draft starts here ("下書き保存" keeps it here)
    hold       保留
    published  公開済み — live on japaneseremovals.com.au/moving-tips/<slug>/ (wp_url)

Publishing ("OK・公開") sends exactly the text the owner had on screen (saved first, guarded by `version`) to the
theme endpoint POST {site}/wp-json/jr/v1/tips, signed with HMAC (key derived from FURNITURE_ENQUIRY_KEY, the
secret the website already shares with this app). WordPress keeps one post per tip_id, so a retry, a double
press or a lost response never creates a second article. If publishing fails the draft is kept and the error
is shown; the owner can press again. Drafts never leave this app: nothing is sent before "OK・公開".
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import config
import database as db
import db_backend

REVIEW, HOLD, PUBLISHED = "review", "hold", "published"
STATUSES = (REVIEW, HOLD, PUBLISHED)
STATUS_LABELS = {REVIEW: "確認待ち", HOLD: "保留", PUBLISHED: "公開済み"}
PUBLISHING, FAILED = "publishing", "failed"
PUBLISH_LOCK_SECONDS = 90          # a crashed publish frees itself after this
MAX_QUESTION, MAX_ANSWER = 200, 3000
SOURCE_TYPES = {
    "google_autocomplete": "Google search suggestion",
    "local_faq": "Local business FAQ",
    "official": "Official / government page",
    "jr_site": "Japanese Removals website",
    "other": "Other public page",
}
DUPLICATE_SIMILARITY = 0.6
REST_PATH = "/wp-json/jr/v1/tips"
FALLBACK_PATH = "/wp-admin/admin-post.php?action=jr_tip_publish"
FIREWALL_STATUSES = (403, 406, 412, 415, 501)


class TipError(Exception):
    """Shown to the owner (Japanese)."""


def site_url() -> str:
    return (os.environ.get("MOVING_TIPS_SITE_URL") or "https://japaneseremovals.com.au").rstrip("/")


def publish_key() -> str:
    base = config.furniture_enquiry_key()
    return hmac.new(base.encode(), b"jr-moving-tips-publish-v1", hashlib.sha256).hexdigest() if base else ""


def sign(timestamp: str, body: bytes, key: Optional[str] = None) -> str:
    return hmac.new((key or publish_key()).encode(), timestamp.encode() + b"\n" + body, hashlib.sha256).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- tables

def ensure_tables(conn) -> None:
    pk = "SERIAL PRIMARY KEY" if db_backend.is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS moving_tips (
            id {pk},
            question TEXT NOT NULL,
            answer TEXT NOT NULL DEFAULT '',
            summary_ja TEXT NOT NULL DEFAULT '',
            notes_ja TEXT NOT NULL DEFAULT '',
            review_notes TEXT NOT NULL DEFAULT '',
            sources_json TEXT NOT NULL DEFAULT '[]',
            topic TEXT NOT NULL DEFAULT '',
            question_key TEXT NOT NULL DEFAULT '',
            batch TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'review',
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT '',
            publish_state TEXT NOT NULL DEFAULT '',
            publish_started_at TEXT NOT NULL DEFAULT '',
            publish_error TEXT NOT NULL DEFAULT '',
            publish_attempts INTEGER NOT NULL DEFAULT 0,
            wp_post_id INTEGER,
            wp_url TEXT NOT NULL DEFAULT '',
            published_at TEXT NOT NULL DEFAULT '',
            published_version INTEGER NOT NULL DEFAULT 0,
            published_question TEXT NOT NULL DEFAULT '',
            published_answer TEXT NOT NULL DEFAULT ''
        )
        """.format(pk=pk)
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_moving_tips_status ON moving_tips (status)")


# ---------------------------------------------------------------- duplicates

_STOP = set("""a an the to do does did i im i'm my me we our you your it its is are be can could should would will
of for in on at with from by and or if when what whats how much many which who where why there this that these those
get got any some need have has before after about into than then just one""".split())
_SYNONYMS = {"removalist": "mover", "removalists": "mover", "removals": "mover", "removal": "mover", "movers": "mover",
             "moving": "move", "moved": "move", "moves": "move", "refrigerator": "fridge", "fridges": "fridge",
             "cost": "price", "costs": "price", "charge": "price", "charges": "price", "prices": "price", "fee": "price",
             "fees": "price", "rate": "price", "rates": "price", "expensive": "price", "cheap": "price",
             "elevator": "lift", "lifts": "lift", "apartment": "unit", "apartments": "unit", "units": "unit",
             "flat": "unit", "boxes": "box", "cartons": "box", "carton": "box", "crates": "crate"}


def _stem(word: str) -> str:
    word = _SYNONYMS.get(word, word)
    for suffix in ("ing", "es", "s"):
        if len(word) > 4 and word.endswith(suffix):
            word = word[: -len(suffix)]
            break
    return _SYNONYMS.get(word, word)


def question_tokens(question: str) -> set:
    words = re.findall(r"[a-z0-9']+", (question or "").lower().replace("’", "'"))
    return {_stem(w) for w in words if w not in _STOP and len(w) > 1}


def question_key(question: str) -> str:
    return " ".join(sorted(question_tokens(question)))


def similarity(a: str, b: str) -> float:
    ta, tb = question_tokens(a), question_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def find_duplicate(question: str, exclude_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """The most similar existing tip (any status) if it counts as the same question."""
    key = question_key(question)
    best, best_score = None, 0.0
    for tip in list_tips("all"):
        if exclude_id and int(tip["id"]) == int(exclude_id):
            continue
        score = 1.0 if key and tip["question_key"] == key else similarity(question, tip["question"])
        if score > best_score:
            best, best_score = tip, score
    if best is not None and best_score >= DUPLICATE_SIMILARITY:
        return dict(best, similarity=round(best_score, 2))
    return None


# ---------------------------------------------------------------- reading

def _decorate(row: Dict[str, Any]) -> Dict[str, Any]:
    tip = dict(row)
    try:
        tip["sources"] = json.loads(tip.get("sources_json") or "[]")
    except ValueError:
        tip["sources"] = []
    for src in tip["sources"]:
        src["type_label"] = SOURCE_TYPES.get(src.get("type") or "", SOURCE_TYPES["other"])
    tip["status_label"] = STATUS_LABELS.get(tip["status"], tip["status"])
    tip["unpublished_changes"] = bool(tip["status"] == PUBLISHED and (
        tip["question"] != tip["published_question"] or tip["answer"] != tip["published_answer"]))
    tip["word_count"] = len(re.findall(r"\S+", tip.get("answer") or ""))
    return tip


def get_tip(tip_id: int) -> Optional[Dict[str, Any]]:
    with db.get_connection() as conn:
        row = conn.execute("SELECT * FROM moving_tips WHERE id = ?", (int(tip_id),)).fetchone()
    return _decorate(dict(row)) if row else None


def list_tips(status: str = REVIEW) -> List[Dict[str, Any]]:
    with db.get_connection() as conn:
        if status == "all":
            rows = conn.execute("SELECT * FROM moving_tips ORDER BY id").fetchall()
        else:
            rows = conn.execute("SELECT * FROM moving_tips WHERE status = ? ORDER BY id", (status,)).fetchall()
    return [_decorate(dict(r)) for r in rows]


def counts() -> Dict[str, int]:
    out = {s: 0 for s in STATUSES}
    with db.get_connection() as conn:
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM moving_tips GROUP BY status").fetchall():
            row = dict(row)
            out[row["status"]] = int(row["n"])
    out["all"] = sum(out[s] for s in STATUSES)
    return out


# ---------------------------------------------------------------- adding drafts

def _clean_text(value: Any, limit: int) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    text = re.sub(r"<[^>]*>", "", text)           # plain text only
    return text[:limit]


def _clean_sources(items: Any) -> List[Dict[str, str]]:
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if url and not re.match(r"^https?://", url):
            url = ""
        src = {
            "title": _clean_text(item.get("title"), 200),
            "url": url[:500],
            "type": item.get("type") if item.get("type") in SOURCE_TYPES else "other",
            "retrieved_on": _clean_text(item.get("retrieved_on"), 10),
            "note": _clean_text(item.get("note"), 300),
        }
        if src["title"] or src["url"]:
            out.append(src)
    return out[:12]


def add_draft(item: Dict[str, Any], batch: str = "") -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """Insert one new draft (status review). Returns (new_id, None) or (None, duplicate_tip)."""
    question = _one_line(_clean_text(item.get("question"), MAX_QUESTION * 2))[:MAX_QUESTION]
    answer = _clean_text(item.get("answer"), MAX_ANSWER)
    if not question or not answer:
        raise TipError("質問と回答の両方が必要です。")
    dup = find_duplicate(question)
    if dup:
        return None, dup
    now = _now()
    with db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO moving_tips (question, answer, summary_ja, notes_ja, review_notes, sources_json, topic, "
            "question_key, batch, status, version, created_at, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (question, answer, _clean_text(item.get("summary_ja"), 1000), _clean_text(item.get("notes_ja"), 1500),
             _clean_text(item.get("review_notes"), 1500), json.dumps(_clean_sources(item.get("sources")), ensure_ascii=False),
             _clean_text(item.get("topic"), 40), question_key(question), _clean_text(batch, 60), REVIEW, now, now, "research"),
        )
        conn.commit()
        return int(cur.lastrowid), None


def import_drafts(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Bulk add (research batches). Duplicates of existing tips, or of earlier items in the same batch, are skipped."""
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise TipError("items がありません。")
    batch = _clean_text(payload.get("batch"), 60) or datetime.now(timezone.utc).strftime("batch-%Y%m%d")
    added, duplicates, invalid = [], [], []
    for item in items[:200]:
        try:
            new_id, dup = add_draft(item if isinstance(item, dict) else {}, batch)
        except TipError as exc:
            invalid.append({"question": str((item or {}).get("question") or "")[:120], "error": str(exc)})
            continue
        if new_id:
            added.append(new_id)
        else:
            duplicates.append({"question": str(item.get("question") or "")[:200], "matches_id": dup["id"],
                               "matches_question": dup["question"], "similarity": dup["similarity"]})
    return {"batch": batch, "added": added, "duplicates": duplicates, "invalid": invalid}


# ---------------------------------------------------------------- owner actions

def _one_line(text: str) -> str:
    return " ".join(text.split())                 # the question is a title: one line, single spaces


def _validate(question: str, answer: str) -> Tuple[str, str]:
    question = _one_line(_clean_text(question, MAX_QUESTION * 2))[:MAX_QUESTION + 1]
    answer = _clean_text(answer, MAX_ANSWER + 1)
    if not question or not answer:
        raise TipError("質問と回答は空にできません。")
    if len(question) > MAX_QUESTION:
        raise TipError("質問が長すぎます（{0}文字まで）。".format(MAX_QUESTION))
    if len(answer) > MAX_ANSWER:
        raise TipError("回答が長すぎます（{0}文字まで）。".format(MAX_ANSWER))
    return question, answer


def save(tip_id: int, question: str, answer: str, expected_version: int, username: str,
         status: Optional[str] = None) -> Dict[str, Any]:
    """下書き保存 / 保留: save the on-screen text (only if nobody changed it since the page was loaded)."""
    question, answer = _validate(question, answer)
    tip = get_tip(tip_id)
    if tip is None:
        raise TipError("原稿が見つかりません。")
    if status == HOLD and tip["status"] == PUBLISHED:
        raise TipError("公開済みの記事は保留にできません（下書き保存で編集だけ保存できます）。")
    new_status = status or (REVIEW if tip["status"] == HOLD else tip["status"])
    dup = find_duplicate(question, exclude_id=tip_id)
    with db.get_connection() as conn:
        cur = conn.execute(
            "UPDATE moving_tips SET question = ?, answer = ?, question_key = ?, status = ?, version = version + 1, "
            "updated_at = ?, updated_by = ? WHERE id = ? AND version = ? AND publish_state <> ?",
            (question, answer, question_key(question), new_status, _now(), username, int(tip_id), int(expected_version), PUBLISHING),
        )
        conn.commit()
        if cur.rowcount != 1:
            raise TipError("この原稿は別の画面で変更されたか、公開処理中です。画面を再読み込みしてください。")
    saved = get_tip(tip_id)
    saved["duplicate_warning"] = dup
    return saved


def _claim_for_publish(tip_id: int, question: str, answer: str, expected_version: int, username: str) -> Dict[str, Any]:
    """Save the on-screen text and mark the tip as publishing — atomically, once."""
    stale_before = (datetime.now(timezone.utc) - timedelta(seconds=PUBLISH_LOCK_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = _now()
    with db.get_connection() as conn:
        cur = conn.execute(
            "UPDATE moving_tips SET question = ?, answer = ?, question_key = ?, version = version + 1, updated_at = ?, "
            "updated_by = ?, publish_state = ?, publish_started_at = ?, publish_error = '', "
            "publish_attempts = publish_attempts + 1 "
            "WHERE id = ? AND version = ? AND (publish_state <> ? OR publish_started_at < ?)",
            (question, answer, question_key(question), now, username, PUBLISHING, now, int(tip_id), int(expected_version),
             PUBLISHING, stale_before),
        )
        conn.commit()
        claimed = cur.rowcount == 1
    tip = get_tip(tip_id)
    if tip is None:
        raise TipError("原稿が見つかりません。")
    if not claimed:
        if tip["publish_state"] == PUBLISHING:
            raise TipError("この記事は公開処理中です。少し待ってから画面を再読み込みしてください（二重に公開されることはありません）。")
        raise TipError("この原稿は別の画面で変更されています。画面を再読み込みして、内容を確認してから公開してください。")
    return tip


def _send(tip: Dict[str, Any]) -> Dict[str, Any]:
    """POST to WordPress. Returns the decoded JSON or raises TipError (message for the owner)."""
    import requests

    key = publish_key()
    if not key:
        raise TipError("公開用のキー（FURNITURE_ENQUIRY_KEY）が設定されていません。")
    body = json.dumps({"tip_id": int(tip["id"]), "version": int(tip["version"]), "question": tip["question"],
                       "answer": tip["answer"]}, ensure_ascii=False).encode("utf-8")
    ts = str(int(time.time()))
    headers = {"Content-Type": "application/json; charset=utf-8", "X-JR-Timestamp": ts,
               "X-JR-Signature": sign(ts, body, key), "User-Agent": "JR-Bookings-MovingTips/1.0"}

    def post(url: str):
        try:
            return requests.post(url, data=body, timeout=25, headers=headers)
        except Exception as exc:  # network / TLS / timeout
            raise TipError("WordPressに接続できませんでした（{0}）。原稿はそのまま残っています。もう一度押してください。".format(type(exc).__name__))

    resp = post(site_url() + REST_PATH)
    rest_status = resp.status_code
    if rest_status == 404 or rest_status in FIREWALL_STATUSES:
        # The host's firewall can refuse POSTs to /wp-json/ (seen: 412 "denied by modsecurity"), and the
        # theme also listens on admin-post.php. Same signed body; WordPress upserts by tip id, so no duplicate.
        resp = post(site_url() + FALLBACK_PATH)
    data: Dict[str, Any] = {}
    try:
        data = resp.json()
    except ValueError:
        pass
    ok = resp.status_code == 200 and isinstance(data, dict) and data.get("ok") and data.get("post_id") and data.get("url")
    if ok:
        return data
    if resp.status_code == 409:
        raise TipError("WordPressで同じ記事を処理中でした。少し待ってからもう一度押してください（重複はしません）。")
    if resp.status_code in (401, 503):
        raise TipError("WordPressが公開を受け付けませんでした（認証 {0}）。キーの設定を確認する必要があります。".format(resp.status_code))
    if rest_status == 404:
        raise TipError("WordPress側の受け口がまだありません（テーマ v1.5.19 以降が必要です）。原稿はそのまま残っています。")
    if resp.status_code in FIREWALL_STATUSES:
        raise TipError("サーバーのファイアウォール（ModSecurity）が送信を拒否しました（HTTP {0}）。原稿はそのまま残っています。"
                       "GITSに許可を依頼する必要があります。".format(resp.status_code))
    raise TipError("WordPressへの公開に失敗しました（HTTP {0}）。原稿はそのまま残っています。".format(resp.status_code))


def publish(tip_id: int, question: str, answer: str, expected_version: int, username: str,
            sender=None) -> Dict[str, Any]:
    """OK・公開: save exactly the on-screen text, then publish that text. Safe to press again."""
    question, answer = _validate(question, answer)
    if get_tip(tip_id) is None:
        raise TipError("原稿が見つかりません。")
    tip = _claim_for_publish(tip_id, question, answer, expected_version, username)
    try:
        data = (sender or _send)(tip)
    except Exception as exc:
        message = str(exc) if isinstance(exc, TipError) else "公開中にエラーが発生しました。原稿はそのまま残っています。"
        with db.get_connection() as conn:
            conn.execute("UPDATE moving_tips SET publish_state = ?, publish_error = ? WHERE id = ?",
                         (FAILED, message[:500], int(tip_id)))
            conn.commit()
        raise TipError(message)
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE moving_tips SET status = ?, publish_state = '', publish_error = '', wp_post_id = ?, wp_url = ?, "
            "published_at = ?, published_version = ?, published_question = ?, published_answer = ? WHERE id = ?",
            (PUBLISHED, int(data["post_id"]), str(data["url"])[:500], _now(), int(tip["version"]), tip["question"],
             tip["answer"], int(tip_id)),
        )
        conn.commit()
    return get_tip(tip_id)
