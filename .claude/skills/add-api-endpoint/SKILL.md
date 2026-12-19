---
name: add-api-endpoint
description: Add or change a backend API route plus the frontend call and page that uses it in Statement Fetcher. Use when a feature needs a new /api route, a new background job, or a new event type shown in the UI.
---

# Add an API endpoint (and the UI for it)

Routes are all defined inside `create_app` in `src/statement_fetcher/app.py` as closures over `ctx`
(an `AppContext` holding `settings` and the `plaid` client). Follow the neighbours.

1. **Storage first**: put new SQL in `storage.py` as a function taking `settings`. Keep SQL out of
   `app.py`. See `storage-schema-change` if tables or columns change.
2. **Route**: `/api/...` for JSON endpoints. Use a pydantic request model defined near the top of
   `app.py`. Plain `def` handlers run in FastAPI's thread pool, which is intended because everything is
   blocking I/O (sqlite, httpx sync). Wrap Plaid calls so `PlaidAPIError` becomes
   `_plaid_http_exception(exc)`, and return 404 via `HTTPException` for unknown ids.
   `/healthz` and `/plaid/*` are also routed to the backend by the ingress. Any new top-level (non-`/api`)
   path must be added to `k8s/base/ingress.yaml` or it goes to the frontend.
3. **Request-thread logging**: if you call `set_log_context`, clear it in a `finally`.
4. **Events**: record user-visible outcomes with `add_event(settings, event_type=..., message=..., level=...,
   account_id=..., item_id=..., job_id=..., metadata={...})`.
5. **Background job** (long-running work): copy `_launch_sync_job` / `_launch_refresh_job`:
   `create_sync_job(...)` with a new `job_type`, a daemon `Thread`, progress callbacks that call the
   `update_*_progress` helpers, and `complete_*` / `fail_sync_job` in the completion and failure paths.
   Guard against concurrent runs with `has_running_job`. Remember that anything that rewrites
   `downloaded_statements` conflicts with a running sync (CLAUDE.md).
6. **Frontend**: call it via `fetchJson('/api/...')` from `frontend/src/api.js`. Errors already arrive as
   readable strings. Pages are in `frontend/src/pages/`, routes in `App.jsx`. For any non-`/api` page route
   served by the backend, also add it next to `home()` / `sync_page()` in `app.py`.
7. **Tests**: add a route test in `tests/test_app_link_flow.py` using `create_app(settings=Settings(...,
   PSF_CONFIG_ROOT=tmp_path), plaid_client=Fake...)` and `run_with_client`. Don't pass `enable_scheduler=True`
   in tests.
8. Run the `verify` skill, and update the "Backend API" notes in README/REQUIREMENTS if the surface changed.
