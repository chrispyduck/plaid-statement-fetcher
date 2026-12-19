---
name: verify
description: Run the same checks CI runs (ruff, pytest, frontend build, optionally kustomize render and docker builds) before declaring a change done in this repo. Use after any code, frontend, k8s or Dockerfile change.
---

# Verify a change

Run only what the change touches, but always the backend pair if any Python changed.

1. **Backend** (any change under `src/`, `tests/`, `pyproject.toml`):
   ```bash
   uv run ruff check .
   uv run pytest
   ```
   Fix lint with `uv run ruff check . --fix` for import ordering and similar. There is no formatter
   gate in CI, so don't reformat unrelated code.
2. **Frontend** (any change under `frontend/`): `cd frontend && npm ci && npm run build`. This is
   the only frontend check; there is no lint or test runner. If the change affects behavior, say it
   was not exercised in a browser unless you actually ran it (`npm run dev` plus a backend with
   `--env sandbox`).
3. **Kubernetes** (any change under `k8s/`): `kubectl kustomize k8s/base > /dev/null` must succeed
   and produce output. For the remote example, don't try to render it locally because it fetches from GitHub.
4. **Docker** (Dockerfile or dependency changes): `docker build -f Dockerfile .` and
   `docker build -f frontend/Dockerfile frontend`. Say so if docker isn't available and skip.
5. **Workflows** (`.github/workflows/`): `docker run --rm -v "$PWD":/repo -w /repo rhysd/actionlint:latest`.

Report the actual results, including failures. If you changed behavior in `sync.py`, `storage.py` or
`app.py`, confirm there is a test covering it and add one if not (see CLAUDE.md for the test style).
