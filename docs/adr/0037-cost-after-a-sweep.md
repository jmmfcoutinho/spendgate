# ADR-0037: The cost of a call whose hold was swept is the charge the ledger kept

**Status:** Accepted (extends [ADR-0009](0009-review-hardening.md), "no cost header unless booked")
**Date:** 2026-12-01

## Context

When a call outlives its lease, a sweeper charges its full hold. The call's own close then comes
late: it books only what the usage costs above the hold (M-04), and a release frees nothing. The
reply still reported what the gateway had decided to charge: the usage, or zero for a release or a
provider 4xx. So `X-Spendgate-Cost`, a stream's cost comment, the `call` log line and
`spendgate_spend_nano_total` could be far below what the ledger and the budgets carried (#124).

ADR-0009 and protocol section 5 define the header as the cost the ledger booked.

## Decision

- A settle or release returns the request's whole charge in the ledger after the call
  (`Settlement.total_nano`), whoever booked it. What is booked, and the order of writes and locks,
  do not change.
- When the ledger answers the close, that charge is what the header, the stream's comment, library
  mode's replies, the `call` log line and the spend metric carry. A release that finds its hold
  swept counts as charged: `SettledEvent.released` and the settle span's `spendgate.released` are
  false, and `charged` on a `spendgate.internal` line is true.
- When the ledger does not answer, nothing changes: no header and no comment, and the log line and
  the metric carry the gateway's decision.
- Replies made outside a close (refusals, a hold or a reply that failed in the gateway) are not
  touched by this decision.
- **No cost-basis header** (`X-Spendgate-Cost-Basis: swept` was suggested). It would be new public
  surface to keep, for a rare case, and no client could act on it: the value is already defined as
  what was booked, and the request id leads to the call's row, where `settled_by: sweeper` and
  `usage_cost_nano` beside `charged_nano` say the same and more.

## Consequences

- Public behaviour: after a sweep the header, the comment, the log line and the metric can be higher
  than before, and an error reply (a 4xx or 429) can carry a cost above zero. A client that bills
  usage through must read `usage_cost_nano` (`GET /admin/v1/calls/{request_id}`; null when no usage
  was reported) or `spendgate usage --basis usage` instead. Through the admin API both need a key
  with `usage:read`.
- A `MoneyLedger` of your own that does not fill `total_nano` sends no cost header and no comment.
- No configuration, error code, schema or migration change.
