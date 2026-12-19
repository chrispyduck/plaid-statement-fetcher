---
name: inspect-production
description: Read-only inspection of the deployed Statement Fetcher (pod logs, recent jobs, events, linked items needing reauth, downloaded statements) via kubectl. Use when debugging missing or duplicate statements, stuck jobs, or reauth problems in prod.
---

# Inspect production (read-only)

Deployed in namespace `apps`: `deploy/statement-fetcher-backend` and `deploy/statement-fetcher-frontend`.
State is `/app/config/state.db` on the backend's PVC. PDFs are in `/app/config/output/`. Do not modify
data here without the user's explicit approval. Everything below is read-only. The DB contains bank
data and access tokens (encrypted when `PSF_ENCRYPTION_SECRET` is set), so never print `access_token`
values or statement contents, and select columns explicitly.

## Logs
```bash
kubectl -n apps logs deploy/statement-fetcher-backend --since=24h | grep -v 'GET /healthz'
```
Lines carry a context prefix such as `[job_id=<uuid> institution=Chase]`, so grep by job id or institution.

## Database queries
The image is python:3.12-slim, which has no `sqlite3` CLI, so use the Python module. Open the DB
read-only so the live WAL database can't be modified by accident:
```bash
kubectl -n apps exec -i deploy/statement-fetcher-backend -- python - <<'PY'
import sqlite3
c = sqlite3.connect("file:/app/config/state.db?mode=ro", uri=True)
c.row_factory = sqlite3.Row
for r in c.execute("""SELECT job_id, job_type, status, started_at, finished_at, listed, downloaded,
                      skipped_existing, errors, requested, failed, error
                      FROM sync_jobs ORDER BY started_at DESC LIMIT 10"""):
    print(dict(r))
PY
```
Useful queries:
- Items needing reauth: `SELECT item_id, institution_name, login_required_at FROM linked_items WHERE login_required = 1`
- Running or stuck jobs: `SELECT * FROM sync_jobs WHERE status = 'running'`
- Recent errors: `SELECT created_at, event_type, message, item_id, job_id FROM events WHERE level = 'error' ORDER BY event_id DESC LIMIT 30`
- Statements per account: `SELECT account_name, count(*), max(statement_date) FROM downloaded_statements GROUP BY account_id`
- Possible duplicates: `SELECT account_id, statement_date, count(*) c FROM downloaded_statements GROUP BY 1, 2 HAVING c > 1`

The same data is available over the API (`/api/jobs/summary`, `/api/sync/jobs`, `/api/events`,
`/api/accounts`, `/api/statements`) via `kubectl port-forward`.

## Reading the symptoms
- **No new statements:** check that a `refresh` job ran recently (default every 168h) and a `sync` job started
  at least 24h after it finished. Plaid has no completion signal, so a sync that runs too early lists nothing new.
- **Statement downloaded again each cycle:** a statement_id is being re-minted. Look at the refresh window
  and `_adopt_reissued_statements` in `sync.py` (see CLAUDE.md, "duplicate-statement protection").
- **Same account listed twice:** an institution was linked again. `merge_duplicate_accounts` needs a shared
  account mask and is skipped while a sync is running. The next sync merges.
- **Scheduler never fires:** a job stuck in `running` (pod killed mid-job) blocks it through `has_running_job`.
- **EncryptionError at startup or sync:** `PSF_ENCRYPTION_SECRET` is missing or changed. Check the Secret.
