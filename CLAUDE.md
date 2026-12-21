# CLAUDE.md — Japanese Removals Booking App

Developer handbook for Claude Code sessions. **Read this whole file before changing anything.**
It is the single source of truth for how the app is built, deployed, and tested.
Older docs: `README.md` / `SETUP.md` (local setup, partly outdated), `docs/DEPLOYMENT.md`, `docs/BACKUP.md`, `docs/ROLLBACK.md`.

Owner: Yasu (Japanese Removals / JR West Pty Ltd, Perth WA). Staff UI is bilingual (English primary, Japanese sublabels).

---

## 0. Session start checklist (do this first, every session)

```bash
cd ~/Projects/japanese-removals-bookings
git status && git log --oneline -5 && git log origin/main..main --oneline   # unpushed work?
curl -s https://japanese-removals-bookings.onrender.com/health | python3 -m json.tool  # what is live?
```

- Compare `/health.git_commit` with `git rev-parse origin/main` — tells you whether production is up to date.
- **Never** `export DATABASE_URL=...` in your shell while running tests — every test script would write to that Postgres (production!).
- Commit / push / deploy only when Yasu asks. Pushing `main` = deploying to production (Render auto-deploys).
- Check **§19 TODO** for open tasks.

---

## 1. Architecture

| Item | Value |
|---|---|
| Stack | Python + Flask (single `app.py`, no blueprints), Jinja templates, vanilla JS/CSS, ReportLab PDFs |
| Python | Local `.venv` = **3.9.6**; Render = **3.11.9**. Write 3.9-compatible code (no `match`, use `from __future__ import annotations` for `X \| None` hints) |
| DB | Local: SQLite `bookings.db` (gitignored). Production: Render PostgreSQL `japanese-removals-db` |
| Prod web | Render service `japanese-removals-bookings`, `gunicorn wsgi:app --workers 2 --timeout 120`, health check `/health` |
| Prod URL | https://japanese-removals-bookings.onrender.com |
| Cron | `render.yaml` defines cron `xero-payment-sync` (every 15 min → `scripts/run_xero_payment_sync.py`), but **as of 2026-10-17 it does not exist on Render**. Only the web service is deployed, and the dashboard shows "Last Xero Sync: 24 Aug 2026". See §17 |
| Repo | https://github.com/YasuJR/japanese-removals-bookings (branch `main`) |
| Timezone | `Australia/Perth` everywhere (`config.TIMEZONE`, `perth_today()`) |

### Module map

| Area | Files |
|---|---|
| App / routes | `app.py` (all `@app.route`s, form parsing, `before_request` → `db.init_db()` + `auth.load_logged_in_user()`), `wsgi.py` (prod entry: bootstrap → init_db → app) |
| Config | `config.py` (env vars, `.env` then `.env.production`, no override), `production_bootstrap.py` (writes OAuth files from env, seeds admin, Stripe/Xero settings into DB) |
| DB | `database.py` (schema, `init_db`, all queries), `db_backend.py` (SQLite/Postgres switch, SQL adaptation, Postgres DDL) |
| Auth | `auth.py` (office login, `login_required`, `admin_required`), `staff_auth.py` (Staff Portal cookie), `create_staff.py` |
| Booking logic | `booking_times.py` (start/finish/duration, sort keys), `booking_helpers.py`, `validators.py`, `job_status.py`, `services.py` (post-save side effects: calendar, SMS, invoice refresh) |
| Pricing | `mover_pricing.py`, `callout_pricing.py`, `extra_charges.py`, `invoice.py`, `invoice_numbering.py`, `booking_profit.py` |
| Conflicts | `double_booking.py`, `trucks.py`, `resource_conflicts.py`, `crew_overlap.py`, `crew.py` |
| Staff Portal | `staff_portal.py` (read-only view builder), `staff_portal_owner.py` (owner writes), `staff_job_times.py` (all hour maths), `star_points.py` |
| Calendar / schedules | `calendar_data.py`, `weekly_schedule_data.py`, `daily_jobs_data.py`, `display_dates.py`, `crew_schedule_data.py`, `driver_run_sheet_data.py` |
| Dashboards | `ceo_dashboard_data.py`, `dashboard_data.py`, `executive_dashboard_data.py`, `sales_dashboard.py`, `profit_data.py`, `outstanding_invoices_data.py` |
| Integrations | `integrations/` — `google_calendar.py`, `gmail_*`, `xero*.py`, `stripe*.py`, `sms*.py`, `invoice_pdf.py`, `invoice_send.py`, `weekly_schedule_pdf.py`, `job_sheet.py`, `company_config.py` (DB company settings override env defaults) |
| Front-end | `templates/` (partials start with `_`), `static/*.js|css`. `static/app.js`, `invoice_pricing.js`, `callout_pricing.js`, `calendar.js` |
| Scripts | `scripts/` — tests (`test_*.py`), prod verification (`verify_production_*.py`), migrations, cron entrypoints, diagnostics |

---

## 2. Flask routes (all in `app.py`)

Auth key: **P** public · **L** `login_required` (office) · **A** `admin_required` · **O** `owner_required` (office admin, else 403) · **S** `staff_login_required` (bypassed while `STAFF_PORTAL_OPEN != "0"`, default open).

| Area | Routes |
|---|---|
| Moving Tips | `/moving-tips` O · `/moving-tips/<id>` POST O · `/moving-tips/import` POST O (§7f) |
| Public / health | `/health` P · `/quote` GET/POST P (website quote form, rate limited) · `/furniture`, `/furniture/start` P · `/furniture/<token>[/save|/photos|/photos/<id>[/delete]]` P (secret token, see §7b) · `/review/go/<token>`, `/review/done/<token>` P · `/pay/<token>`, `/pay/<token>/success`, `/pay/<token>/cancel` P |
| Office auth | `/login`, `/logout` |
| Settings (L) | `/settings`, `/settings/review`, `/settings/company`, `/settings/crew` (**A**), `/settings/trucks`, `/settings/sms`, `/settings/bank-transfers`, `/settings/xero`, `/settings/stripe`, `/settings/gmail` |
| Integrations | `/integrations/google/connect` L, `/integrations/google/callback` L, `/integrations/xero/connect` L, `/integrations/xero/callback` P (state-checked), `/integrations/stripe/webhook` P (signature-verified), `/integrations/twilio/status` P, `/integrations/twilio/inbound` P |
| Dashboards (L) | `/` (CEO dashboard), `/dashboard`, `/leads`, `/automation`, `/executive`, `/invoices`, `/profit`, `/profit/export.csv`, `/driver`, `/driver/run-sheet.pdf`, `/crew-schedule`, `/daily-checklist` |
| Calendar (L) | `/calendar`, `/calendar/daily/<date_iso>`, `/calendar/weekly[/<date_iso>]`, `/calendar/weekly/<date_iso>/schedule.pdf` |
| Bookings (L) | `/bookings/new`, `/bookings/search` (also matches `INV56`, `inv 56`, `56`, `INV-56`), `/bookings/export.csv`, `/bookings/upcoming`, `/bookings/all`, `/bookings/<id>`, `/bookings/<id>/edit`, `/bookings/<id>/payment` POST, `/bookings/<id>/status` POST, `/bookings/<id>/delete`, `/bookings/<id>/job-sheet.pdf`, `/bookings/<id>/actual-times` POST (**O**) |
| WG Days (L) | `/wg-orders` GET/POST, `/wg-orders/import` POST, `/wg-orders/adopt/<id>` POST, `/wg-orders/move/<id>` POST (§7c) |
| Public (no login) | `/about` (app homepage for Google OAuth branding), `/privacy` (privacy policy: Gmail / Calendar data, Limited Use, Anthropic, deletion) — `templates/public/`. Keep the policy in step with §7d if the Gmail import changes. |
| Check to Confirm (L) | `/settings/company-gmail` GET/POST, `/integrations/company-gmail/connect`, `/bookings/<id>/confirm-check` POST, `/gmail-reviews/<id>/done` POST (§7d) |
| Invoice (L) | `/bookings/invoice/preview-calculate` POST, `/bookings/<id>/invoice/calculate` POST, `/bookings/<id>/invoice/preview` GET/POST, `/bookings/<id>/invoice.pdf` (served as attachment for iOS share), `/bookings/<id>/invoice.png` GET/POST (Save as Image), `/bookings/<id>/stripe/checkout` POST, `/bookings/<id>/stripe/success` |
| Staff Portal | `/staff/login`, `/staff/logout` P · `/staff` S · `/staff/wg/<id>[/run-sheet.pdf]` S · `/staff/weekly/schedule.pdf` S · `/staff/furniture/<signed>[/panel|/list.pdf|/photos/<id>]` S · `/staff/crew/<id>/rename` O · `/staff/crew/<id>/star-points/adjust` O · `/staff/crew/<id>/star-points/reset` O · `/staff/bookings/<id>/edit` O |

When adding a route: put it in `app.py` near its area, use the right decorator, and run `scripts/test_navigation_e2e.py`. `app.py __main__` asserts key endpoints exist.

---

## 3. Database

### Backend switch (`db_backend.py`)
- `is_postgres()` ⇔ `config.get_database_url()` (first of `DATABASE_URL`, `POSTGRES_URL`, `POSTGRESQL_URL`, `INTERNAL_DATABASE_URL` starting with `postgres`). Otherwise SQLite `<repo>/bookings.db`.
- `adapt_sql()` (Postgres only): `?`→`%s` (**naive — never put a literal `?` in SQL**), `datetime('now')`→`CURRENT_TIMESTAMP`, `INSERT OR REPLACE`→`INSERT … ON CONFLICT` (gmail table only).
- Postgres INSERTs get `RETURNING id` appended automatically, except `processed_gmail_messages`, `integration_settings`, `invoice_sequence`, `furniture_item_volumes`, and statements with `ON CONFLICT`. A new table without an `id` column must be added to that skip list. Fallback `SELECT lastval()` in a savepoint.
- Inside a request one connection lives on `g._db_connection` (`close()` is a no-op, closed in `teardown_request`).
- **Postgres can return `date`/`datetime` objects** for date-like values. Normalize with `display_dates.normalize_move_date()` / `dashboard_data.job_move_date_iso()`. Never call `.strip()` on a raw DB value.

### Tables (key columns)
- **bookings** — customer_name, phone, email, pickup_address, delivery_address, `move_date` TEXT `YYYY-MM-DD`, num_movers, notes, status, `crew` (CSV of names), `truck_assigned`, `start_time`, `finish_time`, `duration_hours`, `actual_start_time`, `actual_finish_time`, `actual_duration` (min; Staff Paid Hours only, no longer on Booking Edit), `work_period_2_start` / `_finish` / `_movers` / `_rate` / `_callout_minutes` / `_callout_override` / `_crew` (optional second work period, see §7), `pickup_address_2` (optional second pickup, see §7), `wg_products` / `wg_reference` / `wg_payment_amount` / `wg_payment_type` (older per-customer WG bookings), `wg_stop_count` (WG Day, see §7c), `hourly_rate`, `callout_fee`, `callout_minutes`, `gst_enabled`, invoice_* (number, status, issue/due date, description, custom text, bank overrides, sent_at/to/method), payment_* / paid_at / payment_token, stripe_*, xero_invoice_id, xero_payment_id, double_booking_override_at, gmail_message_id, source, review_* / SMS / reminder timestamps, profit fields (staff_cost, fuel_cost, …, estimated_profit, profit_margin_percent). ~85 columns total; list in `database.py BOOKING_EXTRA_COLUMNS`.
- **booking_extra_charges** — booking_id, description, quantity, unit_price, sort_order (breaks live here, see §6).
- **booking_crew_hours** — per-crew time overrides (see §5).
- **crew_members** — name UNIQUE, phone, role, active, `star_points`. **crew_star_point_events** — crew_id, change_type, points_delta, points_after, reason, created_at, created_by_user_id.
- **trucks** — name UNIQUE, registration, truck_type, capacity, active.
- **staff_users** — username, password_hash, display_name, `is_admin` (users `admin` and `STAFF_USERNAME` auto-promoted).
- **invoice_sequence** — single row id=1, next_number.
- **integration_settings** — setting_key (`stripe`, `xero`) → setting_json (prod OAuth/Stripe state lives here, not on disk).
- **wg_stops** — WG Day delivery stops (booking_id, position, customer, products, times, address, phone, payment, reference, notes; §7c).
- Others: automation_log, review_requests, sms_delivery_log, processed_gmail_messages, quote_rate_limit, draft_leads, bank_transactions.
- Seeds when empty: crew Yasu, Tom, Ken; trucks "Truck 1", "Truck 2".

### Migrations (no framework — "ensure on boot")
`database.init_db()` runs once per process (on Postgres under `pg_advisory_lock(824739161)`):
1. Postgres: `db_backend.postgres_ddl()`; SQLite: inline `CREATE TABLE IF NOT EXISTS` in `init_db`.
2. `_ensure_*` chain: bank_transactions → `_ensure_columns` (bookings) → staff columns → crew columns → star point history → booking_crew_hours → invoice_sequence → seed → indexes → `_complete_existing_paid_jobs`. Postgres also runs `_reassign_mistaken_invoice_number_one`.

**How to add a column:** append `(name, type)` to `BOOKING_EXTRA_COLUMNS` / `STAFF_EXTRA_COLUMNS` / `CREW_EXTRA_COLUMNS` in `database.py`. It is added with `ALTER TABLE … ADD COLUMN` on next boot (guarded by `db_backend.table_columns()`). Use types valid in both SQLite and Postgres.

**How to add a table:** add it to **both** the SQLite DDL (`database.py`) and `db_backend.postgres_ddl()`, or write an `_ensure_<table>` that **branches on `db_backend.is_postgres()`** (`SERIAL` / `TIMESTAMP DEFAULT CURRENT_TIMESTAMP` / `DOUBLE PRECISION` vs `INTEGER PRIMARY KEY AUTOINCREMENT` / `datetime('now')` / `REAL`). Copy `_ensure_booking_crew_hours_table` or `_ensure_star_point_history_table`. Then run `scripts/test_postgres_init_ddl_e2e.py`.

**Production migration flow:** commit → push `main` → Render deploys → `wsgi.py` runs `init_db()` → check `/health` (`booking_crew_hours_table`, `database_schema_error`). Data backfills go in `init_db` (idempotent) or a one-off `scripts/migrate_*.py` run from the **Render Shell**. Take a `pg_dump` first for anything destructive (`docs/BACKUP.md`).

---

## 4. Staff Portal (`/staff`)

- **Read-only builder** `staff_portal.build_staff_portal()`. It must **never expose pricing, invoice, cost or profit** (`_serialize_job` = operational fields only).
- **Tabs** (`RANGE_TABS`): Today / Calendar (month or week, `cal_view`) / Weekly / History. "All Staff" is not a tab: it is `staff_id=all` in the staff switcher.
  - Date windows: Today = today. Calendar month = whole month. Calendar week = Mon–Sun ± `week` offset (clamped −104..+12). Weekly = Mon–Sun. History = today−400 days … yesterday.
  - Query params: `staff_id` (crew id or `all`), `range`, `week`, `year`, `month`, `day`, `cal_view`.
- **Individual view:** only bookings whose `crew` CSV contains the name, Cancelled hidden. Today shows the Next Job card plus "Total Paid Hours". Weekly shows Work Days / Scheduled / Actual / Call Out / Paid, plus a per-day paid figure. History is grouped by week.
- **All Staff view:**
  - Today has a block per staff member with their own paid totals (from their `booking_crew_hours`).
  - Weekly reuses the office Weekly Schedule layout (`_weekly_schedule_days.html`). Cancelled jobs are shown on Weekly only.
- **Access:**
  - `STAFF_PORTAL_OPEN` defaults to `"1"` = open with no login. With `0`, staff log in at `/staff/login` with their crew name plus the shared `STAFF_PORTAL_PASSWORD`. That password is rejected if it equals `STAFF_PASSWORD`.
  - The staff identity is in a separate signed cookie `jr_staff_portal` (path `/staff`, 14 days), **not** in the Flask session.
- **Owner controls** (`staff_portal_owner.can_manage_staff_portal` = office user with `is_admin`): ✎ Edit on job cards, rename crew (also rewrites `bookings.crew` CSVs), Star Points admin.
- **Owner edit semantics** (`/staff/bookings/<id>/edit`):
  - `staff_id=<crew id>` (main **or Additional** crew — Additional-only staff were refused before 2026-12-16) → writes **only** `booking_crew_hours` for that person (`save_staff_crew_job_edit`; plus `save_extra_pay` (minutes), and the older `add_extra_pay` / `clear_extra_pay`). If everything equals the booking's and there is no Extra Pay, the row is deleted. `action=reset_staff_times` ("Use Job Time") clears personal times but keeps Extra Pay. `action=clear_actual` blanks that person's actuals.
  - `staff_id=all` → `save_owner_job_edit` updates the booking itself (times, actuals, call-out, status, crew, notes). Its "Extra Pay per staff" fields (`extra_pay__<crew id>__extra_pay_minutes` / `__extra_pay_custom`, main + Additional crew, `staff_portal_owner.job_staff_roster`) are validated **before** anything is saved and then write only changed `extra_paid_minutes` (`apply_all_staff_extra_pay`) — the only `booking_crew_hours` write from a booking-level edit, and it never touches times. The crew checkboxes tick the **main** crew only (`main_crew_names`); before 2026-12-16 they used `crew_names` (main + Additional), so a save moved Additional Crew into the main crew. Known quirks: it recomputes `callout_fee` from minutes (drops any manual override), and `gst_enabled=int(x or 1)` turns GST 0 into 1.

---

## 5. `booking_crew_hours` (per-crew times)

```
booking_crew_hours(id, booking_id, crew_id, start_time, finish_time,
                   actual_start_time, actual_finish_time,
                   extra_paid_minutes INTEGER NOT NULL DEFAULT 0,   -- Extra Pay (ac82c0b)
                   UNIQUE(booking_id, crew_id))
```
- Postgres has FKs with `ON DELETE CASCADE`. SQLite has no FKs, so orphans are possible. Index on `booking_id`.
- DB API: `get_booking_crew_hours`, `upsert_booking_crew_hours` (ON CONFLICT replace), `delete_booking_crew_hours`, `map_booking_crew_hours(ids, crew_id)`.
- **Always read times through `staff_job_times.get_staff_job_times(booking, crew_id=, crew_hours=)`.**
  - `crew_id=None` (All Staff) → the booking row as-is.
  - With a crew id → the person's non-empty fields are overlaid on a copy of the booking.
  - **Invariant:** if the person's row has a personal start/finish but no actual times, booking-level actuals are **cleared** for them. A row that only carries Extra Pay (no personal start/finish) keeps the booking actuals (`_crew_hours_has_personal_schedule`). Nobody ever inherits another crew member's row.
  - `extra_paid_minutes` is **only** read from the crew row (`booking_for_crew_member` pops any booking-level value).
  - "Use Job Time" (`reset_staff_crew_times_to_job`) and "clear actual" keep Extra Pay. A row is deleted only when everything, Extra Pay included, matches the job (`_upsert_or_delete_crew_hours`).
- **Invariants:**
  - A per-crew edit must never write to `bookings`.
  - A booking-level edit must never touch `booking_crew_hours`.
  - One person's edit must never change another person's hours (the bug fixed in 50ee72d / d7c04ed).

---

## 6. Paid Hours, Break, Call out, Extra pay

### Staff Portal paid hours (`staff_job_times.paid_hours`)
```
paid = round(actual_hours − break_hours + callout_hours + extra_pay_hours, 2)   # None if actual_hours is None
```
Actual and Extra Pay come from the per-crew `effective_row`. Break and call-out come from the booking.

- **Extra Pay** (ac82c0b; minutes since 2026-12-16) is per staff per job, stored in `booking_crew_hours.extra_paid_minutes` (one value — editing **replaces** it, never adds, so it can't be counted twice).
  - Owner Edit panel (individual view and All Staff "Extra Pay per staff"): select `staff_job_times.EXTRA_PAY_MINUTE_PRESETS` 0/15/30/45/60/90/120 (a saved non-preset value stays as an option) or type minutes (0–`MAX_EXTRA_PAID_MINUTES` 600, whole numbers; anything else → error, nothing saved). "Save Extra Pay" (`action=save_extra_pay` → `set_staff_extra_pay_minutes`), "Remove Extra Pay"; the times Save also saves the field. 0 removes it (an Extra-Pay-only row is deleted). Old `add_extra_pay` / `clear_extra_pay` (+30 / 0) still work.
  - Actual Hours are never changed; Star Points are separate (no automatic Extra Pay from stars).
  - It is staff pay only. It **never** touches the invoice, booking times, or All Staff job hours.

**`actual_hours` precedence** (`staff_job_times.actual_hours`):
1. Cancelled → `None`.
2. `actual_start_time` + `actual_finish_time` → minutes / 60 (finish ≤ start → 0).
3. `actual_duration` (minutes > 0).
4. Status Completed / Invoiced / Paid → scheduled `start_time`–`finish_time`, else `duration_hours` (0 < h ≤ 24).
5. **Invoice issued and move_date ≤ today** (even if the status is still Confirmed) → same as step 4. Fixed in ef0a456. "Issued" = `outstanding_invoices_data.invoice_has_been_issued`.
6. Otherwise `None` → "Not completed". It is excluded from totals, **not counted as 0**. A quote schedule never counts as actual.

**Components:**
- **Callout hours** (`callout_pricing.callout_hours`) = `callout_minutes / 60`. Legacy fallback: infer minutes from fee = rate × min/60, else `callout_fee / hourly_rate`.
- **Break hours** (`extra_charges.break_hours_from_booking`) = the sum over `booking_extra_charges` rows whose description contains **both "break" and "deduction"**. Minutes are parsed from `"N min break deduction"` × qty, else `|unit_price| × qty / hourly_rate × 60`.
  - Breaks are entered on the booking edit invoice panel ("Break deduction" button plus "Break (min)"). That creates a negative line `"N min break deduction"`, qty 1, unit −rate×N/60.
  - So **one row reduces both the invoice total and the staff paid hours**. Start, finish and duration are not changed. There is no break input in the Staff Portal.
- **No minimum-hours rule exists.** Other extra charges do not affect hours.
- Totals (day / week / history) sum non-None values. Display uses `format_hours_short` (`2.5hr`).

⚠️ **Different formula elsewhere:** `daily_jobs_data._serialize_job` (Daily Jobs, office Weekly Schedule and its PDF) uses `paid = start→finish (default 08:00/18:00) + callout`. It has **no break deduction**, ignores status, and includes cancelled jobs. Don't assume the two match.

### Call out
- Presets 0 / 30 / 45 / 60 / 90 / 120 / 150 / 180 / 210 / 240 / 270 / 300 min (`callout_pricing.CALLOUT_MINUTE_PRESETS`, 120+ added 2026-11-22), default 30. Both selects (Booking New/Edit `_callout_pricing_fields.html`, Staff Portal owner edit) use `callout_minute_options(current)`, which keeps a booking's own value as a choice when it is not a preset, so opening/saving an older booking never changes its call-out. Base hourly rate = **standard rate by day of the week × movers** (§7 Standard hourly rates; before 2026-12-21 a flat 2 movers $180 / 3 movers $235).
- Auto fee = `round(hourly_rate × callout_minutes / 60, 2)` (`callout_pricing.fee_amount`). `callout_fee_override` (≥ 0) wins (`resolve_callout_fee`).
- Invoice line "Callout fee (30 min)" has qty = hours and unit = rate when the fee matches the auto fee; otherwise it is a flat line.
- `callout_minutes` was added in 32b3313. A startup backfill infers it for legacy rows.

### Finish time / duration (source of truth)
- **Finish time is the source of truth.** Duration is derived from start→finish everywhere: invoice, edit, staff.
- The browser can send `HH:MM:SS`, which must be parsed (`booking_times.py`). Fixed in d1cbc00 / 279b4e7.

---

## 7. Invoice generation

- **Totals** (`invoice.calculate_invoice_totals`):
  - hours = `effective_duration_hours(booking, default=1.0)`
  - `labour = hourly_rate × hours + callout_fee`
  - `gross = labour + Σ extra charges`, where negative adjustments and breaks are allowed
  - Missing rate / fee / GST fall back to company settings (DB) → env (180 / 90 / GST on).
- **GST** is 10%. The company setting `gst_pricing_mode` defaults to **inclusive** (total = gross, subtotal = gross / 1.1); exclusive adds GST on top; GST off means none.
- **Labour line:** "Moving Labour — 8:00 AM - 12:00 PM — 4 hrs @ $180.00/hr", or the saved `invoice_description`.
- **Work periods** (`work_periods.py`, 2026-10-28): Booking Edit's Start / Finish / Number of movers / Hourly rate are **Work Period 1**. An optional **Period 2** ("+ Add another work period", for when the number of movers changed mid-job) is stored in `bookings.work_period_2_start/_finish/_movers/_rate`. Empty = Period 1 only, so existing bookings and invoices are unchanged.
  - Period 2's rate defaults to `mover_pricing.hourly_rate_for_movers(movers)` (the same table as Period 1); for a size without a standard rate it must be typed in. It may overlap Period 1 (partly or exactly — staff joining mid-job, or the same hours billed for another crew size); only its own finish > start is validated. Each period is still its own labour line and the call-out fee is charged once.
  - `calculate_invoice_totals` returns `labour_lines` (one per period), `labour_amount` and `labour_hours_total`. `labour_gross = Σ line amounts + callout_fee`: **the call-out fee is charged once**. A single-period booking keeps the exact old formula `rate × hours + callout`. `hours` / `hourly_rate` are still Period 1's.
  - Invoice preview, PDF and Xero use `invoice.invoice_labour_lines`: one "Moving Labour" line per period. With two periods both say "N hrs × M movers @ $rate/hr". Period 1 keeps a custom Invoice Description (preview / PDF); Period 2 is always automatic.
  - Breaks: the "Break deduction" button has a "From Period 1/2" selector. A Period 2 break is priced at Period 2's rate and described "N min break deduction (Period 2)"; staff break hours still come from the minutes in the text.
  - `parse_booking_form` only touches Period 2 when the form has `work_period_2_enabled` (Booking Edit). Other forms never clear it.
  - **Billing only:** Period 2 does not change calendar times, double-booking windows or Daily Jobs. Those still use the booking's start/finish (Period 1). Staff hours change only through Additional Crew (below) or a Staff Portal individual time override.
  - **Additional Call out** (2026-12-01; staff hours 2026-12-16): `work_period_2_callout_minutes` (presets `work_periods.CALLOUT_MINUTE_PRESETS` 0/15/30/45/60/90/120…300, default 0, a saved non-preset value stays) and `work_period_2_callout_override` (NULL = automatic). Fee = Period 2 rate × minutes / 60, override wins (`work_periods.callout_fee`). `calculate_invoice_totals` adds it to `labour_gross` and returns `additional_callout_fee` (0 → totals exactly as before; NULL columns on older bookings = 0). Its own line "Additional Call out fee (N min)" (`invoice.additional_callout_line_parts`: qty hours × Period 2 rate, flat when overridden or when qty × unit isn't exact) on preview / PDF / receipt / Xero / live edit panel / booking detail / Calendar description. The main call-out is unchanged and still charged once. **Staff time (2026-12-16):** with Additional Crew, `staff_job_times.staff_callout_parts` gives main-only staff the main call-out, Additional-only staff the Additional call-out (label "+ 0.75hr (45 min, Additional)"), staff on both the larger one once; without Additional Crew it stays billing only. Computed on read, so older bookings count without a re-save. Staff Portal Today / Weekly / All Staff / weekly PDF / Paid Hours. Staff Cost default is unchanged (it never included call-out).
  - **Additional Crew** (2026-12-01): `work_period_2_crew` (CSV, checkboxes in the Period 2 box, active crew; deactivated saved names kept). Staff hours only, never the invoice. Without it, everything is as before. With it, `staff_job_times.get_staff_job_times(..., crew_name=)` first applies `work_periods.booking_for_staff`: main-only → booking time; Additional-only → Period 2 start→finish, no booking-level actuals, the Additional call-out instead of the main one (`staff_callout_hours`), only "(Period 2)" breaks (`staff_break_hours`; main-only staff get the other breaks); on both → merged span, overlap counted once (a gap between the periods is not paid: `_staff_period_union_minutes`). Personal overrides (`booking_crew_hours`) and Extra Pay apply on top; `save_staff_crew_job_edit` compares with the person's own period time. Staff Portal (`_staff_assigned`, `crew_names` = `work_periods.all_crew`), All Staff Today per-person paid, Weekly, Calendar, weekly PDF, office calendar crew filter. Crew displays (`display_crew`, `_crew_slash_display`) add " + Additional: Ken (12:00 PM – 3:00 PM)". **Staff Cost** default adds `additional_person_hours × $36` (`booking_profit.additional_crew_staff_cost`, also in `job_costs.js` via `window.additionalCrewPersonHours`); manual staff cost is never overwritten. Office Daily Jobs paid figure is still booking-level. Test: `test_additional_work_period_e2e.py` (SQLite and Postgres).
- **Standard hourly rates** (`standard_rates.py`, 2026-12-21): base rate = Move date's day of the week × movers — Weekday (Mon–Fri) 1 man $143 / 2 men $215 / 3 men $287, Saturday $163 / $235 / $307, Sunday $183 / $255 / $327. Editable by admins in **Settings → Company defaults → Standard hourly rates** (stored in `integration_settings['standard_rates']`, survives redeploys; non-admin POST → 403). The weekday comes from the date itself (no time zone); no date = Perth today (also in the browser: `mover_pricing.js` reads the date in UTC). 4+ movers have no standard → typed rate / company default rate.
  - **Booking New / Edit:** the rate input carries `data-rate-auto` and the form posts `hourly_rate_auto`. Auto = 1 (new booking, or a saved rate equal to the standard for its date × movers and an invoice not yet issued to the customer — `invoice_dates.issued_to_customer`) → changing the Move date or movers updates the rate on screen, and `parse_booking_form` **re-applies the standard on save** (server decides, never the browser clock). Typing another rate → auto 0 = **special rate, kept** ("Special rate kept. Standard: … Use standard rate"). A form without the flag (Staff Portal owner edit, imports) never re-prices. Call-out fee = rate × minutes / 60 as before (`callout_fee_override` still wins).
  - **Existing bookings / invoices / payments never change:** a saved rate that is not today's standard (e.g. the old $180) opens as a special rate; a Settings change applies only to bookings created or re-priced afterwards. `work_periods.period_two` keeps the old flat table (`mover_pricing.LEGACY_MOVER_HOURLY_RATES`) for a Period 2 saved without a rate.
  - **Other new bookings:** website quote (`website_quote`), SMS / email enquiries, WG Days use `standard_rates.new_booking_pricing` / the table; Period 2's default rate uses the booking's Move date. Check to Confirm (company Gmail) keeps the rate the email states. Invoice / PDF / Xero read the stored rate, so they always match the booking; GST mode unchanged.
  - Tests: `test_standard_rates_e2e.py` (all 9 patterns + every weekday, call-out, GST, New / Edit follow, special rate kept, old bookings, Settings, quote / WG, preview / PDF / Xero, Period 2, Perth + browser weekday in 3 time zones). Period 2 / WG tests pin the old flat table (`scripts/_flat_rate_fixture.py`).
- **Second pickup** (`pickups.py`, 2026-11-18): New / Edit Booking has "+ Add another pickup address" under Pickup address. It shows **Pickup address 2** (`bookings.pickup_address_2`, TEXT, empty = normal single-pickup booking) and "Remove second pickup", which clears it on save. Route order is always Pickup 1 → Pickup 2 → Delivery.
  - `parse_booking_form` only touches Pickup 2 when the form has `pickup_address_2_enabled` (hidden input next to the field). Other forms (owner Staff Portal edit, website/SMS/Gmail imports) never clear it. Saved by `services._persist_booking_extras` → `db.save_booking_pickup_address_2`.
  - Empty Pickup 2 = every screen/PDF exactly as before ("Pickup:" label). With Pickup 2 the labels become Pickup 1 / Pickup 2 / Delivery on: Booking Detail, Edit map buttons, Staff Portal Today / Weekly / job cards / Calendar (day + week detail; the week cell says "2 pickups"), office Weekly + Daily Jobs, Driver Run Sheet (+PDF), Job Sheet PDF (address cells wrap), Staff Weekly PDF ("P 1:" / "P 2:"), Google Calendar description (+ Pickup 2 map link).
  - Staff Portal: `pickups.staff_fields` adds `pickup_address_2`, `pickup_2_label`, `pickup_2_map_url` (same `apple_maps_url`). Two-pickup jobs get "Map Pickup 1 / Map Pickup 2 / Map Delivery" buttons.
  - Invoice / Receipt (preview + PDF): `invoice_customer_bill_to` returns `pickup_lines` — `["Pickup: …"]` normally, `["Pickup:", "1. …", "2. …"]` with two pickups. `pickup_line` is unchanged.
  - Analyse (Paste Customer Information): `enquiry_parser._extract_two_pickups` fills Pickup 1/2/Delivery only for explicit numbered labels ("Pickup 1:/Pickup 2:", "House 1/House 2", "First/Second pickup", label alone on a line with the address below) plus a labelled delivery ("Delivery:", "Going to:", "Drop-off:"). A vaguer mention of a second pickup stays in Notes with a warning.
  - Search matches `pickup_address_2`. CSV export appends it as the last column. Customer SMS / confirmation texts still name Pickup 1 only.
- **WG Days** (`wg_orders.py`, `/wg-orders`, 2026-11-18) — see §7c.
- **Actual start / finish / duration** left Booking Edit on 2026-10-28. The columns stay. They are written only from the Staff Portal (owner "All Staff" edit, `/bookings/<id>/actual-times`) and are still step 2–3 of the Paid Hours precedence (§6). A Booking Edit save never changes them. When a booking still has them, Booking Edit shows a "Recorded actual time … Staff Paid Hours only" note.
- **Invoice numbers** (`invoice_numbering.py`, `database.allocate_invoice_number`):
  - The counter is in the DB table `invoice_sequence`, row-locked (`FOR UPDATE` on Postgres, `BEGIN IMMEDIATE` on SQLite). It is always `max(next_number, max_used + 1)`.
  - Stored as a plain number string (`"25"`), displayed as `INV25`. If nothing is stored, the display is `INV{booking id}`.
  - Only `services.refresh_invoice_after_booking_save` assigns numbers. Preview, PDF and edit-render must not.
- **Edit → Save unifies the invoice** (e124a0f): a successful `edit_booking` POST calls `services.refresh_invoice_after_booking_save`. That assigns a number if missing, prepares the pay link, recalculates profit, and syncs the Xero draft if one is linked and still DRAFT. The edit panel has no separate Update / Send / Preview buttons.
- **Invoice Date** (`invoice_dates.py`, 2026-12-18): `bookings.invoice_issue_date` defaults to the **job date** (`move_date`), not the day the number was assigned (before: server `date.today()`, UTC). Every output reads the same value (`invoice_dates.display_issue_date` = stored, else job date, else Perth today): preview / Screenshot Mode, PDF, Save as Image (rasterised PDF), receipt, Xero draft `Date` (before: always `move_date`). Due date = issue + `INVOICE_DUE_DAYS`, rewritten whenever the issue date changes.
  - Booking Edit invoice panel has an **Invoice Date / 請求日** field (+ hidden `invoice_issue_date_original`). A typed date is kept (`invoice_issue_date_manual` = 1); typing the job date or clearing the field = follow the job date again. Other forms (no field) never change it.
  - Automatic rule (`auto_issue_date`): not typed and **not issued to the customer** (`issued_to_customer`: `invoice_sent_at`, receipt, `paid_at`, status Invoiced, payment Paid / Part Paid / Overdue, Xero AUTHORISED / SUBMITTED / PAID) → follows a job date change, and an old "created on" date on an upcoming job becomes the job date. Issued invoices are never changed automatically (typing still works). Runs on Edit save, `refresh_invoice_after_booking_save` (`services.sync_invoice_issue_date`) and at boot (`database._sync_upcoming_invoice_issue_dates`: job date ≥ Perth today only — past jobs keep their stored date, since a screenshot may already have been sent). On screen the field follows the Move date input only while `invoice_issue_date_follow` = 1.
  - Never touches prices, GST, Invoice Number or payment fields. Test: `test_invoice_issue_date_e2e.py` (SQLite + Postgres).
  - **Past invoices (2026-12-21):** one-off `scripts/migrate_invoice_dates_to_move_date.py` (dry run by default, `--apply`, `--rollback --apply`) set every existing invoice's date to its job date (stored due date → job date + 7; blank due stays blank). Hand-typed dates (`--include-manual`) and Xero-linked invoices (`--include-xero`; real `xero_invoice_id` or a Xero status) are skipped and listed. Compare-and-set on the old date; before / after kept in `integration_settings['invoice_date_migration']`. Run on production as a Render one-off job after a database export. Test: `test_invoice_date_migration_e2e.py` (SQLite + Postgres).
- **PDF:** `integrations/invoice_pdf.build_invoice_document` (shared with the HTML preview), ReportLab. Due date = issue date + `INVOICE_DUE_DAYS` (7). Bank details: booking override → company settings. Payment reference = invoice number.
- **Compact invoice layout (2026-12-16)** — for sending one iPhone screenshot by SMS / Messages. Layout only: Invoice Number, lines, totals, GST, bank details, Xero are unchanged.
  - **PDF** (`generate_invoice_pdf`): small logo beside the contact lines, smaller TAX INVOICE, Description column 60%, tighter rows, **Payment Method + Payment Details merged into one box** "PAYMENT — BANK TRANSFER" (amount, bank, account, BSB, number, **Payment Reference** + the reference note; card rows only when card payments are on) beside Subtotal / GST / Total. It tries `INVOICE_DENSITY_LEVELS` (3 levels) and keeps the first that fits **one A4 page** (≈30 lines); beyond that the tightest level continues on page 2 — lines are never dropped. The receipt PDF (`generate_receipt_pdf`) keeps the old layout.
  - **Preview** (`invoice_preview.html`, body class `invoice-compact`; the compact CSS is scoped to it, so receipt / pay pages are unchanged): same merged box; print also fits one A4 page.
  - **Screenshot Mode** (`static/invoice_screenshot.js`): hides toolbar / navigation, scales the whole sheet to the screen (never cut; tries layout widths 390–794 px and keeps the biggest text), ✕ Exit fades after 2.5 s (tap to show, Esc). If the scale is < 0.55 it suggests Save as Image.
  - **Save as Image**: `invoice_png` = `invoice_pdf.generate_invoice_png` — the PDF rasterised by PyMuPDF at 3× (≈1785 px wide), blank paper below the footer trimmed, pages stacked if more than one. iPhone / Android → share sheet (Save Image / Messages), PC → download. On an unsaved POST preview the page carries the posted form (`#invoice-image-form`) and the image is made from it (never saved), like the preview itself.
- **Receipts** (`receipts.py`, 2026-10-30): a separate paper from the invoice, only for Payment Status **Paid**. The invoice is never replaced.
  - Columns: `receipt_number`, `receipt_issued_at` (UTC ISO, first issue), `payment_method` (Bank Transfer / Card / Cash / Other), `amount_paid` (invoice total at issue; full payment only; a future Part Paid gives balance = total − amount_paid). Payment date = existing `paid_at`, read as a Perth date via `sales_dashboard.paid_on_perth`.
  - **Number:** `RCT` + the invoice's number (`invoice_numbering.reference_number_for_booking`; INV138 → RCT138), fixed at first issue. If another booking already has it (a legacy duplicate invoice number), it becomes `RCT138-<booking id>`.
  - **Issue** (`POST /bookings/<id>/receipt`, the panel on booking details and Edit): payment date (required, prefilled from `paid_at`, not in the future; if changed it is stored as a date-only `paid_at`) and method (prefilled from `payment_method`, Stripe → Card). Re-submitting updates method/date/amount and keeps the number.
  - **Preview / PDF:** `/bookings/<id>/receipt/preview`, `/bookings/<id>/receipt.pdf` (attachment, like the invoice, for iPhone). Both refuse unless Paid and issued. `invoice_pdf.build_receipt_document` = `build_invoice_document` + receipt fields, so lines, Subtotal, GST and Total are the invoice's own numbers. Title RECEIPT, "PAID IN FULL" stamp, "PAYMENT RECEIVED" box, no bank "please pay" box.
  - If the invoice total changes after the receipt was issued, the panel warns until "Update receipt" is pressed.
  - Payment method is recorded by: Edit → "Mark as Paid" (method select), bank CSV match (Bank Transfer + the transaction date as `paid_at`), and Stripe (Card). Xero payment sync and the dashboard Paid toggle set the date only; the method is chosen when the receipt is generated.
- **Bank transfer only:** `INVOICE_CARD_PAYMENTS_ENABLED` defaults to false. The Stripe card / Pay Now option is hidden and checkout refuses. The `/pay/<token>` page shows bank details.
- **Xero:** a DRAFT invoice with AccountCode `200`, TaxType `OUTPUT` or `NONE`, `LineAmountTypes` Inclusive / Exclusive / NoTax. On update, line items are recreated. The cron `xero-payment-sync` marks bookings paid, and "paid" sets status Completed.
- **Sending** (`integrations/invoice_send.py`): email with the PDF via SMTP, else SMS with the pay link. The company's own phone or email is rejected as a recipient.
- Bank CSV import and matching: `bank_transfer_match.py`, `/settings/bank-transfers`.

### Dashboard Jobs sections (`/dashboard`)

- Each job is in exactly one group (`dashboard_data.dashboard_section_group`, mirrored in `database._dashboard_section_group` for the SQL sort; keep the two in sync):
  −1. **CHECK TO CONFIRM** (2026-12-05): status Check to Confirm (§7d), not Paid, any date (a past one is not REGULAR UNPAID). First in the list, divider like REGULAR UNPAID (orange). **Collapsible**: closed by default (`dash-check-collapsed` on `#dashboard-jobs-table`), the whole divider bar is one button with "N bookings to confirm" (`dashboard_check_to_confirm_count`, the whole filtered list) and ▼; state in `localStorage` `jr.dashboard.jobsCheckToConfirm.open` (separate from the email panel). Confirm Booking → Confirmed → the job moves to TODAY & UPCOMING on the next load. Test: `test_dashboard_check_to_confirm_e2e.py`.
  0. **TODAY & UPCOMING**: not Paid, job date today or later (Perth). Upcoming WG jobs stay here.
  1. **REGULAR UNPAID**: not Paid, past date, not WG.
  2. **WG OUTDOOR LIFE**: not Paid, past date, WG contract job. WG pays in batches weeks or months later, so these are never hidden by age.
  3. **PAID**: Payment status Paid, any date.
- Unpaid groups 1 and 2 sort **oldest date first**, then true start time. **CHECK TO CONFIRM and TODAY & UPCOMING sort by date, then true start time** (`job_start_minutes`, no / TBC start last in its day), then id — since 2026-12-05 status no longer comes first.
- **PAID (group 3) sorts newest first** (2026-11-30, `database._dashboard_sort_key`): move date descending, then start time descending (no start time last within its day), then id descending; job status does not affect it. A job marked Paid with the inline toggle moves into place on the next Dashboard load. Test: `test_dashboard_paid_newest_first_e2e.py`.
- The dividers show "N jobs · Total: $X" (`dashboard_unpaid_summaries`, invoice totals over the whole filtered list, not just the visible page). The WG block has navy 6px bars above and below it and a tinted row background.
- **WG detection** (`wg_jobs.is_wg_outdoor_life`): bookings from the WG Orders page (`source = wg_outdoor_life`, §7c) always count. Otherwise (`is_wg_outdoor_life_name`): there is no company / client field, so it uses `customer_name`. It matches when the first word is "WG" or the name contains the words "WG Outdoor Life" (case-, space- and punctuation-insensitive). Production spellings on 2026-10-25 were "WG", "WG Outdoor Life" and "WG Outdoor life". It never uses a raw substring, so "Wgrace" and "WGM Logistics" don't match.
- The top "Unpaid Amount" stat card (`sales_dashboard.outstanding_invoices`) still includes WG.
- **Monthly Profit Summary** (2026-11-22) is collapsible: closed by default (heading only), "▼ Show / ▲ Hide" button or a click on the heading toggles it. Open/closed is kept in the browser's `localStorage` key `jr.dashboard.profitSummary.open` (inline script in `dashboard.html`, styles `.profit-summary-*` in `style.css`). Display only — the profit figures and queries are unchanged and still rendered in the page.

---

## 7b. Customer furniture lists

- Files: `furniture_catalog.py` (rooms, items, `sanitize_content`, `freeze_units`, `summarize`, frozen `LEGACY_M3`), `furniture_volume_refs.py` (where every standard m³ comes from), `furniture_volumes.py` (admin overrides + change log), `furniture_lists.py` (storage, tokens, photos, linking), `furniture_matching.py` (list ↔ booking matching, Possible Match, link log), `static/furniture.js|css`, `templates/furniture_*.html`, `_booking_furniture_panel.html`, `static/furniture-embed.js` (website button).
- Tables (`_ensure_furniture_list_tables`): **furniture_lists** has `public_id` (FL-XXXXXX), `access_token` (secret), `booking_id` (nullable, one list per booking), `source` (`booking`/`website`), `status` (`not_started`/`in_progress`/`submitted`), contact_* (website only), `content_json`, `estimated_m3`, counts, ISO-UTC `created_at`/`updated_at`/`submitted_at`, `created_ip` (rate limit), and since 2026-12-02 `contact_pickup` / `contact_delivery` / `match_status` / `match_reason` / `match_checked_at`. **furniture_link_suggestions** (list_id, booking_id unique, score, reasons JSON, status open / dismissed / closed) and **furniture_link_log** (event, trigger_name, score, detail, username) belong to `furniture_matching.py`. **furniture_list_photos** stores JPEG bytes in the DB (`BYTEA`/`BLOB`), so photos survive redeploys. There is no disk.
- **Furniture Lists search (2026-12-06):** one large search box (52px, ⌕ icon, × clear) on `/furniture-lists` replaces the old "FL-XXXXXX + Open" lookup. Typing filters live (120 ms debounce → `GET /furniture-lists/search?q=` JSON `{q, count, total, html}`, `no-store`, `login_required`; rows from `_furniture_lists_rows.html`; stale responses dropped; URL kept as `?q=`, which also works without JS). "N of M lists match “q”" / "M lists"; empty box = **every** list (no 200 cap any more), newest update first.
  - `furniture_lists.search_lists(q)` (read only) checks all saved lists: FL code anywhere (the fixed "FL-" is ignored, so "f" does not match everything; "fl" / "fl-" alone = all), name / email of the list contact or linked booking (substring, case-insensitive, every word must match), phone (list contact or booking: spaces / hyphens / brackets ignored, +61 / 61 / 0061 ↔ 0, partial digits) and booking ID prefix ("123" / "#123").
  - A search never writes, never links: the periodic `maybe_sweep` still runs on a **plain** page view only (not with `?q=`, not on the search endpoint).
- **Navigation (2026-10-28):** admins (`is_admin`) get "Furniture Lists" in the desktop top menu and as a header button on phones (`.mobile-top-action`, no need to open More). Both are highlighted on any furniture-list page. Non-admin office users keep the old entry in More. The desktop menu wraps onto its own row between 768 and 1239 px.
- **Access:**
  - Customers reach their list only through `/furniture/<access_token>`. The 43-character token is never derived from the FL id. A photo is served only when `photo.list_id` matches the token's list.
  - `public_id` is a reference only; only office users can open a list by it.
  - Office routes (`/furniture-lists…`, `/bookings/<id>/furniture…`) are `login_required`.
  - Staff open `/staff/furniture/<signed>`, a 30-day itsdangerous token per booking. It is added to Staff Portal job cards (`attach_staff_links`) only when the list has content.
- **Staff Portal job cards (2026-11-03, read only):** every job card (Today, Weekly, Calendar month/week detail, History, Individual and All Staff, incl. the All Staff weekly grid) has a FURNITURE block (`_staff_furniture.html`).
  - `furniture_lists.attach_staff_links(jobs)` loads all the page's lists in **one** query and gives each job `furniture` = `None` (no list, not started or empty) or a card summary.
  - **Compact card (2026-12-06):** the block shows only "FURNITURE · N items · ~X m³" and one small "View Furniture PDF" button (36px, wraps under the totals on narrow phones). No category chips, no "View Furniture List" panel button, no Download PDF, no Updated/notes lines. Jobs with `furniture = None` render **no** Furniture block (no "Not submitted" line). `staff_furniture.js` was removed; the `/staff/furniture/<signed>/panel` route (S, `no-store`; LARGE ITEMS, rooms, removed lines, FURNITURE NOTE, photo link, yellow changes) and `?download=1` on the PDF still exist, unused by the card. `staff_card_summary` still computes categories/changes (unused by the card).
  - **Large items** use only size data already in the list: the stored per-item m³ ≥ `LARGE_ITEM_M3` (1.0), an "Other item" whose L×W×H gives ≥ 1.0 m³, or the catalogue's "Heavy item" hint (piano, treadmill). No separate large-item data.
  - "View Furniture PDF" = the existing `/staff/furniture/<signed>/list.pdf` (inline), rendered only when tapped, never on portal page views.
  - No edit controls (Customer/Admin flows unchanged). `furniture_lists.staff_can_view(booking, viewer_crew_name=None)` is the single hook the panel route checks: today everyone in the portal may view; with per-staff logins, pass the crew name to limit lists to that person's jobs.
  - The office weekly schedule shares `_weekly_schedule_days.html` but its jobs have no `furniture` key, so it shows nothing.
  - Public pages send `no-store`, `noindex` and `no-referrer`.
- **m³** is an *estimate* of truck load volume only. Beds come as "bed + mattress", "frame only" or "mattress only" (mutually exclusive), so nothing is counted twice. Custom items count only when L×W×H are all given. It never sets price or time.
- **Standard m³ sources** (`furniture_volume_refs.py`, reviewed 2026-10-27):
  - Load volumes come only from Australian removalists' published per-item tables (You Pack, Goldline, Easy Peasy, Your Moving Solution, Quick 'n' Slick, Moving With Sam, TT Moving, Get n Go). A value is used only when item, size and condition match (e.g. "bed **with mattress**", cot **assembled**). Otherwise it goes in `excluded` with the reason.
  - 2+ matching values → median; 1 → that value; bed frame only = bed+mattress − mattress (so frame + mattress == bed); none → `provisional` (old value or an interpolation, clearly marked). Ranges (A1) and tape-measure/manufacturer sizes (`outer`) are shown for comparison and never used.
  - `test_volume_references_are_consistent` enforces this. Change a number by editing the refs (with source, label and date), not by typing a new value into the catalogue.
- **Admin overrides:** `/furniture-lists/volumes` (L to view, office admin to change; others get 403) → table `furniture_item_volumes` (item_key PK, no `id`, so it is in `db_backend`'s RETURNING skip list) + `furniture_item_volume_log`. Setting the researched value again deletes the override.
- **Existing lists never change:** each room stores `unit_m3` per item. `freeze_units` keeps the stored m³ for items already in that room (quantity changes included) and gives newly added items the current standard. Browser-sent `unit_m3` is ignored. Lists saved before 2026-10-27 have no `unit_m3`; they read as `LEGACY_M3` (the old unsourced values), so their totals stay the same.
- **Photos:** max 30 per list and 15 MB per upload. Pillow verifies JPEG/PNG/WebP/GIF, applies EXIF rotation, strips metadata (GPS) and re-encodes as JPEG at ≤2000px.
- **Two flows (WordPress contract: website repo `docs/24-booking-app-instructions.md`):**
  - **A. Website quote flow** (`source=website`, no booking yet → `is_quote_flow`): the list is a *draft*. The editor shows "Save" and **"Save & Return to Quote"** (always saves, then goes back to the quote form; a failed save stays on the page). A customer `submit` is ignored, and nothing emails or SMSes on save. The list is received only when the website sends the enquiry and fetches the PDF.
  - **B. Existing-booking link** (`source=booking`): unchanged. "Send list" submits, and the list can be updated any time.
- **Enquiry PDF API** `GET /api/enquiry-list/<FL-ID>.pdf` (`furniture_enquiry.py`, `furniture_pdf.py`), called server to server by WordPress (`jr_furniture_pdf` in the theme's `inc/enquiry.php`):
  - Header `X-JR-Enquiry-Key` must equal env `FURNITURE_ENQUIRY_KEY` (same value as `JR_FURNITURE_KEY` in wp-config.php; the local copy is `~/.config/japanese-removals/furniture-enquiry-key`). Live end to end since 2026-10-30 (theme v1.5.15 + wp-config `JR_FURNITURE_API` / `JR_FURNITURE_KEY`; test list FL-5UVJZV). Unset → 503. Missing/wrong → 401. 10 bad keys/IP/hour, or 60 requests/IP/hour → 429.
  - Only `source=website` lists are served (a booking list → 404). The first fetch sets `enquiry_received_at`, status Submitted, editor "website enquiry". Re-fetches (retry/double send) are OK for 24 h, then 409, so an FL-ID can't ride along with a later enquiry. Every request is logged in `furniture_api_log` (also the rate-limit source).
  - PDF (ReportLab, CID font HeiseiKakuGo-W5): List ID, rooms → items, qty, m³ each/subtotal, room totals, other items, total m³, notes, "写真あり / has photos (N)" (not embedded), "数量・体積は概算（推定値）です".
- **Changes after the first submission are yellow** (office list page + booking panel note, staff view, PDF):
  - The first submitted version is frozen in `baseline_json`/`baseline_at`. That happens on the first customer submit (flow B), the first enquiry fetch (flow A) or office "Submitted". A list submitted before this existed takes its pre-edit version on the next save.
  - `catalog.compare_to_baseline` matches rooms by id, items by key and "Other items" by name. It reports added/changed qty, removed items, added/changed/removed other items and notes. `annotate_changes` marks summary lines.
  - Customers never see the highlight. PDFs: `/furniture-lists/<id>/list.pdf` (L) and `/staff/furniture/<signed>/list.pdf` (S), same renderer as the enquiry PDF.
- `static/furniture-embed.js` is kept identical to the website's self-hosted copy (`theme/japanese-removals/assets/js/furniture-embed.js`). The website does not load it from this app.
- **Website flow:**
  - `/furniture?return=<https://japaneseremovals.com.au/...>`, then POST `/furniture/start` creates a `website` list (20 per IP per hour). Without a return URL, it returns to `DEFAULT_RETURN_URL` (`/contact-us/`).
  - "Back to booking form" returns to the page with `?furniture_list=FL-XXXXXX#quote`. `safe_return_url` only allows https japaneseremovals.com.au.
  - The WordPress quote form keeps its own draft (`jr_quote_draft_v1`). `furniture-embed.js` adds the button, re-opens step 2, and appends `Furniture list: FL-XXXXXX` to the message on send.
  - **Linking (rebuilt 2026-12-02, `furniture_matching.py`; entry points `furniture_lists.auto_link_for_booking` / `auto_link_list`):**
    - **Why rebuilt:** production review (read-only, 2026-12-02): 3 of 51 sent website lists were linked. Causes: the move date had to be *equal* (website date is often 1–4 days off the booked date: 5 real matches blocked); only bookings from today on were checked and the rule only ran from 2026-11-22 (older ones never re-checked); 76/265 bookings carry the office email (`…@japaneseremovals.com.au`) and 27 the office phone as placeholders; 0/265 bookings had an FL number (the paste importer dropped it); 14 lists have no contact details at all; 29 lists have no booking yet (enquiries not booked).
    - **Triggers:** booking created (incl. the pasted enquiry text → FL number), saved / edited, status → Confirmed (Dashboard or Check to Confirm), booking page view; website enquiry PDF fetch; list saved / sent (customer drafts only get "Possible Match" while typing); periodic `rematch_all` (the 15-min `xero-payment-sync` cron + `maybe_sweep` on Dashboard / Furniture lists, ≤ every 10 min per process); "Re-check all now" on `/furniture-lists`. Either creation order links.
    - **FL number** in the booking notes / pasted enquiry / Gmail thread links first (the paste parser now keeps `Furniture list: FL-XXXXXX` in Notes) — refused when the list's own email AND mobile belong to someone else (`contact_conflict`, office placeholders ignored).
    - **Scoring** (`score_pair`): own email 60, own mobile 55 (normalised: case, spaces, invisible marks, `+61`/`61`/`0061`/`04`, gmail dots/`+tag`), name 30 / 25 (middle name) / 18 (surname + initial) / 10 (one word) — order, case, accents, titles, nicknames (Mike→Michael, Cassie→Cassandra…), one-letter typos; address (optional "Moving from / to" on the website list `contact_pickup` / `contact_delivery`, or headers `X-JR-Pickup-Address` / `X-JR-Delivery-Address`): same street 20 (St/Street, Unit 5, 12 = 5/12…), suburb / postcode 8; move date 0 d 20, ≤3 d 14, ≤7 d 8, ≤21 d 3, >60 d −15; booking created within 60 days of the list +5; contact conflict −20.
    - **Placeholders never identify a customer:** `@japaneseremovals.com(.au)`, `COMPANY_GMAIL_ADDRESS`, `COMPANY_PHONE`, and any email / phone used by 4+ different customer names.
    - **Auto-link** only when *strong* (own email / mobile, no conflict — or full name + same street + date ≤3 d) and the job was not over before the list existed (repeat customers) and date gap ≤45 d, and exactly one strong booking (or one leads by 15 points, or is ≤7 d from the list date while the others are ≥21 d). A draft (not sent) needs own email / mobile. Everything else ≥30 points → **Possible Match** (`furniture_link_suggestions`, max 3, yellow on the booking page / list page / index, never shown to staff or customers). Name only (+ date) never links.
    - **Office:** booking page badge green "Furniture List Linked" / yellow "Possible Match" (Link / Not this customer) / grey "Not Linked"; View Furniture List, Download PDF (`?download=1`), Change Furniture List, Unlink, Find & Link (`/bookings/<id>/furniture/find?q=` — FL number, name, email or mobile in any format, best match first; `link-list` with `replace=1` changes the list). Unlink and "Not this customer" are remembered (`status='dismissed'`): automatic matching never links / suggests that pair again (FL number in notes included).
    - **Log:** `furniture_link_log` (linked / possible match / not linked / rejected / linked by office / link failed, trigger, score, reason, user) — on the booking ("Link log") and `/furniture-lists` ("Link log", counts linked / possible / not linked). Each unlinked list keeps `match_status` / `match_reason` (why not linked). A re-check that changes nothing logs nothing.
    - **Guards (unchanged):** never moves a list linked to another booking; only `source=website` lists link automatically; a new list for a booking that already has one becomes current, the older stays as history (`link_as_update`).
  - **Re-sends and history (2026-11-22):** table `furniture_list_versions` (list_id, booking_id, version_no, content_json, content_hash, m³, items, source, created_at) — one row per *sent* version: website enquiry fetch, "Send list" (flow B), office status → Submitted. Same content as the latest version (`catalog.content_hash`, stored m³ ignored) → no row. Never deleted (delete / unlink keep them). Boot backfill (`backfill_versions`, idempotent) gives older submitted lists v1 = baseline, v2 = current if different.
    - The same FL list changed and sent again: the enquiry API serves it even after 24 h (`list_changed_since_last_version`) — only an **unchanged** list is still 409 after 24 h.
    - A **new** list (new FL id) from the same customer for a booking that already has one: linked too; the newer becomes current, the older gets `superseded_by_id` and stays linked as history ("Earlier lists" on the booking). `get_for_booking` / `map_for_bookings` / `attach_staff_links` return the current list (`_CURRENT_FIRST`). Unlink / delete of the current one makes the replaced list current again.
    - **What changed** = current list vs the **previous version** (`_apply_history`: second-newest if the list equals the newest, else the newest) — no longer vs the first submission (lists without versions keep the old baseline rule). `row["diff"]` (`catalog.version_diff`: totals per item across rooms, "3-seater sofa: 1 → 2 (+1)", "…: 1 → 0 (removed)", "…: 0 → 1 (new)") feeds `_furniture_update_summary.html` ("Furniture List Updated") on the booking page (+ "List history"), office list page, Staff Portal card (`updated`, `diff_texts`, first 5 lines) and panel, and the PDF (yellow box). Yellow highlighting uses the same previous version.
- The live website (theme `japanese-removals`) self-hosts the embed script and sets `data-app` to this app's URL. Don't ask for the old `<script src=…onrender.com…>` snippet.

---

## 7c. WG Outdoor Life — WG Days (2026-11-18)

- **One WG Day per date.** WG sends a sheet of deliveries for a day and one crew + one truck runs them in order, so WG is stored per day, not per customer (changed later on 2026-11-18; the first version made one booking per customer).
  - The **WG Day** is one ordinary booking: `source = "wg_outdoor_life"`, `customer_name = "WG Outdoor Life"`, `pickup_address = "WG Outdoor Life"`, `delivery_address = "WG delivery run — see stops"`, status Confirmed, crew / truck / start / finish / invoice like any booking, plus `bookings.wg_stop_count` (not NULL = WG Day, `wg_jobs.is_wg_day`).
  - Its **stops** are in table `wg_stops` (`booking_id`, `position`, customer, products (multi-line as typed), start_time, finish_time, address, phone, payment_amount, payment_type (COD / Confirmed / Invoice / Other or WG's own word e.g. "YASU"), reference ("REX 3277", lists kept), notes). `db.replace_wg_stops` rewrites them and `wg_stop_count`; stops are saved **in the order typed / read from WG's sheet** (= delivery order, never re-sorted by time since 2026-12-02; ↑ / ↓ on each stop card change it — `static/wg_orders.js` renames the fields to the new positions). `delete_booking` deletes them (Postgres also cascades).
  - **Stop times are optional (2026-12-02):** only customer + address are required per stop. A blank time is saved blank (never filled in) and shown as "Time TBC"; only a start → "10:00 AM", only a finish → "Finish 3:00 PM" (`time_range_label`). Order (`_stop_sort_key`): the order typed / on the sheet only — a time never moves a stop. Analyse: a sheet without a time leaves both blank with the yellow warning "No time on the sheet — leave blank (Time TBC) or type it". Adding times later and saving again rewrites the same stops (no duplicates). Day hours (Day start / finish, e.g. #220 9:00 AM–4:00 PM) are separate from the stop times.
  - **Time requests are not times (2026-12-02, #220):** wording such as "PREFER MORNING HAS TO BE BEFORE 2PM", "before / by / after / until", "morning / afternoon", "around / about", "ASAP / TBC", "must / has to" (`wg_import.time_is_request`) never becomes a start / finish. The whole wording goes word for word to the top of the stop's Notes as `Time request (not a fixed start time): …`, plus a second line that names each part with the sheet's own words (`time_request_parts`): **Preferred** (morning / afternoon / ASAP / around 11), **Deadline** (before / by / until 2PM), **Earliest** (after 10AM), Time TBC — and the warning "Time unclear — a time request…". Only a plain time is a **fixed start** (start / finish fields). A blank payment gets "No payment on the sheet — left blank, check with WG" (never borrowed from another order). Plain times ("9-10", "START AT WAREHOUSE 9AM") still fill the fields. Before this, `parse_time_range` took the first clock time ("before 2PM" → start 14:00), and the time sort then moved that stop ahead of the untimed stop 2 (#220, fixed in production 2026-12-02 by re-saving the same 6 stops in sheet order). The AI prompt reads one box per order (top row left → right, then the next row) and never moves text between boxes. Regression: `test_wg_import_e2e.py` case l (the 4 Dec sheet, anonymised — the repo is public, so the real sheet is not committed): Analyse → save → Run Sheet → PDF → Staff Portal → edit form, all 6 in sheet order, each box's phone / REX / payment only in its own block, a later time added never re-sorts, ↑ / ↓ order saved.
  - Start / finish = first stop start → last stop finish, unless the optional "Day start / finish" fields are filled (kept for the hourly invoice; shown only when they differ from the stops).
- **Page** `/wg-orders?date=…`: the saved WG Day summary, "Older WG bookings on this day", and the WG Day form — Date, **WG Day Crew** (one `<label class="wg-crew-option">` per person) and Truck once, then Stop 1, 2, … ("+ Add Stop", a small "Delete stop" link on each stop). "Save WG Day" saves the whole day or nothing (errors / duplicates / truck conflict keep the form as typed). A second WG Day on a date that already has one is refused. No per-stop crew / truck, no "Copy previous", no "Remove Order".
- **Billing:** the WG Day is invoiced like the hand-made "WG" day bookings always were: hourly. A new day gets the standard rate for its date and crew size (at least the 2-men rate; `standard_rates`, §7; before 2026-12-21 a flat 2 → $180, 3 → $235) + 30 min call-out; edit the rate etc. on Booking Edit as usual. **Stop payments are crew information only** (COD to collect…) — never invoice lines, never Dashboard rows. Unpaid past WG Days sit in the Dashboard WG OUTDOOR LIFE section (one row per day).
- **Shown as one job:** Dashboard row "WG Outdoor Life" + "WG Day · 4 stops"; office Calendar "WG OUTDOOR LIFE · 4 stops · Crew …" (clicks open the WG Orders page; on phones "4 stops" stays visible); Staff Portal Today / Weekly / Calendar cards (`wg_orders.staff_fields`: WG OUTDOOR LIFE badge, date · truck · 4 STOPS, "View WG Run Sheet", "Download WG Run Sheet PDF"; no address / customer rows); All Staff / office Weekly ("View WG Run Sheet"); Booking Detail lists the stops. Customer names appear only on the run sheet, the WG Orders page and Booking Detail.
- **Run sheet** `/staff/wg/<id>` (S, no-store) and **PDF** `/staff/wg/<id>/run-sheet.pdf` (S, `integrations/wg_run_sheet_pdf.py`, A4 portrait, big stop number / time / customer, then Products / Address / Phone / Payment / REX / Notes, one stop kept together): both from `wg_orders.run_sheet()`. Each stop has **Map → Google Maps** (`booking_helpers.google_maps_url`) and **Call → tel:**. 404 for non-WG-Day bookings.
- **Search** finds a WG Day by any stop's customer, address, REX, products or phone.
- **No automatic customer contact or Xero** (`wg_jobs.is_wg_order` guards, unchanged): booking SMS, confirmation / thank-you / day-before SMS, review requests, payment reminders, Xero auto-invoice / auto-draft. Google Calendar sync still runs.
- **WG Order Import** (`wg_import.py`, `POST /wg-orders/import`): JPG / JPEG / PNG / PDF (max 15 MB, ≤20 PDF pages; extension + signature checked, filename sanitised, in memory only) → Analyse → `build_day`: **one WG Day** — the sheet's date (most common), the crew names that match active crew (only when sure), the truck if one is named, and every order as a stop. If that date already has a WG Day, the imported stops are added after its saved stops (duplicates flagged). **Analyse never saves.**
  - Text PDFs: PyMuPDF → `parse_text` ("Yasu 1" headings, Name / Products / Date/Time / Address / Phone / Payment / Ready / Notes labels). Photos / scans: Claude vision (`ANTHROPIC_API_KEY`, `WG_IMPORT_MODEL`, default `claude-sonnet-5-5`, 100 s), told never to guess. No key → "not set up" message.
  - `normalize_orders` as before ("10–11:30", a bare 1–6 start read as PM with a warning, "YASU $320" → 320 + YASU, "$330 CONFIRMED" → Confirmed). Yellow warnings: day fields (Date unclear / weekday mismatch, Crew not clear / not found, Truck) and stop fields (Time, Address, Phone, Payment, AI-unsure fields, Possible duplicate — same customer / address / REX within the day or with an older WG booking that date; saving needs "Save anyway").
- **Older WG bookings** (one booking per customer, "WG - <customer>", `wg_stop_count` NULL; and hand-made "WG" jobs) are **left as they are**. The page lists them for their date with owner actions: "Use as this date's WG Day" (hand-made WG booking → WG Day, keeps crew / truck / times / invoice; `POST /wg-orders/adopt/<id>`) and "Move into WG Day" (per-customer booking → a stop of that date's WG Day, then the old booking is deleted; needs the confirm tick; refused if Paid, Xero-linked or invoice sent; `POST /wg-orders/move/<id>`). Their old per-booking Staff Portal display still works. Production on 2026-11-18: only #196 (WG - Paul Dever, 20 Nov) is per-customer; #182 "WG" on 20 Nov is a hand-made day booking — not migrated automatically (crews differ), owner's choice.

## 7d. Company Gmail → Check to Confirm (2026-11-19)

- **Two settings (2026-12-02):** `COMPANY_GMAIL_ACCOUNT` = the Google account the app signs in to (OAuth `login_hint`, `getProfile` check after connecting, Gmail links) and `COMPANY_GMAIL_SENDER` = the only real From address imported (`COMPANY_GMAIL_ADDRESS` = legacy alias of the sender). Both default to **info@japaneseremovals.com** — a Google Workspace mailbox (MX = Google; `.com.au` is GITS mail, a different mailbox). The owner sends confirmations from that address on the iPhone; the copy lands in that mailbox's Sent Mail (not in the personal Gmail, where only received copies appear — checked with a real test email on 2026-12-02). Query `in:sent from:<sender> confirmed after:…`, then `is_from_sender` decides: SENT label + the real From address (`email.utils.getaddresses`, display names ignored) equals the sender. Mail from other addresses (personal, `.com.au`) and received mail are neither imported nor recorded; "Confirmed" only in quoted text is recorded as skipped. A token connected with another account stops checking ("Disconnect, then Connect again"). The settings page shows "Google account to connect / 接続するGoogleアカウント" and "Sender to import / 対象の差出人" separately.
- **What**: every 5 min the app reads the **sent** mail of the connected account. A sent email from the sender whose **own new text** has "Confirmed" (not only a quoted reply) → whole thread (+ up to 3 older threads mentioning the customer's address, e.g. the website quote form) → Claude (`integrations/gmail_confirmed_parser.py`, `ANTHROPIC_API_KEY`, model `GMAIL_IMPORT_MODEL` default `claude-sonnet-5-5`) → kind booking / amendment / payment / cancellation / other + fields. **Never guesses**: unclear → empty + `missing`; ambiguous → `uncertain` (reason). Code: `integrations/company_gmail.py`.
- **Not** the old inbox poller (`gmail_inbox.py`, Pending + admin email) — untouched, not used in production. `info@japaneseremovals.com.au` (GITS mail) is a different mailbox; IMAP was tried and dropped.
- **Login**: own read-only OAuth (`gmail.readonly` only, `google_oauth.make_flow_for_scopes`), `login_hint` = company address, refused unless `getProfile` is that address. Token in PostgreSQL `integration_settings.company_gmail` (`token_json`, `enabled`, `start_after_ms`, `last_*`) — never on disk / GitHub. Same Google client and the **same callback** `/integrations/google/callback` (session `google_oauth_target=company_gmail`); the Calendar token file is never touched.
- **Start from now**: "Turn checking on" sets `start_after_ms` = now; only messages with `internalDate` after it are looked at (`in:sent confirmed after:<epoch>`). Past emails are never imported.
- **Dedupe**: table `gmail_confirmations` (UNIQUE `message_id`, thread_id, kind, outcome created / linked / skipped / error, booking_id, related_booking_id, reviewed_at). Bookings get `gmail_message_id`, `gmail_thread_id`, `gmail_review_json`, `source = gmail_confirmed`. Same thread already has a booking, or same customer email with that date / an upcoming booking → **linked for review** (kind duplicate / amendment / cancellation; booking unchanged), not a new booking. Payment / other → skipped. AI errors retry 3 runs, then `error`.
- **Status `Check to Confirm`** (`job_status.CHECK_TO_CONFIRM`, orange `status-check-to-confirm`, sort first): hidden from Staff Portal (`staff_portal._unconfirmed_email_booking`, both loaders, even owner view), daily jobs / weekly schedule, driver run sheet, crew schedule; no Google Calendar sync (`services`, guard in `google_calendar.sync_booking_to_calendar`), no customer SMS (update SMS, reminders), no payment reminders, excluded from profit; does not block availability. Owner calendar shows it (`cal-check-to-confirm`). Dashboard quick-status cannot confirm it (400).
- **Review / Confirm**: Edit page panel `_check_to_confirm_review.html` — summary, Gmail link, missing (yellow, only while still empty) and uncertain (reasons) fields highlighted, other jobs at the same time (`double_booking.overlapping_jobs`). **Confirm Booking** (`POST /bookings/<id>/confirm-check`) needs customer name, move date, movers; runs `double_booking.validate_save` as Confirmed (override tick on conflict); → Confirmed + `after_booking_updated(previous=Check to Confirm)` = Calendar sync, Staff Portal; **no** confirmation SMS / staff email (that automation is Pending→Confirmed only). Changing status in the edit form also works (normal save validation).
- **Dashboard** `_check_to_confirm_dashboard.html`: counter, pending list (missing / to-check counts, Gmail link, Review), "Email updates to check" (linked rows, "Checked" → `reviewed_at`). No email / push notifications anywhere. **Collapsible** (2026-12-05, like Monthly Profit Summary): closed by default; the header is one button showing "N bookings from email · M email updates to check" (`dashboard_items()["count"]` / `["review_count"]`, counted on every page load) and ▼ on the right; state in `localStorage` `jr.dashboard.checkToConfirm.open`; a `#check-to-confirm` link (after Checked) opens it. The Gmail warning stays visible while closed. Dates read "Sat 12 Dec 2026 · 4:00 PM" (filter `format_date_line`; `format_display_date` returns a dict of parts for the two-line badge — never print it directly).
- **Polling**: daemon thread per gunicorn worker (`wsgi.py` → `company_gmail.start_background_polling`), only one runs per 5 min via `db.try_acquire_lease` (table `job_leases`, TEXT times). On by default on Render (`PRODUCTION`), off locally; `COMPANY_GMAIL_POLLING=false|true` overrides. "Check now" on the settings page runs one check. No Render cron (no extra cost).
- **Gmail links**: `https://mail.google.com/mail/?authuser=<company>#all/<threadId>`.
- **Google Cloud**: Gmail API enabled in project 415287455858; consent screen must be **In production** (Testing tokens expire in 7 days); redirect URI for production must be registered.
- **Deletion**: deleting a booking clears subject / customer email / summary / details of its `gmail_confirmations` rows (message id kept → never re-imported); Settings → Company Gmail → "Clear stored email details" does it for all rows. Described in `/privacy`.
- **Google OAuth branding**: homepage `https://japanese-removals-bookings.onrender.com/about`, privacy `…/privacy`, authorized domain `japanese-removals-bookings.onrender.com` (`onrender.com` is on the Public Suffix List, so the full host is the top private domain).
- Tests: `scripts/test_check_to_confirm_e2e.py` (fake Gmail + fake Claude, SQLite and Postgres).

## 7e. Website quote → booking attribution (2026-12-06, `lead_attribution.py`)

- **Why:** count Google search → website quote → Confirmed booking. Counted only from when tracking started (`measurement_meta.tracking_started_at`); nothing before it is estimated ("計測開始後から集計").
- **Website side** (theme v1.5.18, `~/japanese-removals-website` `inc/attribution.php`, `main.js`): first visit stored in the browser (`localStorage jr_attr_v1`, 90 days): channel, first page (path only), referrer host, utm_*. Saved on the `jr_enquiry` post (`_jr_attr_*`, reference **`WQ-<post id>`**), added to the business email ("Website quote ref / Source / First page"), and posted to **`POST /api/website-leads`** (header `X-JR-Enquiry-Key` = `FURNITURE_ENQUIRY_KEY`, shared bad-key lock-out with the list PDF API; WP-Cron retries). GA4 `generate_lead` fires only on a real save (not on the de-duplicated re-send); GA4 loads only if `JR_GA4_ID` is defined in wp-config.php.
- **No personal data:** the API accepts only quote_ref, saved_at, channel (whitelist `CHANNELS`, else `unknown` = "Unknown (不明)"), landing path, referrer host, utm_*, FL number and HMAC-SHA256 hashes (`contact_hash`, key = FURNITURE_ENQUIRY_KEY) of the email / mobile (last 9 digits). Anything else is dropped. Idempotent on quote_ref (re-send → `duplicate: true`, not counted again).
- **Linking** (`website_leads.booking_id`, one lead ↔ one booking, deterministic only): (1) `WQ-<n>` in the booking notes or `gmail_review_json` (`company_gmail._extract` copies refs from the thread into `website_quote_refs`), (2) the lead's FL number is the booking's furniture list, (3) same email / mobile hash, quote saved ≤120 days before / ≤14 days after the booking was created, and that customer has exactly one such (non-cancelled) booking. Several candidates → not linked. Tried on booking create / update / Gmail fields saved / booking page view, when a lead arrives, and for open leads when the report opens.
- **Confirmed counting:** `booking_confirmations` (UNIQUE booking_id) gets one row the first time a booking moves from a non-confirmed status into `CONFIRMED_STATUSES` (Confirmed, On Route, In Progress, Completed, Invoiced, Paid) — hooked in `database.create_booking` / `update_booking` / `update_booking_status` (`_record_status`, never raises). Re-saves, Cancel → Confirm again, Paid never add a second row; bookings already confirmed before tracking are never counted. Bookings, invoices and payments are not changed.
- **Report:** `/reports/website-leads?days=7|28|90` (login; Settings → "Search → quote → booking"): quotes saved / linked / Confirmed by source, first pages, latest quotes (no names). Search Console clicks show "not connected" until Search Console access exists. Booking page shows "Website quote: WQ-… · source · first page" or "none linked — source Unknown (不明)".
- **Office test quotes:** open the site with `?utm_campaign=jr-internal-test` → `website_leads.is_test = 1`: linked like any lead but left out of every count (listed separately on the report). Confirmed rows of deleted bookings are not counted either.
- Tests: `scripts/test_website_leads_e2e.py` (SQLite + Postgres); website `tests/php/attribution-test.php` (hashes equal the app's).

## 7f. Moving Tips 質問箱 (2026-12-06, `moving_tips.py`)

- **What:** admin-only page `/moving-tips` (O, `no-store`, `noindex`) for short English Q&A articles about moving in Perth. Top menu "Moving Tips" (desktop), a header pill on phones next to Furniture Lists, and in More — admins only. Opens on **確認待ち** (tabs 保留 / 公開済み / すべて). Each card: English question + answer (editable), 日本語の要約, ヤスに確認したいこと, 出典 (type, link, 取得日), reviewer note, buttons 下書き保存 / 保留 / OK・公開. Published cards show the real URL and "unpublished changes" when edited after publishing.
- **Table `moving_tips`** (`database._ensure_moving_tips_table`, both backends): question, answer, summary_ja, notes_ja, review_notes, sources_json, topic, question_key, batch, status (review / hold / published), `version` (optimistic lock), `publish_state` (publishing / failed, 90 s stale lock), publish_error / attempts, wp_post_id, wp_url, published_* (the exact text last sent).
- **Drafts never leave the app.** Only OK・公開 sends, and it sends exactly the on-screen text (question flattened to one line): `POST <MOVING_TIPS_SITE_URL default https://japaneseremovals.com.au>/wp-json/jr/v1/tips` body `{tip_id, version, question, answer}` only, headers `X-JR-Timestamp` + `X-JR-Signature` = HMAC-SHA256(derived key, `ts + "\n" + body`), derived key = HMAC-SHA256(`FURNITURE_ENQUIRY_KEY`, `"jr-moving-tips-publish-v1"`) hex — no new secret (WordPress derives the same from `JR_FURNITURE_KEY`). If `/wp-json/` answers 404 or a firewall status (403/406/412/415/501 — GITS ModSecurity answered 412 "denied by modsecurity" to POSTs on 2026-12-06), the same signed request goes to `/wp-admin/admin-post.php?action=jr_tip_publish` (the theme handles both; upsert by tip id keeps it duplicate-free); if both are refused the card says to ask GITS to allow it. Needs theme **v1.5.19** (`inc/moving-tips.php`, post type `jr_tip`, archive `/moving-tips/`); without it the app shows "テーマ v1.5.19 以降が必要" and keeps the draft.
- **No duplicates:** app side — version check (a stale screen gets 409 and keeps the typed text), atomic publishing claim (double press refused); WordPress side — upsert by `_jr_tip_id`, per-tip lock, older versions ignored. A lost response + retry updates the same post (same URL). A failure keeps the draft (status 確認待ち, error shown).
- **Adding drafts:** `POST /moving-tips/import` (O, JSON `{batch, items:[{question, answer, summary_ja, notes_ja, review_notes, topic, sources:[{type: google_autocomplete|local_faq|official|jr_site|other, title, url, retrieved_on, note}]}]}`, ≤200) — plain text only, every item becomes 確認待ち, near-duplicate questions (token Jaccard ≥ 0.6 vs every saved tip, or within the batch) are skipped and reported. Search volume is never stored or shown; local-business FAQ questions are labelled as such, not as Google searches.
- Instagram: not built (later).
- Test: `scripts/test_moving_tips_e2e.py` (SQLite + Postgres).

## 8. Truck conflict / double booking

- **Blocking statuses** (`double_booking.blocks_availability`): Confirmed, On Route, Paid, Completed. Pending, Quote, Cancelled, In Progress and Invoiced never block.
- **Window:** start = effective start; finish = start + `duration_hours` if set, else `finish_time`, else default duration.
  - Overlap is strict (`a_start < b_end and b_start < a_end`), so back-to-back jobs are OK.
- **Override required only when** the same date + a blocking job + a time overlap **and** `trucks.schedule_overlap_requires_override(a, b)` (fixed in 1af9e1c):
  - both bookings have a truck → conflict only if it is the **same truck** (matched by DB id via a case- and space-insensitive name);
  - both unassigned → conflict (legacy rule);
  - exactly one assigned → no conflict.
- The save error asks the user to tick "I understand this may be double booked" (`double_booking_override_confirm`). Ticking it sets `double_booking_override_at`.
- **Crew / truck warnings** (`resource_conflicts.py`) are flash warnings only and never block a save.
- ⚠️ In `edit_booking`, `_update_booking_from_form` writes to the DB **before** `_validate_double_booking`. A rejected edit still saves its field changes; only the invoice refresh and integrations are skipped. `new_booking` validates first.
- Dashboard badges (conflict / clear / override) come from `badges_for_bookings`, a batched range query via `db.list_by_move_dates_grouped`.

---

## 9. Calendar / Weekly / PDF

- **Weeks always run Monday→Sunday** (`display_dates.monday_week_bounds`, `monday_week_grid_bounds`, `dashboard_data.week_range`). Do not reintroduce Sunday-start grids.
- **Sort by true start time:** `booking_times.job_start_sort_key` → `(job_start_minutes, id)`. Missing or TBC start sorts last (1440).
  - Use this key everywhere: portal, office calendar, daily jobs, weekly schedule. **Never sort on display strings** (the bug fixed in 8cbc91e).
- **Office calendar:** `calendar_data.build_calendar_context` gives month / week / day views with status, crew, truck and payment filters. `static/calendar.js` makes day cells navigate to `/calendar/daily/<iso>`.
- **Office weekly schedule:** `weekly_schedule_data.build_weekly_schedule` calls `build_daily_jobs` for each of the 7 days. The PDF is `integrations/weekly_schedule_pdf.render_weekly_schedule_pdf`.
- **Staff calendar:** `_build_staff_calendar_month` / `_build_staff_calendar_week`. Week bounds come **only from the week offset**, not from a stale `day` param (fixed in e9d87fd). Jobs are deduped by id. The 7 columns must fit without horizontal scroll (090fcce, b73416d).
- **Staff PDF** `/staff/weekly/schedule.pdf` (generated only when this route is hit, never on `/staff` page views):
  - **Data:** `staff_portal.build_staff_weekly_pdf_schedule` calls `build_staff_portal(range=week)` and converts its `owner_weekly` / `week_days`. So the PDF shares the screen's query, staff filter, cancelled rule (All Staff shows Cancelled, Individual hides it), per-staff overrides, `job_start_sort_key` order and Paid Hours. **Never give the PDF its own query or maths again.**
  - All Staff → booking times, 1 card per booking, `weekly-schedule-<monday>.pdf`. Individual → that person's `booking_crew_hours` times, Extra Pay, Daily Paid and a header with Work Days / Scheduled / Actual / Call Out / Weekly Paid Hours, `staff-weekly-<id>-<monday>.pdf`.
  - Each card: time + duration, status, customer, (Movers ·) Crew (everyone), P / D / Ph, Note, Actual · Break · Call Out · Extra Pay, Paid.
  - **Layout** (`integrations/weekly_schedule_pdf.render_staff_weekly_schedule_pdf`): Mon→Sun columns on A4 landscape, zero-padding Frame. It tries font scales `STAFF_SCALES` (7.4pt → 5.6pt floor) and uses the largest that fits on one page. If nothing fits at the floor, the grid continues on page 2 with the day headers repeated (`splitInRow`); jobs are never cut.
  - Long unspaced tokens are broken to the column width (`_break_long_words`), and Japanese runs use the CID font `HeiseiKakuGo-W5` (DejaVu, used on Render, has no CJK glyphs).
  - The office `/calendar/weekly/<date>/schedule.pdf` still uses the older `render_weekly_schedule_pdf` + `build_weekly_schedule` (daily_jobs data).
- Other PDFs: invoice (`invoice_pdf.py`), job sheet (`job_sheet.py`), driver run sheet (`driver_run_sheet_pdf.py`).

---

## 10. Star Rewards (Star Points)

- **Small Stars** = `crew_members.star_points` (0–9). The owner's ＋ adds one; the **10th converts automatically in the same transaction** (`db.adjust_crew_star_points`, compare-and-set so two clicks can't lose a star): a **Big Star** row is added and Small Stars go back to 0. There is no Big Star limit.
- **Big Stars** = rows in `crew_big_stars` (`earned_at`, `awarded_by_user_id` = who gave the 10th Small Star, `reason` = that star's reason, `source` `milestone`/`migration`). They are never deleted; removal sets `revoked_at`/`revoked_by_user_id`/`revoke_reason`. Count = rows with `revoked_at IS NULL` (`get_crew_big_stars`, `get_all_crew_star_rewards`). This is the basis for future bonus payments.
- − on Small Stars stops at 0 and never touches Big Stars. Removing a Big Star is a separate owner action (`/staff/crew/<id>/star-points/remove-big`, confirm).
- Reset (`/star-points/reset`, `confirm=1`): `scope=small` resets Small Stars only; `scope=all` resets Small and revokes all Big Stars. Both buttons have a confirm dialog. `db.reset_crew_star_points(..., scope="all")` is the function default (test baselines).
- **History** `crew_star_point_events` (+ `big_stars_after`): `increment`/`decrement` (with reason), `milestone` ("Milestone reached: 10 Small Stars → 1 Big Star"), `big_star_removed`, `reset_small`, `reset_all`, `migration`, legacy `reset`. The portal shows the latest 50.
- **Migration** (startup, idempotent `_migrate_star_points_to_big_stars`): any `star_points ≥ 10` becomes Big Stars + remainder (27 → 2 Big + 7 Small).
- Display: individual header "⭐ STAR REWARDS" (Big Stars 🌟 large + "PROGRESS TO NEXT STAR ★★★☆… 7 / 10"); owner controls under the staff tabs; All Staff view shows an owner-only overview of everyone. Display and history are visible to any portal viewer; changes are **owner only**.
- Deleting a crew member (only possible when no booking uses them) also deletes their star events and Big Stars.

---

## 11. Environment variables

The full list with defaults is in `config.py`. Templates: `.env.example` (local), `.env.production.example` (Render). Production values live in the **Render Dashboard → Environment** (`render.yaml` marks secrets `sync: false`).

| Group | Vars |
|---|---|
| Core | `SECRET_KEY` (32+ chars in prod), `PRODUCTION`, `RENDER` (auto on Render), `APP_BASE_URL`, `PRODUCTION_DOMAIN`, `TIMEZONE`, `PORT` (local default 5001), `COMPANY_NAME`, `COMPANY_LEGAL_NAME`, `COMPANY_PHONE` |
| DB | `DATABASE_URL` (auto-linked on Render) |
| Office login | `STAFF_USERNAME`, `STAFF_PASSWORD`, `STAFF_DISPLAY_NAME` (admin created on boot if no users) |
| Staff Portal | `STAFF_PORTAL_OPEN` (default `1` = open), `STAFF_PORTAL_PASSWORD` (must differ from `STAFF_PASSWORD`) |
| Google | `GOOGLE_CALENDAR_ENABLED`, `GMAIL_INBOX_ENABLED`, `GOOGLE_CLIENT_ID/SECRET`, `GOOGLE_OAUTH_JSON`, `GOOGLE_TOKEN_JSON`, `GOOGLE_REDIRECT_URI`, `GOOGLE_CALENDAR_ID`, `GOOGLE_CREDENTIALS_FILE`, `GOOGLE_TOKEN_FILE`, `CALENDAR_ORGANIZER_EMAILS`, `GOOGLE_MAPS_API_KEY` |
| Company Gmail (§7d) | `COMPANY_GMAIL_ACCOUNT` (Google account to sign in) and `COMPANY_GMAIL_SENDER` (From address imported), both default info@japaneseremovals.com; `COMPANY_GMAIL_ADDRESS` = legacy alias, `COMPANY_GMAIL_POLLING` (default on in production), `GMAIL_IMPORT_MODEL`, `ANTHROPIC_API_KEY`. Token lives in the DB, not env. |
| Xero | `XERO_ENABLED`, `XERO_CLIENT_ID/SECRET`, `XERO_TENANT_ID`, `XERO_TOKEN_JSON`, `XERO_REDIRECT_URI`, `XERO_TOKEN_FILE` (prod tokens live in DB `integration_settings`) |
| Stripe | `STRIPE_ENABLED`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_SETTINGS_JSON`, `INVOICE_CARD_PAYMENTS_ENABLED` (default false) |
| SMS / Email | `SMS_ENABLED`, `SMS_ON_BOOKING_CREATE/UPDATE`, `TWILIO_ACCOUNT_SID/AUTH_TOKEN/FROM_NUMBER`, `EMAIL_ENABLED`, `SMTP_HOST/PORT/USER/PASSWORD/USE_TLS`, `EMAIL_FROM` |
| Invoice / profit defaults | `INVOICE_DEFAULT_HOURLY_RATE` (180), `INVOICE_DEFAULT_CALLOUT_FEE` (90), `INVOICE_GST_ENABLED_DEFAULT`, `INVOICE_DUE_DAYS` (7), `INVOICE_BANK_*`, `PROFIT_*` (company settings in DB override these) |
| Tooling only | `RENDER_API_KEY` (or `~/.render/cli.yaml` from `render login`), `PRODUCTION_TEST_USERNAME/PASSWORD`, `APP_BASE_URL`/`BASE_URL` overrides for verify scripts, `TEST_ARTIFACT_DIR` |

`/health` reports `git_commit` (from `RENDER_GIT_COMMIT`), `database` (`postgres` / `sqlite`), `database_url_set`, `booking_crew_hours_table`/`_rows`, `database_schema_error` and `stripe`. If it says `"database":"sqlite"` in prod, run `python scripts/render_link_database.py --deploy`.

Never commit `.env`, `credentials/*.json`, `bookings.db` or DB dumps (all gitignored).

---

## 12. Local development

```bash
cd ~/Projects/japanese-removals-bookings
source .venv/bin/activate          # or call .venv/bin/python directly
pip install -r requirements.txt
python3 app.py                     # http://127.0.0.1:5001 (port 5000 = macOS AirPlay)
python create_staff.py admin 'Password123'   # local office login
```

---

## 13. Tests

There is no pytest. Each `scripts/test_*.py` is a standalone script using `app.test_client()`. It prints `PASS:` / `FAIL:` and `N/M passed`, and exits non-zero on failure. No server is needed.

- Tests use the **real local `bookings.db`**; there is no temp DB. They add uniquely named rows and never wipe. Thousands of leftover test bookings exist locally, which is fine.
- `.env` enables Google Calendar / Gmail locally, so a test that saves bookings could hit the **real Google API**. **Always run tests with integrations disabled:**

```bash
cd ~/Projects/japanese-removals-bookings
unset DATABASE_URL
export GOOGLE_CALENDAR_ENABLED=false GMAIL_INBOX_ENABLED=false XERO_ENABLED=false \
       SMS_ENABLED=false STRIPE_ENABLED=false EMAIL_ENABLED=false
.venv/bin/python scripts/test_staff_portal_e2e.py
```

### Core regression suite (run what touches your change, then the rest before pushing)

| Area | Script |
|---|---|
| Staff Portal, paid hours, booking_crew_hours, Star Points, calendar | `test_staff_portal_e2e.py` (66 tests, the most important one) |
| Call out minutes / fee / paid hours | `test_callout_minutes_e2e.py` |
| Standard hourly rates by day × movers (9 patterns, call-out, GST, New / Edit auto, special rate kept, existing bookings, Settings, quote / WG, invoice / PDF / Xero, Period 2, Perth / browser weekday) | `test_standard_rates_e2e.py`, `test_mover_pricing_e2e.py` (also pass on Postgres) |
| Finish time = source of truth | `test_finish_time_source_of_truth_e2e.py`, `test_edit_finish_time_e2e.py`, `test_invoice_duration_from_times_e2e.py` |
| Work periods (Period 2, call-out once, break per period, actual fields removed) | `test_work_periods_e2e.py` (also passes on Postgres) |
| Additional call-out in staff hours (per person, larger-once for both, old bookings, invoice unchanged) + Extra Pay minutes editing (presets / typed / replace / remove / bad input / All Staff per person / owner only / Additional crew editable / crew checkboxes main only / weekly totals + PDF) | `test_staff_callout_extra_pay_e2e.py` (also passes on Postgres) |
| Additional Work Period call out + Additional Crew (fee/override/15 min, invoice/PDF/Xero/receipt lines, staff hours per period, merged overlap, breaks per period, overrides/Extra Pay, Staff Portal views + PDF, staff cost, old bookings unchanged) | `test_additional_work_period_e2e.py` (also passes on Postgres) |
| Second pickup address (form, detail, Staff Portal maps, invoice/receipt, PDFs, search, Analyse) | `test_pickup_address_2_e2e.py` (also passes on Postgres) |
| WG Days (one booking per day, Dashboard / Calendar one entry, crew + truck once, Staff Portal one job, run sheet, PDF, Map/Call, edit + delete stop, duplicates, WG Outstanding, older bookings move/adopt, normal bookings unchanged) | `test_wg_orders_e2e.py` (also passes on Postgres) |
| WG Day form + import (10 stops, crew labels, image → WG Day via mocked Claude, multi-page text PDF, warnings, Analyse never saves, upload checks) | `test_wg_import_e2e.py` (also passes on Postgres) |
| Check to Confirm (company Gmail import, dedupe / links, hidden from staff, no calendar / SMS until Confirm Booking, conflicts, login account check, lease, parser) | `test_check_to_confirm_e2e.py` (also passes on Postgres) |
| Invoice Date = job date (created later still job date, typed date kept, clear → job date, follows job date change until issued, issued never auto-changed, same date on preview / PDF / PNG / Xero, unsaved preview not saved, money / number unchanged, boot sync upcoming only, invalid date, Perth fallback) | `test_invoice_issue_date_e2e.py` (also passes on Postgres) |
| Past-invoice date migration (plan old → new, manual / Xero listed separately, compare-and-set, money / number / payment unchanged, preview / PDF / PNG, re-run idempotent, rollback) | `test_invoice_date_migration_e2e.py` (also passes on Postgres) |
| Receipts (paid only, RCT numbers, payment date/method, totals = invoice, iPhone PDF) | `test_receipts_e2e.py` |
| Compact invoice / Screenshot Mode / Save as Image (one A4 page ≤30 lines, nothing dropped, merged payment box keeps bank + reference, PNG route + unsaved preview, views never change invoice data, receipt unchanged, fit maths) | `test_invoice_screenshot_e2e.py` |
| Invoice | `test_edit_booking_save_unifies_invoice_e2e.py`, `test_invoice_numbering_e2e.py`, `test_invoice_edit_e2e.py`, `test_invoice_negative_adjustments_e2e.py`, `test_invoice_pdf_layout_e2e.py` |
| Double booking | `test_truck_double_booking_e2e.py`, `test_phase14_double_booking_e2e.py` |
| Calendar / weekly | `test_calendar_data_e2e.py`, `test_weekly_schedule_e2e.py`, `test_daily_jobs_e2e.py` |
| Dashboard sections | `test_dashboard_payment_status_divider_e2e.py`, `test_dashboard_today_upcoming_divider_e2e.py`, `test_dashboard_wg_unpaid_e2e.py` (WG name matching, Regular vs WG split, no duplicates, oldest first, counts and totals, Paid leaves WG) |
| Star Rewards (Cases A–G, migration, resets, Big Star removal, overview) | `test_star_rewards_e2e.py` (also passes on Postgres) |
| Staff weekly PDF | `test_staff_weekly_pdf_e2e.py` (screen ↔ PDF job/paid match, sort, Sunday, overrides, break, 45-min call out, Extra Pay, no duplicates, long text/Japanese inside columns, year crossing, busy week) |
| Postgres boot | `test_postgres_init_ddl_e2e.py`, `test_postgres_invoice_sequence_init.py` |
| Website quote → booking attribution (API key / 422 / no personal data / duplicate re-send, quote → Check to Confirm → Confirm counted once, WQ ref / FL / email-hash linking, never guesses, pre-tracking not counted, Unknown, report / booking page / login) | `test_website_leads_e2e.py` (also passes on Postgres) |
| Moving Tips 質問箱 (admin only, drafts never sent, edited text sent exactly, stale screen 409, failure keeps draft + retry, double press / lost response = one post, published edit updates same post, real HTTP HMAC, nav, one-line question) | `test_moving_tips_e2e.py` (also passes on Postgres) |
| Admin Furniture Lists live search (FL code start/middle/end with or without FL-, name / email / booking name, phone +61 / 04 / spaces / hyphens, booking ID, all lists newest first, read only + no sweep, page markup / no-JS ?q=, login) | `test_furniture_lists_search_e2e.py` (also passes on Postgres) |
| Staff Portal furniture (compact card: items + m³ + PDF only, no block without a list, 50+ items, latest/yellow, Individual/All Staff views, PDF, read only, one query) | `test_staff_furniture_e2e.py` (also passes on Postgres) |
| Furniture auto-sync (link on save / enquiry contact / Gmail, wrong-customer guards, re-send after 24 h, new list replaces old as history, "Furniture List Updated" diff on booking / Staff Portal / PDF, no duplicate versions, nothing deleted, backfill) | `test_furniture_auto_sync_e2e.py` (also passes on Postgres) |
| Furniture matching (phone / email / name / address normalising, enquiry-first and booking-first, date a few days off, office placeholder contacts, name only → Possible Match, other "Ben" not suggested, repeat customer, two jobs, edit / confirm triggers, pasted FL number, draft while typing, repair re-check idempotent, reject / unlink never undone, Find & Link / Change, green / yellow / grey, Staff Portal isolation + Download PDF) | `test_furniture_matching_e2e.py` (also passes on Postgres) |
| Furniture lists | `test_furniture_list_e2e.py` (m³ maths and no double count, volume sources/medians, legacy lists keep their m³, admin m³ change applies to new items only, admin page permissions/validation, save → re-edit → submit, photos and EXIF strip, cross-list isolation, office/staff access, website return link, auto-link from notes, rate limit). Passes on SQLite and Postgres |
| Misc | `test_booking_cancel_e2e.py`, `test_mover_pricing_e2e.py`, `test_payment_sets_completed_e2e.py`, `test_navigation_e2e.py`, `test_search_invoice_number_e2e.py`, `test_job_note_display_e2e.py` |

**Known test-baseline issues (as of 2026-10-17, verified identical on clean worktrees of `origin/main` = production code):**
- **Stale since 32b3313 (callout_minutes):** these tests post `callout_fee` without `callout_minutes`. The server now derives the fee from minutes, and missing minutes count as 0, so the expected totals are off:
  - `test_invoice_edit_e2e.py` (5/8), `test_invoice_duration_from_times_e2e.py` (10/12), `test_edit_booking_save_unifies_invoice_e2e.py` (4/5), `test_invoice_negative_adjustments_e2e.py` (8/9), `test_booking_details_e2e.py` (9/11), `test_edit_finish_time_e2e.py` (1–3/4).
  - Fix by adding `callout_minutes` to their form fixtures (pending Yasu's OK). Real forms always send `callout_minutes`.
- `test_daily_jobs_e2e.py` passes 8/8 on a fresh DB but fails 2 tests against the cluttered local `bookings.db`.
- Tip: for a clean baseline, run tests in a throwaway worktree (`git worktree add /tmp/x HEAD`). It gets its own fresh `bookings.db`; call the main repo's `.venv/bin/python scripts/...` from inside it.
- `test_phase14_double_booking_e2e.py` Test D fails locally. Leftover bookings from earlier runs sit on the same relative date (today+63, no truck), so they conflict. It is a test-isolation problem, not a code bug, and fails on clean `main` too.
- `test_staff_portal_e2e.py` (66 tests): on a clean DB, 2 tests fail on HEAD both before and after the 2026-10-18 PDF change. `test_this_week_tab_includes_later_week_jobs` fails on Sundays (its "later this week" date falls back to today), and `test_week_calendar_matches_month_for_same_week_all_staff` is date-dependent. It was flaky once before (63/65, then 65/65).
- `test_truck_double_booking_e2e.py` Case D fails only on the cluttered local DB (5/5 clean).
- `test_weekly_schedule_e2e.py` and `test_booking_details_pricing_visual.py` need Playwright for screenshots. Artifacts go to `test_results/artifacts/` (override with `TEST_ARTIFACT_DIR`).

**Tests that hit production or real APIs (run only when asked):**
- `verify_production_*.py`, `test_production_readiness.py --production`, `deploy_production_and_verify.py`, `diagnose_production_environment.py`, `smoke_live_booking.py`.
- **Write to production data — do not run without explicit permission:**
  - `test_production_booking_cancel.py` creates and cancels a booking.
  - `verify_production_finish_time.py` creates and edits a booking.
  - `verify_production_star_points.py` **resets a real crew member's Star Points to 0** and then increments them.
- Read-only and safe: `verify_production_daily_jobs.py`, `verify_production_crew_times.py`, `verify_production_calendar_sort.py`, `verify_production_staff_calendar.py`, `verify_production_xero_payment_sync.py`, `verify_production_paste.py` (Analyse only, no save), `deploy_production_and_verify.py`.
- Xero / Stripe / Google scripts: `test_xero_*`, `test_phase7/8_*`, `verify_stripe_integration.py`, `verify_google_calendar.py`, `resync_xero_invoices.py`, and similar.
- Results land in `test_results/<phase>/*.json`; these are committed, and re-runs dirty them.

---

## 14. Git / GitHub push

- Remote `origin` = `https://github.com/YasuJR/japanese-removals-bookings.git`. Auth: `gh` is logged in as `YasuJR`.
  - If plain `git push` fails with `could not read Username … Device not configured` (the keychain is not reachable from the Claude Code shell), push with:
    `git -c credential.helper= -c credential.helper='!gh auth git-credential' push origin main`
- Work directly on `main` (the historical workflow), or on a branch with a PR via `gh pr create` if Yasu prefers review.
- Commit style: imperative one-line summary ending with a period (e.g. `Fix double booking override to require same truck, not just time overlap.`), a short body explaining why, and the Claude `Co-Authored-By` trailer.
- Before pushing: run the relevant tests above, `git status` (don't commit `test_results` noise unless intended), then `git push origin main`.

## 15. Render deploy

1. `git push origin main` → Render auto-deploys the web service and cron (Blueprint `render.yaml`, branch `main`).
2. Verify: `python scripts/deploy_production_and_verify.py`. It polls `/health` until `git_commit` matches `origin/main` (up to 15 min).
   - To force a deploy: `TRIGGER_RENDER_DEPLOY=1 python scripts/deploy_production_and_verify.py`, which calls `render_link_database.py --deploy --clear-cache`. This needs `RENDER_API_KEY` or `render login`.
3. Optional prod checks: `verify_production_*.py` for the area you changed.
4. **Rollback:** Render Dashboard → Deploys → "Rollback to this deploy". This does **not** revert the DB (`docs/ROLLBACK.md`).
- Render CLI: a vendored binary is at `.bin/cli_v2.17.0` (gitignored); `render` is not on PATH.
  - Scripts read the API key from `RENDER_API_KEY` or `~/.render/cli.yaml`. That CLI token **expires** (check `expires_at`); expired means Render API calls return 401.
  - Refresh with `.bin/cli_v2.17.0 login`, a browser device-code flow that Yasu approves. Run it in the background and give Yasu the printed URL and code.
- Production office credentials for verify scripts come from the Render env vars `STAFF_USERNAME` / `STAFF_PASSWORD` via the API. Never print them.
- Xero credentials in prod live in the DB (`integration_settings`), not in env vars. `verify_production_xero_payment_sync.py` reporting "env vars missing" is expected.
- Production DB access: Render Dashboard → `japanese-removals-db` → connection string / Shell. Back up with `pg_dump "$DATABASE_URL" -Fc -f backup-YYYYMMDD.dump` before risky data changes.

---

## 16. Major past bugs (don't reintroduce)

| Commit | Bug → fix |
|---|---|
| 216914a | Render boot crash: `_ensure_booking_crew_hours_table` ran SQLite `AUTOINCREMENT` DDL on Postgres → the DDL now branches by backend |
| d339eaf | Postgres boot abort: an `invoice_sequence` `ON CONFLICT` insert went through RETURNING/lastval → those are skipped for that table |
| 963c8fa / d6e7866 / 4466a1c | `create_booking` 500 on Postgres: RETURNING injection missed multiline INSERTs → `lastval()` fallback |
| 2a5b1cf, d0e77a1, (2026-10-17) | Postgres returns `date`/`datetime` objects → normalize before `.strip()` / compare. The 2026-10-17 fix covers `database.list_by_move_dates_grouped` |
| 1af9e1c | Override was demanded for any time overlap → only the **same truck** requires an override |
| 8cbc91e | Calendar order wrong (sorted on display strings) → shared `job_start_sort_key` |
| e9d87fd | Staff week calendar missed jobs (stale `day` param) → bounds come only from the week offset |
| 090fcce / b73416d | Week columns clipped or horizontal scroll → layout fit |
| 50ee72d / d7c04ed | One crew member's time edit changed everyone's → `booking_crew_hours` plus `get_staff_job_times` |
| a9c29b4 | Paid hours ignored breaks → Paid = Actual − Break + Call out (+ Extra Pay since ac82c0b) |
| ef0a456 | Invoiced-but-Confirmed jobs had 0 paid hours → invoice-issued fallback |
| 18c37ae / 5b46f43 | Weekly worked showed 0hr → use start/finish or duration |
| d1cbc00 / 279b4e7 | Finish time overwritten by a stale duration, `HH:MM:SS` not parsed → Finish is the source of truth |
| 81138a7 / 1e4a2f8 | Redeploy reset the invoice counter, giving a duplicate INV1 → max(existing)+1 and a startup INV1 reassignment |
| a648f6a / e1f136a | Dashboard missing invoice numbers → `INV{id}` fallback |
| 2026-12-02 furniture matching | Only 3/51 sent website lists linked in production: exact move-date rule, future-only bookings, office placeholder email/phone, FL number dropped by the paste importer, no re-check of older lists, no "possible match" → `furniture_matching.py` (scored matching, Possible Match, reject memory, link log, periodic re-check, Find & Link) |
| 2026-11-22 furniture sync | Website furniture lists only linked when someone opened the booking page (Staff Portal showed nothing until then); Gmail-imported bookings lost the FL id; a changed list re-sent after 24 h got 409 (WordPress "could not attach the PDF"); a new list from the same customer never reached a booking that already had one; changes were compared with the first submission only, no history → automatic linking on save/enquiry, `furniture_list_versions`, current/superseded lists, previous-version diff |
| 9f82585 | Cancel 500 (expired Google creds, re-sync on cancel) → cancel deletes the calendar event |
| a7f9210 / 80e909c / c7f5e14 | Typo'd stored Stripe key overrode env → validate the key, prefer env |
| c7fbbab / 970a790 | Invoice sent to the company's own phone/email → rejected as recipient |
| 43565b3 / f84beb6 | Paste-enquiry parser leaked fields into notes; HTML5 validation blocked Analyse |
| 30b2f97 | Missing Jinja filter `margin_badge` in prod → register filters in `app.py` |
| (2026-10-18) | Staff weekly PDF drifted from the screen. The All Staff PDF used the office pipeline (`build_weekly_schedule` → `db.list_by_date` exact-string match per day, default 08:00 for TBC, no break deduction). The Individual PDF dropped Phone / Actual / Break / Call Out / Extra Pay / Paid. One Paragraph per day overflowed into the next column on long tokens, Japanese rendered as tofu, and `KeepInFrame(shrink)` made busy weeks unreadable → the PDF is now built from `build_staff_portal(range=week)` with a new card renderer |

## 17. Known quirks / open issues

- With `STAFF_PORTAL_OPEN=1` (the default), anyone with the URL can view every schedule and star history.
- Staff Portal "All Staff" owner edit recomputes `callout_fee` (losing overrides) and forces GST 0 → 1 (`staff_portal_owner.save_owner_job_edit`).
- An invoiced job whose status is still Confirmed shows a "CONFIRMED" badge and counts as upcoming in the portal, even though its hours are counted.
- In `edit_booking`, a rejected double-booking edit still persists the field changes (see §8).
- **Xero payment sync cron is not deployed.** The Render service list (2026-10-17) only shows the web service `japanese-removals-bookings`. The blueprint cron `xero-payment-sync` was never created, so bank-transfer payments in Xero are not auto-marked Paid; there is a manual sync button on `/dashboard`. Creating it (Render Dashboard → New → Cron Job, or Blueprint sync) costs money, so it is Yasu's decision.
- Cron scripts for Gmail, SMS, review and payment reminders exist (`scripts/run_*.py`) but are **not** scheduled in `render.yaml`.
- `CRON_SECRET` is defined but unused.

## 18. Tooling notes

- This project was developed with Cursor until 2026-10. The ~113 old commits with a `Co-authored-by: Cursor` trailer are history only. There are no Cursor config files, rules or MCP dependencies in the repo.
- **Watch for Cursor background agents still pushing to `main`.** ac82c0b (2026-10-14, author `Cursor Agent`) was pushed straight to `main` and auto-deployed. Always `git fetch` and check `git log main..origin/main` before starting work. If Yasu wants Claude Code only, disconnect the Cursor GitHub integration (github.com → Settings → Applications → Cursor, and Cursor Dashboard → Background Agents / Integrations).
- Use Claude Code for everything: Bash / git / `gh` / Render API scripts.
- Browser checks: use Playwright (as the visual test scripts do) or Claude in Chrome against `http://127.0.0.1:5001`.
- Keep this file updated. When you fix a notable bug or change a rule (pay, invoice, conflict, schema), update the relevant section and §16 in the same commit.

## 19. TODO (open tasks)

Remove an item from this list in the same commit that finishes it.

- [ ] **Xero payment sync cron.** `render.yaml` defines cron `xero-payment-sync` (every 15 min, `python scripts/run_xero_payment_sync.py`), but it was never created on Render (checked 2026-10-17). The last automatic sync was 24 Aug 2026.
  - To do: create it (Render Dashboard → New → Cron Job, or Blueprint sync). It needs the same env vars as the web service: `DATABASE_URL`, the Xero settings, and `SECRET_KEY`. Xero OAuth credentials are stored in the DB.
  - Then confirm the first run marks Xero-paid bookings as Paid.
  - Costs money on Render, so get Yasu's OK first. Until then, use the manual sync button on `/dashboard`. See §1 and §17.
- [ ] **Stale call-out tests.** Six tests post `callout_fee` without `callout_minutes` (pre-32b3313 style), so they fail on production code: `test_invoice_edit_e2e.py`, `test_invoice_duration_from_times_e2e.py`, `test_edit_booking_save_unifies_invoice_e2e.py`, `test_invoice_negative_adjustments_e2e.py`, `test_booking_details_e2e.py`, `test_edit_finish_time_e2e.py`.
  - To do: add `callout_minutes` to their form fixtures, update the expected totals (fee = rate × minutes / 60), and confirm they pass in a clean worktree. Details in §13.
