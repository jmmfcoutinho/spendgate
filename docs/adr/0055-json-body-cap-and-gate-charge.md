# ADR-0055: A gate charge that covers the measured peak, and a 1 MiB JSON cap from 0.8.0

**Status:** Accepted (amends [ADR-0049](0049-hold-covers-what-is-sent.md), what its memory table is
used for; the 1 MiB default amends [ADR-0009](0009-review-hardening.md) from 0.8.0, and is not in
effect before)
**Date:** 2026-12-04

## Context

The process gate (`pipeline.intake.Gate`) bounds the body memory of the requests in flight. It
charges a JSON body its bytes times a factor, `JSON_AMPLIFICATION`, and refuses with 429
`rate_limited` what it cannot take. The factor was 32, from an earlier measurement of one shape
(`[{},{},...]`, 24 times its size).

ADR-0049 added a table of shapes whose peak memory before the send is asserted
(`tests/integration/test_sent_within_hold.py`, 64 KiB bodies, every shape on the OpenAI, Gemini and
Bedrock adapters, plain and with one wide character; `make test-memory` runs the rows `make test`
leaves out). Its ceiling is 52 times the body, and the deeply nested shapes (90 to 95 levels) come
close to it:

| Shape (64 KiB) | Peak, times the body, the body's own bytes aside |
|---|---|
| Lists 95 deep in tool arguments, one emoji (Gemini, Bedrock) | 50.3 |
| Lists 90 deep in a response schema, one emoji (Bedrock) | 50.3 |
| Lists 95 deep in a tool's parameters, one emoji (every adapter) | 47.5 |
| Lists 90 deep in a response schema, plain (Bedrock) | 46.8 |
| Lists 95 deep in tool arguments, plain (Gemini, Bedrock) | 46.6 |
| Objects 95 deep in a tool's parameters, one emoji (OpenAI) | 40.4 |

The deeply nested shapes at 1 MiB took 47.6 to 49.9 times. So a burst of such bodies that the
gate admitted at 32 could hold about one and a half times the memory the gate thought it had given
out.

The default JSON cap is 4 MiB (`server.max_json_body_bytes`, ADR-0009). Steps 1 to 8 (parse,
count, render; no send) are CPU work on the one event loop. Measured best of three on one laptop:

| Shape | 1 MiB | 4 MiB |
|---|---|---|
| Lists nested in a tool's parameters, Gemini | 0.48 s | 2.07 s |
| Lists nested in tool arguments, Bedrock | 0.45 s | 1.90 s |
| Objects in a tool's parameters, Gemini | 0.23 s | 1.01 s |
| Floats in a tool's parameters, Gemini | 0.28 s | 1.15 s |
| Short messages, OpenAI | 0.11 s | 0.44 s |

While that runs, no other request on the process moves: streams pause, other keys wait.

## Decision

- **The gate charges a JSON byte 56 times** (`intake.JSON_AMPLIFICATION`), from 0.7.1: the byte
  itself, the table's ceiling of 52, and a little room. The table's ceiling stays 52, and
  `test_t_dos_07_the_gate_charges_a_json_byte_at_least_the_peak_of_the_bodies_named_here` fails if
  the factor falls below the ceiling plus the body's bytes. A new shape that raises the ceiling
  raises the factor with it.
- **The default JSON cap becomes 1 MiB in 0.8.0** (`DEFAULT_MAX_JSON_BODY_BYTES = 1_048_576`). It
  is decided, not in effect: 0.7.1 keeps 4 MiB, so that a patch release refuses no request it
  accepted before. The setting stays: `server.max_json_body_bytes` raises it, as now, with no other
  upper bound. A larger body gets the error it always got, 413 `request_too_large` with
  `details.max_body_bytes`, before any byte is read when `Content-Length` says so, and at the read
  cap otherwise. 0.8.0's changelog carries the upgrade note.
- The gate's memory stays `max(384 MiB, max_body_bytes x 3, max_json_body_bytes x 56)`. At either
  default that is 384 MiB, as before.

## Consequences

From 0.7.1, with the 4 MiB cap:

- Each JSON body weighs more in the gate. A 4 MiB body weighs 224 MiB, where it weighed 128 MiB,
  so one at a time fits in the default gate, where three did; requests that do not fit meanwhile
  get 429 `rate_limited`. One key may hold a quarter of the gate (96 MiB) and can always have one
  request in flight: a body over about 1.7 MiB (96 / 56; it was about 3 MiB) is admitted only when
  its key has nothing else in flight. Small bodies are unaffected in practice: a 20 KiB chat
  request weighs 1.1 MiB.
- An operator who raises the cap past about 6.8 MiB (384 MiB / 56; it was 12 MiB) raises the gate's
  memory, and needs a container that much larger than the reference 512 MiB: about the gate's
  memory plus 128 MiB for the interpreter and the ledger. Event-loop time grows with the cap, about
  half a second a MiB for the worst shapes above.
- Money is untouched: holds, charges and refusals of the calls that are admitted are as before.
- Neither number is a bound for every body. ADR-0049 still holds: memory is asserted on the shapes
  the table names, and the container needs headroom above the gate.

From 0.8.0, with the 1 MiB default:

- A client that sends a JSON body over 1 MiB is refused unless the operator raises the cap. Bodies
  that reach it are mostly inline images over about 750 KB (a base64 data URL is a third larger
  than the image), agent and chat clients with long histories (200,000 tokens is about 0.8 to
  1 MB), long documents pasted into one request, and large embedding batches.
- A 1 MiB body weighs 56 MiB, where it weighed 32 MiB: about six fit at once in the default gate,
  where twelve did, and one key holds one at a time, where it held three.
- Setting `max_json_body_bytes: 4194304` keeps 0.7.1's cap and its costs above.

## Rejected

- **Keep 4 MiB for good, with the new factor:** one 4 MiB body weighs 224 MiB, more than a key's
  quarter, and still holds the event loop for seconds.
- **Lower the default in 0.7.1:** it would refuse requests that worked, in a patch release.
- **Parse in a thread:** `json.loads` and the render hold the GIL (on the usual build), so the
  loop still waits; a process pool would copy the body and its objects across, and is a larger
  change.
- **Bound the element count before parsing:** a second parser to keep in step with Python's, for
  the same result as a smaller cap on the shapes measured.
- **A factor of 64:** more headroom than the table needs, paid by every honest request.
