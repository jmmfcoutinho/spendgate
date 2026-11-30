## What and why

<!-- What changes, and the reason. Link the issue. -->

## Rule or target affected

<!-- Money rule, threat-model row or size target this touches. Say so if it needs the security-focused
review, or is something the maintainer is told first (CONTRIBUTING.md section 4). -->

## Tests

<!-- Tests added or changed, named for the rule they prove. -->

## Gate output

<!-- Paste `make check` result and the lightweight report delta
(`uv run python scripts/lightweight_report.py`). -->

## ADR

<!-- Link the ADR if public behaviour changed (config format, error codes, endpoints,
ledger schema, default policy, new runtime dependency, raised size limit). Otherwise "n/a". -->

## Documents

<!-- The rows of the change table (CONTRIBUTING.md section 4) that apply, what you updated, and what
you checked and found not applicable, with why. -->

## Checklist

<!-- Tick each line, or end it with "(n/a: reason)", three words or more on the same line. The last
two lines are always ticked. CI checks this. -->

- [ ] CHANGELOG.md updated
- [ ] No new runtime dependency (or justified in an ADR)
- [ ] No secrets, real keys or personal data in the diff
- [ ] Compared with the scope in SECURITY.md: not a security fix, or its advisory is already published
