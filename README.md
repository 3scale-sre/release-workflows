# Release workflows

Shared image publication, base-image bump, promotion reconciliation, operator
release, and generated-source checks for 3scale SRE repositories. These workflows
and scripts do not deploy workloads; the operator/catalog lane remains separate.

## Image-only contract

`image-release.yaml` publishes immutable image candidates. `base-image-bump.yaml`
proposes source-recipe input updates. Consumers retain their Dockerfiles, local
build/test targets, capability-specific checks, and small pin adapters. Neither
workflow accepts a deployment environment or creates a GitOps promotion PR.

Call each reusable workflow at a full 40-character commit SHA and pass that exact
SHA as `implementation_ref`. Helpers are checked out separately at that SHA.
The workflow validates the input's SHA format, not equality with the caller's
`uses:` reference; maintain both pins together during reviewed caller updates.
Do not fetch a moving helper script or copy shared scripts into consumers.
The shared repository must be public for public consumers.

### Recipe

Keep one version 1 JSON recipe in the producer repository. Its common envelope is:

| Field | Contract |
| --- | --- |
| `schema_version` | Integer `1` |
| `producer` | Stable lowercase token; one publisher workflow owns its candidate namespace |
| `source_paths` | Nonempty list of actual build-input files/directories or POSIX globs |
| `images` | Required output list for publication; an image has the fields below |
| `updates` | Base-update entries, selected by exact `id` |

Literal source directories include descendants. In globs, `*` matches one path
segment and `**` matches recursively. Include application code, compiler/module
locks, base-pin files, `.github/workflows` **publication caller**, and build/check
adapters. Do not select every repository file if deployment pins live beside the
producer. Recipe bytes, Dockerfiles, context `.dockerignore`, and
Dockerfile-specific ignore files are automatic inputs.

Each image declares:

| Field | Contract |
| --- | --- |
| `variant` | Unique lowercase token, such as `apicast` or `soyuz-ci` |
| `repository` | Full registry/repository; autossl is `quay.io/3scale/autossl`, not an inferred organization namespace |
| `context`, `dockerfile`, optional `target` | Repository-relative build inputs and optional production stage |
| `platforms` | Explicit Linux platform list |
| `build_args` | String build arguments |
| `base_inputs` | Build-argument-name to full digest-pinned image reference; cannot overlap `build_args` |
| `checks` | Nonempty list of command argv arrays; no implicit shell interpolation |
| `ownership` | Nonempty `runtime_profile`, `owner`, and `update_sources` list |

Record builder/runtime/donor provenance through named `base_inputs`; identify
compiler, modules, copied binaries, and language dependency update sources in
ownership and their source locks. Architecture support is explicit, not inferred
from an image name. Scratch/distroless static Go runtimes do not acquire UBI
runtime libraries or unused-library respin requirements. OS-dependent runtimes
use their approved Red Hat profile; metadata-only bundles remain OS-less.
Platform comparison uses containerd architecture/default-variant normalization:
for example, `linux/arm64/v8` and `linux/arm64` denote one required platform,
not two outputs. Aliased duplicates in a recipe are rejected.

Checks run against the **loaded candidate**, once per declared platform, with
`IMAGE_REF`, `SOURCE_SHA`, `VARIANT`, `PLATFORM`, and absolute `RECIPE_PATH`.
Use an argv command such as a local executable or Make target. When a shell is
necessary, declare it explicitly as `["sh", "-c", "..."]`.
Check the production artifact's real runtime behavior; a successful Docker build
or version print alone is not functional acceptance. Check adapters must not
rebuild/retag the candidate or modify tracked/nonignored source files.
Local build caches must be ignored and excluded from the Docker context.

### Image workflow inputs and identity

| Input | Meaning |
| --- | --- |
| `implementation_ref` | Same full SHA as the reusable workflow reference |
| `recipe` | Repository-relative recipe path |
| `source_sha` | Exact main push/dispatch event SHA |
| `change_base_sha` | Push event `before` SHA; full comparison history must exist |
| `force_rebuild` | Explicit main-bound dispatch only; allows an intentional respin with no comparison SHA |
| `dry_run` | Inspect candidate state without building or publishing |

Trigger on main pushes and manual dispatch, not PRs or tags. Supply
`source_sha: ${{ github.sha }}`, `change_base_sha: ${{ github.event.before || '' }}`,
and `force_rebuild: ${{ github.event_name == 'workflow_dispatch' }}`.
The exact source SHA is retained after acquiring the publication lock; this
differs deliberately from the operator lane's current-main coalescing.

The workflow requests `contents: read` and accepts only explicit `REGISTRY_USER`,
`REGISTRY_PASSWORD`, and optional `BASE_PULL_CONFIG` secrets. The latter is Docker
config JSON for separately scoped private-base read access. Do not pass
`BUMP_TOKEN`, AWS credentials, or `secrets: inherit` to image publication. PR checks
remain separate, read-only workflows without these credentials.

Relevant-input detection runs before registry login or Docker setup. An
unrelated deployment-pin-only merge returns `unchanged`; a mixed merge containing
real build inputs still publishes. Missing comparison history is an error, not
an unchanged result. This prevents producer/consumer self-update loops without
excluding robot-authored source updates.

The canonical tag is:

```text
<variant>-ci-<caller-workflow-run-number>-<source-sha12>
```

Same-run retries retain the tag; `run_attempt` is excluded. A new dispatch gets
a new build number. Discovery must filter one producer/variant family and order
the numeric build number, never SHA, lexical tag order, or creation time.
Workflow replacement/renumbering requires an explicit tag-family transition.
Existing producers and old-tag pollers are not switched by installing this
foundation; change each producer and its discovery contract together.

The queued per-repository publication lock covers every output and uses
[`queue: max`](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
GitHub permits up to 100 pending jobs in that group and cancels overflow.
Do not duplicate this group in the caller, and do not assign two repositories
ownership of the same candidate namespace: the lock is not organization-wide
or a registry-side create-if-absent operation.

Before any build, the publisher inspects every expected tag. Matching source,
producer/variant, run/build, recipe, base inputs, implementation, and runnable
platform metadata permit reuse of the existing digest. Missing/conflicting
provenance fails without overwrite. Registry denial/outage is not image absence.
Missing outputs are built with Buildx into Docker's containerd image store,
checked, then pushed from that store without a second build. QEMU enables
foreign-platform checks in the reusable workflow. This is not a claim of native
arm64 acceptance for a consumer.

Only a fully verified output set returns `status=published` and
`publication_complete=true`. Other successful statuses are `unchanged` and
`planned`. Outputs also include `source_sha`, numeric `build_id`, and
`images_json` with variant/repository/tag/digest/platforms, source/build identity,
base inputs, and implementation SHA. Partial failures fail the job; retry reuses
matching published outputs and repairs only the missing set. No release ledger,
legacy aliases, GitHub Release, or mutable `latest` tag is introduced.

For direct use, invoke `scripts/image_release.py --help`. `--check-inputs`
performs only source/input validation; `--dry-run` also reads registry state.
The checkout must be clean and at the requested SHA. Source changes during
build/check execution fail before publication.

### Base-bump recipe and adapter

Each `updates` entry supplies `id`, `stream`, a typed `selector`, repository-relative
executable `adapter`, and an exact nonempty `files` allowlist. The adapter runs
from the fetched target base, not a potentially stale caller checkout:

- `<adapter> read` emits `{"schema_version":1,"files":[...],"pins":{...}}`
  and must not mutate source.
- `<adapter> apply` receives `{"schema_version":1,"pins":{...}}` on stdin,
  applies exactly those selected values, and emits the same read-result shape.
- `adapter` is either a repository-relative executable (the contract above) or a
  shared adapter object: `{"shared": "recipe-base-inputs", "recipe": "<declared
  file>", "inputs": {"<pin>": "<INPUT_KEY>"}, "variant": "<optional>"}`. Shared
  adapters come from a finite allowlist next to this module, run with the shared
  interpreter, and receive only that narrow context, so a recipe cannot name
  arbitrary code. `recipe-base-inputs` edits `images[].base_inputs` in place, one
  line per changed input, selecting the image by `variant` when the recipe declares
  more than one, and refuses a pin that is not in its canonical form.
- `files` must equal the recipe allowlist. Pin IDs are lowercase tokens; values
  are full `registry/repository:tag@sha256:...` references. Every changed file,
  including ignored new files in the temporary adapter worktree, must be allowed.
- The adapter performs no GitHub API calls. Shared code owns Git and PR lifecycle.

Supported selectors are deliberately finite:

| `selector.type` | Configuration and selection |
| --- | --- |
| `product-supported-stream` | `repository`, `upstream_repo` (`owner/name`), supported `branch`, optional `pin` ID (default `base`); selects newer version/build tags only with matching upstream repository and commits contained in the supported branch, then considers a same-tag digest rebuild |
| `ubi-pair` | Optional `builder_pin` and `runtime_pin` IDs (defaults `builder`/`runtime`); approved same-major UBI9/UBI10 `ubi`/`ubi-minimal` repositories, both on the same major.minor tag; the IDs may be identical for one common base |
| `base-inputs` | `pins`: a nonempty list of `{pin, repository, mode, ...}` rules, each keyed to the repository already written in that pin. `mode: tag-line` with `line` (`1.26`) advances to the newest patch of that line and refreshes the digest of the pinned tag when no patch is newer (see `platforms`); `mode: floating-tag` with `tag` (`nonroot`) keeps its tag and refreshes only the digest, which is how runtime data moves without a compiler change. All changed pins become one proposal (`bump` or `refresh`); a line or tag change is a reviewed recipe edit, never an automatic decision. Optional `platforms` (`["linux/amd64", "linux/arm64"]`) narrows a same-tag digest refresh: the refresh only happens when one of those platforms' manifests moved, so a rebuilt index that only changes an unused platform (a Windows entry in a multi-platform base, say) does not rebuild and re-promote an identical image. Without `platforms`, any index change counts |

`update.stream` equals the supported product branch, the current UBI stream tag, the
`base-inputs` compiler line (or the floating tag when the selector has no `tag-line`
rule), or the pinned image tag.
UBI resolves current-stream digest fixes independently of a held newer-minor
proposal, choosing only streams present in both repositories. Major/profile
migrations are reviewed source changes, not automatic selector decisions.
Registry/GitHub uncertainty fails instead of inventing an allowed candidate.

Call `base-image-bump.yaml` on a schedule or manual dispatch with
`implementation_ref`, `recipe`, `update`, optional `base_branch` (default main),
and optional `dry_run`. Pass explicit `BUMP_TOKEN` authenticated as `3scale-robot`,
plus optional read-only `BASE_PULL_CONFIG`; no image-publication credentials are
needed. The reusable workflow has `contents: read`; the robot token authorizes
the same-repository push/PR. The source checkout retains that scoped Git
credential only for the job. A separate queued lock serializes base updates.

The recipe and adapter are loaded from freshly fetched base. A branch is stable
per producer/update, target base branch, proposal kind, and original stream.
Readable slugs are disambiguated by a hash of that complete identity tuple.
Only explicitly allowed changed paths are staged, including declared ignored
outputs; unrelated ignored caches remain untouched. Optional signing is
available through the standalone PR helper.
The robot-owned head branch is force-pushed when its content differs. The helper
ensures the PR exists whenever the desired branch differs from main, including
after a prior successful push followed by an API failure. Already-desired main is
a no-op, not an empty commit.

PR lookup uses explicit repository/base/head identity. Existing holds and human
labels are retained. The purpose label `automated/base-image-bump` and, for held
proposals, `do-not-merge/hold` must already exist. Supersession uses a body marker
hashing the full proposal identity plus robot author, repository/base, and
purpose. Only after confirming the replacement PR are eligible older PRs closed.
Human, held, and production-labeled PRs are excluded; branches are never deleted.

Workflow outputs are `status` (`noop`, `planned`, `updated`), `changed`,
`pr_number`, and `pr_url` for the first proposal. Direct
`scripts/base_image_bump.py --output PATH` reports every proposal and its
selected pins. `dry_run` discovers without branch/PR writes. The reusable
`scripts/pull_requests.py` CLI takes explicit identities and allowed files and
has no dependency on an Actions event; future Tekton callers can reuse it at the
same immutable helper pin.

For human-reviewed promotions, call the standalone helper with
`--no-purpose --no-supersede` (API: `purpose=None, supersede=False`).
This adds no purpose label and never closes another review, while retaining the
same signed/scoped Git and missing-PR recovery behavior. `--no-supersede` also
works with an explicit `--purpose`. Unlabeled supersession is rejected. Base-bump
callers retain their purpose label and scoped supersession by default. Mapped
promotion always uses the independent mode, since each target has one fixed head
branch that is updated in place.

### Consumer rollout

Installing these workflows does not migrate any current producer or Tide policy.
Keep existing required contexts until each caller's emitted context names have
been observed; explicitly require the new relevant checks before unattended
merging. Preserve normal source review, supported-stream gates, and human-gated
pro-saas/OLM delivery. Validate native architecture behavior and actual consumer
capabilities during onboarding. Do not count this foundation as a completed
application, base-profile, or central delivery migration.
Reconcile legacy unmarked bump PRs explicitly during each reviewed migration;
the shared helper does not guess their stream from a broad branch prefix.

## Promotion reconciliation

Consumers own the live `targets.json`: repositories, base/head branches, exact
files and selectors, accepted image names (including any legacy aliases),
annotation selectors, source/target relationships, labels and `tag_order`
(`none` or `semver`). With `semver` the candidate writer leaves a file untouched,
annotations included, unless the candidate tag sorts strictly above every pinned
block (`sort -V`): an equal or older tag is a no-op, so a poller cannot re-propose
the pinned release or downgrade it. This repository owns execution:

- A structured target declares every required annotation selector
  (`image-digest`, `image-build-date`, `image-url`, `image-upstream-commit-url`,
  `image-vcs-ref`) and may additionally declare the optional `image-base-image`
  selector. The optional one is written only when the target declares it and the
  candidate carries the value (`IMAGE_BASE_IMAGE`, the base images a shared
  producer recorded in `io.github.release-workflows.base-inputs`), so adding it
  never changes every mapping in the fleet at once.
- A mapping file entry declares `kind`: `structured` (an image block with `tag`,
  `name`, `pullSecretName`), `reference` (a JSON-patch array holding one full
  digest-pinned reference per field), `scalar` (a plain string field in a resource,
  such as a ConfigMap entry or a Deployment `image`), or `kustomize-image` (an
  `images:` entry in a Kustomization, selected as
  `.images[] | select(.name == "<image>")`; the writer maintains `newTag` and
  `digest` together, so a new tag never keeps the old digest). A `scalar` entry also
  declares `value`, either `tag` (written from `IMAGE_TAG`, semver ordering applies
  when the target says so) or `reference` (written from a digest-pinned
  `IMAGE_REFERENCE` and validated against `accepted_image_names`). This is how a
  centralized pin ConfigMap is updated without a per-consumer writer.
- `scripts/promotion_writer.py candidate` fetches the configured fresh base and
  changes only configured image fields and metadata.
- `scripts/promotion_writer.py promote` snapshots the explicitly selected source
  revision before fetching the target base, then copies only mapped image and
  annotation values. It requires `--source-environment`; it does not infer a
  production source or annotation namespace.
- `scripts/promotion_pr.py` adapts mounted author/signing credentials to
  `pull_requests.ensure_pull_request`. It owns no helper download logic.

All commands require `--mapping`, `--repository-dir`, `--environment` and
`--component`; promotion accepts `--source-revision` (default `HEAD`). The writers
write only the mapped image `tag` (or full digest reference) and metadata
annotations; image name and pull secret belong to the manifest and are only
validated against `accepted_image_names`.
Candidate inputs are `IMAGE_NAME` plus `IMAGE_TAG` for structured images or
`IMAGE_REFERENCE` for a digest-pinned scalar reference. Optional metadata inputs
are `IMAGE_DIGEST`, `IMAGE_BUILD_DATE`, `IMAGE_URL`, and
`IMAGE_UPSTREAM_COMMIT_URL`. Every configured path is subject to PR
reconciliation, so the caller must run it after every successful writer
invocation, including a no-op.

The PR adapter requires `--author-dir`, `--gpg-dir`, and `--title`. The author
directory contains `github_personal_access_token`, `github_username`, and
`github_email`. With `--sign true` (default), the GPG directory contains
`gpg_signing_key_secret` (base64), `gpg_signing_key_passphrase`, and
`gpg_signing_key_id`. Temporary signing material is outside the source checkout
and removed afterward. `--body` defaults to `PR_BODY`; `--hold` defaults to `no`.
Use `--sign false` only when signing is intentionally disabled by the caller.

The mapping is version 1 and every target declares `accepted_image_names`
(including `image_name`) and `tag_order`. See
[`tests/fixtures/promotion`](tests/fixtures/promotion) for a synthetic mapping
covering structured, full-reference, JSON-patch, multi-file and source-promotion
shapes. Selectors are finite literal object paths or supported JSON-patch
selectors, not arbitrary yq programs. No repository, branch, environment,
directory, legacy image alias, or annotation namespace is hardcoded in execution.

Consumers must fetch the entire public helper checkout at a reviewed full
40-character commit SHA, not `main`, and invoke its scripts. Keep one pin source
for their Tasks and CI. The runtime needs Python 3.12, Git, Mike Farah yq v4,
kubectl/Kustomize, and `gh`; signing also needs GPG. Consumers retain only
runtime wiring, their live mapping, and integration checks against their actual
manifests. Shared tests do not read a sibling consumer checkout.

### Suspended targets

A target MAY declare `"suspended": true`. The field is optional and defaults to
`false`; it must be a JSON boolean, so `"true"`, `1` and `"yes"` are config
errors rather than "enabled". While it is set, the PR adapter publishes nothing
for that target: no stage, commit, push, or pull request. It reports
`{"status": "suspended", "head": ..., "held_pull_requests": [...]}` and exits 0,
so the TaskRun stays green and the state is visible where the poller ran. Every
open robot pull request for that head/base receives `do-not-merge/hold`; none is
closed or rewritten, so a review opened before the suspension keeps its diff,
and none can merge while the target is suspended.

This is the rollback lever. Suspending a target, then moving the human image pin,
stops discovery from re-proposing the reverted-away candidate; deleting the field
resumes promotion. Do not pause a poller with CronJob `spec.suspend`: that value
is not recorded in git and the next sync of the owning application restores the
manifest.

The mapping is the live configuration, so the pause takes effect when the
consumer's ConfigMap carrying it is synced. Suspend first and let one poller run
report `suspended` before moving the pin: a run that started before the sync
still publishes, and an unattended merge path will take that proposal.
Suspension applies to candidate and production publication for that target key;
it does not block a human-authored pin change.

Run the behavioral suite with `python3 -m unittest discover -s tests -v`.
The shared runtime smoke uses public Soyuz and local bare Git/fake GitHub,
without network, cluster access, registry writes, or credentials:

```sh
python3 tests/smoke_promotion.py --scratch /path/to/throwaway/promotion-smoke
```

Its default mapping is synthetic. A consumer can provide `--mapping`, `--task`,
`--ref-file`, `--helper-repository` and target-role options to run the same
scenarios through every step of its actual Tekton PR Task, including the pinned
helper checkout. Scenarios cover recovery after push/failed PR creation, exact
multi-file Git trees, no-op main, held/labeled reviews, signed commits,
and rejection of edits outside the configured paths.

## Operator contract

The consumer keeps thin merged-PR and manual-dispatch workflows. Call
`3scale-sre/release-workflows/.github/workflows/operator-release.yaml@<commit>`
with the same full commit SHA in `implementation_ref`; that input checks out the
helper scripts from the pinned implementation, not from either repository's
moving `main` branch.

Inputs:

| Input | Meaning |
| --- | --- |
| `package` | `marin3r`, `saas-operator`, or `prometheus-exporter-operator` |
| `mode` | `alpha`, `stable-patch`, or `stable-minor` |
| `implementation_ref` | Same full commit SHA as the reusable workflow reference |
| `version_override` | Optional exact stable `X.Y.Z`; never accepted for alpha |
| `dry_run` | Inspect the next version, a pending release, or a base-only catalog respin without publishing |

Pass `BUMP_TOKEN`, `REGISTRY_USER`, and `REGISTRY_PASSWORD` explicitly.
`BUMP_TOKEN` must authenticate as `3scale-robot`; commits and pushes are unsigned
and use HTTPS. The default `GITHUB_TOKEN` is not the robot identity.

A consumer whose catalog image is built `FROM` a Red Hat product base
(`registry.redhat.io/openshift4/ose-operator-registry`) also passes
`REGISTRY_REDHAT_USER` and `REGISTRY_REDHAT_PASSWORD`: a read-only credential kept
apart from the Quay push pair and from the clusters' own pull secret. Both logins are
podman logins into the same auth file, so the catalog build sees the push credential
for `quay.io` and the pull credential for `registry.redhat.io` at once. The secrets
are declared optional so a consumer can change its pinned implementation and its
catalog base in one pull request; one that needs them and omits them fails at the
login step, before any release work.

The shared repository must be **public** for public consumer repositories to call
its reusable workflow. This repository does not need the consumers' secrets
configured locally; secrets are passed by the caller for that job.

### State and publication

Each consumer has its own protected `catalog` branch, bootstrapped once from the
**published** catalog rather than from a copy of `main`: render the catalog image
currently served to the clusters (`opm render quay.io/3scale-sre/<package>-catalog:<tag>`)
or copy the channel files and CSVs from wherever they were last published, then
check the result with `opm validate` and by listing the head of every channel.
A bootstrap cut from a stale checkout drops channel entries and CSVs without
complaining, and the first release publishes a catalog whose stable channel ends
wherever that snapshot ended: fresh installs regress to an older version, and a
subscription that is later moved to the alpha channel has no edge to follow.
Copying `main` is only correct while `main` is what the published catalog was
built from. The first publisher checkpoint then cleans the branch's checkout using
a normal fast-forward commit; it does not rewrite history, require a force push,
or discard catalog entries.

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

### Channel migration

Stable releases are appended to both the alpha and stable channels, so in a
complete catalog the next alpha `replaces` the stable head and switching a
subscription from `stable` to `alpha` follows it. Do not rely on that alone:

* Give the alpha entry a `skipRange` covering the stable line it should be
  reachable from (for example `>=0.9.0 <0.9.3`). The switch then resolves to a
  single InstallPlan for the channel head instead of walking intermediate entries,
  and it keeps working if the channel history is ever incomplete.
* Exercise the switch on a throwaway cluster before touching a real subscription.
  With no edge OLM does **not** fail loudly: the subscription keeps its
  `installedCSV`, creates no InstallPlan and reports no condition, so the
  migration looks applied while nothing moves.

The only mutable registry tag in this flow is `catalog:latest`. Existing versioned
images are never rebuilt or overwritten.

A merge whose only change since the last published release is `catalog.Dockerfile` is
**not** a release. The catalog content (packages, channels, CSVs) is identical, so
allocating a version would add a bundle, a channel entry and a GitHub release for no
operator change. The publisher detects that exact case and instead rebuilds the catalog
image from the current `catalog` branch content on the newly pinned base, publishes it
under an immutable `v<version>-base<source>` tag and moves `:latest` to it: no version is
consumed, the versioned catalog tag keeps its original digest, and OLM serves the same
graph from a different base. Anything else — including a Dockerfile change together with
source — takes the release path, which rebuilds the catalog anyway. Re-running the same
merged commit is idempotent: the candidate tag already exists, so nothing is pushed. A failed registry/API request fails the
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

The operator release workflow sets `RAISE_INOTIFY=yes` for publication and
validation on its disposable hosted runner. Consumers with opt-in inotify
management use their shared E2E raise/restore path; local Make invocations retain
their non-mutating default. The shared workflow does not duplicate sysctl logic.

The operator release job pins `ubuntu-24.04`: Ubuntu 26.04's AppArmor profile
currently denies Podman signalling its `pasta` network helper during rootless
network teardown ([runner-images#15182](https://github.com/actions/runner-images/issues/15182)).
Revisit the pin only after the upstream image fix is deployed and release
teardown is verified. Cleanup errors remain fatal; the workflow does not modify
AppArmor policy or switch container runtimes.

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

The image/base helpers additionally exercise partial-output retry, conflicting
provenance, recursive input matching, paired base-stream selection, real
bare-Git push/PR-failure recovery, holds, and scoped supersession.

The `image-publication` CI job runs:

```sh
python3 tests/smoke_image_release.py --scratch "$RUNNER_TEMP/image-publication-smoke"
```

For a local feature checkout, point `--scratch` at the feature container's
`zz-ignore/image-foundations-verification` directory. Docker must have its
containerd image store enabled and Buildx available. This smoke builds and runs
two amd64 candidates (including default-variant normalization), deliberately
fails the second check, retries without replacing the first digest, verifies CLI
outputs against the registry, rejects conflicting provenance, and proves a
pin-only merge needs no registry access. It uses digest-pinned public test images
and an ephemeral loopback registry, not a production image namespace. Its own
container, image tags, and source fixtures are removed; normal downloaded layer
and build caches remain. It does not prove native arm64 or live GitHub execution.

`actionlint` 1.7.12 does not recognize GitHub's documented `concurrency.queue`
property, including the existing operator workflow's `queue: max`. Do not remove
the queue or replace it with default pending-run cancellation to silence that
validator limitation.
