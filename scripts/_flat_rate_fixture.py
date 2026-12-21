"""Test helper: pin the pre-2026-12-21 flat rate table (2 men $180, 3 men $235, every day)
while a test that checks Period 2 / WG maths runs, then restore what was stored.

Those tests check work-period and WG mechanics with fixed numbers; the day-of-week table
itself is covered by test_standard_rates_e2e.py.
"""

import database as db
import standard_rates

FLAT = {day: {1: 180.0, 2: 180.0, 3: 235.0} for day in standard_rates.DAY_TYPES}


def run_with_flat_rates(main):
    db.init_db()
    previous = db.get_integration_settings(standard_rates.SETTINGS_KEY) or {}
    standard_rates.save_rates(FLAT, username="test fixture")
    try:
        return main()
    finally:
        db.save_integration_settings(standard_rates.SETTINGS_KEY, previous)
