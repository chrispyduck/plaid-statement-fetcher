# Statement Fetcher

Links bank accounts through Plaid Link and downloads their statement PDFs. FastAPI backend with a
SQLite state store, a React/MUI SPA frontend, deployed to Kubernetes as two separate services.
Plaid is the only statement provider; there is no provider abstraction.

## Commands

```bash
uv sync --dev                                   # backend deps
uv run pytest                                   # 47 tests, ~3s, no network needed
uv run ruff check .                             # lint (CI runs this; there is no `ruff format` check)
uv run statement-fetcher serve --env sandbox    # API on 127.0.0.1:8765, scheduler enabled
uv run statement-fetcher fetch --dry-run        # one-off sync from the CLI (see `--help` for others)

cd frontend && npm ci && npm run dev            # Vite on :5173, proxies /api and /healthz to the backend
cd frontend && npm run build                    # the only frontend check; there is no frontend lint or test setup
```

CI (`.github/workflows/pr-validation.yml`) runs ruff, pytest, `npm run build`, multi-arch docker
builds without a push, and `kubectl kustomize k8s/base`. Before finishing a change, run ruff and
pytest, plus `npm run build` if you touched `frontend/`. The `verify` skill does this.

## Layout

```
src/statement_fetcher/
  app.py          FastAPI app factory `create_app`, all routes, job launching, scheduler
  sync.py         refresh_statements + sync_statements + duplicate-item merge/adoption logic
  storage.py      ALL SQLite access, schema creation + in-place migrations, event/job helpers
  plaid_api.py    PlaidClient (httpx, raw REST, no Plaid SDK) and PlaidAPIError (carries retriable/details)
  settings.py     pydantic-settings `Settings` (env vars; PSF_* have aliases, PLAID_* don't)
  models.py       Pydantic DTOs (LinkedItem, LinkedAccount, DownloadedStatement, StateFile, ...)
  crypto.py       Fernet encryption for access tokens, keyed by PSF_ENCRYPTION_SECRET
  logging_utils.py  ContextVar log context ([job_id=... institution=...] prefix on log lines)
  cli.py          Typer CLI (serve, fetch, status, init, link start/list/remove)
tests/            pytest; fake Plaid clients + tmp_path SQLite, no mocks of storage
frontend/src/     api.js (fetch helpers, Plaid reconnect flow), pages/, components/EventLogTable.jsx
k8s/base/         kustomize base: backend/, frontend/, ingress.yaml. k8s/examples/http-reference/
```

State lives in `<PSF_CONFIG_ROOT>/state.db` (SQLite, WAL) and PDFs in `<PSF_CONFIG_ROOT>/output/`.
`settings.configuration_path` / `state_path` (`*.json`) are dead leftovers from before SQLite (unused, safe to delete). The
`ConfigurationFile` / `StateFile` models are just in-memory containers that
`load_configuration` / `load_state` build from the database.

## Architecture you need to know before changing things

**Two independent job types, each on a dedicated thread, recorded in `sync_jobs`:**
- `refresh` calls Plaid `/statements/refresh`. Plaid only fetches statements once, at Link time, so
  nothing new appears in `/statements/list` until a refresh has been requested.
- `sync` lists and downloads statements. It never triggers a refresh.
- `scheduler_tick` (polled every 300s from a daemon thread, started only when `enable_scheduler=True`)
  runs a refresh every `PSF_REFRESH_INTERVAL_HOURS` (168) and one sync `PSF_FETCH_AFTER_REFRESH_HOURS`
  (24) after each refresh completes, because Plaid sends no completion signal. Tests inject
  `launch_refresh`/`launch_sync`.

**Duplicate-statement protection is layered. Don't remove one without understanding the others:**
1. `dedupe_key = "{institution}|{account_id}|{statement_id or date}"`.
2. The refresh window starts one day after the newest known statement. Including the newest one makes
   some institutions (Chase, Navy Federal) re-mint it under a new `statement_id` every refresh.
3. `existing_period_keys` in sync treats a known (institution, account, date) as already downloaded.
4. `_adopt_reissued_statements` re-keys a downloaded record when its id is no longer listed and exactly
   one candidate shares the date. This covers re-linked items.

**Re-linking an institution creates a second item with new account_ids.** `merge_duplicate_accounts`
(storage) matches accounts by mask + type/subtype (or by name when there is no mask), moves alias,
statements and events onto the newer account, deletes the empty old item, and
`merge_duplicate_linked_items` (sync) then calls Plaid `/item/remove` on it, best-effort. It requires at
least one shared mask, so unrelated logins at one institution are not merged.

**`save_state` deletes every row in `downloaded_statements` and reinserts from memory.** A sync
loads state at the start and writes it at the end (not in `dry_run`). So anything that edits
`downloaded_statements` while a sync runs gets overwritten. This is why `app.py` skips the merge when
`has_running_job(..., "sync")`. Keep that constraint when touching either side.

**Reauth flow.** `ITEM_LOGIN_REQUIRED` sets `linked_items.login_required` and records an
`item_login_required` event. It is cleared by the next successful list or account refresh, and
`upsert_linked_item` resets it to 0. The frontend reconnects through Plaid Link **update mode**
(`/api/plaid/link/token` with `item_id`, no `products`) and must NOT call `/api/plaid/link/exchange`
afterwards. Exchanging a new token is what produced duplicate accounts before. A failure on one item must
`continue` to the next item and never abort the job.

**Runtime service config.** A whitelist of settings can be overridden from the UI and persisted in the
`service_config` table. `_apply_service_overrides` resets to env defaults, then applies the overrides.
Secrets and `PLAID_ENV` are intentionally not overridable. See the `add-service-setting` skill.

**Logging context.** `set_log_context(job_id=..., institution=...)` tags every log line on the current
thread, including httpx's. Job threads are dedicated, so they need no cleanup. Request-handler threads
come from FastAPI's shared pool, so call `set_log_context()` in a `finally` to clear it (see
`refresh_linked_item` in app.py).

## Conventions

- Python 3.12, ruff line length 100, rules E/F/I/B/UP. `from __future__ import annotations` in every module.
- All SQL stays in `storage.py`, using `sqlite3.Row` and parameterized queries. Schema changes are
  `CREATE TABLE IF NOT EXISTS` plus a `PRAGMA table_info` / `ALTER TABLE ADD COLUMN` block in
  `_initialize_database` (no migration framework). Create an index on a new column only after its
  migration runs. See the `storage-schema-change` skill.
- Backend errors from Plaid are `PlaidAPIError` with `retriable`, `status_code` and
  `details` (Plaid's JSON body). Routes convert them to HTTP 400 with the Plaid fields via
  `_plaid_http_exception`. Retriable means HTTP 429/5xx or a transport error. Downloads retry with
  exponential backoff and jitter.
- Every notable action records an `add_event(...)`. The UI's event tables read these, so new
  user-visible outcomes need an `event_type` (and a level mapping where the sync job's event
  callback assigns levels).
- Tests build `Settings(plaid_env="sandbox", PSF_CONFIG_ROOT=tmp_path)`, pass a hand-written fake Plaid
  client (only the methods the code under test calls), and exercise real SQLite in `tmp_path`. Match that
  style. Route tests use `httpx.ASGITransport` through the `run_with_client` helper in
  `tests/test_app_link_flow.py`.
- Frontend: plain JS (no TypeScript), React 18, MUI 6, React Router 6. All API calls go through
  `fetchJson` / helpers in `api.js` using relative `/api` paths. Plaid Link is loaded from the CDN script
  in `index.html` and used as `window.Plaid`.

## Secrets and safety

- Never commit `credentials.json`, `.env` or anything under `config/` (all gitignored). They hold Plaid
  credentials, access tokens and downloaded financial statements.
- Access tokens are encrypted at rest only when `PSF_ENCRYPTION_SECRET` is set (`enc:v1:` prefix).
  Losing or changing the secret makes stored tokens undecryptable (`EncryptionError`). The README still
  says tokens are plaintext. That is outdated.
- Do not log access tokens, public tokens, or statement contents.
- Tests must not hit Plaid. Use fakes.

## Deployment

Push to `main`, and the `Publish Artifacts` workflow pushes
`ghcr.io/chrispyduck/plaid-statement-fetcher-{backend,frontend}:main` (plus `:sha-*`). Pods use
`imagePullPolicy: Always`, so a deploy is a `kubectl rollout restart`. Tags `v*` trigger the `Release`
workflow. Pushing to main and restarting production are outward-facing actions: confirm with the user
every time, since approval does not carry over from one change to the next. The `deploy` and
`inspect-production` skills have the details.

## Known doc drift and rough edges

- Keep README / REQUIREMENTS current when you change refresh/sync scheduling, reauth, duplicate
  merging or the `PSF_*` settings.
- Existing production databases still have a `provider` column on `linked_items` from an earlier
  version. It has a default and no code reads or writes it. Leave it, since dropping columns is not
  safe to roll back.
- The backend serves `frontend/dist` itself only if that directory exists, relative to the process's
  working directory. In Kubernetes the frontend container (nginx) serves the SPA instead.
- CORS allowed origins are hardcoded in `create_app`.
- `k8s/base` uses placeholder hosts (`statement-fetcher.example.com`). Real hosts live in the consuming
  kustomization in the separate `k8s-apps` repo.
