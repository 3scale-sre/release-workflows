# Release workflows

Shared release orchestration and generated-source checks for 3scale SRE
repositories. `operator-release.yaml` and `generated-check.yaml` are used by
`marin3r` and `saas-operator`. Image-only release workflows are not implemented here.

## Operator contract

The consumer keeps thin merged-PR and manual-dispatch workflows. Call
`3scale-sre/release-workflows/.github/workflows/operator-release.yaml@<commit>`
with the same full commit SHA in `implementation_ref`; that input checks out the
helper scripts from the pinned implementation, not from either repository's
moving `main` branch.

Inputs:

| Input | Meaning |
| --- | --- |
| `package` | `marin3r` or `saas-operator` |
| `mode` | `alpha`, `stable-patch`, or `stable-minor` |
| `implementation_ref` | Same full commit SHA as the reusable workflow reference |
| `version_override` | Optional exact stable `X.Y.Z`; never accepted for alpha |
| `dry_run` | Inspect the next version and unfinished release without publishing |

Pass `BUMP_TOKEN`, `REGISTRY_USER`, and `REGISTRY_PASSWORD` explicitly.
`BUMP_TOKEN` must authenticate as `3scale-robot`; commits and pushes are unsigned
and use HTTPS. The default `GITHUB_TOKEN` is not the robot identity.

The shared repository must be **public** for public consumer repositories to call
its reusable workflow. This repository does not need the consumers' secrets
configured locally; secrets are passed by the caller for that job.

### State and publication

Each consumer has its own protected `catalog` branch. Terraform initially copies
`main` to preserve the historical graph. The first publisher checkpoint cleans
that branch's checkout using a normal fast-forward commit; it does not rewrite
history, require a force push, or discard catalog entries.

The ownership boundary is:

| Location | Contents |
| --- | --- |
| `main` | Handwritten source, CRDs, generation templates, Make targets and the catalog Dockerfile; development `VERSION=0.0.0-dev` and matching checked-in Go defaults |
| `catalog` branch checkout | Only `catalog/`, generated `bundle/`, and `release-state.json` |
| Generated source snapshot commits | Pinned main source plus release-specific generated code, bundle/Dockerfile and catalog; retained for restart and immutable release/API tags |

Generated `bundle/`, `bundle.Dockerfile` and restored `catalog/` are ignored build
outputs on main, not stale checked-in release artifacts. The publisher explicitly
includes those outputs in generated source snapshots.

Source and catalog state use separate worktrees. Every state checkpoint retains
its generated source snapshot as a commit parent, so fresh clones and garbage
collection cannot lose an unfinished release. The snapshot is reachable from the
catalog history but is **not** the catalog branch's checked-out tree. Metadata
records both the resumable `worktree` snapshot and final tagged `snapshot`.

Before removing the bootstrap checkout's source files, the publisher records its
last released Makefile VERSION as the metadata `baseline`. Allocation then uses
that baseline and the release ledger, never main's development version.
No generated release pull requests or independent catalog-push workflows remain.

One per-consumer job lock covers the entire publication. `queue: max` preserves
pending human stable requests rather than allowing later alpha requests to
replace them. Checkout/version resolution happens after acquiring the lock.
Queued alpha events build current `main`; duplicate events for the same source
coalesce without dropping the newest source revision.

Publication proceeds through durable checkpoints:

1. Reserve a previously unused version and exact source commit on `catalog`.
2. Generate the release source/bundle and run the consumer's unit and e2e checks.
3. Build and push the immutable versioned operator image.
4. Generate the bundle with the operator **digest**, validate, then push it.
5. Render the bundle **digest** into the accumulated catalog and validate it.
6. Build and push the immutable versioned catalog image.
7. Tag the generated release snapshot and publish a GitHub prerelease (alpha) or
   stable release. Stable also gets `api/vX.Y.Z`.
8. Copy the catalog by digest to `:latest`, verify the pointer, and mark the
   release published.

The only mutable registry tag in this flow is `catalog:latest`. Existing versioned
images are never rebuilt or overwritten. A failed registry/API request fails the
job; it is not interpreted as an absent artifact or a completed release. Legacy
unmerged releases may have orphan images, so alpha allocation also skips versions
already occupied in the registry.

The release tag targets the separate generated source snapshot, **not** the
artifact-only catalog branch tip or a later merge commit on `main`. Release
metadata and GitHub release notes record the exact main source commit and image digests.
Stable is a new versioned build from pinned main source, not a claim of
digest-identical promotion from staging.
Stable bundles enter both the alpha and stable catalog channels. Existing OLM
subscriptions continue to install alpha automatically in staging and require
manual InstallPlan approval in production.

### Recovery

Re-run the failed caller job. An unfinished reservation with published artifacts
is resumed with the same source and version, even if main has advanced. Each image
already present under that reservation is reused; recorded digests must match.
Source/bundle snapshots are persisted before publication, so a restart never
replaces an artifact with newly generated content.

A different queued request first finishes the pending release, then publishes its
own source/mode as needed. A failed alpha with **no published images** can instead
be superseded automatically by corrected main. Its version remains consumed and
the abandonment reason is committed to catalog history. Stable intent is never
automatically abandoned. Re-running a completed workflow request is a no-op.

For a permanent source failure after image publication, use the reviewed helper
from a clean consumer checkout with the robot's credentials and no publisher
running:

```sh
python3 /path/to/release-workflows/scripts/operator_release.py \
  --source "$PWD" --state-dir ../catalog-recovery \
  --package marin3r --mode alpha --request-id recovery \
  --abandon-version 0.13.6-alpha.5 \
  --abandon-reason 'Approved recovery: reserved source fails bundle generation'
```

Set `GITHUB_REPOSITORY` to the consumer and `GH_TOKEN` to the robot credential;
registry credentials are required for private image checks. Substitute the exact
pending version/package. The operation restores the previous catalog graph and
bundle and records a terminal `abandoned` state without deleting artifacts or reusing the
version. It refuses to abandon a version with a Git/API tag or a catalog already
exposed through latest. Trigger the corrected source release afterward.
A mismatched tag/digest is an integrity error, not permission to overwrite.

`dry_run` does not publish or advance the branch. If a release is unfinished, its
reservation is displayed alongside the next requested version.

### Consumer Make stages

The publisher supplies `VERSION` and `CHANNEL=alpha|stable` to every stage:

- `release-prepare`: run `verify-generated` at the development identity, then
  generate and verify the explicitly allocated release version.
- `release-check`: unit and e2e gates for the generated release.
- `release-operator-build`, `release-operator-push`.
- `release-bundle`: regenerate with `IMG=<operator>@sha256:...`; stable metadata
  includes both `alpha,stable` channels.
- `release-bundle-validate`, `release-bundle-build`, `release-bundle-push`.
- `release-catalog`: append `BUNDLE_IMGS=<bundle>@sha256:...` and validate.
- `release-catalog-build`, `release-catalog-push`.

The shared publisher, not a consumer target, advances `catalog:latest`.

## Required generated-source check

Consumers call
`3scale-sre/release-workflows/.github/workflows/generated-check.yaml@<commit>`
from a job named `generated`, with the **same full 40-character commit SHA** in
the required `implementation_ref` input. The reusable job is named `check`, so
configure the consumer's required PR check as `generated / check` after confirming
that context in its first run. Run the caller on every `pull_request` to the
protected branch, without path filters or actor exclusions, including Dependabot
PRs. The shared repository must be public.

This workflow requests only `contents: read`, accepts no secrets, and needs no
robot or registry credentials. The caller must allow `contents: read` and must
not pass `secrets: inherit`. It uses the normal `pull_request` checkout (including
the PR merge revision), not `pull_request_target`; both the consumer under
`operator/` and the SHA-pinned helper under `release-tools/` are checked out with
`persist-credentials: false`. Go is selected from the consumer's `go.mod`.

The consumer owns these local Make targets; neither target fetches shared
workflow code at Make runtime:

- `update-generated` deterministically regenerates **all tracked source-derived
  outputs** at the fixed development identity `VERSION=0.0.0-dev`, regardless of
  a caller's version override. This includes generated Go, vendored code when
  applicable, embedded assets and tracked manifests. Do not generate bundle,
  catalog or release-only version substitutions in this target.
- `verify-generated` runs `update-generated`, then fails for tracked differences
  from `HEAD` (including staged changes) or new nonignored untracked generated
  files. Ignored build/tool caches are not generated-source changes. Keep this
  target usable directly from a local checkout.

The shared helper runs `make verify-generated`. A failed generator or verifier
remains a failed job, even when it leaves no changes or repair artifact creation
succeeds. It also rejects a nonempty final diff if the consumer target accidentally
returns success. After generation, including failure, it constructs a binary
`repair.patch` against `HEAD` using a temporary Git index. Tracked edits,
deletions and nonignored new files are included; the real index is not modified
by patch construction.

On failure, download the **generated-source-repair** artifact from the Actions
run and extract `repair.patch`. In a clean checkout of the checked revision:

```sh
git apply /path/to/repair.patch
make update-generated
```

Review and commit the resulting source changes, then run `make verify-generated`
from the clean committed checkout. A generation failure can leave only a partial
repair (or an empty patch); fix the underlying error and rerun generation rather
than treating artifact availability as a successful check. For local regeneration
without downloading an artifact, run `make update-generated`, commit the results,
then run `make verify-generated`.

Dependabot maintains module files and vendored Go dependencies, not project-specific
generators. A dependency PR that changes generated output needs a reviewed repair
commit; this check never pushes one automatically. Include `[dependabot skip]` in
that commit's message if Dependabot should be allowed to overwrite it on a later
update, then regenerate again after that update.

## Initial rollout

1. Publish and verify the shared implementation; make this repository public
   before any public consumer calls it.
2. Quiesce legacy operator release publishers, including open generated release
   PRs and queued/running publication jobs. Do not merge unrelated source changes
   between catalog bootstrap and consumer cutover.
3. Merge **and apply** the platform change creating both `catalog` branches.
   Verify their historical graphs are present and only `3scale-robot` can push;
   disallow force pushes and deletion. Do not require PRs or Tide checks there.
4. If alpha workflows were disabled during bootstrap, re-enable the canary's
   alpha workflow immediately before merging its pinned consumer migration,
   with no unrelated source merges in between. The merge must produce an alpha
   visible through the staging subscription and an artifact-only catalog checkout.
   Exercise failure recovery and perform a stable dispatch only when an actual
   stable release is authorized.
5. Activate the second consumer after that canary succeeds.

Do not apply the branch bootstrap after removing catalog sources from main. Do
not add a separate catalog-branch push publisher: it would create another writer
outside the publication lock.

## Verification

Run `python3 -m unittest discover -s tests -v`. The suite uses local Git remotes
and isolated registry fixtures to exercise publication order, exact source
reservation, immutable image recovery, channel/version transitions and errors.
It also applies generated-source repair patches to real Git checkouts, covering
binary/new/deleted files, staged changes, index preservation and failed generators.
No live registry credentials or Kubernetes cluster are required.
