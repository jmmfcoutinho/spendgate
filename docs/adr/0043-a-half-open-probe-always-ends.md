# ADR-0043: A half-open probe always ends, and an attempt says only what it knows

**Status:** Accepted (extends [ADR-0033](0033-caller-caused-errors-do-not-open-the-breaker.md), amends [ADR-0021](0021-short-throttle-cooldown.md), half-open)
**Date:** 2026-11-30

## Context

A deployment's circuit breaker is shared by every key routed to it. Three faults let one key, or no
attacker at all, refuse the deployment to everyone:

- **A probe that ended without an answer kept its place.** After the cooldown the breaker let one
  probe through and freed its place only on a success, a failure or a 429. A probe the adapter could
  not translate, whose credentials could not be readied, that its client cancelled or that met
  `server.max_request_seconds` told the breaker nothing, so no other call was admitted until the
  process restarted.
- **What the caller's own text or chosen size causes counted as a failure.** A stream over an SSE
  limit and a buffered answer over the size cap were failures of the deployment. The 64 KiB line
  limit made this easy: an event is one `data:` line, so it was the real event limit (the documented
  one is 1 MiB), and a Responses stream that echoes long `instructions` broke on it. Its usage was
  then discarded and the full hold charged.
- **A stream counted twice:** a success at its head and, if it broke, a failure at its end.

## Decision

- **A permit, left like a file.** `DeploymentHealth.allow` returns a `Permit` or None. The failover
  loop runs each attempt inside `with permit:`; leaving it frees the half-open place, whatever ended
  the attempt (a return, an exception, a cancel, an interrupt, the coroutine being closed). No ending
  has to remember to, and no list of endings is kept. The place is held only there: a stream that has
  its head no longer holds it.
- **One more each cooldown, as a last resort.** While a probe is out, half-open lets one more call
  through beside it every `cooldown_seconds`, the pace at which a failing deployment is probed
  anyway. The pace is that of admission: calls admitted a cooldown apart that then wait for the same
  slow identity endpoint are sent together when it answers. So a probe that hangs, or is lost on a path nobody thought of, costs the others one cooldown
  and not the request deadline. A call that ends without having sent anything gives that place back,
  if no later call has taken it, so calls that cost nothing use up none. The place is offered only to
  a call that has tried nothing and has no other deployment to try or to wait for: it may hang as the
  probe does, be charged its hold, and cannot fail over. The probe's own failure reopens the breaker;
  the failure of a call beside it counts in the failure window like any other (`min_requests`,
  `failure_threshold_pct`), or one bad call could discard a slow, healthy probe. Any success closes.
- **A verdict per ending, in one table** (`core.verdicts`, total over the error codes):

  | Ending | Says |
  |---|---|
  | Never sent: refused by `translate` or `prepare`, either raising, a request the HTTP library cannot build, our own connection pool full | nothing |
  | Stopped before an answer or a stream's head: client cancel, `max_request_seconds`, shutdown, anything raised into it | nothing |
  | A buffered answer over the size cap, or one our adapter raised on | nothing, unless the status alone is a fault |
  | A complete answer, a stream's 2xx head, any 4xx not listed below | working |
  | A stream that then ends normally, crosses a size limit, is stopped by us or its client (kill switch, lease, session time, deadline, disconnect, shutdown), or on which our relay raises | nothing more: its head stands |
  | A stream the provider then cuts or garbles | broken, in place of its head |
  | Connection, TLS, proxy or DNS failure, a timeout or cut on the wire, a 5xx, 408, 401, 1xx or 3xx, a code the adapter marks `deployment_fault` | broken |
  | 429 (529 for `anthropic`), and a charged throttle on another status (ADR-0044) | cools, as ADR-0021 says |

  Nothing is neither a success nor a failure: it does not close a half-open breaker, reopen it, or
  change the failure share.
- **One result per attempt.** A stream's head is an answer and counts at once. If the provider breaks
  the stream later, that entry is withdrawn and a failure is added, dated when the stream broke: dated
  at its head, a stream cut after 40 s would be good for 40 of the window's 60 s and bad for 20.
  Nothing is counted in flight: a stream that nobody reads, ends or closes is one past result, and
  leaves the window like any other.
- **A failure from before the latest trip** says nothing while half-open, where the probe decides, and
  counts once the breaker has closed: a provider that still fails those calls is failing now. An answer
  is news about now, whenever its call was sent: in half-open it closes the breaker, as before. A 429
  always counts.
- **The SSE line limit equals the event limit, 1 MiB,** and an unfinished event and the line after it
  share it. The parser keeps them as bytes and searches a long line once. A relay remembers counters
  between events, never a parsed event. Which error ends an SSE stream, its limits
  included, does not depend on its chunks (Bedrock's binary frames are not SSE and make no such
  promise).
- **The charge rule is unchanged:** a cut stream is charged its final usage if seen, else the full
  hold (M-13). What a call is charged does change where an event is between 64 KiB and 1 MiB: its
  usage is now read. That is nearly always less than the hold, and more where the provider goes on
  after its "final" usage, which is then not trusted.

## Measured

Share of the calls admitted, on 0.6.0 and on this decision. The provider is healthy unless stated; "bad
call" is one key's call that draws a 5xx. G: through the whole gateway with a scripted provider. The
others simulate `core.health` alone for ten minutes, with one seed or the mean of five. They compare
designs and do not predict a real provider.

| Case | 0.6.0 | this |
|---|---|---|
| G: cold start, 2 streams/s of 6 s, 1 bad call/s | 100 % | 100 % |
| G: after an outage, 3 streams/s of 4 s, 1 bad call/s | 100 % | 100 % |
| G: a slow call holds the probe, then 1 bad call/s from second 30, repeated; 1 stream/s of 10 s | 0 % | 99 % |
| G: a slow call holds the probe, 10 free calls/s beside it; first call of another key served | never | at 5 s |
| G: provider cuts every stream after 40 s, 1 stream each 4 s | 63 % | 63 % |
| Background 5 % 5xx, 20 streams/s of 20 s, after an outage | 99 % | 99 % |
| Background 5 % 429, 20 streams/s of 10 s, after an outage | 71 % | 71 % |
| Background 5 % 5xx, 20 buffered calls/s of 45 s, cold start / after an outage | 93 / 85 % | 93 / 87 % |
| 30 % of streams cut after 40 s, 5/s | 100 % | 100 % |
| All streams cut at once by a provider restart, 20/s | 100 % | 99 % |
| One key takes the place with slow calls as often as it can, 5 streams/s | 0 % | 96 % |
| One key sends 10 bad calls/s, 5 streams/s | 6 % | 6 % |
| Provider answers 504 after 60 s, from an open breaker, 20 calls/s: calls sent | 10 | 110 |
| The same from a closed breaker, 5 calls/s: share of calls sent | 12 % | 13 % |
| Provider never answers, clients leave after 60 s, from an open breaker: calls sent | 1 | 119 |
| 70 % 504 after 60 s, 30 % answers in 2 s, 5/s | 52 % | 59 % |
| 70 % 504 after 10 s, 30 % answers in 2 s, 5/s | 27 % | 37 % |

A provider that cuts every stream, by how long after its head, at 1 / 5 / 20 streams a
second (the mean of eight seeds):

| Cut after | 0.6.0 | this |
|---|---|---|
| 0.5 s | 40 / 18 / 19 % | 52 / 21 / 12 % |
| 2 s | 53 / 91 / 93 % | 55 / 39 / 41 % |
| 5 s | 84 / 93 / 93 % | 64 / 65 / 65 % |
| 10 s | 89 / 88 / 88 % | 71 / 66 / 66 % |
| 20 s | 88 / 83 / 82 % | 77 / 69 / 68 % |
| 31 s | 87 / 78 / 74 % | 80 / 73 / 69 % |
| 40 s | 84 / 76 / 77 % | 82 / 74 / 68 % |
| 55 s | 85 / 74 / 73 % | 86 / 78 / 74 % |
| 65 s | 84 / 72 / 72 % | 89 / 78 / 73 % |
| 90 s | 85 / 72 / 70 % | 88 / 78 / 70 % |
| 120 s | 82 / 67 / 62 % | 87 / 72 / 63 % |
| 300 s | 87 / 71 / 64 % | 89 / 82 / 66 % |
| uniform, 1 to 60 s | 87 / 79 / 74 % | 78 / 72 / 64 % |

## Considered

- *Report the missing endings to the breaker one by one.* It is how the fault came about: the next
  path nobody lists leaks again.
- *Count a stream at its end only.* Failures arrive in under a second and successes after the whole
  stream, so a healthy streaming deployment with any background of failures opens, and one key can
  open it (the table).
- *Count it at its end, with open streams in the denominator.* The same protection while the streams
  run, but a count that every ending must give back, and buffered and throttled calls not helped.
- *Turn the head's entry into a failure where it stands.* A provider that cuts every stream 30 to 60 s
  after its head then never opens the breaker. *Dating the failure when it happens, and ignoring
  failures from before the trip for ever:* it opens, but 92 to 98 % of the calls are still admitted.
- *Half-open for everyone after 30 s.* A provider that fails slowly or hangs gets all the traffic of
  each half-open period; and as the limit is per half-open, whoever reopens the breaker restarts it.
- *No limit, the permit only.* A hung provider, or a task that is lost, would hold it for the request
  deadline or for ever.
- *One more call every 2 s instead of every cooldown.* Recovers a little sooner behind a slow probe,
  and sends a provider that hangs or fails slowly two and a half times as many calls.
- *Count limit breaches per key.* A second health table, and several keys still open the shared one.
- *A larger event limit* (the JSON body may be 4 MiB, so an echo of it may be too). Each open stream
  could then hold four times the memory.

## Consequences

- A provider that really sends endless or oversize streams does not open the breaker. Each is still
  cut at its limit and charged.
- A provider that cuts every stream opens the breaker at each duration and rate measured (the second
  table). From 5 to 40 s after the head less is admitted than on 0.6.0, by up to 29 points. From 55 s on
  more is, by up to 11 points (300 s at 5 streams a second), because there the failures are half of
  the window, which is the threshold, on both. Below 5 s it depends on the rate: much less at 2 s and
  5 or 20 a second, more at 0.5 s and 1 or 5 a second (by up to 12 points) and at 2 s and 1 a second.
- A provider that hangs, or fails slowly, is given one call each cooldown where one call used to block
  all others until its deadline, when its alias has no other deployment to use: in the table, 110
  calls in ten minutes instead of 10 for a 504 after 60 s. Those callers are charged as any timeout
  is. The pace is per gateway process. With another deployment to use, only the probe is sent.
- The price of that: while another deployment serves the alias, a deployment whose probe hangs is not
  tried again until the probe ends (at `server.max_request_seconds` at the latest), as in 0.6.0.
- How long a hung probe keeps the others waiting scales with `cooldown_seconds`: with 120 s, 60 % of one
  call a second were admitted over ten minutes, with 30 s 90 %, with 5 s 98 %.
- A slow provider that fails most of its calls is sent more of them than in 0.6.0 (the table).
- A breaker closed by a stream's head is closed, also if that stream is cut later; it then takes
  `min_requests` to reopen, as it did.
- What this does not bound: a key whose failing calls are at least `failure_threshold_pct` of a
  deployment's traffic keeps opening it, and one that is first after each cooldown with a call the
  provider answers 5xx reopens it each time. Each such call is charged to it in full. This is as it
  was (the first table). One slow call that holds the probe delays the others by one cooldown; a caller
  that also wins each place beside it with a call it pays for delays them until one of theirs wins, and
  no fixed time bounds that. A call whose credentials take long to ready holds its place meanwhile.
- An event over 1 MiB is still cut and charged in full: a Responses stream with instructions near
  that size cannot be relayed.
- Memory is bounded per open stream: less than 1.5 MiB held by the parser for an unfinished event, plus
  one outgoing event. Tested with 16 streams (under 24 MiB held, under 128 MiB peak while parsing)
  on chat through the OpenAI adapter in six shapes, and with one event per stream on the OpenAI,
  Anthropic and Gemini adapters. Not covered: more streams than that (it grows with their number),
  compressed bodies, and the memory of the HTTP library.
- A relay that raises at the end of a stream ends it with the error event and `relay_error`; it used
  to be recorded as `cancelled`. The charge is the same.
- A clock set back while the breaker is open extends the refusal by `max_cooldown_seconds` at most,
  from the first call after it.
- No new configuration key, error code, endpoint, ledger change or dependency.
