# Contributing to spendgate

How spendgate code is written, reviewed and released. Where a command can check a rule, CI runs
that command; section 4 lists what no command checks. The targets are defined in this file and in
the `Makefile`.

## 1. Code style

- Readable over clever. If a reviewer has to pause, rewrite it.
- Type hints everywhere (`mypy --strict`). No `Any` in `core/` and `ledger/`.
- Docstrings for the public API only (one summary line, plus a paragraph when behaviour is non-obvious). Internal code gets a short comment where the reason is not obvious.
- Comments explain why, never what.
- Size limits (hard, CI, ADR-0007): module <= 400 lines, function <= 50 lines, provider adapter <= 400 lines, counted on the ruff-formatted text; no limit on total product lines (the total is reported). The lightweight report (section 3) fails on any module, function or adapter over its limit; raising a limit needs an ADR. `# fmt: skip` is for tables only (section 3): packing a call or a signature onto fewer lines does not make it smaller to read.
- No module-level mutable state. Dependencies are passed by constructor; time, randomness and I/O are injected (`Clock`, `Ledger`, `Provider` ports). Globals are constants only.
- Money is an integer in **nano**-units (fields end in `_nano`; `Decimal` only at the edge); never `float`.
- Fail closed: an unknown, unpriced or unreachable condition refuses the call. Any fail-open option is explicit, named and logged at start.
- Dependency direction is `cli > gateway | local > pipeline > ledger, providers, config, client > core` ([architecture.md](docs/architecture.md) section 4). No provider SDK in the base install; SDKs are optional extras.
- No telemetry, no remote price fetches, no hidden defaults.
- Plain SQL with numbered migration files; no ORM.

## 2. Tests

Pyramid, from most to fewest:

| Layer | Location | What it proves |
|---|---|---|
| Unit | `tests/unit/` | Pure `core/`: money, catalog, cost, estimation, policy, limits, settlement; plus `test_threat_model.py` (threat-model.md rows have control and test ids) and `test_dependencies.py` (base install has at most 6 runtime dependencies, 5 used) |
| Contract | `tests/contract/` | Every `Ledger` implementation (SQLite, Postgres) and every `Provider` adapter passes the same suite against recorded fixtures |
| Integration | `tests/integration/` | Gateway + fake provider + SQLite (and Postgres in CI) end to end |
| Load | `tests/load/` | No overshoot (8 processes x 50 calls), overhead p50/p99; by hand only (`make load`, no workflow runs them), wall-clock limits a busy runner with coverage cannot keep (catalog start, 100k-call report) |
| Perimeter | `tests/perimeter/` | Compose perimeter: no key outside the gateway, apps have no internet, apps reach the gateway |

Rules:

- A test name states the rule: `test_unpriced_model_is_refused_before_upstream_contact`. Every money rule has such a test.
- Hypothesis for money and the ledger (reserve/settle/release/expire/late-settle sequences never break the invariants: `spent + held <= effective_cap + overrun + excess`, no negative balances, idempotent settle).
- No network. Tests that need a real provider are marked `@pytest.mark.live`, excluded by default (`-m "not live"`) and never run in CI.
- Docker tests take their project, image, network and volume names from `tests/docker_run.py`, and publish no port on the host. Each pytest process (an xdist worker too) has its own names and removes only what it created. They run only with `-m docker`: `make test-docker` (CI's `docker` job) runs them in one process and fails if Docker is missing (`SPENDGATE_TEST_REQUIRE_DOCKER=1`), and `make test` skips them. The README and guide tests take their loopback servers from `tests/docs/servers.py`.
- Injected clock; no `sleep` in tests. Time moves by `clock.advance(...)`.
- `make test` and `make test-postgres` run the tests in parallel (pytest-xdist, one worker per CPU; `TEST_WORKERS=0` for one process), then the tests marked `serial` alone. Mark `serial` a test a busy machine can fail (a time limit on our own code, or a short deadline that also bounds work the test needs done) and a test that uses Postgres state the whole server shares (a fixed advisory lock id, or lock waiters counted in `pg_locks` or `pg_stat_activity`). Tests share nothing else across processes: files under `tmp_path`, ports the system assigns, and on Postgres a schema per test (`workdir_location`); a schema separates tables, not advisory locks or the lock and activity views, which are server-wide.
- A bug fix starts with a failing test.
- Anyone (or any agent) testing a command that listens uses only a port the system assigns, and checks that the listener is their own process.
- Coverage (line and branch, `make test`): >= 90% over all of `src/spendgate`, then per package >= 95% on `core/`, >= 90% on `ledger/` and >= 90% on `pipeline/`. Without a Postgres server the `ledger/` figure counts the Postgres backend at what the other tests reach; `make test-postgres` (CI's integration job) holds `ledger/postgres*.py` to >= 90% on the Postgres run alone. The floors are `COVERAGE_GATES` and `COVERAGE_POSTGRES_FLOOR` in the `Makefile`, compared at two decimals (`precision = 2` in `pyproject.toml`). CI checks them on Python 3.14, which reads slightly lower than 3.13 (`ledger/` about 91.9%); its 3.13 leg runs the same tests with `make test COVERAGE=0` (no coverage, no floors), because before 3.14 branch coverage needs coverage's slow C tracer.
- `make test-postgres` runs every `postgres`-marked test, including the Postgres load cases (`tests/load`, under coverage): CI has no separate load job, so the integration job is where they run in CI. Locally, `uv run pytest -m "postgres and not load" -q` is the quick Postgres gate and `make load` runs the load suite.
- Fuzz (`tests/fuzz`, marker `fuzz`): `make fuzz` is the short mode and is not part of `make test`; the pinned regressions (`test_regression_*.py`) are. `.github/workflows/fuzz.yml` runs every target weekly in long mode (`SPENDGATE_FUZZ_SECONDS=60` each, a new seed per run) and uploads one JSON report per target. A failure there is a finding: pin a regression test with its seed, then fix.
- Every money rule has an id `M-NN` in the money-rule table (section 7) and a test named for it.

## 3. Gates

All gates run locally and in CI with the same commands. None is added "later". CI is green on all of them or the PR does not merge.

| Gate | Command | Threshold |
|---|---|---|
| Lint | `uv run ruff check .` | zero findings |
| Format | `uv run ruff format --check .` | no diff |
| Types | `uv run mypy --strict src tests` | zero errors |
| Tests + coverage | `make test`: `uv run pytest -m "(not live and not load and not fuzz and not memory) and not serial" -n auto --cov`, then the `serial` tests alone with `--cov --cov-append --cov-fail-under=90` | >= 90% over `src/spendgate` |
| Package coverage | `make coverage-gates` (run by `make test`): `uv run coverage report --include="src/spendgate/<pkg>/*" --fail-under=<floor>` | `core/` >= 95%, `ledger/` >= 90%, `pipeline/` >= 90% |
| Postgres + coverage | `make test-postgres` (needs `SPENDGATE_TEST_POSTGRES_URL`; CI integration job): `pytest -m "postgres and not load and not serial" -n auto --cov`, then the Postgres load cases and `serial` tests alone with `--cov-append`, then `coverage report --include="src/spendgate/ledger/postgres*" --fail-under=90` | >= 90% on the Postgres backend |
| Fuzz (weekly) | `SPENDGATE_FUZZ_SECONDS=60 make fuzz` (`.github/workflows/fuzz.yml`) | no failing case |
| Architecture | `uv run lint-imports` | all contracts kept (core imports nothing; layers `cli` > `gateway` \| `local` > `pipeline` > leaf packages > `core`; `local` never imports `gateway`; no Starlette/uvicorn in `pipeline`; providers never import each other) |
| Dependencies | `uv run pip-audit` | no known vulnerabilities (documented, dated ignores only) |
| Secrets | `uv run detect-secrets-hook --baseline .secrets.baseline $(git ls-files)` | no new findings |
| Image scan | `docker build -t spendgate:ci . && trivy image --exit-code 1 --severity HIGH,CRITICAL spendgate:ci` | no HIGH/CRITICAL with a fix available |
| Lightweight report | `uv run python scripts/lightweight_report.py` | see below |

Coverage floors live in the `Makefile` (what is measured, in `pyproject.toml`); the pre-commit
hooks (ruff, ruff-format, mypy, detect-secrets) live in `.pre-commit-config.yaml`;
`uv run pre-commit run --all-files` runs the fast gates locally. Python 3.13 and 3.14 both run the tests; coverage is measured on 3.14.

### Lightweight report

`scripts/lightweight_report.py` (standard library only, plus the `ruff` executable) prints and
checks the following. Every line count is taken on the ruff-formatted text: each file is
formatted in memory, never on disk (even one the ruff configuration excludes), at the root
`pyproject.toml`'s `[tool.ruff] line-length`, after removing any `# fmt: skip` that does not mark
a table. A `ruff.toml` or `.ruff.toml` under the sources stops the report (exit 2): it would
format them by other rules.

- product lines under `src/spendgate` excluding `providers/` (reported only, ADR-0007);
- lines per provider adapter (hard: <= 400 each);
- lines per module (hard: <= 400) and per function or method (hard: <= 50);
- formatter directives (hard: none outside tables). `# fmt: skip` may only end a *table*: an
  assignment (`=` or annotated) spanning more than one line, to names or dotted names, under an
  annotation made of names, dotted names and subscripts of them, whose value is a list, tuple,
  set or dict display, or `frozenset(<display>)`, holding only constants, signed numbers, names,
  dotted names, `*name`, `**name` and nested displays of the same. The table must stand at
  module or class level (a class defined inside a function does not count), start a logical
  line (not after `;` or a backslash continuation) and share none of its lines with another
  statement: ruff leaves every line of a skipped statement as it is. `# fmt: off`/`# fmt: on` is never allowed;
- runtime dependency count of the base install, from `[project].dependencies` (hard: <= 6).

Exit code 1 if any of these targets is exceeded, 2 if ruff cannot be run or a nested ruff
configuration is found. Run it:
`uv run python scripts/lightweight_report.py`.
Raising a limit needs an ADR.

## 4. Change management

- **Conventional Commits**: `feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `build:`, `ci:`, `chore:`; `!` or a `BREAKING CHANGE:` footer for breaking changes. Small commits in logical blocks.
- **Commit as yourself.** Commit messages, pull request titles and descriptions carry no assistant trailers, session links or generated-content markers, and a commit's author and committer are people, never a coding assistant's own git identity. `scripts/check-commit-message.sh` and `scripts/check-commit-identity.sh` enforce this in CI and as commit-msg hooks.
- **Pull requests** use `.github/pull_request_template.md`: what and why; the rule or target affected; tests added (named for the rule); gate output (including the lightweight report delta, and whatever failed or was not run); ADR link if public behaviour changed; documents (the change table below); checklist (CHANGELOG, no new runtime dependency without justification, no secrets, the security scope).
- **ADR** (`docs/adr/NNNN-title.md`) for any public behaviour change: config format, error codes, endpoints, ledger schema, default policy, a new runtime dependency, a raised size limit.
- **SemVer**: 0.x while the API settles (minor = may break, patch = fixes); 1.0 freezes the SDK, config, error codes and migrations. Migrations are append-only and follow expand/contract ([operations](docs/operations.md#upgrades-and-rollbacks), ADR-0018).
- **CHANGELOG.md** in Keep a Changelog format (`Added / Changed / Deprecated / Removed / Fixed / Security`), updated in the PR, not at release time.
- **Review**: one approval, plus a security-focused review for anything touching `core/`, `ledger/`, auth, key handling or the perimeter.
  - **Who reviews.** By default an agent: an assistant session that did not write the change and was not given its author's own verdict or review notes (the description is theirs to read). A person is always welcome. Nobody reviews their own work.
  - **What the maintainer is told first.** Every change or decision in `core/` or `ledger/`, and anything anyone flags as high importance or high severity: a design choice with money, security or data consequences, a high or critical finding, a reviewer who says "do not merge". They are told what it is, why it matters and what is recommended, before it merges and before anyone acts on the decision. They then review it or delegate the review to an agent. Silence is not approval.
  - **How they are told.** The author names it under "Rule or target affected" in the pull request; an assistant also tells them in its session.
  - **Where it is recorded.** In one comment on the pull request: who or what reviewed, which commit, what was checked, the result and, for what the maintainer is told first, their answer (reviewed or delegated).
  - **When the maintainer is the author.** The `main` ruleset asks for a code owner's approving review, and the maintainer, the only code owner, cannot approve their own pull request. They merge it with the admin bypass instead (`gh pr merge` with `--admin` and `--match-head-commit <full head sha>`), and the bypass stands in for that approval only when all of this holds for the head commit that merges: `CI gate` is green on it; no review thread on the pull request is left unresolved; a review recorded on the pull request as above covers it (a commit pushed after the review is reviewed too); and anything the maintainer is told first has their answer recorded.
  - **Never in public.** Anything in the scope of [SECURITY.md](SECURITY.md) is reported to the maintainer privately and is in no public pull request, description or comment before its advisory is published; a security release keeps its record as [releasing.md](docs/releasing.md#security-release) says.

### What a change must update

Walk this table before opening the pull request and follow every row that matches. **T** marks what
CI fails on when it is forgotten, and only the part named after it; the rest depends on you and the
reviewer.

| Kind of change | Update |
|---|---|
| Anything a user, operator or client developer can notice: package, images, defaults, messages, documented procedures | `CHANGELOG.md` (**T** for an entry when `src/` changes); an upgrade note when they may have to act or something that worked may stop |
| Public behaviour (the ADR list above) | An ADR; its line in [architecture.md](docs/architecture.md) section 6 (**T** once the ADR exists); the status line of an ADR it amends |
| Config key or default | [configuration.md](docs/configuration.md), from `scripts/gen_config_docs.py` (**T** for keys, types and defaults); [examples/](examples/); [operations.md](docs/operations.md) |
| Endpoint, header or error code | [protocol.md](docs/protocol.md) (**T** for codes); [admin-openapi.yaml](docs/admin-openapi.yaml) for the admin API (**T** for paths, methods and scopes); [data-model.md](docs/data-model.md) for `calls.error_code` (**T** for its values) |
| CLI command, flag or exit code | operations.md; README quickstart and [local.md](docs/deploy/local.md) (**T** for the commands they run); where they show it, [deploy/compose/README.md](deploy/compose/README.md), [library-mode.md](docs/library-mode.md) and [catalog-how-to.md](docs/catalog-how-to.md) |
| Ledger schema, migration or reservation state | data-model.md; [ledger-state-machine.md](docs/ledger-state-machine.md); an upgrade note saying whether `spendgate migrate` is needed |
| Money rule: hold, charge, budget, session, price lookup | Section 7; [how-money-is-protected.md](docs/how-money-is-protected.md) (**T** for a row per rule and for cited tests that exist); ledger-state-machine.md |
| Threat or control: auth, keys, secrets, logging, limits, network, abuse | [threat-model.md](docs/threat-model.md): row, control, test id (**T** for the form of the rows and the ids they cite, not for a missing row) |
| Model or price | The catalog, with its source; `CHANGELOG.md` (the price watch's line comes with the release commit, [releasing.md](docs/releasing.md#price-updates)); counts and lists of models in the README and catalog-how-to.md; `scripts/price_diff_accepted.yaml` and `scripts/bedrock_models.yaml` when they apply |
| Catalog format | `schema.json`; [catalog-schema.md](docs/catalog-schema.md); [catalog-example.yaml](docs/catalog-example.yaml) |
| Provider adapter | [provider-how-to.md](docs/provider-how-to.md); protocol.md; operations.md (credentials, failures); README feature matrix |
| Image, Compose or perimeter | [deploy/compose/](deploy/compose/); local.md (**T** for its commands); operations.md; threat-model.md |
| Metric, log field, trace or alert | operations.md |
| Library mode or SDK helper | library-mode.md; README quickstart |
| Package, import rule or runtime dependency | architecture.md sections 2, 4 and 5 |
| A guarantee or comparison made to readers | README; [litellm-comparison.md](docs/litellm-comparison.md) |
| Security scope, supported versions or reporting | [SECURITY.md](SECURITY.md); the triage in [AGENTS.md](AGENTS.md) (**T** for the scope's categories); issues-and-prs.md |
| Project decision, or what the design promises | [decisions.md](docs/decisions.md); [design-summary.md](docs/design-summary.md) |
| New page under `docs/` | [docs/README.md](docs/README.md) |
| Gate, workflow or release step | Sections 3 and 6; [releasing.md](docs/releasing.md) |
| Planned work started, finished or dropped; anything left undone | [ROADMAP.md](ROADMAP.md) and issues, by [issues-and-prs.md](docs/issues-and-prs.md#issues-and-the-roadmap) |

### How to write it

**Changelog entry.** For the person running spendgate, not the reviewer: what happened or is new, what
happens now, the effect on money, and the issue, ADR or test id. The headings above, in that order (a
security release may put `Security` first), once per version. Example (0.1.1):

> `X-Spendgate-Budget-Remaining`, `X-Spendgate-Budget-Scope` and the `spendgate_budget_remaining_nano`
> gauge now consider only the budgets the call's hold took. A budget whose `model_filter` does not match
> the call's model was reported as the call's tightest budget. Reporting only: holds, refusals and
> charges were already correct.

**Upgrade note.** One per version, above its first heading: `**Upgrading from X.Y.Z:**`, whether a
migration is needed, then one bullet per change saying who is affected, what they will see, what to do
and what stays the same. A pull request adds its bullet under Unreleased. Example (0.6.0):

> **Bootstrap without a terminal.** A `spendgate migrate --bootstrap` run without a terminal on stderr
> (a Kubernetes Job, CI, a Compose service) whose config declares a key that does not exist yet now
> exits 2 and creates nothing. Add `--secrets-file PATH` on a volume only the operator reads, or create
> the keys once from a terminal. Runs that create no key are unchanged (ADR-0032).

**Release notes** are the version's changelog section, word for word. The release pull request opens the
section with what kind of release it is, who should upgrade, and which public issues are known and not
fixed. Example (0.5.0):

> A security release. Upgrade every gateway: four advisories are fixed (below), and budget-warning
> webhooks are delivered again.

**Pull request description.** Example: [#130](https://github.com/jmmfcoutinho/spendgate/pull/130)
(older than the "Documents" section and the security line). It gives the failure as a user sees it,
then the change and what else it costs, credits who reported it, says exactly what was run, and says
what could not be tested before the next release.

### What CI checks here, and what it does not

- `tests/docs/test_change_process.py`: every ADR is in the index, and the changelog is well formed.
- `scripts/check_pull_request.py`, in the `commit-messages` job: the description has every section of the
  template filled in; every checklist line is ticked or ends with `(n/a: <reason>)`, three words or more
  on the same line, and the secrets and security lines are ticked; a change under `src/` adds a changelog
  entry or says on that line why not. Descriptions by Dependabot and the price watch are not checked,
  and the price watch may change its catalog file without an entry.

These are reminders: someone who wants to can satisfy them falsely. Not enforced:

- that any of it is true, complete or well written; table rows beyond their **T**; the upgrade note;
  issues and the roadmap;
- that a review was done, or that the maintainer was told and answered;
- a description edited after the last push or reopen, which is when CI reads it;
- a `workflow_dispatch` run, which skips the description check and still reports `CI gate` on the commit;
- a pull request that changes the script, the template or the workflow: CI uses its own copy;
- an advisory's private fork, where CI does not run, and a direct push, which has no description.

## Issues and pull requests

Report problems and ideas with the issue forms, and follow [docs/issues-and-prs.md](docs/issues-and-prs.md):
no secrets or personal data anywhere, security problems through a private advisory, one issue per branch.

## 5. Security process

See [SECURITY.md](SECURITY.md): supported versions, private reporting, response targets and scope.
Security is a gate on every change: perimeter and block tests run in CI; `pip-audit`, detect-secrets
and the image scan run on every PR and weekly on `main`. Releases, security releases included, follow
[docs/releasing.md](docs/releasing.md).

## 6. Supply chain

- GitHub Actions pinned by full commit SHA (with a `# v4.x.y` comment); updates via Dependabot.
- Workflow `permissions: {}` by default; each job grants only what it needs (`contents: read`; `id-token: write` only in the release job; `packages: write` only for GHCR push; `contents: write` only in the job that creates the GitHub Release and, with `pull-requests: write`, in the daily price watch's job that pushes `prices/daily-watch` and opens its pull request; `actions: write` only in the price watch's job that dispatches CI on that branch). No `pull_request_target` with untrusted code; no long-lived secrets.
- Tools pinned by exact version in `uv.lock` (dev tools in the `dev` dependency group); CI installs with `uv sync --frozen`.
- Base images pinned by digest (`python:3.13-slim@sha256:...`), refreshed by Dependabot. The Dockerfile frontend (`# syntax=`) and the release build's helper images (QEMU's `binfmt`, with the action's image cache off, and BuildKit) are pinned by digest too, the tag recorded beside each, and bumped by hand. Final image is non-root, read-only root filesystem, no shell tools beyond need, no setuid or setgid file and no world-writable file.
- Release: PyPI through trusted publishing (OIDC, no token); GHCR image with SBOM and keyless signature (cosign); a GitHub Release whose notes are the tag's CHANGELOG section, created after both publish; built in CI from a tagged commit; tag only after the independent code and security reviews pass ([releasing.md](docs/releasing.md#before-the-tag) says where they are recorded, and that a price-only patch release needs none).
- Base install stays at <= 6 runtime dependencies; each addition needs an ADR entry naming why and what was considered.
- Releases are reproducible from the tag: `uv build` and the Dockerfile use pinned inputs only.

## 7. Money-rule table

Feeds `docs/how-money-is-protected.md`. Each rule gets an id, one sentence, the test that proves it and the doc section it comes from. Rows below are the rules; the tests are named for them.

| Id | Rule | Test name (to be written) | Source |
|---|---|---|---|
| M-01 | One reservation per client request, pending across attempts; hold = max over candidate deployments | | ledger-state-machine.md, scenario 4 (T-MON-02) |
| M-02 | A hold on an existing request id raises `conflict`; `release` is final and only when `not_processed` holds for every attempt | | scenarios 11 (T-MON-01) |
| M-03 | Reported usage is always booked, never clamped; the sanity cap only flags | | scenario 8, threat-model C-22 |
| M-04 | A late settle after `expired` books `max(0, charge - held)` as overrun and updates the sweeper's row and the reservation's `charged_nano` | | scenario 13 (T-MON-03) |
| M-05 | Owner and sweeper race on one hold: exactly one money transition | | scenario 12 (T-MON-10) |
| M-06 | Effective cap = cap + active grants; expiry records `excess` lazily; `spent + held <= effective_cap + overrun + excess` | | scenario 10 (T-MON-04) |
| M-07 | An overrun inside the cap never blocks; a breach with `strict_overrun` blocks until `ack-overrun` | | scenarios 8, 15 (T-MON-05) |
| M-08 | Lowering then raising a cap keeps the invariant and recomputes `excess` | | scenarios 7, 16 (T-MON-06) |
| M-09 | A missing FX rate or a missing output ceiling is refused, never defaulted | | T-MON-07, T-MON-08 |
| M-10 | Catalog data cannot fail open (`charge_zero`, `free_statuses` outside 429/529 rejected) | | T-MON-09 |
| M-11 | Session steps count per client request; idle expiry restarts a session; sessions need `session_defaults`; a `session_required` key refuses a call without the session header before the hold; `max_new_sessions_per_hour` defaults to 60 | | T-SESS-04..06, T-SESS-08, T-SESS-09 |
| M-12 | Ledger unavailable: no upstream contact | | T-BLK-06 |
| M-13 | Once the upstream request has been sent, a cancel or failure (client cancel, 5xx, timeout, stream cut) is charged the full hold unless usage was seen (for a stream, only its final end-of-stream usage counts, never a mid-stream running total; usage missing a required counter is unreadable, not 0); free only if `not_processed` (never sent, or a `free_statuses` answer such as 429) or a rejection that M-28 shows to be free (settled at 0, no failover). Failover only after `not_processed` (never sent, or a `free_statuses` answer), at cost 0 | | scenarios 17-19 (T-MON-11) |
| M-14 | Images: inline media other than png, jpeg, webp or gif images is refused before routing; only parts in content positions count as images (an image label elsewhere is text); each image is held at the entry's `limits.max_image_tokens` or the conservative default (the largest documented per-image cost plus 25 percent). Text: without a tokenizer the input estimate is at or above the real count for natural and random text after the margin; chosen text can reach about 1.6x the margined estimate, never more than one token per UTF-8 byte (the excess is booked as overrun); tool definitions add their hidden prompt; the long-context tier is taken when the margined estimate reaches 80% of the threshold or the byte bound reaches it (proven for text, tool JSON and opaque inputs at their UTF-8 bytes; assumed for images at the catalog image ceiling and hidden prompts at the documented overheads) | `test_m14_input_estimate_is_an_upper_bound_without_a_tokenizer`, `test_m14_chosen_text_stays_within_the_documented_bound` and the other `test_m14_*` in `tests/unit/test_estimate_upper_bound.py`; the image `test_m14_*` in `tests/unit/test_estimate.py`, `tests/unit/test_catalog.py`, `tests/integration/test_inline_media.py`, `tests/contract/providers/test_ssrf_nested.py` and `tests/contract/providers/openai/test_litellm_fields.py` | protocol.md 2.1 (Inline media), catalog-schema.md; heuristic.py, estimate.py, cost.py `worst_case` |
| M-15 | The upstream body carries exactly one output ceiling, equal to the one the hold was sized with; the client's ceiling fields are dropped and the resolved one is sent (added when the request had none) | `test_m15_the_forwarded_ceiling_equals_the_held_one` | protocol.md section 2.1 |
| M-16 | A header that understates the audio never lowers the hold: each container's duration is counted from what a decoder decodes (MP3 and FLAC frames, Ogg and Matroska packets, AAC samples in the MP4 tables, PCM bytes), a declared length can only raise it, and a file holding more audio bytes than its counted length can carry at the codec's highest bitrate is refused; anything that cannot be counted is `invalid_request` | the `test_m16_*` in `tests/unit/test_audio_counted.py` (one per container, generated fixture plus forged twin, and the size floor) | protocol.md section 2.5, ADR-0029, threat-model C-10 (T-AUD-04) |
| M-17 | A session budget alone is not a budget: a call is admitted only when an active budget on a non-session scope of the key's chain applies to it, else `forbidden` with `details.reason` `no_budget`, as for a chain with no budget at all; a session's own budget only narrows the shared ones | `test_m17_a_session_budget_alone_is_not_a_budget` | ledger-state-machine.md step 6, ADR-0030 |
| M-18 | A rotated key inherits its key kill switch: a `key` switch applies to every secret of a key rotated in place (ADR-0056), and to the key and every key that replaced it by a rotation before 0.8.0 (`replaces_key_id`, however long the chain), open streams included; lifting it lifts it for all of them | `test_m18_a_rotated_key_inherits_its_key_kill_switch`, `test_a_key_kill_switch_binds_every_secret_of_the_key` | ledger-state-machine.md step 1, ADR-0030 |
| M-19 | A token-billed transcription holds its output ceiling: a transcription entry with an output meter needs `limits.max_output_tokens`, and the hold takes it whatever the key sets (no request field bounds a transcript); without it the call is refused | `test_m19_a_token_billed_transcription_holds_its_output_ceiling`, `test_m19_every_transcription_entry_with_an_output_meter_has_a_ceiling` | protocol.md section 2.1, catalog-schema.md, ADR-0031 |
| M-20 | Concurrent new sessions on one key never exceed `max_new_sessions_per_hour`: a hold that names a session locks the key row before it counts the key's new sessions | `test_m20_concurrent_new_sessions_on_one_key_never_exceed_max_new_sessions_per_hour` | ledger-state-machine.md, Admission step 2 (T-SESS-10) |
| M-21 | A configured amount the ledger cannot store exactly is refused where it enters (cap, grant, session budget, key and session limits, exchange rate, catalog price), and so is a cap or grant that would take the effective cap past int64 now or at any later instant; what is stored already stays readable, listable, patchable and revocable | `test_t_int_03_m21_*` and `test_m21_*` in `tests/unit/test_int64_bounds.py`, `tests/contract/test_ledger_int64.py` and `tests/integration/test_int64_money.py` | ADR-0039 |
| M-22 | No stored sum or counter leaves exact int64, on either backend. A hold that does not fit is a budget refusal. A charge that does not fit on what its period has spent still ends its hold: `spent` becomes 2^63 - 1, the call keeps the exact charge and is flagged for review, the breach is judged by the exact sum, and the period admits nothing more | `test_t_int_01_m22_*`, `test_t_int_02_m22_*`, `test_t_int_05_m22_*` and `test_m22_*` in `tests/contract/test_ledger_int64.py` and `tests/integration/test_int64_money.py`; `tests/contract/test_ledger_int64_properties.py` | ledger-state-machine.md, ADR-0039 |
| M-23 | The sweeper passes over a hold or a budget it cannot process: it stays held and reported, and never blocks the others, however many there are; a ledger that does not answer still ends the pass with its error | `test_t_int_04_m23_*` and `test_m23_*` in `tests/contract/test_ledger_int64.py` and `tests/integration/test_int64_money.py` | ledger-state-machine.md, ADR-0039 |
| M-24 | A call is admitted on the whole chain of its key's scope or not at all: from that scope (with a session, from the session, for budgets) to an org with no parent, each scope strictly below its parent; a chain cut short, circular or out of order is refused (`scope_chain`), and so is a key on a session scope (`key_on_session`) | `test_m24_the_org_binds_a_call_at_the_deepest_chain`, `test_m24_a_chain_that_cannot_be_read_in_full_refuses_the_call` | ledger-state-machine.md step 0b, ADR-0041 |
| M-25 | A catalog entry prices only the meters its mode's worst case counts (any other is a load error). For the generated requests (common words or dense text, three clip lengths, two tier thresholds), under M-14's input-estimate assumptions, the hold is at least the test's yardstick for every mode, meter, ceiling source and adapter. A new mode or meter fails the generated table until its hold is decided | the `test_m25_*` in `tests/unit/test_hold_table.py` and `tests/integration/test_hold_table.py` | catalog-schema.md section 2, ADR-0042 |
| M-26 | Token-billed speech holds its output ceiling: a speech entry with an output meter needs `limits.max_output_tokens`, and the hold takes it whatever the key or the defaults set (no request field bounds the audio) | `test_m26_token_billed_speech_holds_its_output_ceiling` | protocol.md section 2.1, ADR-0042 |
| M-27 | An Anthropic entry prices cache writes (`cache_write_per_mtok`), which a caller's `cache_control` makes the provider bill above the input price; presence only, the price is checked only when drafting from LiteLLM (`catalog import` and `scripts/litellm_prices.py`) | `test_m27_an_anthropic_entry_prices_cache_writes` | catalog-schema.md section 2, ADR-0042 |
| M-28 | A rejected call costs what its provider may bill for it: the input part of the hold for a plain rejection from the provider's own host; the whole hold where we recognise that output may exist (408, 424, 499, 5xx, a case listed in ADR-0044), where the adapter must read the error to show that it is cheaper and cannot, where it speaks of an answer or of a verdict and its provider does not document a failed request as not billed (Anthropic and Google do, except one whose client went away), or from any other host; nothing where the provider's page (quoted in ADR-0044 and beside the rule) says so, or the answer says that our credential or deployment is wrong; usage reported on an error, or a stream or answer that says it failed in a shape listed in ADR-0044, is charged at least the hold; a charged throttle is not retried and cools its target | the `test_m28_*` in `tests/contract/providers/test_least.py`, `tests/integration/test_rejected_calls_cost.py` and `tests/unit/test_input_part.py` | ledger-state-machine.md, ADR-0044 |
| M-29 | A kill switch or a disabled scope binds every hold that commits after it, on every ledger: whatever it names (a session too, across an idle restart and retention), whatever lock the hold waited for, whatever clock dated it | the `test_*_m29_*` in `tests/contract/test_kill_switches.py` | ledger-state-machine.md steps 0a, 2 and 4b, ADR-0045 |
| M-30 | A stop on a scope or key that does not exist, on an admin key or on a session row that a restart has replaced is refused by the ledger, never recorded; the admin API also refuses a provider without an adapter and a model that is not in the catalog (a known one that no deployment uses is accepted) | the `test_*_m30_*` in `tests/contract/test_kill_switches.py` and `tests/integration/test_kill_in_flight.py` | protocol.md section 6, ADR-0045 |
| M-31 | A stop reaches the calls in flight at a beat: one whose request has not left (as the transport tells) is not sent and released, a stream ends whether or not its head has come (sent: charged per M-13), a buffered one that was sent finishes from usage and makes no further attempt | the `test_*_m31_*` in `tests/integration/test_kill_in_flight.py`, `tests/integration/test_kill_unsent.py`, `tests/integration/test_gateway_stream_slow_head.py` and `tests/unit/test_waiting.py` | protocol.md section 2.8, ADR-0045 |
| M-32 | A beat that cannot read the switches is a failed beat, logged and counted, and a call whose last good check is a lease old, after two failed beats or more in a row, is ended | the `test_*_m32_*` in `tests/integration/test_kill_in_flight.py` and `tests/unit/test_streaming_leases.py` | operations.md, ADR-0045 |
| M-33 | The sweeper charges a hold only if its lease is over in the transaction that charges it: one that its owner renewed or closed after the list of due holds was read is not charged | `test_t_led_04_*` in `tests/contract/test_ledger_sweep_race.py` | ledger-state-machine.md, Sweeper |
| M-34 | `tpm` counts every token an answer reports, text and audio, input and output; an answer that reports no tokens keeps the estimate | `test_t_led_06_m34_*` in `tests/integration/test_tpm_counts.py` | configuration.md, ADR-0047 |
| M-35 | A client that leaves while its failed hold is being given back keeps no limit slot, and a hold that did commit is still released at 0, if the ledger takes it before the lease ends | `test_t_led_07_m35_*` in `tests/integration/test_hold_give_back.py` | ledger-state-machine.md (Ambiguous hold commit), ADR-0047 |
| M-36 | Leases are renewed before any close is retried. A round of retries delays the next renewal by a quarter of what the lease leaves beside a heartbeat and one try at most. Settles, releases of answered calls and refused calls take turns (3, 1, 1), and the next round goes on where the last one stopped: no kind of close waits behind stuck closes of another | `test_t_led_08_m36_*` in `tests/integration/test_unsettled_closes.py` and `test_unsettled_turns.py` | ledger-state-machine.md, ADR-0047 |
| M-37 | The sweep's pass over expired grants locks only the budgets whose excess is not recorded, each in its own transaction | `test_t_led_11_m37_*` in `tests/contract/test_ledger_grant_expiry.py` | ledger-state-machine.md, ADR-0047 |
| M-38 | Every transition locks budgets in ascending code point order, whatever the database's collation | `test_t_led_10_*` in `tests/contract/test_postgres_lock_order.py` | ledger-state-machine.md (Lock order), ADR-0047 |
| M-39 | A stream's usage is its charge only when the answer had ended when it came and nothing after it says otherwise: content after it, a final usage that cannot be read, or a later one that lowers anything that costs, makes it doubtful, and a doubtful usage costs the larger of the hold and what was reported, each priced part at the most a final usage gave it | the `test_m39_*` in `tests/contract/providers/test_stream_final_usage.py` and `tests/integration/test_doubtful_usage.py` | ADR-0048 |
| M-40 | A transcription's input tokens are audio except those its usage calls text; with input and no audio tokens, all of them are audio and the call costs at least its hold | the `test_m40_*` in `tests/contract/providers/test_transcription_usage.py` and `tests/integration/test_doubtful_usage.py` | ADR-0048 |
| M-41 | Cached tokens that may be audio get no cached text price: a booking with audio and cached tokens is at least the bill however the provider splits them | the `test_m41_*` in `tests/contract/providers/test_transcription_usage.py` | ADR-0048 |
| M-42 | The hold covers the body that is sent: every adapter renders its upstream body before any limit or hold; the estimate and the byte bound hold the larger of what the client wrote and what that rendering holds (names copied, numbers re-written, defaults added, tool definitions and calls whole as JSON), each image at the image price, and the bound is never below the rendered bytes (image payloads aside); `translate` sends exactly those bytes plus the model name (and, on OpenAI's own hosts, `service_tier`, ADR-0053), and a body larger than that is never sent and its hold is released. The count is the heuristic's (M-14); LiteLLM's history fields on chat (`reasoning_content`, `thinking_blocks`, `thought_signature`) are held string by string at the larger of their bytes and their margined count (ADR-0061) | `test_m42_generated_chat_bodies_are_sent_within_their_hold`, `test_t_mon_12_m42_a_body_larger_than_its_hold_is_never_sent` and the other `test_m42_*` in `tests/integration/test_sent_within_hold.py`, `tests/integration/test_sent_counting.py`, `tests/unit/test_input_count.py`, `tests/unit/test_sent.py`, and the `test_m42_*` in `tests/unit/test_estimate_history.py` and `tests/integration/test_litellm_agent_loops.py` | ADR-0049; `core/sent.py`, `core/input_count.py`, `Provider.render`, `steps._measure`, `routing._check_within_hold` |
| M-43 | A request cannot grow past a documented bound before it is sent: the rendered body is at most 6 times the client's bytes plus 8 KiB, names an adapter copies have the provider's documented limit, JSON is at most 100 levels deep, and the tokenizer reads at most 12 times the body plus 16 KiB; anything past the growth, name and depth limits is refused with nothing held. Peak memory before the send is asserted on the bodies the tests name and not bounded for every body: size the container with headroom | `test_t_dos_07_m43_the_worst_bodies_found_stay_within_the_growth_and_memory_limits` and the other `test_m43_*` and `test_t_dos_07_*` in `tests/integration/test_sent_within_hold.py` | ADR-0049, threat-model C-34 |
| M-44 | A session is idle only when none of its calls started, was in flight or ended for `idle_seconds`; otherwise a hold that would restart it continues it, with its own budget, steps and time limit and no new-session slot | `test_t_sess_11_m44_*`, `test_m44_*` | ledger-state-machine.md, Admission step 2; ADR-0050 (T-SESS-11) |
| M-45 | An OpenAI data residency or FedRAMP host is never booked at the global price: an `openai` deployment on `<label>.api.openai.com` has the region `<label>` and is priced only by an entry that lists it, else refused at start and at call time, and, for any `openai` deployment with a region, a region-less override at least as new as its regional entry is refused at start rather than skipped, with a remedy that keeps the uplift; the bundled entries carry the 10% uplift on every meter, on the data residency hosts for every model without a dated snapshot before 2026-03-05 and on `gov` for every model | `test_m45_a_call_through_a_data_residency_host_is_booked_with_the_uplift`, the other `test_m45_*` in `tests/unit/test_openai_residency.py`, `tests/unit/test_openai_residency_overrides.py`, `tests/unit/test_openai_residency_remedy.py` and `tests/unit/test_openai_residency_catalog.py` | ADR-0051, catalog-how-to.md section 8 (T-CAT-07) |
| M-46 | An OpenAI or Azure OpenAI chat or Responses answer is booked at the service tier it names: the catalog entry's `service_tiers` multiplier, the dearest listed tier (never below 1) for a tier the entry does not list, and at least the hold as well where the entry lists no tiers; an answer that names none costs the dearest listed tier on OpenAI's own hosts, the standard tier elsewhere, and the meters where the entry lists no tiers (`core.cost.unnamed_tier`); a client may not name a tier, and on OpenAI's own hosts the request names the standard one; a stream that ends before its usage, or an answer without usable usage, is charged its hold at the tier it already named, never below the hold | the `test_m46_*` in `tests/integration/test_service_tiers.py` and `tests/unit/test_service_tiers.py` | ADR-0053, catalog-schema.md `service_tiers` (T-PRV-02) |
| M-47 | An ElevenLabs call names a voice listed in `elevenlabs.voices`, else it is refused before the hold; its hold and its charge are the input's characters times the voice's multiplier, rounded up, at the catalog price; `character-cost` (credits) can only raise the charge | `test_t_prv_03_m47_a_listed_dear_voice_is_held_and_charged_at_least_its_bill`, `test_t_prv_03_m47_an_unlisted_voice_is_refused_before_any_hold_or_upstream_call` and the other `test_m47_*` in `tests/integration/test_elevenlabs_voices.py`, `tests/contract/providers/elevenlabs/test_voices.py`, `tests/unit/test_config_voices.py`, `tests/unit/test_estimate.py` | ADR-0054, threat-model C-39 (T-PRV-03) |
| M-48 | A chat `thinking` budget is below the output ceiling that is held and forwarded; `thinking` holds only `type`, `budget_tokens` and `display`, and is never sent where the provider does not take it (OpenAI's own hosts, Azure OpenAI) | `test_m48_thinking_is_forwarded_unchanged_and_held_within_the_ceiling`, `test_m48_a_thinking_budget_not_below_the_ceiling_is_refused_before_any_hold` and the other `test_m48_*` in `tests/integration/test_chat_thinking.py` and `tests/contract/providers/openai/test_requests.py` | ADR-0058, protocol.md section 2.2 |
| M-49 | A model kill switch stops every call of its model, whatever name the call used: it matches the call's catalog id or any route key to that catalog id, in the hold (both reads, M-29) and at each beat of a call in flight (M-31) | the `test_*m49*` in `tests/unit/test_policy.py`, `tests/contract/test_kill_switch_route_keys.py` and `tests/integration/test_kill_switch_route_keys.py` | ADR-0059, protocol.md section 6 |
| M-50 | Cache writes an OpenAI-shaped answer reports are booked at the entry's write price wherever the answer counts them: the largest of `cache_write_tokens`, `cache_creation_tokens`, the top-level `cache_creation_input_tokens` and a split by lifetime (a LiteLLM proxy's fields by version), writes named only at the top level added to the input; a write counter that is no count is unreadable; on an `openai` deployment off OpenAI's own hosts, reported writes on an entry without `cache_write_per_mtok` cost at least the hold, and such a route is warned about at start and in `check-config`; behind such a server, usage whose input total is below its reads and writes costs at least the hold, and LiteLLM's `text_tokens` beside top-level writes is booked as plain input | the `test_m50_*` in `tests/contract/providers/openai/test_litellm_cache_writes.py` and `tests/integration/test_litellm_cache_writes.py` | ADR-0060, catalog-schema.md `cache_write_per_mtok` |
| M-51 | A chat cache mark (`cache_control` on a content part, a message or a tool definition) is accepted only where the route's catalog entry prices `cache_write_per_mtok`, and a `ttl: 1h` mark, on chat and on `/v1/messages`, only where that price is at least twice the input price, else refused before the hold naming the mark; the hold prices the whole prompt at the dearest input meter, so a prompt written to the cache in full is covered; top-level `cache_control` is refused | `test_m51_a_cached_agent_turn_is_forwarded_unchanged_and_held_as_written_in_full`, `test_m51_a_cached_agent_turn_is_refused_before_any_hold_without_a_write_price` and the other `test_m51_*` in `tests/integration/test_litellm_agent_loops.py` and `tests/contract/providers/openai/test_litellm_fields.py` | ADR-0061, protocol.md section 2.2 |
| M-52 | A LiteLLM response-cache hit is settled at zero only on a deployment configured `upstream: litellm` (refused at load on `api.openai.com`, an Azure OpenAI host and `api.anthropic.com`) and only when LiteLLM's cache-hit signal (`x-litellm-cache-key`) is present and `x-litellm-response-cost` is exactly zero; any other answer, a missing or malformed header, or a `direct` upstream is priced from its usage as before; LiteLLM's stated cost is recorded, never charged | `test_m52_four_identical_calls_through_a_litellm_cache_are_charged_once` and the other `test_m52_*` in `tests/integration/test_litellm_response_cache.py`, `tests/unit/test_upstream_facts.py` and `tests/contract/test_usage.py` | ADR-0063, configuration.md `upstream` |
| M-53 | A token count (`/v1/messages/count_tokens`) is never held, charged or booked, and reaches no pricing path; it is sent only to a deployment on `api.anthropic.com` or one with `forward_count_tokens: true` (`anthropic` only), else it is refused `invalid_request` before any contact; it is admitted with the key, model, kill switch and rate checks of a message, and its answer is relayed only when it carries a count, else it is an error; each count sent is logged without its body; `/v1/messages` accepts only the context edits that clear input (`clear_tool_uses_20250919`, `clear_thinking_20251015`, each field checked) and refuses compaction (`compact_*`) | `test_m53_a_token_count_is_relayed_and_never_held_or_charged`, `test_m53_a_failed_count_is_an_error_never_a_made_up_number` and the other `test_m53_*` in `tests/integration/test_cli_through_litellm.py`, `tests/unit/test_config_anthropic.py` and `tests/contract/providers/anthropic/test_cli_shapes.py` | ADR-0062, protocol.md section 2.7, configuration.md `forward_count_tokens` |
| M-54 | A cache write is charged per lifetime at its own meter (`cache_write_5m_per_mtok`, `cache_write_1h_per_mtok`) when the answer reports the split and the entry prices it, else at `cache_write_per_mtok`, which must be at least each split meter (else the catalog does not load); a split that cannot be read is no split, nor is one in an answer that reports `usage.iterations` anywhere in its usage or in an OpenAI-shaped stream; a 1-hour mark is accepted when the entry prices 1-hour writes (`cache_write_1h_per_mtok`, or `cache_write_per_mtok` at least twice input), else refused before the hold; the hold prices writes at the dearest price the settle could apply | `test_m54_a_5_minute_write_is_charged_at_the_5_minute_price`, `test_m54_a_bundled_anthropic_write_is_charged_at_the_price_of_its_lifetime` and the other `test_m54_*` in `tests/unit/test_cache_write_ttl.py`, `tests/contract/providers/test_cache_write_ttl_usage.py` and `tests/integration/test_cache_write_ttl.py` | ADR-0064, catalog-schema.md `cache_write_per_mtok` |
| M-55 | A GPT Image call (`/v1/images/generations`, `/v1/images/edits`; mode `image`) is held at `n` pictures, each at the output tokens of OpenAI's calculator (`limits.image_output`: patches and multipliers by quality) plus the safety margin, at the requested size and quality, or at 2880x2880 and the dearest priced quality when left to the model, priced at the dearer output meter; a route's `image_defaults` stand in for a size or quality left to the model, are sent and held, and load refuses one the entry could not hold; the prompt as text and each picture and mask at `limits.max_image_tokens` (else 61,000), once per picture made, at the dearer input meter; an exact half in the calculator's rounding is rounded up. A size the API refuses, a quality the entry does not price, `n` outside 1 to 10, streaming, partial pictures and fields that change the price are refused before the hold; an image entry without `limits.image_output` does not load. The charge is the usage: text input at `input_per_mtok`, other input at `image_input_per_mtok`, every output token at `image_output_per_mtok`; unreadable usage costs the full hold | `test_m55_a_generation_is_held_by_the_calculator_and_charged_its_usage`, `test_m55_no_size_holds_more_tokens_than_the_largest` and the other `test_m55_*` in `tests/unit/test_image_output.py`, `tests/contract/providers/openai/test_images.py`, `tests/unit/test_config_image_defaults.py`, `tests/unit/test_catalog.py` and `tests/integration/test_images.py` | ADR-0065, protocol.md 2.9 |
| M-56 | A Gemini image call (mode `image` with `limits.image_output.sizes`, `/v1/images/generations` and `/v1/images/edits` on a `google` route to the Gemini API) is held at one picture's tokens at the requested size, or the largest size the entry prices when the size is left to the model, plus `extra_tokens`, priced at the dearer output meter, and that ceiling is sent as `maxOutputTokens`; the prompt as text and each reference picture at `limits.max_image_tokens` (else 61,000). `n` other than 1, a `quality` other than `auto`, a size outside `512`, `1K`, `2K`, `4K` or one the entry does not price, a mask, more than 14 pictures, streaming and fields that GPT Image takes but this API does not are refused before the hold; a Vertex AI route to an image entry does not load, and the adapter refuses images on a bearer-token deployment; an entry gives `patches` (`openai` only) or `sizes` (`google` only), not both, and prices `output_per_mtok` with `sizes` only, at most `image_output_per_mtok`, and then no `image_input_per_mtok`. The charge is `usageMetadata`: prompt at `input_per_mtok`, candidate tokens called TEXT and thoughts at `output_per_mtok`, every other candidate token at `image_output_per_mtok`, thoughts too when a thought carries a picture; unreadable usage, or details that add up to more than the candidates, costs the full hold | `test_m56_a_gemini_generation_is_held_at_the_cap_sent_and_charged_its_usage`, `test_m56_the_hold_covers_the_cap_at_the_dearer_output_price_and_the_pictures_read` and the other `test_m56_*` in `tests/integration/test_gemini_images.py`, `tests/unit/test_gemini_image_hold.py`, `tests/contract/providers/google/test_images.py`, `tests/unit/test_config_image_defaults.py` and `tests/unit/test_catalog.py` | ADR-0066, protocol.md 2.9 |
