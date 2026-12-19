# Statement Fetcher

Statement Fetcher is a split web application for linking accounts with Plaid and downloading statement PDFs.

- Backend: FastAPI + SQLite state store
- Frontend: React SPA (Material UI)
- Deployment target: Kubernetes (frontend/backend split)
- Container publication target: GitHub Container Registry (GHCR)

## Architecture

- Frontend service:
  - Serves SPA pages (Home, Account Details, Sync Progress, Service Config)
  - Calls backend over relative `/api` routes
- Backend service:
  - Plaid link token creation + exchange
  - Linked account and alias management
  - Statement refresh and sync jobs (manual or scheduled) + detailed event logs
  - Reauthentication (`ITEM_LOGIN_REQUIRED`) detection and reconnect via Plaid Link update mode
  - Duplicate account merging when an institution is linked again
  - Runtime service configuration persistence

State is stored in `config/state.db` (SQLite) and PDFs in `config/output`.

### Refresh and sync

Plaid's Statements product only fetches statements once, at Link time, so two separate jobs are used:

- **Refresh** asks Plaid to check each institution for newly posted statements.
- **Sync** lists and downloads statements, skipping ones already downloaded.

When the backend runs via `serve`, a scheduler checks every 5 minutes. It starts a refresh every
`PSF_REFRESH_INTERVAL_HOURS` and a sync `PSF_FETCH_AFTER_REFRESH_HOURS` after each refresh completes,
since Plaid gives no completion signal. Either job can also be started manually from the Sync page.
An institution that needs reauthentication is flagged in the UI and does not stop other
institutions from syncing. Re-linking an institution creates new accounts that are merged into the
existing ones, keeping aliases, statements and events.

## Repository Layout

```text
.
├── Dockerfile                         # Backend image
├── frontend/
│   ├── Dockerfile                     # Frontend image
│   ├── nginx.conf
│   └── src/
├── k8s/
│   └── base/
│       ├── backend/
│       │   ├── deployment.yaml
│       │   ├── service.yaml
│       │   ├── configmap.yaml
│       │   ├── secret.example.yaml
│       │   ├── pvc.yaml
│       │   └── kustomization.yaml
│       ├── frontend/
│       │   ├── deployment.yaml
│       │   ├── service.yaml
│       │   └── kustomization.yaml
│       ├── ingress.yaml
│       └── kustomization.yaml
├── src/statement_fetcher/
└── .github/workflows/
    ├── pr-validation.yml
    ├── publish-artifacts.yml
    └── release.yml
```

## Runtime Configuration

Backend reads configuration from environment variables.

Required:
- `PLAID_CLIENT_ID`
- `PLAID_SECRET`

Core settings:
- `PLAID_ENV=sandbox|production`
- `PLAID_LANGUAGE=en-US`
- `PLAID_PRODUCTS=statements`
- `PLAID_COUNTRY_CODES=US`
- `PLAID_REDIRECT_URI=auto` or explicit callback URL
- `PSF_CONFIG_ROOT=/app/config`
- `PSF_ENCRYPTION_SECRET=your-long-random-secret`
- `PSF_RETRY_MAX_ATTEMPTS=5`
- `PSF_RETRY_BASE_DELAY_SECONDS=1`
- `PSF_RETRY_MAX_DELAY_SECONDS=30`
- `PSF_SYNC_MIN_INTERVAL_SECONDS=0.35` (minimum spacing between Plaid requests)
- `PSF_REFRESH_INTERVAL_HOURS=168` (how often the scheduler requests a refresh)
- `PSF_FETCH_AFTER_REFRESH_HOURS=24` (delay between a completed refresh and the scheduled sync)
- `PSF_STATEMENTS_START_DATE` / `PSF_STATEMENTS_END_DATE` (optional `YYYY-MM-DD` statement window; defaults to the last 730 days)

Notes:
- `PLAID_ENV` is a mode flag only; state path does not branch by env.
- `PSF_ENCRYPTION_SECRET` enables encryption at rest for access tokens. Keep it stable: if it is lost
  or changed, stored tokens can no longer be decrypted and institutions must be linked again.
- Credentials may alternatively be read from a `credentials.json` in the working directory (gitignored).
- Service configuration page can override selected non-secret settings at runtime.

## Local Development

### Backend

```bash
uv sync --dev
uv run statement-fetcher serve --env sandbox --host 127.0.0.1 --port 8765
```

### Frontend

```bash
cd frontend
npm ci
npm run dev
```

Use `frontend/.env.example` to create local env overrides if needed.

## Docker

### Backend image

```bash
docker build -t statement-fetcher-backend:local -f Dockerfile .
```

Run:

```bash
docker run --rm -p 8765:8765 \
  -e PLAID_ENV=production \
  -e PLAID_CLIENT_ID=... \
  -e PLAID_SECRET=... \
  -v $(pwd)/config:/app/config \
  statement-fetcher-backend:local
```

### Frontend image

```bash
docker build -t statement-fetcher-frontend:local -f frontend/Dockerfile frontend
```

Run:

```bash
docker run --rm -p 8080:8080 statement-fetcher-frontend:local
```

## Kubernetes Deployment

The base uses split components with distinct labels:
- `app.kubernetes.io/component=backend`
- `app.kubernetes.io/component=frontend`

Ingress routes:
- `/api`, `/healthz`, `/plaid` -> backend service
- `/` -> frontend service

### 1. Configure secrets

Create backend secret from template:

```bash
cp k8s/base/backend/secret.example.yaml /tmp/statement-fetcher-secret.yaml
# edit PLAID_CLIENT_ID and PLAID_SECRET
kubectl apply -f /tmp/statement-fetcher-secret.yaml
```

### 2. Set image references

Update image fields in:
- `k8s/base/backend/deployment.yaml`
- `k8s/base/frontend/deployment.yaml`

### 3. Deploy

```bash
kubectl apply -k k8s/base
```

Remote HTTP reference example:

```bash
kubectl apply -k k8s/examples/http-reference
```

This example uses an HTTPS GitHub reference to consume the stack and is defined in:
- `k8s/examples/http-reference/kustomization.yaml`

The example also generates `statement-fetcher-backend-secrets` via `secretGenerator`.
Replace placeholder values for:
- `PLAID_CLIENT_ID`
- `PLAID_SECRET`
- `PSF_ENCRYPTION_SECRET`

### 4. Verify

```bash
kubectl get deploy,svc,ingress
kubectl rollout status deploy/statement-fetcher-backend
kubectl rollout status deploy/statement-fetcher-frontend
```

## GitHub Publication and Release

Workflows:
- `PR Validation` (`.github/workflows/pr-validation.yml`)
  - Backend lint/tests
  - Frontend build
  - Backend/frontend container build (no push)
  - Kustomize render check
- `Publish Artifacts` (`.github/workflows/publish-artifacts.yml`)
  - On `main` pushes, publishes backend/frontend images to GHCR
  - Uploads rendered Kubernetes manifests as workflow artifact
- `Release` (`.github/workflows/release.yml`)
  - On `v*` tags, publishes versioned + latest images
  - Creates GitHub release with:
    - rendered manifest bundle
    - k8s base tarball
    - checksums

### Required GitHub permissions/secrets

- `GITHUB_TOKEN` with package write permission (workflow permissions already set)
- No extra registry secret is needed for GHCR in the same repo/org when using `GITHUB_TOKEN`

### Release process

```bash
git tag v0.1.0
git push origin v0.1.0
```

This triggers the `Release` workflow.

## Using the Service

1. Open frontend URL.
2. Link an institution from the Home page via "Link via Plaid".
3. Manage aliases or remove accounts on Account Details page.
4. Start a refresh or sync from the Sync page and watch logs (or let the scheduler do it).
5. If an account shows that it needs reauthentication, use its reconnect action to re-run Plaid Link.
6. Adjust non-secret runtime options in Service Configuration page.

### CLI

```bash
uv run statement-fetcher status
uv run statement-fetcher link list
uv run statement-fetcher fetch --dry-run [--since YYYY-MM-DD] [--account-id ID] [--max-downloads N]
```

## Security and Production Notes

- Access tokens are encrypted in SQLite when `PSF_ENCRYPTION_SECRET` is set, and stored in plaintext
  otherwise. Always set it in production. Downloaded PDFs are not encrypted.
- Run backend PVC on encrypted storage class for production.
- Restrict ingress host/TLS to real domain and managed certs.
- Consider network policies limiting frontend<->backend and egress to Plaid only.
- Consider external secret manager integration for Plaid credentials.
