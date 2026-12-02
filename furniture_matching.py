"""Furniture list ↔ booking matching (2026-12-02).

Why this exists: in production only 3 of 51 sent website lists were linked. The old rule needed
the *same* move date (customers' preferred date on the website often differs by 1–4 days from the
date finally booked), looked only at bookings from today on (so a booking made before the rule
shipped, or a list found later, never linked), and 76 of 265 bookings carry the office's own email
or phone as a placeholder, which made "same email" useless for them. The FL number never reached a
booking either (pasted enquiries dropped it).

This module scores every unlinked website list against every active booking with normalised
signals and decides one of:

* **link**     — certain: the FL number is in the booking, or the customer's own (non-office)
                 email / mobile matches exactly one plausible booking (or one is clearly best);
* **possible** — something matches but not enough to be sure (name only, name + date, contact
                 differs, the customer has several bookings, …) → shown to the office as
                 "Possible Match" with the reasons; never shown to staff or customers;
* **none**     — nothing fits; the reason is kept on the list for the office.

Safety rules (never relaxed):
* a list already linked to a booking is never moved automatically;
* the office's own email / phone (and any contact shared by several different customers) is
  ignored as an identifier;
* a name alone (or name + date) never links;
* a pair the office rejected ("Not this customer" / Unlink) is never linked or suggested again;
* a list made after the move is not linked to that (finished) job.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import config
import database as db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- scores / thresholds

SCORE_EMAIL = 60
SCORE_PHONE = 55
SCORE_NAME_FULL = 30
SCORE_NAME_STRONG = 25      # every word of the shorter name is in the longer one (2+ words)
SCORE_NAME_SURNAME = 18     # same surname + same first initial
SCORE_NAME_FIRST = 10       # one word in common (often just the first name)
SCORE_STREET = 20           # same street address (number + street)
SCORE_SUBURB = 8            # same suburb / postcode
SCORE_CONFLICT = -20        # both sides give an email / mobile and none of them agree
SCORE_TIMING = 5            # booking created within 60 days of the list
DATE_SCORES = ((0, 20), (3, 14), (7, 8), (21, 3))
DATE_FAR_DAYS = 60
DATE_FAR_SCORE = -15

SUGGEST_MIN = 30            # Possible Match shown from this score
AUTO_MAX_DATE_GAP = 45      # identity match further than this from the list's date → only possible
AUTO_CLEAR_LEAD = 15        # several strong candidates: best must lead by this much
MAX_SUGGESTIONS = 3
PLACEHOLDER_MIN_NAMES = 4   # an email / phone used by this many different customers is a placeholder

OFFICE_EMAIL_DOMAINS = ("japaneseremovals.com.au", "japaneseremovals.com")

STATUS_LINKED = "linked"
STATUS_POSSIBLE = "possible"
STATUS_NONE = "not_linked"

# How an automatic link is recorded on the list (link_method). "FL number in booking" and
# "customer contact" are kept from 2026-11-22 so older rows read the same.
METHOD_FL = "FL number in booking"
METHOD_CONTACT = "customer contact"
METHOD_DETAILS = "name, address and date"

SWEEP_INTERVAL_SECONDS = 10 * 60


# ---------------------------------------------------------------- normalising

_INVISIBLE = re.compile(r"[​-‏‪-‮⁦-⁩﻿]")


def norm_email(value: Any) -> str:
    text = _INVISIBLE.sub("", str(value or "")).strip().lower()
    if "@" not in text or " " in text:
        return ""
    local, _, domain = text.rpartition("@")
    if domain == "googlemail.com":
        domain = "gmail.com"
    if domain == "gmail.com":
        local = local.split("+", 1)[0].replace(".", "")
    return "{0}@{1}".format(local, domain) if local and "." in domain else ""


def norm_phone(value: Any) -> str:
    """Australian numbers → last 9 digits ("0411 270 966", "+61 411 270 966", "61411270966",
    "(08) 9221 1234" and invisible direction marks all compare equal)."""
    digits = re.sub(r"\D", "", _INVISIBLE.sub("", str(value or "")))
    if digits.startswith("0061"):
        digits = digits[2:]
    if digits.startswith("61") and len(digits) >= 11:
        digits = "0" + digits[2:]
    return digits[-9:] if len(digits) >= 8 else ""


_TITLES = {"mr", "mrs", "ms", "miss", "mx", "dr", "prof", "sir", "madam", "mister"}
_NICKNAMES = {
    "mike": "michael", "mick": "michael", "micky": "michael", "bob": "robert", "rob": "robert",
    "robbie": "robert", "bill": "william", "will": "william", "liam": "william", "jim": "james",
    "jimmy": "james", "jamie": "james", "tom": "thomas", "tommy": "thomas", "dave": "david",
    "davy": "david", "steve": "stephen", "steven": "stephen", "chris": "christopher",
    "kate": "katherine", "katie": "katherine", "kathy": "katherine", "catherine": "katherine",
    "kat": "katherine", "liz": "elizabeth", "beth": "elizabeth", "lizzie": "elizabeth",
    "jen": "jennifer", "jenny": "jennifer", "matt": "matthew", "nick": "nicholas",
    "nicolas": "nicholas", "sam": "samuel", "dan": "daniel", "danny": "daniel", "ben": "benjamin",
    "joe": "joseph", "tony": "anthony", "andy": "andrew", "drew": "andrew", "alex": "alexander",
    "pete": "peter", "rick": "richard", "rich": "richard", "dick": "richard", "ted": "edward",
    "ed": "edward", "eddie": "edward", "greg": "gregory", "jon": "jonathan", "john": "jonathan",
    "johnny": "jonathan", "sue": "susan", "susie": "susan", "suzie": "susan", "pat": "patrick",
    "cassie": "cassandra", "cass": "cassandra", "jess": "jessica", "jessie": "jessica",
    "tim": "timothy", "nate": "nathan", "zac": "zachary", "zach": "zachary", "josh": "joshua",
    "mel": "melissa", "nic": "nicole", "nikki": "nicole", "becky": "rebecca", "bec": "rebecca",
    "vicky": "victoria", "tori": "victoria", "fred": "frederick", "harry": "henry",
}


def _ascii_lower(value: Any) -> str:
    text = unicodedata.normalize("NFKD", _INVISIBLE.sub("", str(value or "")))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def name_tokens(value: Any) -> List[str]:
    words = re.findall(r"[a-z]+", _ascii_lower(value).replace("'", ""))
    return [_NICKNAMES.get(w, w) for w in words if w not in _TITLES]


def _close(a: str, b: str) -> bool:
    """Same word or one typo apart (only for words of 5+ letters)."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diffs = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diffs) == 1 or (len(diffs) == 2 and diffs[1] == diffs[0] + 1
                                   and a[diffs[0]] == b[diffs[1]] and a[diffs[1]] == b[diffs[0]])
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def name_score(list_name: Any, booking_name: Any) -> Tuple[int, str]:
    a = [t for t in name_tokens(list_name) if len(t) > 1]
    b = [t for t in name_tokens(booking_name) if len(t) > 1]
    if not a or not b:
        return 0, ""

    def matched(words, others):
        return [w for w in words if any(_close(w, o) for o in others)]

    in_b = matched(a, b)
    in_a = matched(b, a)
    if len(in_b) == len(a) and len(in_a) == len(b):
        return SCORE_NAME_FULL, "same name"
    shorter = a if len(a) <= len(b) else b
    longer = b if shorter is a else a
    if len(shorter) >= 2 and len(matched(shorter, longer)) == len(shorter):
        return SCORE_NAME_STRONG, "same name (extra / missing middle name)"
    initials_a = name_tokens(list_name)
    initials_b = name_tokens(booking_name)
    if len(initials_a) >= 2 and len(initials_b) >= 2 and _close(initials_a[-1], initials_b[-1]) \
            and initials_a[0][:1] == initials_b[0][:1]:
        return SCORE_NAME_SURNAME, "same surname and initial"
    if in_b:
        return SCORE_NAME_FIRST, "name partly matches ({0})".format(", ".join(sorted(set(in_b))))
    return 0, ""


_STREET_TYPES = {
    "street": "st", "st": "st", "road": "rd", "rd": "rd", "avenue": "ave", "ave": "ave", "av": "ave",
    "drive": "dr", "dr": "dr", "drv": "dr", "court": "ct", "ct": "ct", "crt": "ct", "place": "pl",
    "pl": "pl", "crescent": "cres", "cres": "cres", "cr": "cres", "cresent": "cres",
    "highway": "hwy", "hwy": "hwy", "parade": "pde", "pde": "pde", "terrace": "tce", "tce": "tce",
    "terr": "tce", "boulevard": "blvd", "blvd": "blvd", "bvd": "blvd", "lane": "ln", "ln": "ln",
    "close": "cl", "cl": "cl", "circuit": "cct", "cct": "cct", "way": "way", "grove": "gr", "gr": "gr",
    "gve": "gr", "square": "sq", "sq": "sq", "esplanade": "esp", "esp": "esp", "loop": "loop",
    "rise": "rise", "retreat": "rtt", "rtt": "rtt", "vista": "vsta", "view": "vw", "vw": "vw",
    "mews": "mews", "gardens": "gdns", "gdns": "gdns", "link": "link", "walk": "walk", "bend": "bend",
    "chase": "ch", "promenade": "prom", "prom": "prom", "entrance": "ent", "approach": "app",
    "app": "app", "ramble": "rmbl", "turn": "turn", "heights": "hts", "hts": "hts",
}
_DROP_WORDS = {"wa", "western", "australia", "unit", "apartment", "apt", "flat", "u", "lot", "no",
               "level", "lvl", "shop", "house", "home", "perth"}


def address_parts(value: Any) -> Dict[str, Any]:
    """'Unit 5, 12 Smith Street, Subiaco WA 6008' → street '5/12 smith st', suburb words, postcode."""
    text = _ascii_lower(value)
    text = re.sub(r"\b(?:unit|apartment|apt|flat|u)\s*(\d+[a-z]?)\s*[,/]?\s*(\d+)", r"\1/\2", text)
    postcode = ""
    m = re.search(r"\b(6\d{3})\b", text)
    if m:
        postcode = m.group(1)
        text = text.replace(m.group(1), " ")
    words = re.findall(r"[a-z0-9/]+", text)
    street = ""
    suburb: List[str] = []
    for i, word in enumerate(words):
        if word in _STREET_TYPES and i > 0:
            start = i - 1
            while start > 0 and not re.match(r"^\d", words[start]):
                start -= 1
            if re.match(r"^\d", words[start]):
                street = " ".join(words[start:i] + [_STREET_TYPES[word]])
                suburb = [w for w in words[i + 1:] if w not in _DROP_WORDS and not w.isdigit()]
                break
    if not street:
        suburb = [w for w in words if w not in _DROP_WORDS and not re.match(r"^\d", w)
                  and w not in _STREET_TYPES]
    return {"street": street, "suburb": " ".join(suburb), "postcode": postcode}


def address_score(list_addr: Any, booking_addrs: Iterable[Any]) -> Tuple[int, str]:
    a = address_parts(list_addr)
    if not (a["street"] or a["suburb"] or a["postcode"]):
        return 0, ""
    best = (0, "")
    for raw in booking_addrs:
        b = address_parts(raw)
        if a["street"] and b["street"] and a["street"] == b["street"]:
            return SCORE_STREET, "same address"
        if (a["postcode"] and a["postcode"] == b["postcode"]) or (
            a["suburb"] and b["suburb"] and (a["suburb"] == b["suburb"]
                                             or a["suburb"] in b["suburb"] or b["suburb"] in a["suburb"])
        ):
            best = max(best, (SCORE_SUBURB, "same suburb"))
    return best


def _day(value: Any) -> Optional[date]:
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def date_gap(list_row: Dict[str, Any], booking: Dict[str, Any]) -> Optional[int]:
    a, b = _day(list_row.get("contact_move_date")), _day(booking.get("move_date"))
    return abs((a - b).days) if a and b else None


def date_score(gap: Optional[int]) -> Tuple[int, str]:
    if gap is None:
        return 0, ""
    for limit, score in DATE_SCORES:
        if gap <= limit:
            return score, "same move date" if gap == 0 else "move date {0} day{1} apart".format(gap, "" if gap == 1 else "s")
    if gap > DATE_FAR_DAYS:
        return DATE_FAR_SCORE, "move date {0} days apart".format(gap)
    return 0, "move date {0} days apart".format(gap)


def list_first_seen(list_row: Dict[str, Any]) -> Optional[date]:
    days = [d for d in (_day(list_row.get("created_at")), _day(list_row.get("enquiry_received_at"))) if d]
    return min(days) if days else None


# ---------------------------------------------------------------- placeholders (office contacts)

def placeholder_contacts(bookings: Iterable[Dict[str, Any]]) -> Tuple[Set[str], Set[str]]:
    """Emails / phones that do not identify a customer: the office's own, and any shared by
    several different customers (the office typed its own details in)."""
    emails: Set[str] = set()
    phones: Set[str] = set()
    office_email = norm_email(getattr(config, "COMPANY_GMAIL_ADDRESS", ""))
    if office_email:
        emails.add(office_email)
    office_phone = norm_phone(getattr(config, "COMPANY_PHONE", ""))
    if office_phone:
        phones.add(office_phone)
    names_by_email: Dict[str, Set[str]] = defaultdict(set)
    names_by_phone: Dict[str, Set[str]] = defaultdict(set)
    for b in bookings:
        name = " ".join(sorted(name_tokens(b.get("customer_name"))))
        email, phone = norm_email(b.get("email")), norm_phone(b.get("phone"))
        if email:
            names_by_email[email].add(name)
        if phone:
            names_by_phone[phone].add(name)
    emails.update(e for e, names in names_by_email.items() if len(names) >= PLACEHOLDER_MIN_NAMES)
    phones.update(p for p, names in names_by_phone.items() if len(names) >= PLACEHOLDER_MIN_NAMES)
    return emails, phones


def is_office_email(email: str, placeholders: Set[str]) -> bool:
    return not email or email in placeholders or email.endswith(tuple("@" + d for d in OFFICE_EMAIL_DOMAINS))


# ---------------------------------------------------------------- booking index

_BOOKING_COLUMNS = (
    "id, customer_name, email, phone, pickup_address, pickup_address_2, delivery_address, "
    "move_date, status, created_at, notes, source"
)


class BookingIndex:
    """All active bookings, indexed by email / phone / name word / suburb word."""

    def __init__(self, bookings: List[Dict[str, Any]]):
        self.bookings = {int(b["id"]): b for b in bookings}
        self.placeholder_emails, self.placeholder_phones = placeholder_contacts(bookings)
        self.by_email: Dict[str, List[int]] = defaultdict(list)
        self.by_phone: Dict[str, List[int]] = defaultdict(list)
        self.by_word: Dict[str, List[int]] = defaultdict(list)
        for bid, b in self.bookings.items():
            email, phone = self.email(b), self.phone(b)
            if email:
                self.by_email[email].append(bid)
            if phone:
                self.by_phone[phone].append(bid)
            for word in set(t for t in name_tokens(b.get("customer_name")) if len(t) > 1):
                self.by_word[word].append(bid)
            for raw in (b.get("pickup_address"), b.get("pickup_address_2"), b.get("delivery_address")):
                parts = address_parts(raw)
                if parts["street"]:
                    self.by_word["@" + parts["street"]].append(bid)

    @classmethod
    def load(cls, conn=None) -> "BookingIndex":
        sql = ("SELECT {0} FROM bookings WHERE COALESCE(status, '') <> 'Cancelled' "
               "AND COALESCE(source, '') <> 'wg_outdoor_life'").format(_BOOKING_COLUMNS)
        if conn is None:
            with db.get_connection() as own:
                rows = own.execute(sql).fetchall()
        else:
            rows = conn.execute(sql).fetchall()
        return cls([dict(r) for r in rows])

    def email(self, b: Dict[str, Any]) -> str:
        email = norm_email(b.get("email"))
        return "" if is_office_email(email, self.placeholder_emails) else email

    def phone(self, b: Dict[str, Any]) -> str:
        phone = norm_phone(b.get("phone"))
        return "" if not phone or phone in self.placeholder_phones else phone

    def list_email(self, row: Dict[str, Any]) -> str:
        email = norm_email(row.get("contact_email"))
        return "" if is_office_email(email, self.placeholder_emails) else email

    def list_phone(self, row: Dict[str, Any]) -> str:
        phone = norm_phone(row.get("contact_phone"))
        return "" if not phone or phone in self.placeholder_phones else phone

    def candidate_ids(self, row: Dict[str, Any]) -> Set[int]:
        ids: Set[int] = set()
        email, phone = self.list_email(row), self.list_phone(row)
        if email:
            ids.update(self.by_email.get(email, []))
        if phone:
            ids.update(self.by_phone.get(phone, []))
        words = [t for t in name_tokens(row.get("contact_name")) if len(t) > 1]
        for word in words:
            hits = self.by_word.get(word, [])
            if len(hits) <= 400:   # a very common first name alone is not worth scanning
                ids.update(hits)
        for raw in (row.get("contact_pickup"), row.get("contact_delivery")):
            parts = address_parts(raw)
            if parts["street"]:
                ids.update(self.by_word.get("@" + parts["street"], []))
        return ids


# ---------------------------------------------------------------- scoring

def score_pair(row: Dict[str, Any], booking: Dict[str, Any], index: BookingIndex) -> Dict[str, Any]:
    reasons: List[str] = []
    score = 0
    l_email, l_phone = index.list_email(row), index.list_phone(row)
    b_email, b_phone = index.email(booking), index.phone(booking)
    email_hit = bool(l_email and l_email == b_email)
    phone_hit = bool(l_phone and l_phone == b_phone)
    if email_hit:
        score += SCORE_EMAIL
        reasons.append("same email")
    if phone_hit:
        score += SCORE_PHONE
        reasons.append("same mobile")
    comparable = [(a, b) for a, b in ((l_email, b_email), (l_phone, b_phone)) if a and b]
    conflict = bool(comparable) and not any(a == b for a, b in comparable)
    if conflict:
        score += SCORE_CONFLICT
        reasons.append("email / mobile differ")
    n_score, n_reason = name_score(row.get("contact_name"), booking.get("customer_name"))
    if n_score:
        score += n_score
        reasons.append(n_reason)
    street_hit = False
    for list_field, booking_fields, label in (
        ("contact_pickup", ("pickup_address", "pickup_address_2"), "pickup"),
        ("contact_delivery", ("delivery_address",), "delivery"),
    ):
        a_score, a_reason = address_score(row.get(list_field), [booking.get(f) for f in booking_fields])
        if a_score:
            score += a_score
            reasons.append("{0} ({1})".format(a_reason, label))
            street_hit = street_hit or a_score >= SCORE_STREET
    gap = date_gap(row, booking)
    d_score, d_reason = date_score(gap)
    score += d_score
    if d_reason:
        reasons.append(d_reason)
    seen = list_first_seen(row)
    move = _day(booking.get("move_date"))
    finished_before_list = bool(seen and move and move < seen - timedelta(days=2))
    if finished_before_list:
        reasons.append("job was before the list was made")
    created = _day(booking.get("created_at"))
    if seen and created and abs((created - seen).days) <= 60:
        score += SCORE_TIMING
    identity = (email_hit or phone_hit) and not conflict
    details = n_score >= SCORE_NAME_STRONG and street_hit and gap is not None and gap <= 3 and not conflict
    strong = (identity or details) and not finished_before_list and (gap is None or gap <= AUTO_MAX_DATE_GAP)
    return {
        "booking_id": int(booking["id"]),
        "score": score,
        "reasons": reasons,
        "identity": identity,
        "strong": strong,
        "conflict": conflict,
        "gap": gap,
        "finished_before_list": finished_before_list,
        "method": METHOD_CONTACT if identity else METHOD_DETAILS,
    }


def _rejected_pairs(list_ids: Iterable[int], conn=None) -> Set[Tuple[int, int]]:
    ids = [int(i) for i in list_ids]
    if not ids:
        return set()
    sql = ("SELECT list_id, booking_id FROM furniture_link_suggestions WHERE status = 'dismissed' "
           "AND list_id IN ({0})".format(",".join("?" * len(ids))))
    if conn is None:
        with db.get_connection() as own:
            rows = own.execute(sql, tuple(ids)).fetchall()
    else:
        rows = conn.execute(sql, tuple(ids)).fetchall()
    return {(int(dict(r)["list_id"]), int(dict(r)["booking_id"])) for r in rows}


def _date_clearly_closest(strong: List[Dict[str, Any]]) -> bool:
    """Same customer, several jobs: the list's move date is within a week of one job and 3+ weeks
    from every other one."""
    best = strong[0]["gap"]
    return best is not None and best <= 7 and all(r["gap"] is not None and r["gap"] >= 21 for r in strong[1:])


def decide(row: Dict[str, Any], index: BookingIndex, rejected: Optional[Set[Tuple[int, int]]] = None,
           allow_auto: bool = True, suggest_only: bool = False) -> Dict[str, Any]:
    """What to do with one unlinked list. Never writes. ``allow_auto=False`` (a draft the customer
    has not sent yet): only an exact own email / mobile match links. ``suggest_only``: never link
    (the customer is still typing — linking would change their page mid-edit)."""
    list_id = int(row["id"])
    rejected = rejected or set()
    has_contact = any(str(row.get(k) or "").strip() for k in (
        "contact_name", "contact_email", "contact_phone", "contact_pickup", "contact_delivery"))
    if not has_contact:
        return {"action": "none", "status": STATUS_NONE, "candidates": [],
                "reason": "No customer details on the list (name / email / mobile were left empty) — "
                          "link it by its FL number."}
    scored = []
    for bid in index.candidate_ids(row):
        if (list_id, bid) in rejected:
            continue
        result = score_pair(row, index.bookings[bid], index)
        if result["score"] > 0 or result["strong"]:
            scored.append(result)
    if not allow_auto or suggest_only:
        # A draft (not sent yet) links only on the customer's own email / mobile, never on details.
        for r in scored:
            r["strong"] = r["strong"] and r["identity"]
    if suggest_only and any(r["strong"] for r in scored):
        best = [r for r in scored if r["strong"]][:MAX_SUGGESTIONS]
        return {"action": "possible", "status": STATUS_POSSIBLE, "candidates": best,
                "reason": "Same email / mobile as booking #{0} — the customer has not sent the list yet.".format(best[0]["booking_id"])}
    scored.sort(key=lambda r: (-int(r["strong"]), -r["score"], r["gap"] if r["gap"] is not None else 999, -r["booking_id"]))
    strong = [r for r in scored if r["strong"]]
    if len(strong) == 1:
        return {"action": "link", "status": STATUS_LINKED, "candidates": strong, "choice": strong[0],
                "reason": ", ".join(strong[0]["reasons"])}
    if len(strong) > 1 and (
        strong[0]["score"] - strong[1]["score"] >= AUTO_CLEAR_LEAD
        or _date_clearly_closest(strong)
    ):
        return {"action": "link", "status": STATUS_LINKED, "candidates": strong, "choice": strong[0],
                "reason": ", ".join(strong[0]["reasons"]) + " (closest of {0} bookings)".format(len(strong))}
    possible = [r for r in scored if (r["strong"] or r["score"] >= SUGGEST_MIN) and not r["finished_before_list"]]
    if possible:
        possible = possible[:MAX_SUGGESTIONS]
        if len(strong) > 1:
            why = "This customer has {0} bookings that fit — choose the right one.".format(len(strong))
        else:
            why = "Not certain ({0}) — check before linking.".format(", ".join(possible[0]["reasons"]) or "partial match")
        return {"action": "possible", "status": STATUS_POSSIBLE, "candidates": possible, "reason": why}
    l_email = norm_email(row.get("contact_email"))
    l_phone = norm_phone(row.get("contact_phone"))
    if (l_email or l_phone) and not index.list_email(row) and not index.list_phone(row) \
            and not str(row.get("contact_name") or "").strip():
        reason = "The list only has the office's own email / phone — link it by hand."
    elif any(r["finished_before_list"] for r in scored):
        reason = "Only an earlier, finished job of this customer was found — no booking for this list yet."
    elif any(r["conflict"] for r in scored):
        reason = "A booking with a similar name has a different email / mobile — not linked."
    else:
        reason = "No booking with this email, mobile or name yet (it links automatically when the booking is made)."
    return {"action": "none", "status": STATUS_NONE, "candidates": [], "reason": reason}


# ---------------------------------------------------------------- log

def log_event(conn, *, event: str, list_row: Dict[str, Any], booking_id: Optional[int] = None,
              trigger: str = "", score: Optional[int] = None, detail: str = "", user: str = "") -> None:
    conn.execute(
        "INSERT INTO furniture_link_log (created_at, list_id, public_id, booking_id, event, trigger_name, "
        "score, detail, username) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            _now_iso(), int(list_row["id"]), str(list_row.get("public_id") or ""),
            int(booking_id) if booking_id else None, event[:40], trigger[:60],
            int(score) if score is not None else None, detail[:500], user[:60],
        ),
    )


def recent_log(limit: int = 60, list_id: Any = None, booking_id: Any = None) -> List[Dict[str, Any]]:
    where, args = [], []
    if list_id:
        where.append("list_id = ?")
        args.append(int(list_id))
    if booking_id:
        where.append("booking_id = ?")
        args.append(int(booking_id))
    sql = "SELECT * FROM furniture_link_log {0} ORDER BY id DESC LIMIT ?".format(
        ("WHERE " + " AND ".join(where)) if where else "")
    with db.get_connection() as conn:
        rows = conn.execute(sql, tuple(args) + (int(limit),)).fetchall()
    import furniture_lists

    out = []
    for raw in rows:
        item = dict(raw)
        item["created_display"] = furniture_lists.format_perth(item.get("created_at"))
        out.append(item)
    return out


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- applying decisions

_OPEN_LIST_SQL = (
    "SELECT {cols} FROM furniture_lists WHERE booking_id IS NULL AND source = 'website' "
    "AND (status = 'submitted' OR (status = 'in_progress' AND item_count > 0)) ORDER BY id"
)


def _list_columns() -> str:
    import furniture_lists

    return furniture_lists._LIST_COLUMNS


def open_lists(conn=None) -> List[Dict[str, Any]]:
    sql = _OPEN_LIST_SQL.format(cols=_list_columns())
    if conn is None:
        with db.get_connection() as own:
            return [dict(r) for r in own.execute(sql).fetchall()]
    return [dict(r) for r in conn.execute(sql).fetchall()]


def _store_suggestions(conn, list_id: int, candidates: List[Dict[str, Any]]) -> None:
    keep = []
    now = _now_iso()
    for c in candidates:
        keep.append(int(c["booking_id"]))
        reasons = json.dumps(c["reasons"])
        cur = conn.execute(
            "UPDATE furniture_link_suggestions SET score = ?, reasons = ?, updated_at = ? "
            "WHERE list_id = ? AND booking_id = ? AND status = 'open'",
            (int(c["score"]), reasons, now, list_id, int(c["booking_id"])),
        )
        if not (cur.rowcount or 0):
            conn.execute(
                "INSERT INTO furniture_link_suggestions (list_id, booking_id, score, reasons, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'open', ?, ?) ON CONFLICT (list_id, booking_id) DO NOTHING",
                (list_id, int(c["booking_id"]), int(c["score"]), reasons, now, now),
            )
    if keep:
        conn.execute(
            "DELETE FROM furniture_link_suggestions WHERE list_id = ? AND status = 'open' "
            "AND booking_id NOT IN ({0})".format(",".join("?" * len(keep))),
            (list_id,) + tuple(keep),
        )
    else:
        conn.execute("DELETE FROM furniture_link_suggestions WHERE list_id = ? AND status = 'open'", (list_id,))


def _set_match_state(conn, row: Dict[str, Any], status: str, reason: str, trigger: str,
                     score: Optional[int] = None, booking_id: Optional[int] = None) -> None:
    changed = (row.get("match_status") or "") != status or (row.get("match_reason") or "") != reason
    conn.execute(
        "UPDATE furniture_lists SET match_status = ?, match_reason = ?, match_checked_at = ? WHERE id = ?",
        (status, reason[:500], _now_iso(), int(row["id"])),
    )
    if changed and status != STATUS_LINKED:
        log_event(conn, event="possible match" if status == STATUS_POSSIBLE else "not linked",
                  list_row=row, booking_id=booking_id, trigger=trigger, score=score, detail=reason)


def apply_decision(row: Dict[str, Any], result: Dict[str, Any], trigger: str) -> Optional[Dict[str, Any]]:
    """Write one decision: link (via furniture_lists.link_as_update), or keep suggestions + reason."""
    import furniture_lists

    list_id = int(row["id"])
    if result["action"] == "link":
        choice = result["choice"]
        linked = furniture_lists.link_as_update(row, choice["booking_id"], choice["method"])
        with db.get_connection() as conn:
            if linked:
                conn.execute(
                    "UPDATE furniture_lists SET match_status = ?, match_reason = ?, match_checked_at = ? WHERE id = ?",
                    (STATUS_LINKED, result["reason"][:500], _now_iso(), list_id),
                )
                conn.execute(
                    "UPDATE furniture_link_suggestions SET status = 'closed', updated_at = ? "
                    "WHERE list_id = ? AND status = 'open'", (_now_iso(), list_id),
                )
                log_event(conn, event="linked", list_row=row, booking_id=choice["booking_id"], trigger=trigger,
                          score=choice["score"], detail="Automatic: " + result["reason"])
            else:
                log_event(conn, event="link failed", list_row=row, booking_id=choice["booking_id"],
                          trigger=trigger, detail="List was linked elsewhere meanwhile.")
            conn.commit()
        return linked
    with db.get_connection() as conn:
        if result["action"] == "possible":
            _store_suggestions(conn, list_id, result["candidates"])
            best = result["candidates"][0]
            _set_match_state(conn, row, STATUS_POSSIBLE, result["reason"], trigger, best["score"], best["booking_id"])
        else:
            _store_suggestions(conn, list_id, [])
            _set_match_state(conn, row, STATUS_NONE, result["reason"], trigger)
        conn.commit()
    return None


def rematch_list(row: Optional[Dict[str, Any]], trigger: str, index: Optional[BookingIndex] = None,
                 suggest_only: bool = False) -> Optional[Dict[str, Any]]:
    """Match one website list now (enquiry received, list saved / sent). Returns the list if linked."""
    if not row or row.get("booking_id") or row.get("source") != "website":
        return None
    fresh = _fresh(row["id"])
    if not fresh or fresh.get("booking_id"):
        return None
    if fresh.get("status") not in ("submitted", "in_progress"):
        return None
    if fresh.get("status") == "in_progress" and not int(fresh.get("item_count") or 0):
        return None
    index = index or BookingIndex.load()
    result = decide(fresh, index, _rejected_pairs([fresh["id"]]), allow_auto=fresh.get("status") == "submitted",
                    suggest_only=suggest_only and fresh.get("status") != "submitted")
    return apply_decision(fresh, result, trigger)


def _fresh(list_id: Any) -> Optional[Dict[str, Any]]:
    with db.get_connection() as conn:
        raw = conn.execute(
            "SELECT {0} FROM furniture_lists WHERE id = ?".format(_list_columns()), (int(list_id),)
        ).fetchone()
    return dict(raw) if raw else None


def rematch_for_booking(booking: Dict[str, Any], trigger: str) -> List[Dict[str, Any]]:
    """A booking was created / saved / confirmed: re-check the open lists this booking could own."""
    if not booking or not booking.get("id"):
        return []
    if str(booking.get("status") or "") == "Cancelled" or booking.get("source") == "wg_outdoor_life":
        return []
    index = BookingIndex.load()
    bid = int(booking["id"])
    if bid not in index.bookings:
        return []
    lists = open_lists()
    if not lists:
        return []
    rejected = _rejected_pairs([r["id"] for r in lists])
    target = index.bookings[bid]
    linked = []
    for row in lists:
        if (int(row["id"]), bid) in rejected:
            continue
        pair = score_pair(row, target, index)
        if not (pair["strong"] or pair["score"] >= SUGGEST_MIN):
            continue
        result = decide(row, index, rejected, allow_auto=row.get("status") == "submitted")
        done = apply_decision(row, result, trigger)
        if done and int(done.get("booking_id") or 0) == bid:
            linked.append(done)
    return linked


def rematch_all(trigger: str = "re-check") -> Dict[str, int]:
    """Re-check every unlinked website list (repair + periodic). Idempotent."""
    index = BookingIndex.load()
    lists = open_lists()
    rejected = _rejected_pairs([r["id"] for r in lists])
    counts = {"checked": 0, "linked": 0, "possible": 0, "not_linked": 0}
    for row in lists:
        counts["checked"] += 1
        try:
            result = decide(row, index, rejected, allow_auto=row.get("status") == "submitted")
            if apply_decision(row, result, trigger):
                counts["linked"] += 1
            elif result["action"] == "possible":
                counts["possible"] += 1
            else:
                counts["not_linked"] += 1
        except Exception:  # one bad row must not stop the rest
            logger.exception("Furniture rematch failed for list %s", row.get("id"))
    return counts


_sweep_lock = threading.Lock()
_last_sweep = {"at": 0.0}


def maybe_sweep(trigger: str = "periodic") -> Optional[Dict[str, int]]:
    """Run ``rematch_all`` at most every SWEEP_INTERVAL_SECONDS per process (office page views and
    the 15-minute cron call this). Never raises."""
    now = time.monotonic()
    if now - _last_sweep["at"] < SWEEP_INTERVAL_SECONDS or not _sweep_lock.acquire(blocking=False):
        return None
    try:
        _last_sweep["at"] = now
        return rematch_all(trigger)
    except Exception:
        logger.exception("Furniture list periodic re-check failed")
        return None
    finally:
        _sweep_lock.release()


# ---------------------------------------------------------------- office actions / views

def suggestions_for_booking(booking_id: Any) -> List[Dict[str, Any]]:
    import furniture_lists

    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT s.list_id, s.booking_id, s.score, s.reasons, f.public_id, f.contact_name, f.contact_email, "
            "f.contact_phone, f.contact_move_date, f.item_count, f.estimated_m3, f.updated_at, f.status "
            "FROM furniture_link_suggestions s JOIN furniture_lists f ON f.id = s.list_id "
            "WHERE s.booking_id = ? AND s.status = 'open' AND f.booking_id IS NULL ORDER BY s.score DESC, s.list_id DESC",
            (int(booking_id),),
        ).fetchall()
    out = []
    for raw in rows:
        item = dict(raw)
        item["reasons"] = _reasons(item.get("reasons"))
        item["updated_display"] = furniture_lists.format_perth(item.get("updated_at"))
        out.append(item)
    return out


def suggestions_for_list(list_id: Any) -> List[Dict[str, Any]]:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT s.list_id, s.booking_id, s.score, s.reasons, b.customer_name, b.move_date, b.status "
            "FROM furniture_link_suggestions s JOIN bookings b ON b.id = s.booking_id "
            "WHERE s.list_id = ? AND s.status = 'open' ORDER BY s.score DESC",
            (int(list_id),),
        ).fetchall()
    out = []
    for raw in rows:
        item = dict(raw)
        item["reasons"] = _reasons(item.get("reasons"))
        out.append(item)
    return out


def suggestion_map(list_ids: Iterable[Any]) -> Dict[int, List[Dict[str, Any]]]:
    ids = [int(i) for i in list_ids]
    if not ids:
        return {}
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT s.list_id, s.booking_id, s.score, b.customer_name, b.move_date FROM furniture_link_suggestions s "
            "JOIN bookings b ON b.id = s.booking_id WHERE s.status = 'open' AND s.list_id IN ({0}) "
            "ORDER BY s.score DESC".format(",".join("?" * len(ids))),
            tuple(ids),
        ).fetchall()
    out: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for raw in rows:
        item = dict(raw)
        out[int(item["list_id"])].append(item)
    return dict(out)


def _reasons(value: Any) -> List[str]:
    try:
        data = json.loads(value or "[]")
        return [str(x) for x in data] if isinstance(data, list) else []
    except (TypeError, ValueError):
        return []


def reject_pair(list_id: int, booking_id: int, user: str, trigger: str = "office: not this customer") -> None:
    """The office says this list is not this booking's: never link / suggest the pair again."""
    now = _now_iso()
    with db.get_connection() as conn:
        cur = conn.execute(
            "UPDATE furniture_link_suggestions SET status = 'dismissed', updated_at = ? WHERE list_id = ? AND booking_id = ?",
            (now, int(list_id), int(booking_id)),
        )
        if not (cur.rowcount or 0):
            conn.execute(
                "INSERT INTO furniture_link_suggestions (list_id, booking_id, score, reasons, status, created_at, updated_at) "
                "VALUES (?, ?, 0, '[]', 'dismissed', ?, ?) ON CONFLICT (list_id, booking_id) DO NOTHING",
                (int(list_id), int(booking_id), now, now),
            )
        raw = conn.execute("SELECT id, public_id FROM furniture_lists WHERE id = ?", (int(list_id),)).fetchone()
        if raw:
            log_event(conn, event="rejected", list_row=dict(raw), booking_id=booking_id, trigger=trigger, user=user,
                      detail="Office: not this customer's list.")
        conn.commit()


def record_manual(list_row: Dict[str, Any], booking_id: Optional[int], event: str, user: str, detail: str = "") -> None:
    with db.get_connection() as conn:
        if event == "linked by office":
            conn.execute(
                "UPDATE furniture_lists SET match_status = ?, match_reason = ?, match_checked_at = ? WHERE id = ?",
                (STATUS_LINKED, "Linked by the office.", _now_iso(), int(list_row["id"])),
            )
            conn.execute(
                "UPDATE furniture_link_suggestions SET status = 'closed', updated_at = ? WHERE list_id = ? AND status = 'open'",
                (_now_iso(), int(list_row["id"])),
            )
        log_event(conn, event=event, list_row=list_row, booking_id=booking_id, trigger="office", user=user, detail=detail)
        conn.commit()


def search_lists_for_booking(booking: Dict[str, Any], query: str = "", limit: int = 30) -> List[Dict[str, Any]]:
    """Find & Link: unlinked website lists, best match for this booking first; ``query`` filters by
    FL number, name, email or mobile (normalised)."""
    import furniture_lists

    q = str(query or "").strip()
    q_ids = furniture_lists.public_ids_in(q)
    q_phone = norm_phone(q) if len(re.sub(r"\D", "", q)) >= 6 else ""
    q_email = norm_email(q)
    q_words = [t for t in name_tokens(q) if len(t) > 1] if not (q_ids or q_phone or q_email) else []
    with db.get_connection() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT {0} FROM furniture_lists WHERE booking_id IS NULL AND source = 'website' AND status <> 'not_started' "
            "ORDER BY id DESC LIMIT 2000".format(_list_columns())
        ).fetchall()]
    index = BookingIndex([dict(booking)])
    out = []
    for row in rows:
        if q_ids and row["public_id"] not in q_ids:
            continue
        if q_phone and norm_phone(row.get("contact_phone")) != q_phone \
                and not norm_phone(row.get("contact_phone")).endswith(re.sub(r"\D", "", q)[-6:]):
            continue
        if q_email and norm_email(row.get("contact_email")) != q_email:
            continue
        if q_words:
            hay = set(name_tokens(row.get("contact_name"))) | set(name_tokens(row.get("contact_email")))
            if not all(any(_close(w, h) or h.startswith(w) for h in hay) for w in q_words):
                continue
        pair = score_pair(row, dict(booking), index)
        row["match_score"] = pair["score"]
        row["match_reasons"] = pair["reasons"]
        row["updated_display"] = furniture_lists.format_perth(row.get("updated_at"))
        row["status_label"] = furniture_lists.STATUS_LABELS.get(row.get("status"), "")
        out.append(row)
    out.sort(key=lambda r: (-r["match_score"], -int(r["id"])))
    if not q:
        out = [r for r in out if r["match_score"] > 0][:limit] or out[:10]
    return out[:limit]


def link_state_for_booking(booking_id: Any, current: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Green / yellow / grey badge for the booking page."""
    if current and current.get("status") != "not_started":
        return {"state": "linked", "label": "Furniture List Linked", "suggestions": []}
    suggestions = suggestions_for_booking(booking_id)
    if suggestions:
        return {"state": "possible", "label": "Possible Match", "suggestions": suggestions}
    return {"state": "none", "label": "Not Linked", "suggestions": []}


def summary_counts() -> Dict[str, int]:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT CASE WHEN booking_id IS NOT NULL THEN 'linked' WHEN match_status = 'possible' THEN 'possible' "
            "ELSE 'not_linked' END AS k, COUNT(*) AS n FROM furniture_lists WHERE source = 'website' "
            "AND status = 'submitted' GROUP BY 1"
        ).fetchall()
    counts = {"linked": 0, "possible": 0, "not_linked": 0}
    for raw in rows:
        item = dict(raw)
        counts[str(item["k"])] = int(item["n"])
    counts["total"] = sum(counts.values())
    return counts
