#!/usr/bin/env python3
"""Sync paid Xero invoices to booking payment_status (Render cron entrypoint)."""

import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import production_bootstrap

production_bootstrap.bootstrap_production()

import database as db
import services

logging.basicConfig(level=logging.INFO, format="%(message)s")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    dry_run = "--dry-run" in args
    db.init_db()
    production_bootstrap.bootstrap_xero_settings()
    result = services.sync_xero_payments(source="cron", dry_run=dry_run)
    for line in result.get("log_lines") or []:
        print(line)
    print(json.dumps({k: result[k] for k in result if k != "log_lines"}, indent=2, sort_keys=True))
    if not dry_run:
        # Same 15-minute cron: re-match unlinked website furniture lists (never fails the job).
        try:
            import furniture_matching

            print("Furniture lists re-check:", json.dumps(furniture_matching.rematch_all(trigger="cron (every 15 min)")))
        except Exception:  # noqa: BLE001
            logging.exception("Furniture list re-check failed")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
