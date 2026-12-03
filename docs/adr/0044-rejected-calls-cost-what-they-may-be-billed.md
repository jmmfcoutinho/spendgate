# ADR-0044: A rejected call costs what its provider may bill for it

**Status:** Accepted (the rule, option E, decided by the maintainer)
**Date:** 2026-12-01

## Context

Rule S-03 settled every provider 4xx without usage at 0: "rejected, free". The hold bounded each
call and was then released, so a key whose requests a provider refuses *after* doing billable work
could spend without limit. A provider's documentation, not the status, says what is billed, and
no page was behind the rule. The one test for the case (an Azure `content_filter` 400 is "a free
client error") cited a page that says nothing about charges.

What each provider's own pages say, read 2026-12-01 with a plain client: each quote of a page was found
again in what the page served (page date in brackets when it has one). The wordings of errors that no
page shows (a prompt or `max_tokens` too large on OpenAI, Azure and Anthropic, the Marketplace refusal,
on-demand throughput, the account limits) are general knowledge. They decide which errors cost less, so
they belong to our readings below. *Billed*
and *not billed* are statements of the page, *conditional* states both, *not stated* is silence; where
another page or our own reading is in the way the row says so. Not read, because the page was gone or
refused: OpenAI's help center articles on errors, Azure's new-Foundry FAQ and content-filter pages,
ElevenLabs' moderation page, Bedrock's service tiers page.

| Provider | Answer | Billed? | Source and quote |
|---|---|---|---|
| Azure OpenAI | 400 `content_filter` | conditional, leaning billed | [FAQ](https://learn.microsoft.com/azure/foundry-classic/openai/faq) (2026-11-17): "If the service performs processing, you'll be charged even if the status code isn't successful (not 200). Common examples of this are, a 400 error due to a content filter, or a 408 error due to a time-out.", in answer to "We noticed charges associated with API calls that failed to complete with status code 400." No page found says outright that a refused prompt is billed, or that it is not |
| Azure OpenAI | which 400 that is | | [Content filtering](https://learn.microsoft.com/azure/foundry-classic/foundry-models/concepts/content-filter) (2026-10-19): "Prompts that are classified at a filtered category and severity level return an HTTP 400 error"; its example has `"param": "prompt"`, `"code": "content_filter"`. The example is a legacy Completions request. A filtered completion is a 200 |
| Azure OpenAI | the same on Responses | | [Responses](https://learn.microsoft.com/azure/foundry/openai/how-to/responses) (2026-08-18): "When guardrails block your input, the API returns an HTTP 400 error with the code content_filter"; the body it shows has no `param`, and `content_filters[].source_type` tells prompt from completion |
| Azure OpenAI | 400 `context_length_exceeded` | not billed, by inference | [Quotas](https://learn.microsoft.com/azure/foundry/openai/how-to/quota) (2026-08-13): "Requests rejected due to input length limits (HTTP 400) might still count toward rate limiting but won't appear in billed token metrics." The sentence is under "billed tokens from successfully processed requests". That this is the code of those requests is our reading |
| Azure OpenAI | 401, 429 | not billed, on a condition | FAQ: "If the service doesn't perform processing, you won't be charged. For example, a 401 error due to authentication or a 429 error due to exceeding the Rate Limit." |
| Azure OpenAI | other 4xx | conditional | [Billing concepts](https://learn.microsoft.com/azure/foundry/concepts/billing-concepts) (2026-11-22): "A failed request is billed only if it includes billable processing [...] The HTTP status code alone doesn't determine whether you're charged." |
| Azure OpenAI | 200, `finish_reason` `content_filter` | billed | FAQ: "Charges will also occur when a status 200 is received with a finish_reason of content_filter." |
| Azure OpenAI | Responses stream with an error event | not billed | [Responses](https://learn.microsoft.com/azure/foundry/openai/how-to/responses) (2026-08-18): "You aren't charged for tokens generated during failed streaming responses." Says nothing of the input |
| OpenAI | 400, 403, 404, 409, 413, 422 | not stated | [Error codes](https://developers.openai.com/api/docs/guides/error-codes), rate limits, pricing, services agreement, all the guides in `llms-full.txt`. [`cyber_policy`](https://developers.openai.com/api/docs/guides/safety-checks/cybersecurity) errors "may be returned in the midst of other streaming events", so work was done. A [forum post](https://community.openai.com/t/openai-keeps-billing-me-for-failed-requests/1027696) (not OpenAI) reports being billed for `invalid_prompt` 400s |
| OpenAI | 401 | not stated | Error codes: a wrong key, organisation or source IP. Ours |
| OpenAI | 429 | flex: not billed; else not stated | [Flex](https://developers.openai.com/api/docs/guides/flex-processing): "`429 Resource Unavailable` error code. You will not be charged when this occurs." Error codes: "our services have temporarily blocked you from sending more" |
| OpenAI | `response.failed`, stream error event | not stated | none found |
| Anthropic | any 4xx, 429, 529 | not billed, contradicted below | [Help center](https://support.claude.com/en/articles/8977456) (2026-11-17): "You're billed only for successful API calls and completed tasks. Failed requests aren't charged. Note: If your client disconnects or times out in the middle of a request that was on track to succeed, that request is still charged." [Stop reasons](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons): "Errors (failed requests)" are "HTTP status codes 4xx or 5xx" |
| Anthropic | error event in a stream | not stated | [OpenTelemetry](https://platform.claude.com/docs/en/api/opentelemetry/spans): token counts are those "your organization is billed for, even when the request fails". Written of any failed request, so it also sits badly with the help center; it names no status and no case where a 4xx is billed |
| Anthropic | `stop_reason` `refusal` (a 200) | conditional | [Refusals](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback): some categories are billed before any output; usage is always reported, and booked |
| Gemini API | any 4xx or 5xx | not billed | [Billing](https://aistudio.google.com/docs/billing): "HTTP 4xx or 5xx error (request still counts against quota)": input "Not billed", output "Not billed"; "Canceled stream after one or more chunks": "May be billed" |
| Gemini API | blocked prompt, `SAFETY` (a 200) | not billed; input billed | the same table; `usageMetadata` can show tokens that are not billed, and is booked |
| Vertex AI | anything but 200 | not billed (first-party Google models, the only ones the adapter sends) | [Pricing](https://cloud.google.com/vertex-ai/generative-ai/pricing): "You're charged only for requests that return a 200 response code. Requests returning any other response codes, such as 4xx and 5xx codes, aren't charged for the input or output." |
| Bedrock | 400 `ValidationException` and other 4xx | not stated | [CloudWatch metrics](https://docs.aws.amazon.com/bedrock/latest/userguide/monitoring-runtime-metrics.html): `Invocations` counts accepted requests, including those "that later failed with a client-side or server-side error", not "requests that were rejected during input validation before Amazon Bedrock began processing them". The answer does not say which it was |
| Bedrock | 424 `ModelErrorException` | not stated | [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html): "The request failed due to an error while processing the model." |
| Bedrock | 429 | not stated | The same metrics page: `Invocations` "doesn't include throttled requests" |
| Bedrock | 403, 404 of our identity or model | not stated | [Error codes](https://docs.aws.amazon.com/bedrock/latest/userguide/troubleshooting-api-error-codes.html): each names credentials, grants, account or model |
| ElevenLabs | 400, 403, 404, 422 | not stated | [Errors](https://elevenlabs.io/docs/eleven-api/resources/errors) (2026-11-25), help center, API pricing. "Not charged" is stated for a failed Flows node only |
| ElevenLabs | 401, 402 | not stated | Help page [API - Error Code 400 or 401](https://elevenlabs.io/docs/help-center/technical/api-error-code-400-or-401): `quota_exceeded`: "You have insufficient quota to complete the request." |
| ElevenLabs | 429 | not stated | [Help](https://elevenlabs.io/docs/help-center/technical/api-error-code-429): `system_busy`: "your request could not be processed"; the other code is the concurrency limit |
| Azure Speech | 400, 404, 413, 422 | not stated | [Pricing](https://azure.microsoft.com/pricing/details/speech/): "Speech to text hours are measured as the hours of audio sent to the service" |
| Azure Speech | 401, 403 | not stated | [Troubleshooting](https://learn.microsoft.com/azure/ai-services/speech-service/troubleshooting) (2026-11-30): a page about the Speech SDK, not fast transcription: "Connection requests without a valid Ocp-Apim-Subscription-Key or Authorization header are rejected with a status of 403 or 401." |
| Azure Speech | 429 | not stated | [Quotas](https://learn.microsoft.com/azure/ai-services/speech-service/speech-services-quotas-and-limits) (2026-11-09): the service "doesn't immediately have enough resources to serve the request" |

## Decision

**M-28, option E.** An answer that rejects the request costs, in this order:

| Answer | Costs |
|---|---|
| A `free_statuses` answer (429; 529 from Anthropic's own host) without usage | nothing, fails over |
| Any answer that reports usage | the larger of usage and hold |
| 408, 424, 499, 5xx, a failed or broken stream, an answer that says it failed | the hold (the larger of usage and hold) |
| Anything from a host that is not the provider's own | the hold |
| A 429 or 529 that is charged | the hold, not retried |
| Free today, on the provider's own host: Anthropic and Google 4xx, Azure `context_length_exceeded`, a 401, a wrong credential, account or deployment | nothing |
| We recognise that output may exist (the list below), or cannot read the answer | the hold |
| Any other 4xx: a plain rejection | **the input part of the hold** |

**The input part** is the hold's own estimate priced without output: the same long-context tier (it
depends on the input alone) and the dearest input meter. A plain rejection has no output to bill, and
a prompt of at most the estimated tokens cannot be billed more. `steps._price` computes it
(`test_m28_steps_prices_the_input_part_as_the_hold_without_its_output`). For meters without an output
side it **is** the hold, and is not below the bill because the caller sends everything that is
metered: characters for speech (ElevenLabs, OpenAI, Azure), audio seconds for minute-billed
transcription (Azure Speech, OpenAI, Azure), input tokens for embeddings. A token-billed
transcription does have an output side (the transcript), so there the two differ.

**Where we recognise that output may exist, so the hold is kept.** The pages were read again on 2026-12-01
for every case E lowers. A case is here when a page, or an ordinary reading of it, leaves room for billed
output, or when the answer cannot show that none was made. The list is what we recognise, not a proof
that nothing else can follow output:

| Case | Why |
|---|---|
| OpenAI, Azure and Bedrock: a 4xx whose error the adapter must read to show that it is cheaper, and cannot (no code, type or message, a list, another shape, not JSON) | an answer nobody can read is not cheaper than one we can. An answer that is free by its status alone (a 401, an Azure Speech 403, Anthropic's and Google's 4xx on their own hosts) is free unread |
| Any provider and status, except a free answer that its provider documents (Anthropic and Google, below): a word of a verdict or of an answer anywhere in the body but the name in `error.param` (`answer_words.py`: output, generat, complet, truncat, finish, interrupt, stopped, refus, reached, cut; policy, safety, safeguard, filter, moderat, blocked, flagged, violat, classif, invalid_prompt). A few whole messages that carry a word are left out of the search, only when the message is that and nothing else: the two-part "maximum context length" wording ("5000 in the completion"), "max_tokens is too large: 5000. This model supports at most 4096 completion tokens, whereas you provided 5000.", "Your AWS Marketplace subscription for this model cannot be completed at this time.", and a quota or limit of the account ("You have reached your quota.", "Your account has reached its limit."; not a token limit). One more word before or behind, or any other wording, counts. Names that carry a word are removed first: `max_output_tokens`, `max_completion_tokens`, `chat/completions`, `output_text`, `function_call_output`, `output_config`, `generation_config`, `'refusal'`, the methods of the Gemini API, ARNs, and every kind of policy that [AWS](https://docs.aws.amazon.com/IAM/latest/UserGuide/troubleshoot_access-denied.html) names in a denial (identity-based, resource-based, session, service control, resource control, VPC endpoint, role trust). A documented refusal of the prompt (below) is searched for the first group only | [OpenAI](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-5.6) on GPT-5.6: "safeguards that block or refuse some requests due to real-time cyber and biology misuse classifiers that are run as model outputs are generated". [`cyber_policy`](https://developers.openai.com/api/docs/guides/safety-checks/cybersecurity): "For streaming requests, these errors may be returned in the midst of other streaming events". [`misalignment_policy_violation`](https://developers.openai.com/api/docs/guides/safety-checks/misalignment-monitoring): "Streaming integrations must also handle errors while consuming the stream, even after receiving output". `invalid_prompt`: no page; a forum post reports that the refused calls were billed |
| the same: "Could not finish the message because max_tokens or model output limit was reached", whatever `param` it carries | a 400 of which Microsoft staff say on [Q&A](https://learn.microsoft.com/answers/questions/5790474/could-not-finish-the-message-because-max-tokens-or) (2026-03-03): "the service can sometimes fail mid generation and return a generic token limit style error". The page shows the message only: no page found shows its `code` or `param` |
| OpenAI and Azure: a type other than `invalid_request_error`, a code we do not know, a 403 with any code, a 400 that names neither a `param` nor a known code | a refusal nobody explains. Honest errors are here: `decimal_above_max_value`, `integer_below_min_value`, `invalid_json_schema` and other codes outside the list. Azure's network 403s (`AccessDenied`, or code `403` and "Access denied due to Virtual Network/Firewall rules.") too: only forum posts show them, no page with the exact code and message was found |
| Azure 400 `content_filter`, except the two bodies Microsoft documents for a refused prompt (chat: `param` `prompt` and a message that begins "The response was filtered"; Responses: no `param` and "The response was filtered due to the prompt triggering ..."), and those too when anything in the body speaks of an answer, or a `source_type` is not `prompt`; and any on a transcription | the filter also acts on completions, and no page says what a blocked output returns on Responses |
| Bedrock: everything but a `ValidationException` whose whole message is one AWS documents for an input (below), at every status | CloudWatch: accepted requests can have "later failed with a client-side or server-side error". [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html) on 424: "The request failed due to an error while processing the model". Anthropic's models answer ["Output blocked by content filtering policy"](https://privacy.claude.com/en/articles/10023638-why-am-i-receiving-an-output-blocked-by-content-filtering-policy-error). The throttle and quota types on a 400 are here too |
| What is free by our reading only (a 401, a fault code, Azure's `context_length_exceeded`, ElevenLabs, Azure Speech, OpenAI, Bedrock), when its text has such a word | it is not what the code says |
| 408, 424, 499 and 5xx anywhere, whatever the text, Anthropic's and Google's own hosts and the refused prompts included | the request was being processed, or its client went away |
| Any rejection from another host | [LiteLLM](https://docs.litellm.ai/docs/proxy/guardrails/quick_start): `post_call` guardrails "Run after LLM call, on input & output" |

**Documented as not billed, except a request whose client went away, so free whatever the text says:** a
4xx from Anthropic's own host ("Failed requests aren't charged"), and from the Gemini API's and Vertex
AI's ("Not billed"; "charged only for requests that return a 200 response code"). An honest "max_tokens:
N > M, which is the maximum allowed number of output tokens" costs nothing there. Usage on the error, a
408, 424, 499 and 5xx cost the hold: Anthropic's help center adds that a request whose client disconnects
or times out "is still charged", and Google's table that a cancelled stream "May be billed". The known
tension is Anthropic's OpenTelemetry page, which speaks of token counts "your organization is billed for,
even when the request fails"; it names no status and no case, and the help center is explicit.

**Where it is the input part.** OpenAI and Azure: a 400 that names the input it rejects (a `param`, or a code
such as `unsupported_parameter`), a 403 without a code, and any other 4xx without a code or whose code is
its status, when the error can be read and none of the above applies. Azure: the two refused prompts.
Bedrock: a `ValidationException` ("The input fails to satisfy the constraints specified by Amazon
Bedrock") with one of these whole messages:

| Message | Page (opened 2026-12-01) |
|---|---|
| "Invalid regex in pattern field." | [structured output](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html) |
| "Schema is too complex." | the same page |
| Nova models only: "This request has been blocked by our content filters. Please adjust your text prompt to submit a new request.", and the same with "input image" and "input video" | [Nova errors](https://docs.aws.amazon.com/nova/latest/userguide/text-error-handing.html) |

Seven more messages (an invalid model identifier, on-demand throughput, a malformed request, an input too
long, an account or operation that is not allowed) are known from two re:Post articles. That site refuses
automated readers, so its pages do not count as opened and the messages cost the hold.

**These are our readings, not a page's statement:** that OpenAI and Azure send a `param` or a known code only
before generation; that their other plain 4xx (404, 409, 413, 422 and a 403 without a code) are refusals
of the request, its path or its permission and never follow output; that a 401, a fault code and
`context_length_exceeded` never follow output; that Azure's documented prompt bodies, and Nova's input
sentences on Converse, are only ever the prompt; that Converse words its messages as the pages do; that
the words we look for cover the wordings that matter (an answer with a known code or a `param` and none
of the words costs the input part); that the names removed first (an ARN included) and the whole messages
left out of the search never say that an answer was begun; and that no customer runs a server inside the hosts in `providers/billing.py`.

**What else holds:**

- **Only on the provider's own host.** Every reason below to charge less than the hold holds only when
  `base_url` is that provider's own API (`billing.at_host`, `at_bedrock`). A proxy or another cloud may
  have paid for work before it answered with the same status and code. Per promise:

  | Promise | Own host | Any other host |
  |---|---|---|
  | Anthropic, Google 4xx; Azure `context_length_exceeded` | nothing | hold |
  | Any plain rejection, Azure's filtered prompt included | input part | hold |
  | 401, `model_not_found`, every `deployment_fault` and adapter code | nothing | hold |
  | 529 | free, fails over (Anthropic) | hold, no failover; one such host in the alias is enough |
  | 429 | free, fails over | **also free**: the maintainer keeps the 429 default as it is. `free_statuses: []` charges it, for the provider's every host |

- **Nothing** when the provider writes that the answer is not billed (Anthropic, Google, and Azure
  `context_length_exceeded` by our reading of its code), or when the answer says that our credential,
  account or deployment is wrong: a 401 (except ElevenLabs' for a text or voice ID format, ADR-0048), a `deployment_fault` code (ADR-0033), and the codes listed in
  the adapter. For the second group the pages are silent on billing (Azure says it of a 401, on the
  condition that nothing was processed): that nothing ran is our reading.
- **Usage on an error** (in the body, a list body included, or in a header) is never free and stops the
  failover, even on a 429: the charge is the larger of that usage and the hold.
- **A charged throttle is not retried.** A 429 that is not free, or a throttle on another status
  (Bedrock's `ThrottlingException` on a 400), is answered with `x-should-retry: false` and cools its
  target as a free one does (the SDKs retry a 429 twice, and each retry would be charged). A cooldown
  is shared by every key on the deployment; a real 429 cools as long as it asks, as a free one always
  did, and a throttle on another status cools for at most the second a 429 without a hint gets. Like a
  free 429 it tells the breaker nothing else: a half-open probe that meets one trips the breaker again
  (ADR-0043). A charged 529 is a 5xx: not retried, and the breaker counts it.
- **Failed streams and failed 200s.** Usage only raises the charge above the hold once a stream carried
  an error event or a 200 says it failed. Read as that, in every adapter that reads SSE: an event named `error`, `failed`
  or `cancelled` (or ending in one after a dot) whatever its data, an object or a list of objects with
  `error`, `object: "error"`, such a `type`, or a `status` `failed`, `cancelled` or `canceled`. Bedrock
  has its own framing: an exception or a `:message-type: error` frame. A speech
  answer is audio and has no such body (OpenAI, Azure, ElevenLabs). A failure reported in any other
  words is not seen. A content filter or refusal that ends normally is charged its
  usage, and so is a Nova answer whose output was filtered (a success whose `error` field is the sentence
  AWS documents), if it reports usage.
- **`free_statuses`.** 429 stays free and fails over: charging it would end failover and bill honest
  callers for their provider's limits. Azure (if nothing was processed), Anthropic, Google and, for
  flex, OpenAI write "not charged"; OpenAI standard, Bedrock, ElevenLabs and Azure Speech are silent
  on billing, so there it is a judgement. `free_statuses: []` is the opt-out: it used to turn a 429
  into a *free* client error; it now charges the hold and does not fail over. 529 may be listed for
  `anthropic` only.

The charge of a 408, a 5xx, a 3xx and everything without an answer is unchanged (the hold).

### Options considered

| | An unexplained 4xx costs an honest caller | Why not |
|---|---|---|
| A | the whole hold | up to 32.64 USD for one bad parameter (gpt-5-pro); one client's mistakes emptied a shared budget |
| B | the input part, output or not | output billed on a rejected call is not charged |
| C | nothing, except on Azure | unlimited spend wherever a provider bills it |
| **E (decided)** | the input part, and the hold where we recognise that output may exist. What is not shown to be safe stays at the hold, as the maintainer accepted | |

What a caller pays for one refused call. 50 input tokens, no `max_tokens`, a bad parameter the provider
names. *A* was never released:

| Model | 0.6.0 | A | E |
|---|---|---|---|
| gpt-5-pro | 0 | 32.64075 USD | 0.00075 USD |
| gpt-5.4-pro on Azure, data zone | 0 | 25.34565 | 0.00165 |
| gpt-5.5-pro | 0 | 23.0415 | 0.0015 |
| gpt-5.4-pro | 0 | 23.0415 | 0.0015 |
| gpt-5.2-pro | 0 | 21.50505 | 0.00105 |
| o3-pro | 0 | 8.001 | 0.001 |
| gpt-6-astra | 0 | 6.400625 | 0.000625 |
| gpt-6.2-astra | 0 | 5.1205 | 0.0005 |
| Bedrock Claude Opus 5.5 | 0 | 2.81644 | 2.81644 (see below) |
| gpt-6.2-sol | 0 | 1.280125 | 0.000125 |
| Bedrock Claude Haiku 5.5 | 0 | 0.070411 | 0.070411 (see below) |

On Bedrock anything AWS does not document as an input's message costs the hold, a bad parameter included.
The input part (0.00044 and 0.000011 USD here) holds only for "Invalid regex in pattern field." and "Schema
is too complex.", and for Nova's three sentences on Nova models.

| Case, shared budget of 1.00 USD | 0.6.0 | A | E |
|---|---|---|---|
| One client repeats a bad parameter (gpt-6-luna, `max_tokens` 100,000) | 0 | 19 calls, 0.95 USD, the other key refused | 0.00000525 USD a call; about 181,000 calls before the other key is refused (60 measured, the rest arithmetic) |
| The same, with a 400 that names nothing or speaks of an output | 0 | 19 calls, 0.95 USD | the same as A |
| Azure 404 with code `404`, 60 calls of gpt-6.2-astra at 8,000 | 0 | 3 calls, 0.96 USD, 57 refused | 60 calls, 0.0252 USD |
| Bedrock `ValidationException` "Invocation of model ID ... with on-demand throughput isn't supported.", 60 calls | 0 | 60 calls, 0.2646 USD | the same as A |
| ElevenLabs 403 `model_access_denied`, 1,800 characters | 0 | 5 calls, 0.90 USD, 55 refused | the same as A: characters have no output side |

### Left for later

No per-key cap in this release, by the maintainer's decision. Should rejected calls count towards a cap of
their own, per key? Such a cap (a number or an amount of
rejections per key and period, then `rate_limited` or a key block) would bound one client's effect on
the others. It needs configuration, ledger state and its own error, so an ADR of its own.

## Consequences

- **Honest callers pay the input part of what they sent** for a plain rejection, and the hold where
  we recognise that output may exist. Without `max_tokens` that hold is the model's own ceiling (the A column above), so a key or
  config `max_output_tokens` still matters.
- **They also pay for the operator's mistakes** that no code we read identifies, at the same rates, and no
  breaker stops it: ADR-0033's "each call to it fails at once, is charged 0" no longer holds for them. Behind
  another host that is every mistake, a wrong key included, at the hold.
- **One buggy client can still empty a budget it shares**, as the table shows; see "Left for later".
- Anthropic, Gemini and Vertex 4xx stay free on their own hosts, except a 408, 424, 499 and an answer
  that reports usage.
- A charge above the hold is possible on an error that reports usage above it (M-03), and under
  `strict_overrun` it can block the budget.
- Not covered: text chosen to beat the estimate (M-14, up to about 1.6x) is under-charged by that
  factor, as on every charge without usage. Such a key can spend up to about 1.6 times its budget
  on rejected calls, not without limit. A whole hold would not help: the caller picks `max_tokens`.
- If one of our readings is wrong, a rejection that a provider billed with its output is charged the
  input part, and nothing flags it: it reports no usage, so there is no overrun and no review.
- A provider that says "not billed" and bills, or that changes its pages, is outside what the guard
  can see. Reread the pages when an adapter's errors change.
- Internal only: no config key, error code, endpoint, ledger column or dependency changes. The
  `Provider` and `StreamRelay` protocols gain `least`.
