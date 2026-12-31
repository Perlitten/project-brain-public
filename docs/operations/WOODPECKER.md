# Woodpecker migration and cutover

## Since 2026-12-31: verification runs on GitHub Actions

All nine release checks moved to `.github/workflows/ci.yml`. GitHub's standard
runners are free for public repositories and include Windows and a real Docker
daemon, which the retired workstation agents used to provide. The release gates
read one green main-push run of `ci.yml` for the exact revision
(`BRAIN_CI_PROVIDER=github`, `BRAIN_GITHUB_REPOSITORY`,
`BRAIN_GITHUB_CI_WORKFLOW=ci.yml`, `BRAIN_GITHUB_TOKEN` with Actions read access).
The Woodpecker verification workflows are removed, so `BRAIN_CI_PROVIDER=woodpecker`
fails closed. The remaining `.woodpecker/` files are the tag, cron and manual jobs.
In GitHub, only `ci.yml` and `codeql.yml` are enabled. The text below is history.

## State at the original migration

The configuration migration is staged and the repository is now activated on
Woodpecker. GitHub Actions have been disabled in repository settings to stop
workflow execution; the YAML files are dormant. This does not establish
successful replacement coverage. The current server has one Linux amd64 Docker
agent with capacity two; Windows and the isolated local-backend capabilities
below are not provisioned. Private S3 artifact credentials are provisioned and the uploader transport has
passed a real upload/download probe. Per-workflow artifact production and release
credentials still need live verification. Keep production publication fail-closed until every required
Woodpecker workflow is green.

Normal verification workflows also accept manual runs on main/master for
bootstrap diagnostics. The release gate deliberately continues to require a
real exact-revision main push, never a manual run.

## Workload inventory

| Existing Actions workload | Woodpecker workflow | Execution requirement |
| --- | --- | --- |
| CI / test, migrations, PostgreSQL race/restore, wheel smoke | `test` | Linux Docker backend; ephemeral pgvector PostgreSQL 15, Redis, Neo4j |
| CI / web, production-mode web tests | `web` | Linux Docker backend, Node 22 |
| CI / Lite Linux | `lite` | Linux Docker backend, Python 3.12 |
| CI / Lite Windows | `lite-windows` | Windows amd64 local backend; Python 3.12, git, PowerShell |
| CI / public privacy and launch checks | `public-privacy` | Linux Docker backend, full git history |
| CI / real Docker execution isolation | `container-real-docker` | Isolated Linux local agent, `capability=brain-docker` |
| Team proxy | `team-proxy` | Same isolated Docker-capable agent |
| Team e2e opt-in | `team-e2e` | Same agent, deployment task `team-e2e` |
| CodeQL Python and JavaScript | `codeql-python`, `codeql-javascript` | Unprivileged Linux Docker backend, pinned locally built CodeQL 2.27.3 image |
| Weekly harness benchmark | `benchmark` | Linux Docker backend; services; cron `benchmark` or deployment task `benchmark` |
| Weekly lock update | `lock-update` | Linux Docker backend; cron `lock-update` or deployment task `lock-update` on main |
| Whole-package mutation baseline | `mutation-baseline` | Linux Docker backend; services; deployment task `mutation-baseline`; 32 matrix shards |
| Tagged release | `release` | Separate Linux local agent, `capability=brain-release`; Python 3.12, Docker, gh, Syft |

Normal CI runs for PRs targeting main/master and pushes to those branches.
Team proxy runs on every main/master push because the exact-revision release
gate requires its result even for documentation-only merges. PR path filters
retain the focused source GitHub workflow paths. Mutation
measurement is explicit opt-in through deployment task or a mutation-baseline
label update; external PRs still require server-side approval. Use the server's existing two execution slots as the
concurrency ceiling; each shard has its own database and 335-minute measurement
limit. Set the server workflow timeout to at least 360 minutes for mutation runs.

## Agents and secrets

Keep ordinary Python/Node workflows on the unprivileged Docker backend. The
local backend has no isolation: Docker/Windows agents must be disposable,
restricted to this repository, and must not run on production or alongside
release credentials. Retain approval requirements for external PRs. Provision
reviewed, pinned versions of native tools and record them in the server setup.
Local agents use a credential-free checkout of this public repository; they do
not need a forge token or a clone-plugin executable.

The Docker test agent needs Python 3.12, git, Docker Engine with Compose v2 and
PostgreSQL 15 clients. Limit its concurrency to one because existing team e2e
uses fixed container names. The release agent also needs `gh`, `syft` and a
separate Docker configuration directory with no pre-existing credentials.
CodeQL now runs inside the ordinary unprivileged Docker sandbox with the official
2.27.3 bundle and matching standard query packs, SHA-256 verified during image build.
It needs no host Docker socket, privileged mode or new local agent.
CodeQL runs outside Actions; successful main-push SARIF is uploaded to GitHub code
scanning. PR analysis is stored as SARIF; automatic GitHub PR alert comparison
still needs a credential-isolated uploader before the old CodeQL workflow is removed.

Configure these Woodpecker repository secrets; do not copy them into source:

| Secret | Scope |
| --- | --- |
| `github_release_token` | Tag event, contents write and GHCR package write, release agent only |
| `woodpecker_server` | HTTPS origin of the existing server |
| `woodpecker_repo_id` | Numeric Woodpecker repository ID, not the GitHub ID |
| `woodpecker_read_token` | Read pipeline results; tag event only |
| `github_lock_update_token` | Main cron/deployment only; contents and PR write |
| `github_code_scanning_token` | Main push only; security events write |
| `ci_artifact_bucket`, `ci_artifact_endpoint` | Private S3-compatible artifact destination |
| `ci_artifact_access_key`, `ci_artifact_secret_key` | Separate private bucket; repository key has read/write/owner only for that bucket; secrets restricted to approved S3 plugin image/binary |

Provision the S3 plugin binary `plugin-s3` on local agents. Docker agents use the
published Woodpecker S3 plugin image. Artifacts are separated by pipeline,
workflow and mutation shard. Keep benchmark reports for 90 days; mutation raw
metadata/witnesses for at least one day. Configure these lifecycle policies on
the artifact store. Mutation metadata is retained in artifacts; automatic cache
restore/resume remains a cutover prerequisite, not a claim of this staging PR.

Create server cron entries on main: `benchmark` and `lock-update` at
`0 6 * * 1`, and `codeql` at `17 4 * * 1` (UTC). Cron schedules are server
configuration; a `cron` filter in YAML does not register a schedule.

## Production and release gate

The release gate supports an explicit `BRAIN_CI_PROVIDER=woodpecker` provider.
It retrieves paginated pipeline history, chooses the latest exact-SHA main-push
pipeline, and requires every named workflow to have succeeded. Skipped/missing
Windows or Docker results fail closed. The legacy GitHub provider remains the
default during staging.

For production, put `BRAIN_WOODPECKER_SERVER`, `BRAIN_WOODPECKER_REPO_ID` and
`BRAIN_CI_PROVIDER=woodpecker` in `.env` only at cutover. Put the read token
`BRAIN_WOODPECKER_TOKEN` in the host-only mode-0600 `.deploy.env`. It is never
passed into application containers. Production checks CI before backups/builds.

The release pipeline checks the immutable pushed tag and package version,
builds distributions once, validates installed-image SBOM coverage and image
revision labels, verifies checksums, then rechecks CI and refuses replacement of
an existing release. Publication uses those exact built files and image bytes.
A release runner must have only one slot. Do not trigger a real tag just to test
this migration: validate build/checksum/SBOM steps without publishing first.

## Cutover acceptance

1. Activate the repository using config path `.woodpecker/`, approve runner
   restrictions, provision the missing Windows/Docker/release capabilities,
   scoped secrets and artifact store, and register the three crons.
2. Run the migration PR on Woodpecker. Check every required status, database
   readiness, Windows behavior and artifact retrieval. Validate opt-in benchmark,
   e2e, one mutation shard plus resumability, and lock PR creation. Complete the
   isolated PR SARIF uploader and mutation cache restore mentioned above.
3. Validate release builds/SBOM/identity/checksums without pushing images or
   creating a release. Run the gate against a green and a red exact-revision
   main-push fixture. Configure production's Woodpecker connection and validate
   its read access without deploying the application.
4. Replace the required Actions checks in GitHub branch protection/rulesets with
   the exact observed Woodpecker contexts. Keep all nine required workflows in
   `scripts/woodpecker_gate.py`; do not remove Windows/Docker checks to force a
   green pipeline.
5. After a verified green main push, remove all eight `.github/workflows/*.yml`,
   remove the `github-actions` Dependabot section, switch the production provider,
   and update existing workflow-contract tests and links to the new definitions.
   Confirm that no automatic Actions run is created on a subsequent push.

## Local validation performed

Woodpecker CLI 3.19.0 strict lint accepts all 14 workflow files. Bash syntax,
Python compilation, repository Ruff checks and 86 focused gate/release/deployment
and inventory tests passed (one existing skip). These checks do not claim that
any Woodpecker agent, secret, cron, artifact upload or publishing run has passed.

## Artifact storage on Contabo — 2026-10-20

Private repository-specific Garage buckets use path-style S3. The benchmark prefix
`benchmark/` retains artifacts for 90 days, mutation prefix `mutation-baseline/`
for one day, and test prefix `test/` for seven days. Older `project-brain/` objects
retain the previous seven-day policy. No artifact is public. The current two-slot
Linux agent is not a replacement for the isolated local Docker/release or
Windows agents listed above; those capabilities remain unfinished.

The first live privacy gate rejected shallow history. Clone steps explicitly set
`partial: false` alongside `depth: 0`; zero depth alone did not request full history
from plugin-git. The privacy check remains fail-closed and must pass on a real clone.

## Containerized CodeQL toolchain — 2026-10-21

On this single Docker host the administrator builds the image before enabling the
two CodeQL workflows; it is not built from PR code and no socket is mounted into CI:

```
docker build -t localhost/woodpecker-codeql:2.27.3-node22.23.3 -f scripts/ci/images/codeql.Dockerfile scripts/ci/images
```

The Dockerfile pins the Python base digest and official CodeQL bundle checksum.
The workflows pin the installed local manifest
48e89e410cce721de876673c0d8c58dd931f74a046a5cbab84835b8c8f2da47f; each step
checks CLI version 2.27.3. The digest was verified by an actual pull=never
container run on Contabo. Rebuilding after package changes requires reviewing and
updating the image digest in both workflows; a mutable tag is not used by CI. The localhost image name fails closed if the
image is absent; no public-registry fallback is used. Build the same reviewed
image on any additional Docker host before scheduling these jobs there.
The original build-mode=none analysis script, two threads, 4096 MiB query RAM,
exact-SHA anonymous public checkout and main-only publication command are retained.
SARIF archives use the plugin-restricted private S3 image and codeql/ seven-day
lifecycle. Manual diagnostic variable PIPELINE_TASK=codeql selects both languages
on a review branch without credentials or publishing. This is not a main-push
release attestation. Manual pipeline10 passed both language analyses on the pinned Node-enabled image;
manual pipeline9 passed the original guarded PostgreSQL phase through the loopback
adapter. These diagnostics do not establish a complete exact-main release gate.
GitHub SARIF publication still needs the separately scoped credential/uploader;
its absence must not be converted into an omitted release gate.

The team PostgreSQL fixtures deliberately require a loopback URL before destructive
database tests. The Docker runner uses a loopback-only socat listener forwarding to
its ephemeral postgres service, so the original safety assertions remain unchanged.
All normal test.sh phases remain mandatory; the proxy is stopped on shell exit.
The CodeQL JavaScript extractor also requires a Node executable on PATH. The image
copies Node22.23.3 from the pinned official Bookworm image; no npm install or host
credential is needed by that extractor.

The digest-pinned S3 binary bf0a088... exposes --acl / PLUGIN_ACL; Docker uploaders
now set acl:private explicitly. The earlier access field was ignored and relied
on the binary's private default. Current artifact credentials/event filters were
read back; all four keys enable pull_request and stay plugin-restricted.
The one-time PostgreSQL diagnostic workflow was removed after its successful run.
All normal test.sh phases and all nine release-required workflow names are retained.

Manual10 produced five Python and one JavaScript finding. They are untriaged
scanner results, not a clean-security attestation. Analysis errors still fail;
the source action's finding/reporting behavior is unchanged. SARIF now records
the language category explicitly so future multi-language uploads cannot overwrite
each other. GitHub publication/comparison remains an unfinished credentialed step.


## Explicit manual task selection

Use the Run pipeline variable PIPELINE_TASK=benchmark, codeql, team-e2e or
lock-update to select the corresponding source workflow_dispatch family.
The lock updater remains main-only and fail-closed without its scoped token.
Normal main/master manual CI excludes these named families, so a benchmark or
CodeQL run cannot accidentally launch test/native/proxy jobs. Empty/default
manual CI behavior is retained. Push/PR/tag/cron filters and every required
release workflow are unchanged. Legacy deployment selectors remain available
only where deployments are enabled; Contabo currently disables that event.
The benchmark container trusts only its exact CI workspace before indexing.
No new deployment permission, credential or native capability is enabled.

The source same-repository-only mutation restriction is enforced before bootstrap
and measurement on PR metadata events. The public GitHub PR API is read without
credentials and checked against the exact repository/PR number; fork, missing,
network or rate-limit failures stop the job. Each shard checks independently;
no mutation score, shard count, timeout or measurement command is changed.

Mutation's ephemeral PostgreSQL service uses the same loopback-only adapter that
passed the full normal test workflow. Its restricted-role fixture URL is loopback,
matching the source runner and unchanged destructive-test assertions. Exact-path
git trust is configured before mutation. The original mutation.sh,32 shards and
335-minute timeout remain unchanged; a complete mutation measurement is unverified.

## Isolated native agents — 2026-10-23

The Windows local backend may run inside a credential-isolated AppContainer.
Provision Python 3.12, PATHEXT and an explicit tool PATH before starting it. The
optional BRAIN_CI_WINDOWS_PATH restores that provisioned PATH in both steps.
Windows Lite downloads the public GitHub source archive for CI_COMMIT_SHA over
verified HTTPS. It validates the exact revision prefix and archive paths before
extracting, then runs the unchanged hash-locked dependencies and native acceptance
commands. These tests do not consume Git history; the separate privacy workflow
still performs its mandatory full-history Git checkout.

Agent labels for native local backends must use mandatory matching, for example
!platform=windows/amd64,!backend=local, and additionally !capability=brain-docker
on Linux. Optional labels alone allow unrelated unlabelled workflows to run on
the wrong operating system. Restrict both agents to this repository. They receive
only their own agent credentials, never release or host credentials.

A Docker-capable local agent must own an isolated daemon, without the workstation
or production Docker socket mounted into its jobs. Nested Docker needs delegated
cgroup v2 controllers before starting its daemon; verify an actual container with
CPU and memory limits. Where nested overlay mounts are unavailable, use vfs.
Keep its network isolated from host/private services and persist those rules.
The workstation must be running for workstation-hosted native agents to accept
jobs; their availability is not supplied by the ordinary Contabo Docker agent.

## Credentialed CodeQL publishing plugin — 2026-10-23

Image-filtered Woodpecker secrets are available only to plugin steps with no
custom commands. Both language workflows now use a fixed-purpose, static Go
publisher from scripts/ci/codeql-publish. It executes no shell or repository code,
uses the image's fixed CA bundle and GitHub API origin, accepts only this public
repository's exact main-push metadata, and preserves the SARIF findings. A green
publication requires GitHub's processing receipt to reach complete; API errors,
failed processing and missing reports fail the workflow.

Build the reviewed source on the administrator's Docker host:

```
docker build -t localhost/brain-codeql-publish:20261023 scripts/ci/codeql-publish
```

The Dockerfile pins the official Go compiler image, runs HTTP upload/processing
regression tests, and emits a non-root scratch image with only the binary and CA
bundle. The tested local manifest is
5cfb507368419fe8c823969384d68f30b19b26160a2664fe3eb552ce6e0dd88b.
Verify it with an actual pull=never run before updating either workflow's digest.
A source change requires an administrator rebuild and a reviewed digest update;
PR code never builds an image that receives this credential.

Restrict github_code_scanning_token to this exact publisher image and push events.
The plugin and workflow both require refs/heads/main. The GitHub fine-grained
credential needs Code scanning alerts read/write and automatic metadata read,
selected for Perlitten/project-brain-public only. Keep its expiry in the secret
note and rotate it before expiry; it is never a production runtime credential.
The separate analysis toolchain, query suites, language categories and private
SARIF artifact uploads are unchanged.
