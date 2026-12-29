# Schema / migration safety rule

An update must never break an existing database, local SQLite or Turso.
Any change that touches tables, columns, indexes, triggers or migrations MUST be:

1. **Idempotent** — safe to run on every start, any number of times, on a DB at any older version
   (`CREATE ... IF NOT EXISTS`, add a column only if `PRAGMA table_info` lacks it). Running `init_db()` twice must change
   nothing the second time.
2. **Additive and backwards-compatible** — only add nullable columns or columns with a `DEFAULT`
   (`engine.NEW_COLUMNS`, applied by `ensure_new_columns`). Never `DROP`/`RENAME` a table or column, never change a
   column's type or meaning, never make an existing column `NOT NULL` without a default. Old rows must stay valid.
   The previous release's code must keep working against the migrated schema (rollback = redeploy old code).
3. **Guarded at query time** — code that reads a new column must not crash on a DB that has not been migrated yet
   (Streamlit hot-reloads code before `init_db` runs). `db()` calls `_schema_guard` once per process; new reads of a
   brand-new column should also tolerate `no such column` where a crash would block login or the audit log.
4. **Turso-compatible** — one statement per `execute` (no `executescript` for new DDL), and **no triggers that call
   Python-registered functions** (libSQL has no `create_function`). Triggers may only use plain SQL.
5. **Separated from data backfills** — schema DDL runs automatically at startup; **data backfills / rewrites do not**.
   A backfill that updates or deletes existing business rows must be an explicit, user-triggered action (or a
   one-time step gated by `schema_version`/a settings flag), dry-run first, wrapped in one transaction, and recorded in
   the audit log. Never put a bulk `UPDATE`/`DELETE` of ledger, voucher, invoice or audit rows in an automatic
   startup path.
6. **Audit-chain safe** — never `UPDATE`/`DELETE` sealed `audit_log` rows and never change the `row_hash` formula
   (`audit._hash` / the payload in `seal_pending` and `verify_audit_chain`). New integrity data goes in new nullable
   columns (e.g. `row_mac`), so every existing row still verifies.
7. **Tested before push** — run the full suite (`python -m pytest`), including `tests/test_schema_safety_rule.py`,
   and test schema changes against a copy of an *old* DB (unmigrated columns, missing triggers) as in
   `tests/test_treasury_dates_invoice_pdf_schema.py::test_unmigrated_db_is_healed`.
