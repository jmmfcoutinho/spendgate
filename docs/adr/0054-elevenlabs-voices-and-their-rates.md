# ADR-0054: Only listed ElevenLabs voices, each held and booked at its rate

**Status:** Accepted
**Date:** 2026-12-02

## Context

ElevenLabs bills text-to-speech by the characters of the text, at a price per 1,000 characters that
the catalog lists per model. A Voice Library voice can carry its own rate, set by its owner: it then
costs more per character. ElevenLabs' help page "What are custom rates and credit multipliers?" says
such a voice "will cost more credits to generate", that the multiplier is "based on the custom rate
chosen by the voice owner as well as the subscription plan of the user of the voice", and that custom
rates are "a legacy feature that is no longer available for newly shared voices". The shared-voices
API gives each voice a `rate` and a `fiat_rate`, "The rate of the voice in USD per 1000 credits. null
if default". No page gives a largest rate. The API pricing page says "Dollar prices are the same on
every plan" and "Self-serve plans deduct credits at a plan-specific rate", and gives no price for a
credit. Sources, read 2026-12-02:
[custom rates](https://elevenlabs.io/docs/help-center/product/voices/voice-library/what-are-custom-rates-and-credit-multipliers),
[shared voices](https://elevenlabs.io/docs/api-reference/voices/voice-library/get-shared),
[API pricing](https://elevenlabs.io/pricing/api).

Measured on one account (2026-12-02), 37 characters on `eleven_flash_v2_5` (0.04 USD per 1,000
characters): a voice at the standard rate was billed 0.0014 USD and answered `character-cost: 7`; a
Library voice with `rate` 2.0 and `fiat_rate` 0.25 was billed 0.00315 USD and answered 16. The
`character-cost` header counts the credits charged, not characters. Any voice id works, also one the
account has not added (the call adds it).

spendgate held the input's characters at the catalog price and booked the larger of them and the
header, read as characters. The voice was not part of either. A caller could name a dearer voice and
spend past the hold and the budget, by the voice's multiplier (2.25 for the voice above on that plan),
while the header never raised the booking: on that plan a Flash credit was worth five characters.

The header cannot price the call: a credit's price depends on the plan and is not published, so any
fixed price per credit books some plan wrong. What the operator can know is each voice's multiplier on
their own plan.

## Decision

- **`elevenlabs.voices`** maps each voice id callers may name to its credit multiplier on the
  operator's plan: an integer or a quoted decimal from 1 to 100 with at most four decimals (`1` for a
  voice at the standard rate). Every ElevenLabs deployment shares the list; with several accounts the
  operator lists the highest multiplier any of them pays. A key that is no voice id, or a multiplier
  outside that range or not exact, stops the configuration from loading.
- **A voice that is not listed is refused** `invalid_request`, param `voice`, before anything is held
  or sent. With no list, every ElevenLabs call is refused; `check-config`, `serve` and library mode
  warn at start once per ElevenLabs route. There is no default list: ElevenLabs retires its default
  voices on 2026-12-31 (its page "What are Default voices?"), and no page says that its own or an
  account's voices are at the standard rate.
- **The hold and the charge are the same**: the input's characters times the voice's multiplier,
  rounded up to a whole character, at the catalog price (M-47). The adapter names those characters on
  the rendered body (`Sent.characters`), and the estimate holds the larger of them and the input's
  length, so the hold covers what ElevenLabs bills for the voices as listed (M-42).
- **`character-cost` can only raise the charge.** We take a character at the standard rate to cost at
  most one credit (ElevenLabs' help pages give one credit per character on its website; the API was
  measured at 0.2 on Flash and 0.4 on Multilingual v2), so credits above the characters booked show a
  voice dearer than listed. They are then booked as characters, as
  an overrun past the hold (M-03), and a warning names the voice and the two counts. A lower, missing
  or unreadable header leaves the booking as held.

## Consequences

- Every ElevenLabs deployment refuses every call until its operator lists the voices callers use. An
  upgrade note says so.
- A voice listed below its real rate is under-booked by up to the difference, unless the difference
  is large enough to show in the header; the header cannot be priced, so nothing smaller is seen.
- A plan change can change a voice's multiplier; the operator updates the list. The list is read at
  start, so a change needs a restart (SIGHUP re-reads only secrets).
- The Voice Library API's `rate` is not the multiplier on the operator's plan (the measured voice had
  `rate` 2.0 and cost 2.25 times as much); the operations guide says to measure it.
- Holds for listed dearer voices are larger, so a budget near its end refuses them earlier than the
  same text with a standard voice.
- Streaming speech and the other ElevenLabs endpoints that take a voice (streaming, timestamps,
  speech-to-speech) are not served: the adapter builds only `POST /v1/text-to-speech/{voice_id}`.

## Alternatives

- **A price per credit set by the operator, and the header booked at it.** Exact for every voice, but
  the hold still needs a largest multiplier, so the operator sets two values instead of one per voice.
- **A bundled price per credit.** Not published; any value books some plans wrong.
- **A largest multiplier for every call.** No published bound; it holds every honest call higher.
- **Looking the voice up before each call.** An extra upstream call, a wider key permission, and the
  plan's credit price would still be needed.
- **A bundled list of ElevenLabs' default voices.** They expire on 2026-12-31.
