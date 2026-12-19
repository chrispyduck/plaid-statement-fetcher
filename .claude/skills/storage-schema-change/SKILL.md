---
name: storage-schema-change
description: Change the SQLite schema in storage.py (new table, new column, new index) safely for an existing production database. Use whenever linked_items, linked_accounts, downloaded_statements, events, sync_jobs or service_config change shape.
---

# Change the SQLite schema

There is no migration framework. `_initialize_database` in `src/statement_fetcher/storage.py` runs on
every `ensure_environment_files` call, so it must be idempotent and must upgrade a database created by
any earlier version. Production holds real data on a PVC, so a bad migration is costly.

1. **New table**: add `CREATE TABLE IF NOT EXISTS` (and its indexes) to the `executescript` block.
2. **New column on an existing table**:
   - Add it to the `CREATE TABLE` for fresh databases.
   - Add a guarded block after the script, following the existing pattern:
     ```python
     columns = {row[1] for row in conn.execute("PRAGMA table_info(<table>)").fetchall()}
     if "<col>" not in columns:
         conn.execute("ALTER TABLE <table> ADD COLUMN <col> <TYPE> [NOT NULL DEFAULT ...]")
     ```
     A `NOT NULL` column needs a `DEFAULT` for `ALTER TABLE ADD COLUMN` to work in SQLite.
   - Create any index on that column only **after** the guarded block. On an old database the column
     doesn't exist when the `executescript` runs (see the `idx_sync_jobs_job_type` comment).
3. **Wire it through**: update the pydantic model in `models.py`, the row-to-model code in
   `load_configuration` / `load_state` / `_job_row_to_dict`, and the matching writers.
   Watch these two traps:
   - `save_state` deletes and reinserts all of `downloaded_statements`, so a new column there must be
     written in that insert or it is wiped on every sync.
   - `upsert_linked_item` is an `INSERT ... ON CONFLICT DO UPDATE`. Columns it does not list keep their
     value, and it currently resets `login_required` to 0. Decide deliberately what an upsert does to your column.
   - Access tokens are encrypted/decrypted in `load_configuration` / `save_configuration` /
     `upsert_linked_item` (crypto.py). New secret-bearing columns need the same treatment.
4. **Test the upgrade path**: in `tests/test_storage.py`, create a database with the *old* schema by hand
   (raw `sqlite3`), then call `ensure_environment_files` or the changed function and assert the column
   exists, old rows survive and defaults apply. Existing tests there show the style.
5. Run the `verify` skill. Before deploying, remember that a rollback to the previous image runs against
   the already-migrated database. Added columns are harmless to old code, but renames and drops are not
   safe, so avoid them.
