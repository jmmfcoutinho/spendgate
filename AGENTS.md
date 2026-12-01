# Instructions for coding assistants

For any coding assistant a contributor uses in this repository. Humans follow the same rules in
[CONTRIBUTING.md](CONTRIBUTING.md); where they differ, CONTRIBUTING.md wins.

## What this is

spendgate is a small, auditable LLM spend guard: a Python SDK plus a proxy that holds provider
keys and refuses any call that could break a budget. Start with
[docs/design-summary.md](docs/design-summary.md), then [docs/architecture.md](docs/architecture.md).
Planned work is in [ROADMAP.md](ROADMAP.md).

## Rules

- **Follow the design.** `docs/` is the spec. A change to public behaviour (config, error codes,
  endpoints, ledger schema, default policy, a new runtime dependency) needs an ADR in `docs/adr/`.
- **Respect the layers:** `cli > gateway | local > pipeline > ledger, providers, config, client > core`.
  `core` is pure: no I/O, no internal imports. `uv run lint-imports` enforces this.
- **Money is integer nano-units**, never `float`. Fail closed on anything unknown.
- **Keep it small.** Modules at most 400 and functions at most 50 ruff-formatted lines (hard,
  `make size`; `# fmt: skip` only on module- or class-level tables), at most 6 runtime
  dependencies. Readable over clever; comments explain why, not what.
- **No network in tests.** Inject the clock; never `sleep`. Mark real-provider tests `live`.
- **Every money rule has a test named for it** (rule ids `M-NN` in CONTRIBUTING.md section 7).
- **Run `make check` before declaring work done.** All gates must pass.
- **Never commit secrets,** real API keys or personal data. Use obviously fake values in tests.
- **Commits:** Conventional Commits, small logical blocks, authored and committed as the contributor,
  never under an assistant's own git identity (CI rejects it).

## Issues and pull requests

- Report problems and ideas as GitHub issues with the forms in `.github/ISSUE_TEMPLATE/` (bug, wrong or missing
  price, idea); follow `docs/issues-and-prs.md`.
- **Open issues only when the user asks.** Show the draft first unless the user already asked you to open it.
- Never put secrets (API keys, `sg-`/`sga-` keys, the pepper, database URLs), prompts, model outputs or personal
  data in issues, PRs, commits or tests. Use obviously fake values.
- Every finding goes through the security triage below before anything about it is public.
- One issue or small group per branch from `main`; the PR uses `.github/pull_request_template.md` and says
  "Closes #N"; merge only with CI green.

## Before opening a pull request

After the security triage, on the final diff (`git diff --stat` against the base):

1. Walk the change table in CONTRIBUTING.md section 4 row by row and update what each matching row names.
   Write the changelog entry, upgrade note and description by the standards under it.
2. In the description's "Documents" section, say which rows apply, what you updated, and what you checked and
   found not applicable, with why. Claim only checks you made.
3. If the change needs the security-focused review, say so. Never record your own work as reviewed.

## Security triage (before anything is public)

Do this for every finding, before the first issue, pull request, pushed branch, commit message, changelog
line, comment or alert dismissal that mentions it.

1. **Compare it with the scope in [SECURITY.md](SECURITY.md):** bypass of a budget or limit, unpriced or
   unknown model reaching upstream, key leakage, auth bypass, perimeter escape, ledger corruption.
2. **In scope, or unsure: keep it private.** Tell the maintainer and wait for their decision. A low severity,
   a "hardening" label, needing an admin key or an unusual configuration does not make it public.
3. **Ship the fix privately.** Build and gate it locally and hand it to the maintainer, who ships it through
   the advisory's private fork (`docs/releasing.md`). Nothing about it is public before the maintainer
   merges it from the advisory page, and nothing is added between that merge and the advisory's publication
   beyond what `docs/releasing.md` allows.
4. **Out of scope:** say why in the draft, then continue as an ordinary issue.
5. **Found while working on something public** (a test, a review, another fix): stop, keep it out of
   that branch, and go to step 1. Work that is in scope or undecided is committed only in a separate clone
   with its remote removed or its push address disabled; a worktree of the same clone shares its remote.
6. **Already public by mistake:** tell the maintainer at once. Do not edit, delete or add detail on your own;
   they decide on the advisory, the public text and how soon to release.

Work handed to another assistant or agent carries these rules in its instructions, and its result goes through
the triage again before it is published.

## Reporting and shipping

- **Say where a fact comes from.** A provider behaviour, code, limit or price written from memory is labelled
  so, and is confirmed against its source before the change is merged.
- **Before a merge, follow "Review" in CONTRIBUTING.md section 4:** who reviews, what the maintainer is told
  first (tell them in your session), and where it is recorded.
- **Before asking for a release or merge decision, list what is still open** from the tracker, not from memory.
- **Merge, tag, publish an advisory or dismiss an alert only when the maintainer asked for that item.** An
  earlier approval does not cover a new one. Approving a deployment is always the maintainer's own step.
- **Keep evidence you cite** (scripts, inputs, logs) somewhere that lasts, never only in a temporary folder.
