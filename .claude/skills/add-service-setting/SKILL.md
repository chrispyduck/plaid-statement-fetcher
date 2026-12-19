---
name: add-service-setting
description: Add a new runtime-configurable setting to Statement Fetcher end to end (env var, UI-overridable service config, frontend form, tests). Use when adding or changing anything on the Service Config page or a PSF_*/PLAID_* env var.
---

# Add a service setting

A setting has up to three layers. Decide first whether it should be editable from the UI. Secrets
(`PLAID_SECRET`, `PLAID_CLIENT_ID`, `PSF_ENCRYPTION_SECRET`) and `PLAID_ENV` must never be.

## 1. Env var (always)
`src/statement_fetcher/settings.py`: add a `Settings` field. Use `Field(default=..., alias="PSF_NAME")`
for `PSF_*` vars. `PLAID_*` vars map from the field name (`plaid_language` is `PLAID_LANGUAGE`). Because
the model uses aliases, tests construct it as `Settings(PSF_CONFIG_ROOT=tmp_path, PSF_NAME=...)`.
Document it in the README "Runtime Configuration" list, and in `k8s/base/backend/configmap.yaml` if
the cluster should set it.

## 2. UI override (only if editable at runtime)
In `src/statement_fetcher/app.py`, all of these must stay in sync:
- `AppContext.default_service_config`: capture the env default.
- `SERVICE_CONFIG_KEYS`: key to parser (`str`, `int`, `float`, `date.fromisoformat`). This is the whitelist
  that `_apply_service_overrides` and `_runtime_service_config` iterate.
- `ServiceConfigUpdateRequest`: optional field (accept `int | str | None` style for numerics).
- The `PUT /api/service/config` handler is generic over `SERVICE_CONFIG_KEYS`. It validates each value with
  the parser, persists it, and treats an empty string as "clear the override and fall back to the env default".
  It needs no per-setting edit, but a bad parser makes it return 400.

Overrides are stored as strings in the `service_config` table and applied on startup and after each update.
Invalid persisted values are logged and skipped, not fatal.

## 3. Frontend
`frontend/src/pages/ServiceConfigPage.jsx`: add the field to the form, using the existing fields as the pattern.

## 4. Tests
Extend the service-config tests in `tests/test_app_link_flow.py` (GET shows default, PUT overrides,
empty PUT reverts). Then run the `verify` skill.
