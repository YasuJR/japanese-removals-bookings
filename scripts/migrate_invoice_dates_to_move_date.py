#!/usr/bin/env python3
"""One-off: set every existing invoice's Invoice Date to its booking's job date (move_date).

Owner request 2026-12-21: past invoices too (Paid, Unpaid, Completed, Invoiced), so the
preview, PDF, Screenshot Mode and Save as Image all show the job date.

Only ``invoice_issue_date`` changes, plus ``invoice_due_date`` when one is stored (it stays
issue + INVOICE_DUE_DAYS; a blank due date is already derived from the issue date).
Prices, GST, Invoice Number, payment status / paid_at, receipts and Xero fields are never
written.

Skipped and listed unless asked for:
  * hand-typed dates (invoice_issue_date_manual = 1)          --include-manual
  * Xero-linked invoices (real xero_invoice_id or a Xero status) --include-xero
    (their date in Xero is an accounting record; report first)

Every change is compare-and-set on the old date, and the before / after list is saved in
integration_settings['invoice_date_migration'] so ``--rollback`` can restore it.

  python scripts/migrate_invoice_dates_to_move_date.py            # dry run (default)
  python scripts/migrate_invoice_dates_to_move_date.py --apply
  python scripts/migrate_invoice_dates_to_move_date.py --rollback --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import database as db  # noqa: E402
import invoice_dates  # noqa: E402
from integrations import xero  # noqa: E402

SETTINGS_KEY = "invoice_date_migration"
XERO_STATUSES = ("DRAFT", "Draft Created", "AUTHORISED", "SUBMITTED", "PAID")


def _is_xero_linked(row: Dict[str, Any]) -> bool:
    if xero.is_real_invoice_id(row.get("xero_invoice_id")):
        return True
    return str(row.get("invoice_status") or "").strip() in XERO_STATUSES


def plan(include_manual: bool = False, include_xero: bool = False) -> Dict[str, Any]:
    with db.get_connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, move_date, status, payment_status, invoice_status, invoice_number,
                       invoice_issue_date, invoice_due_date, invoice_issue_date_manual,
                       xero_invoice_id, paid_at
                FROM bookings
                WHERE COALESCE(invoice_number, '') <> ''
                ORDER BY id
                """
            ).fetchall()
        ]
    changes: List[Dict[str, Any]] = []
    skipped_manual: List[Dict[str, Any]] = []
    skipped_xero: List[Dict[str, Any]] = []
    no_job_date: List[int] = []
    unchanged = 0
    for row in rows:
        job = invoice_dates.job_date(row)
        if not job:
            no_job_date.append(int(row["id"]))
            continue
        old_issue = invoice_dates.stored_issue_date(row)
        if old_issue == job:
            unchanged += 1
            continue
        old_due = invoice_dates.iso_date(row.get("invoice_due_date"))
        item = {
            "id": int(row["id"]),
            "invoice_number": str(row.get("invoice_number") or ""),
            "status": row.get("status") or "",
            "payment_status": row.get("payment_status") or "",
            "move_date": job,
            "old_issue_date": str(row.get("invoice_issue_date") or ""),
            "new_issue_date": job,
            "old_due_date": str(row.get("invoice_due_date") or ""),
            "new_due_date": invoice_dates.due_date_for_issue(job) if old_due else str(row.get("invoice_due_date") or ""),
        }
        if invoice_dates.is_manual(row) and not include_manual:
            skipped_manual.append(item)
            continue
        if _is_xero_linked(row) and not include_xero:
            item["xero_invoice_id"] = str(row.get("xero_invoice_id") or "")
            item["invoice_status"] = str(row.get("invoice_status") or "")
            skipped_xero.append(item)
            continue
        changes.append(item)
    return {
        "invoices": len(rows),
        "already_job_date": unchanged,
        "no_job_date": no_job_date,
        "changes": changes,
        "skipped_manual": skipped_manual,
        "skipped_xero": skipped_xero,
    }


def apply(changes: List[Dict[str, Any]]) -> List[int]:
    """Compare-and-set each change. Returns the ids actually updated."""
    done: List[int] = []
    with db.get_connection() as conn:
        for item in changes:
            cur = conn.execute(
                """
                UPDATE bookings
                SET invoice_issue_date = ?, invoice_due_date = ?
                WHERE id = ? AND COALESCE(invoice_issue_date, '') = ?
                  AND COALESCE(invoice_due_date, '') = ?
                """,
                (
                    item["new_issue_date"],
                    item["new_due_date"],
                    item["id"],
                    item["old_issue_date"],
                    item["old_due_date"],
                ),
            )
            if int(cur.rowcount or 0) == 1:
                done.append(item["id"])
        conn.commit()
    return done


def save_record(record: Dict[str, Any]) -> None:
    existing = db.get_integration_settings(SETTINGS_KEY) or {}
    runs = list(existing.get("runs") or [])
    runs.append(record)
    db.save_integration_settings(SETTINGS_KEY, {"runs": runs})


def rollback_changes() -> List[Dict[str, Any]]:
    """The last applied run, reversed (new → old)."""
    runs = list((db.get_integration_settings(SETTINGS_KEY) or {}).get("runs") or [])
    applied = [r for r in runs if r.get("mode") == "apply" and r.get("applied_ids")]
    if not applied:
        return []
    last = applied[-1]
    ids = set(last["applied_ids"])
    out = []
    for item in last["changes"]:
        if item["id"] in ids:
            out.append(
                dict(
                    item,
                    old_issue_date=item["new_issue_date"],
                    new_issue_date=item["old_issue_date"],
                    old_due_date=item["new_due_date"],
                    new_due_date=item["old_due_date"],
                )
            )
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument("--include-manual", action="store_true")
    parser.add_argument("--include-xero", action="store_true")
    parser.add_argument("--rollback", action="store_true", help="undo the last applied run")
    args = parser.parse_args(argv)
    db.init_db()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if args.rollback:
        changes = rollback_changes()
        print("ROLLBACK candidates:", len(changes))
        if args.apply and changes:
            done = apply(changes)
            save_record({"mode": "rollback", "at": now, "changes": changes, "applied_ids": done})
            print("ROLLED BACK:", len(done))
        return 0

    result = plan(include_manual=args.include_manual, include_xero=args.include_xero)
    changes = result["changes"]
    summary = {
        "invoices": result["invoices"],
        "already_job_date": result["already_job_date"],
        "to_change": len(changes),
        "skipped_manual": len(result["skipped_manual"]),
        "skipped_xero": len(result["skipped_xero"]),
        "no_job_date": result["no_job_date"],
    }
    print("SUMMARY " + json.dumps(summary))
    for label in ("changes", "skipped_manual", "skipped_xero"):
        for item in result[label]:
            print("{0} {1}".format(label.upper(), json.dumps(item, sort_keys=True)))
    if not args.apply:
        print("DRY RUN — nothing written.")
        return 0
    done = apply(changes)
    save_record(
        {
            "mode": "apply",
            "at": now,
            "include_manual": args.include_manual,
            "include_xero": args.include_xero,
            "changes": changes,
            "applied_ids": done,
            "skipped_manual": result["skipped_manual"],
            "skipped_xero": result["skipped_xero"],
        }
    )
    missed = sorted(set(c["id"] for c in changes) - set(done))
    print("APPLIED {0} of {1}".format(len(done), len(changes)) + (" (changed meanwhile, left alone: {0})".format(missed) if missed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
