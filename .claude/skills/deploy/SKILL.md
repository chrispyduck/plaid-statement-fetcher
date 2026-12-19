---
name: deploy
description: Deploy Statement Fetcher to the production cluster (push main, wait for image publish, rollout restart). Only when the user explicitly asks to deploy or ship to prod.
disable-model-invocation: true
---

# Deploy to production

Pushing to `main` and restarting production pods are outward-facing and hard to undo. Confirm with the
user before each of steps 2 and 5, even if they approved a deploy earlier. Approval for one change is
not standing approval.

1. **Verify**: run the `verify` skill. Don't deploy with failing checks.
2. **Push** `main` (create a branch and PR instead if the user wants review). Check `git status` first
   and push only commits the user expects.
3. **Wait for the image**: the `Publish Artifacts` workflow builds and pushes
   `ghcr.io/chrispyduck/plaid-statement-fetcher-{backend,frontend}:main` (arm64 and amd64).
   ```bash
   gh run list --workflow "Publish Artifacts" --limit 3
   gh run watch <run-id> --exit-status
   ```
4. **Check for running jobs** so a restart doesn't kill a sync mid-download. Use the `inspect-production`
   skill, query `sync_jobs WHERE status = 'running'`, and wait or ask the user if there is one. A killed job
   stays `running` in the DB, and since `has_running_job` then blocks the scheduler, it has to be cleaned up by hand.
5. **Roll out** (images use `imagePullPolicy: Always`, so a restart pulls the new `:main`):
   ```bash
   kubectl -n apps rollout restart deploy/statement-fetcher-backend deploy/statement-fetcher-frontend
   kubectl -n apps rollout status deploy/statement-fetcher-backend
   kubectl -n apps rollout status deploy/statement-fetcher-frontend
   ```
   Restart only the deployment that changed if the diff only touches one side. If only `k8s/` manifests changed,
   the cluster consumes them from the separate `k8s-apps` repo (`kustomizations/statement-downloader/`, which
   references `k8s/base?ref=main`), so check whether Flux reconciles on its own.
6. **Confirm**: `kubectl -n apps logs deploy/statement-fetcher-backend --tail=50` shows "App startup" and
   "Scheduler enabled", and `/healthz` is OK. If startup fails, `kubectl -n apps rollout undo deploy/...`
   restores the previous ReplicaSet. Note that `:main` is a moving tag, and `:sha-<short>` tags exist to pin an older build.

Schema changes are applied by the new pod on startup (`_initialize_database`). Before deploying one, see `storage-schema-change`.
