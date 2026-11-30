# Issues and pull requests

How to report a problem or suggest an improvement, and how changes come back as pull requests.

## Secrets and privacy (always)

- Never paste API keys, virtual keys (`sg-…`, `sga-…`), the key pepper, database URLs or any other secret into an
  issue, a pull request, a commit, a test or a screenshot. Use obviously fake values in examples.
- Never paste prompts, model outputs or personal data from a deployment. Refer to calls by request id
  (`X-Spendgate-Request-Id`) and describe data in general terms.
- Keep logs short and remove anything secret or personal first.

## Security problems

A way to bypass a budget or a limit, send an unpriced or unknown model to a provider, leak a key, bypass
auth, escape the perimeter or corrupt the ledger is a **vulnerability**, whatever its severity: report it
privately through a GitHub security advisory, never as a public issue. If you are not sure, report it
privately. See the scope in [SECURITY.md](../SECURITY.md). Coding assistants follow the security triage in
[AGENTS.md](../AGENTS.md).

## Opening an issue

Go to **Issues → New issue** and pick a form:

| Form | Use it for |
|---|---|
| **Bug report** | Something does not work: an error, a wrong charge, a hold that never settles, a refused call that should pass. |
| **Wrong or missing price** | A catalog price is wrong, stale or missing, or a model is retired. Give the provider's own page as the source. |
| **Idea or improvement** | A new feature, provider or deployment pattern, or a change to how something works. |

One problem per issue. Say what happened, what you expected, how to reproduce it, the version and the severity.

Labels: `bug`, `prices`, `enhancement` (set by the forms); add `money` when charging or budgets can be wrong,
`documentation` for docs-only issues.

## Issues and the roadmap

Issues are problems and started work; the [roadmap](../ROADMAP.md) is larger work nobody has started.

- **Opening.** A defect found and not fixed in the same pull request, or a step left for later, gets an issue; a
  line in a description or a changelog is not enough.
- **Closing.** "Closes #N" only when all of it is resolved; otherwise "Part of #N" and a comment on what is left.
  Closed without a change: say why, as "not planned". Example: #123, closed by #130, which credits the reporter.
- **Starting a roadmap item.** Open an issue and link it from the item.
- **Finishing one.** The pull request that finishes it moves the item to "Done"; the release pull request adds the
  version. What remains stays in place, reworded. Example: "Soft-threshold webhook alerts before a cap is reached
  (0.2.0)".
- **Dropping one.** Delete it, or move it to "Not planned" when people are likely to ask again.
- **A limitation** users can meet, added or removed: update the roadmap's known limitations.

## Pull requests

- One issue or one small group per branch, from `main`, named `<type>/<short-kebab-description>`
  (type: feat, fix, docs, chore, refactor, test, ci, perf, build, deps, prices, release); the PR says "Closes #N".
- Fill in every section of the [pull request template](../.github/pull_request_template.md), as
  [CONTRIBUTING.md section 4](../CONTRIBUTING.md#4-change-management) says.
- CI must be green before merging. Behaviour that touches money needs a test that fails before the fix.
