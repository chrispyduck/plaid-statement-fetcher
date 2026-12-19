---
name: release
description: Cut a versioned release of Statement Fetcher by tagging vX.Y.Z, which triggers the Release workflow (versioned and latest images, rendered manifests, GitHub release). Only when the user explicitly asks to release or tag.
disable-model-invocation: true
---

# Cut a release

Tagging publishes images (`:vX.Y.Z` and `:latest`) to GHCR and creates a public-facing GitHub release.
Confirm the version number and that the user wants this before pushing the tag.

1. Be on an up-to-date `main` with a clean tree: `git status`, `git fetch && git status -sb`. Run the `verify` skill.
2. Pick the next version from the existing tags (`git tag --sort=-v:refspec | head`). `pyproject.toml`
   and `frontend/package.json` say `0.1.0` and the FastAPI app title version is `0.1.0` in `app.py`. They
   are not tied to the tags automatically. Ask the user whether to bump them.
3. Tag and push (this triggers the workflow):
   ```bash
   git tag vX.Y.Z
   git push origin vX.Y.Z
   ```
4. Watch it: `gh run list --workflow Release --limit 3`, then `gh run watch <id> --exit-status`.
   The release gets `k8s-manifests-<tag>.yaml`, `k8s-base-<tag>.tar.gz`, `checksums-<tag>.txt` and
   auto-generated notes.
5. Consumers pin with `?ref=vX.Y.Z` and `newTag: vX.Y.Z` (see `k8s/examples/http-reference/kustomization.yaml`).
   The production cluster currently tracks `main`. Moving it to a tag is a change in the `k8s-apps` repo, not here.
