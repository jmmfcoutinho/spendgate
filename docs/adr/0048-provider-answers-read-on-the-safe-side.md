# ADR-0048: A provider's usage and error codes are read on the safe side

**Status:** Proposed (extends M-13, [ADR-0031](0031-transcription-output-ceiling.md) and
[ADR-0033](0033-caller-caused-errors-do-not-open-the-breaker.md)); amended 2026-12-04: the legacy
ElevenLabs `status` behind the code `unauthorized` (#147)
**Date:** 2026-12-01

## Context

What a call costs and whether it counts towards the shared circuit breaker rest on what an adapter
reads in the provider's answer. In five places the reading was looser than the provider's own
documentation allows. The pages were read on 2026-12-01.

- **Final usage meant something else in each adapter.** Anthropic's first `message_delta` was final, but
  its [streams](https://platform.claude.com/docs/en/build-with-claude/streaming) have "one or more", and
  content after it was ignored. Bedrock kept an earlier `metadata` when a later one could not be read.
  On OpenAI, Azure and Bedrock a later, smaller usage replaced a larger one.
- **A transcription's tokens were priced as text when the answer did not split them.** OpenAI's
  [reference](https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create)
  types `input_token_details` and its `audio_tokens` as optional. 10,000 audio tokens of Azure
  gpt-4o-transcribe were booked at 0.026 USD and not 0.061 USD.
- **Cached tokens were all taken for text.** `cached_tokens` covers text and audio together, but the
  audio was taken out of the input and not out of the cached part. No bundled transcription entry
  has a cached price, so only a custom catalog was affected.
- **A transcript was held below Microsoft's limit.** Microsoft's catalog page of
  [gpt-4o-mini-transcribe](https://ai.azure.com/catalog/models/gpt-4o-mini-transcribe) (version
  2025-12-15) says "Token limits 4096 output"; OpenAI's page of the same model says 2,000, and 2,000
  was held. No request field bounds a transcript, so a call could cost more than its hold.
- **Any ElevenLabs 401 opened the breaker, and the legacy field was read first.** Their help page
  [API - Error Code 400 or 401](https://elevenlabs.io/docs/help-center/technical/api-error-code-400-or-401)
  lists `voice_not_found`, `max_character_limit_exceeded` and `quota_exceeded` beside
  `invalid_api_key`. It gives a status for two of them: 400 for the character limit, 401 for the key.
  The [errors page](https://elevenlabs.io/docs/eleven-api/resources/errors) puts an unknown voice under
  404, a long text under 400 and missing credits under 402, so no page says that a caller's fault
  comes as a 401, and the live API was not asked. If it does, one key could refuse the deployment to
  all. The errors page calls `status` "a legacy field that is no longer used, instead use the `code`
  property".

## Decision

- **M-39, final usage.** A stream's usage is its charge only when the answer had ended when it came and
  nothing after it says otherwise. It is doubtful when content or an event that cannot be read follows
  it, when a final usage cannot be read, when a later one lowers any separately priced part (plain,
  cached or written input, text or reasoning output, audio, or a total), whichever way the catalog
  prices them, or when a usage outside its place differs from it. An event with no name whose data is
  empty or `[DONE]` says nothing either way. For Anthropic the answer has ended once a `message_delta`
  gives a `stop_reason`; its events are known by their name or by the `type` in their data. OpenAI's
  usage-only chunk and terminal events, and Bedrock's `metadata`, are the end by our reading of their
  pages: no finish reason is asked for.
- **A doubtful usage is charged the larger of the hold and what was reported**, as a failed stream is
  (M-28). Each separately priced part counts at the most any final usage gave it, so the charge can never
  fall below a final usage the host reported, and one above the hold still shows as an overrun (M-03,
  `strict_overrun`). Dropping the usage would cap every call to such a host at its hold. Running
  totals are still no usage: a stream that ends before any final usage costs the hold (M-13).
- **M-40, audio or text.** A transcription's input is audio except for what its usage calls text. Where
  it has input and no audio tokens (no split, or a zero, which cannot be right for a clip), all of it is
  read as audio and the charge is the larger of that and the hold. Where the two counters do not cover
  the input, the rest is audio. A counter that is no count is unreadable (the hold).
- **M-41, cached audio.** Of `cached_tokens`, only those that cannot be audio (the number above the audio
  tokens) get the cached text price. The rest are charged the full price of text and of audio, which
  is at least the bill however the provider splits them, for cached prices up to the full ones.
- **M-19, Azure transcripts** are held at the limit of the model's page in Microsoft's catalog: 4,096 tokens
  for gpt-4o-mini-transcribe; 2,000 as before for gpt-4o-transcribe and its diarize variant.
- **ElevenLabs counts towards the breaker by its code alone.** A new `UpstreamError.by_code_only` says so
  to the pipeline; a 401 from every other provider counts by its status, as before. An ElevenLabs 401
  whose code was never read (its body was over the size cap, or the adapter raised on it) says
  nothing to the breaker; with any other provider it counts, as a 5xx does with ElevenLabs
  (`providers.port.UNAUTHORIZED_BY_CODE_ONLY`, `core.verdicts`). Counted, whatever the status:

  | Code | Why |
  |---|---|
  | `invalid_api_key`, `missing_api_key`, `invalid_authorization_header` | errors page, `authentication_error`: each is about the key or header we send |
  | `missing_permissions` | our reading, as in ADR-0033. The errors page has no such code. The one page that names it ([changelog, 2026-11-17](https://elevenlabs.io/docs/changelog/2026/11/17), "Voice design permission") is about four text-to-voice paths the gateway never calls |

  Not counted: `voice_not_found`, `max_character_limit_exceeded`, `text_too_long`, `quota_exceeded` and
  `insufficient_credits` (a shorter text may still fit); `unauthorized` ("Authentication is required
  to access this resource"), `sign_in_required`, `insufficient_permissions`, `forbidden`,
  `voice_access_denied`, `subscription_required` and `feature_not_available`, which can be about the
  voice or format asked for; `model_access_denied` and `model_not_found`, which are ours but whose
  charge would change; and every code we do not know, or none.
- **`code` is read before `status` and `type`.** Nothing changes where `status` and `code` agree, as in
  every example ElevenLabs shows. Where they disagree, on any status but 401, the charge and the error follow
  `code`, in both directions:

  | `status` says | `code` says | Was | Is |
  |---|---|---|---|
  | anything else (`voice_not_found`, `unauthorized`, unknown) | our key, permission or credit (`invalid_api_key`, `missing_api_key`, `invalid_authorization_header`, `missing_permissions`, `insufficient_permissions`, `quota_exceeded`, `insufficient_credits`, `payment_required`) | the hold | nothing |
  | our key, permission or credit | anything else | nothing | the hold |

  With the eleven codes of the table on six statuses that is 240 of 726 combinations, 120 each way. A quota code
  against another one also moves the client's error between `invalid_request` and
  `upstream_unavailable`.

  Amended 2026-12-04 (#147): the live API answers a key that does not exist with
  `{"type": "authentication_error", "code": "unauthorized", "status": "invalid_api_key"}`, so read
  this way a wrong key never opened the breaker. Behind the generic code `unauthorized` the legacy
  `status` is now read too: one of the four counted codes there counts towards the breaker. Being a
  breaker fault, such an answer is also free on any status (M-28, ADR-0044: the answer says our key
  is wrong). On a 401 that changes nothing, as a 401 with `unauthorized` was already free; on any
  other status (a 403 with `unauthorized` and `invalid_api_key` or `missing_permissions`) it was
  charged the hold and now costs nothing. The client's error is unchanged.

- **An ElevenLabs 401 about the caller's text or voice ID format is charged the hold**, as the same code is on a 400,
  403, 404 or 422 (ADR-0044: ElevenLabs does not say what a rejection costs). Only five codes:
  `invalid_voice_id`, `text_too_long`, `text_too_short`, `empty_text` and `invalid_text`. No page
  documents any of them on a 401; the errors page lists them as `validation_error` ("The request
  contains invalid parameter values", HTTP 400), each about the request itself. A 401 with any other
  code, an unknown one or none stays free: it may be a wrong key in a shape we cannot read, which must
  not charge every caller. So do `voice_not_found`, for which the help page sends the reader to their
  own voices (for us, the gateway account's: an operator who removes a voice would make every caller
  pay), `max_character_limit_exceeded`, which the help page gives for accounts that are not signed in
  (a missing key), and `voice_access_denied`, an `authorization_error` that may depend on our plan.

What an unknown ElevenLabs code means for the breaker, either way:

| | Counted | Not counted (decided) |
|---|---|---|
| A caller can cause it | one key refuses the deployment to everyone | that caller's calls fail |
| It is our credential | traffic moves to the next deployment | every call to the deployment fails at once until it is fixed; traffic does not move |

## Considered

- *`message_stop` as the end of an Anthropic answer.* Certain, but a stream that its client leaves
  between the last delta and `message_stop` would be charged its hold instead of its usage. After a
  stop reason the model writes no more, and the count in it is cumulative.
- *An unreadable or doubtful usage costs the hold alone.* Simpler, but then a host that reports more
  than the hold is booked below its own report.
- *Unsplit transcription tokens at the audio price alone.* Cheaper than the hold, but not a bound for a
  custom entry whose text costs more than audio. The larger of the two is.
- *A finish reason before OpenAI's and Bedrock's final usage.* By our reading, their final usage says by its
  place that the answer is over, and a compatible host that sends no finish reason would pay its hold on
  every stream.

## Consequences

- A stream or a transcription that a host reports in another order, or without the `stop_reason` or the
  split, is charged at least its hold. The answers the providers' own pages show are charged what they
  were, except one case not yet checked: Azure OpenAI's
  [Asynchronous Filter](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/content-streaming)
  sends an annotation chunk with non-empty `choices` and no delta after the chunk with
  `finish_reason: "stop"`, and the page does not show where the `include_usage` chunk falls. If the usage
  comes first, the annotation reads as content after it, and every stream under that filter is charged
  at least its hold. That case stays on the safe side until it is checked against a live Azure answer.
  OpenAI's reference allows itself to omit the split.
- **What an unsplit clip costs.** The hold counts 50 audio tokens a second and the whole output ceiling. If
  a provider counts 10 a second (OpenAI's Realtime cost guide: "1 token per 100 ms"; its transcription
  pages give no rate) and the transcript has 100 tokens, a gpt-4o-transcribe clip on Azure Global holds
  0.0215 USD against 0.0013 at 5 s, 0.038 against 0.0046 at 60 s, and 0.32 against 0.061 at 1,000 s.
- **The hold of an Azure gpt-4o-mini-transcribe call grows** by 2,096 output tokens, at most 0.0139 USD. The
  charge does not change, except where the hold is charged. The same tokens count against the key's
  `tpm`, and the amount against `per_call_ceiling`: a key whose `tpm` is below the call's new total, or
  whose ceiling is below its new hold, is refused every such call until the limit is raised.
- **A wrong ElevenLabs key** that the provider reports with a code not in the table, or without a code, no
  longer opens the breaker, and neither does **an exhausted account** (a 401 `quota_exceeded`): calls to
  that deployment fail one by one and traffic does not move to the next one. Watch
  `spendgate_requests_total{outcome="client_error"}`.
- A caller whose 401 names their text or voice ID format pays the characters they sent (1,800 at 0.10 USD per 1,000:
  0.18 USD), where it was free.
- No new configuration key, error code, endpoint, ledger change or dependency.
