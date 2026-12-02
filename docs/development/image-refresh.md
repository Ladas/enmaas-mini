# Quay image digest refresh

The **Quay image digest refresh** workflow runs daily at 06:23 UTC and through **Actions → Quay image digest refresh → Run workflow** (select `main`). Refresh runs only in `redhat-et/enmaas-mini` on `refs/heads/main`. Runs are serialized and update one aggregate PR from `automation/quay-image-digests` to `main`; there is no auto-merge. A no-op scan creates no new PR or commit. The publisher reconciles an existing automation PR with the current diff, including closing it when no changes remain.

A separate checkout of `redhat-et/enmaas-helm` at `main` lives in `_image-catalog`. The catalog is `_image-catalog/charts/enmaas/values.yaml`; its revision is `git -C _image-catalog rev-parse HEAD`. It is never included in the PR.

The updater discovers Quay image repositories from Helm main’s values catalog and resolves each repository’s `main` tag to an immutable `sha256:` image digest. It skips migration images and other registries. It updates matching full image references across tracked UTF-8 files, along with chart digest pins where present. Tag-only YAML definitions receive a digest pin. Digest scalars using YAML anchors are rejected before any file writes; use independent explicit pins for these assets. Companion source revisions are updated only for the installer map supported by the updater. New repositories must first enter the Helm catalog; this is not a general registry or dependency updater.

An image digest identifies registry image content; it is **not a Git commit SHA**. OCI metadata can identify a source repository and source revision. Those source revisions and the catalog Git revision are provenance information, not interchangeable with image digests. Review the Markdown report for resolved images, revisions, changes, and skips.

The report is written to `$RUNNER_TEMP/image-refresh-report.md`, copied to the workflow job summary, and used as the PR body. It is not committed. Before publication, the `assets` step generates a multiline `git ls-files` output and passes it as the publisher’s `add-paths`. Every tracked asset, including newly tracked root files, is covered automatically. The untracked `_image-catalog` checkout and temporary reports are excluded, including on no-op runs; the publisher still runs to reconcile an existing PR.

## Detection and validation

Daily/manual refresh detects newly published `main` images and proposes digest changes; it does not prove runtime compatibility or deploy anything. Review the report and diff, approve required CI runs, and run the applicable deployment/integration checks before merging. The separate read-only test job runs on PRs targeting `main` and pushes to `main`:

```sh
python3 -m unittest discover -s tests/ci -p 'test_*.py'
```

For a local preview, install Python 3, PyYAML, and skopeo (on Ubuntu: `sudo apt-get install python3-yaml skopeo`), then run:

```sh
python3 scripts/ci/update_images.py \
  --catalog CATALOG_PATH \
  --catalog-revision CATALOG_GIT_SHA \
  --report /tmp/image-refresh-report.md
```

Use the catalog path and checked-out catalog revision described above. The default is a dry run; add `--apply` to update tracked repository files. Reports remain outside the repository.

## Repository setup and permissions

Enable GitHub Actions and permit the pinned `actions/checkout` and `peter-evans/create-pull-request` actions. The publisher is pinned to [create-pull-request v7.0.8](https://github.com/peter-evans/create-pull-request/releases/tag/v7.0.8), commit `271a8d0340265f705b14b6d32b9829c1cb33d45e` (verified against the official GitHub tag API).

The refresh job requests `contents: write` and `pull-requests: write`; tests receive only `contents: read`. All checkouts disable credential persistence. The repository secret `IMAGE_UPDATE_TOKEN` is passed only to the PR publisher, falling back to `github.token` when workflow files are unchanged. It is required when the updater changes `.github/workflows/`: the built-in token cannot publish workflow-file changes. A preflight checks the workflow diff before publishing and fails with setup instructions if the secret is absent. Only a boolean indicating whether the secret is configured reaches the preflight; its value never reaches the scanner or checkout steps. With the built-in token, enable **Settings → Actions → General → Workflow permissions → Allow GitHub Actions to create and approve pull requests**, subject to organization policy. This workflow never approves or merges PRs. See [GitHub repository Actions settings](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository).

As documented by GitHub in December 2026, `GITHUB_TOKEN`-created or updated PRs can trigger `opened`, `synchronize`, and `reopened` PR workflow runs in an approval-required state. A maintainer with write access selects **Approve workflows to run**. Pushes made with that token generally do not trigger new push workflows. To avoid this token-specific PR approval requirement, configure `IMAGE_UPDATE_TOKEN` with a suitably authorized, maintained personal access token (PAT); repository policies still apply. GitHub App installation tokens expire quickly, so storing one as a static secret is not a durable setup. An App-based approach requires external token rotation or per-run token generation; this workflow does not implement App token generation. See [GitHub’s current token trigger rules](https://docs.github.com/en/actions/concepts/security/github_token).

The publisher credential needs repository contents and pull-request write access. Because matching references may occur in `.github/workflows`, updating those files also requires permission to modify workflows: for a classic PAT, include the `workflow` scope alongside repository access; for a fine-grained PAT or GitHub App, grant the applicable Workflows write permission. Configure this token before a refresh that changes workflow pins. In enmaas-mini, Praxis image refreshes also update workflow references, so those refreshes require it. Keep the PAT valid and rotate it before expiry, or provide external rotation for a short-lived token. The preflight checks presence, not validity or scopes; the publisher will reject an expired or insufficiently scoped credential. Do not give that token to the scanner or checkout steps.
