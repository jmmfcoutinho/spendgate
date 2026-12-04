# ADR-0033: Errors a caller causes do not open the shared circuit breaker

**Status:** Accepted; extended by [ADR-0043](0043-a-half-open-probe-always-ends.md) (every ending of an attempt); what a 4xx is charged is replaced by [ADR-0044](0044-rejected-calls-cost-what-they-may-be-billed.md), the ElevenLabs row and its 401 by [ADR-0048](0048-provider-answers-read-on-the-safe-side.md); every code checked against provider sources and live answers on 2026-12-04 (#147, [Sources](#sources))
**Date:** 2026-11-27

## Context

Each deployment has one circuit breaker (`core.health.DeploymentHealth`), shared by every alias,
key and org routed to it. When enough of its recent attempts fail, it opens for
`routing.cooldown_seconds` and every call routed only to it is refused with `503
upstream_unavailable` ("every deployment is temporarily unavailable").

A penetration test (SG-PT-03, recon H-06 and H-39) found that any key allowed one alias could open
it on purpose, for free:

- The pipeline counted every provider 401, 403 and 404 as a failure, on the grounds that they mean
  "our key, model or deployment is wrong, not busy". That holds for a 401, but a 403 or 404 can
  also answer one caller's request: a model the account may not use on this endpoint, a model that
  is not served on that path, a voice that does not exist.
- Nothing checked the endpoint against the routed catalog entry's `mode`, although the
  `RequestKind` docstring said they were equal. A chat alias sent to `/v1/embeddings` was forwarded
  with an input-only hold, and OpenAI answers it with 403 "You are not allowed to generate
  embeddings from this model", unbilled. On `/v1/audio/speech` it answers 404.

Four such calls (charged 0) opened the breaker in the lab; a key of another org then got 503 on
every call for the cooldown, and the attacker could repeat it every cooldown. With failover the
next deployment can be tripped the same way. No money is at risk; availability is. ElevenLabs had
the same hole without the mode mismatch: a 404 `voice_not_found`, for a voice the caller names,
also counted.

## Decision

- **A request goes only to an endpoint of its model's mode.** After the price lookup, before the
  output ceiling and the adapter's `validate`, the routed entry's `mode` must serve the endpoint's
  `RequestKind` (`core.modes.serves`). The text modes, chat, responses and messages, are one
  family: they say how an entry is billed, and each text adapter already refuses the text
  endpoints it cannot carry (a Bedrock `messages` model is served on `/v1/chat/completions`, an
  OpenAI `responses` model on both chat and Responses). Embedding, transcription and speech need
  an entry of their own mode. Anything else is refused with the existing `invalid_request` (400),
  `param` `model`, before any limit is counted, any hold is taken or anything is sent. No new code.
- **Only what fails for every caller counts towards the breaker.** A sent, answered error counts as
  a failure when it is a 5xx or 408 (as before), a 401 (only our credential is sent: a caller
  cannot cause it), or an answer the adapter marks `deployment_fault` on `UpstreamError`. Every
  other 4xx, a 403 or 404 included, counts as an answer, as a 400 always did.
- **Each adapter reads its provider's own codes.** `deployment_fault` is set only for a code that
  says our key, account or configured model is wrong, that a provider source or a live answer
  confirms, and that no request a caller can send through the adapter causes (amended 2026-12-04,
  #147; each code's source is under [Sources](#sources)):

  | Adapter | Deployment faults |
  |---|---|
  | `openai` | `error.code` `invalid_api_key`, `model_not_found` (the model name is the deployment's, never the caller's) |
  | `azure_openai` | `error.code` `DeploymentNotFound`, only on a path that names the deployment (`/openai/deployments/{name}/...`, the classic chat, embeddings and audio paths); not on the classic Responses path or any v1 path, where the name is in the body and the caller picks the endpoint (`UpstreamResponse.path`). A wrong key, a missing role and disabled key auth are documented as 401s, which count by status |
  | `anthropic` | `error.type` `authentication_error`, `not_found_error` (the body names no other resource: only base64 images are accepted) |
  | `google` | an `ErrorInfo` reason in `google._FAULT_REASONS` (a bad key arrives as a 400), a 402, `UNAUTHENTICATED`, `NOT_FOUND` (media arrive inline, so only the model can be missing) |
  | `bedrock` | `x-amzn-ErrorType` `UnrecognizedClientException`, `InvalidClientTokenId`, `ExpiredTokenException`, `IncompleteSignature`, `IncompleteSignatureException`, `InvalidSignatureException`, `MissingAuthenticationTokenException`, `OptInRequired`, `MPAgreementBeingCreated`, `FTUFormNotFilled`, `ResourceNotFoundException` (the caller picks neither the model nor any other resource) |
  | `elevenlabs` | as [ADR-0048](0048-provider-answers-read-on-the-safe-side.md) says: `invalid_api_key`, `missing_api_key`, `invalid_authorization_header`, `missing_permissions`, read in `detail.code`, or in the legacy `detail.status` when the code is absent or only `unauthorized` |
  | `azure_speech` | none: its bodies cannot tell our resource from the request; a 401 counts by status |

- **Nothing else changes.** The error code the client sees, the charge (then usage-or-zero for a 4xx;
  since ADR-0044, what the answer may cost), failover (only `not_processed` attempts fail over) and
  the cooldown rules of ADR-0021 stay as they were. An Anthropic `permission_error` is not counted: it can answer one
  request's feature as well as a key that lacks the model.

We considered counting 403 and 404 per (deployment, key) instead of per deployment. It needs
a second health table keyed by caller, and still lets an attacker with several keys open the
shared breaker; reading the provider's own code needs no new state and is tested per adapter.

## Consequences

- A chat alias on `/v1/embeddings` or `/v1/audio/speech`, an embedding or speech alias on chat or
  Responses, and the like, now get `400 invalid_request` with `param` `model` instead of being
  forwarded. Nothing correct is lost: the provider answered them with a 4xx, or (against an
  OpenAI-compatible `base_url` that serves both) billed them against an input-only hold (H-06).
- One key's 403s and 404s no longer refuse other keys' calls (T-DOS-05). A bad provider key, a
  missing Azure deployment or model, revoked AWS credentials or a disabled Google API still open
  the breaker, as a 5xx does, and the traffic moves to the next deployment of the alias.
- The trade-off: a misconfiguration that a provider reports with a 403 or 404 but no code we read
  (an Anthropic workspace without the model, a Bedrock `AccessDeniedException`, an Azure Speech
  403) no longer opens the breaker. Each
  call to it still fails at once and is answered `502 upstream_unavailable` with
  `details.provider`, so it shows in `spendgate_requests_total` and in the `calls` rows
  (`http_status`, `error_code`); it is not silently served. It was charged 0 when this was written;
  since ADR-0044 it is charged what the answer may cost. Traffic does not move to the next
  deployment until the operator fixes it. A provider that changes its codes falls on the same
  side, never on the side of refusing other tenants.
- Default policy changes, so this ADR. No new config key, error code, endpoint, ledger change or
  dependency.

## Sources

The first version of the table was mostly written from memory (#147). On 2026-12-04 each code was
compared with the provider's documentation, API specification or official SDK source, and where a
request that costs nothing could draw it (a key that does not exist, a model name that does not
exist, a model sent to an endpoint it is not served on), with the live answer. Those answers are
recorded, with request ids and the echoed key replaced, in
`tests/contract/providers/test_breaker_codes.py`. A code stays only if a source shows it and no
request a caller can send through the adapter causes it.

| Code | Source | What it says |
|---|---|---|
| openai `invalid_api_key` | live, 401 to a key that does not exist; the recorded fixture `error_401.json` | "Incorrect API key provided" |
| openai `model_not_found` | live, 404 to a model name that does not exist and to retired models (`o1-pro`, `gpt-5-codex`, on chat and on Responses); [openai-dotnet recorded answer](https://github.com/openai/openai-dotnet/blob/main/tests/SessionRecords/ModelsTests/GetModelCanParseServiceError.json) | "The model `...` does not exist or you do not have access to it."; "has been deprecated". A model served only on another text endpoint answered `code: null` (gpt-5-pro on chat, `param` `model`), as did a chat model on embeddings and an embedding model on chat |
| azure_openai `DeploymentNotFound` | [Debug a hosted agent](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/debug-hosted-agent), "Fix `ResourceNotFound` or `DeploymentNotFound`"; [Troubleshoot common HTTP errors](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/troubleshoot-errors) for the 404 | "Model deployment name mismatch"; 404: "Incorrect endpoint URL, deployment name doesn't exist, unsupported API version". Not confirmed live, and no source says what Azure answers when a deployment that exists is sent to an endpoint its model does not serve. So it counts only where the path names the deployment; with a classic `api_version` the same deployment is also reached on `/openai/responses` with its name in the body, and there, as on every v1 path, it does not count. Its charge is nothing on every path, as before |
| anthropic `authentication_error` | [Errors](https://platform.claude.com/docs/en/api/errors); live, 401 to a key that does not exist; SDK type `BetaAuthenticationError` | "401 - `authentication_error`: There's an issue with your credential" |
| anthropic `not_found_error` | [Errors](https://platform.claude.com/docs/en/api/errors); live, 404 to a model name that does not exist; SDK type `BetaNotFoundError` | "Check the endpoint path and any resource IDs in the request URL."; live: "model: claude-spendgate-no-such-model" |
| google reasons | [google/api/error_reason.proto](https://github.com/googleapis/googleapis/blob/master/google/api/error_reason.proto), one definition each; `API_KEY_INVALID` also live (a 400 `INVALID_ARGUMENT` to a key that does not exist) and in the [Gemini API errors page](https://aistudio.google.com/docs/api-errors) | for example "The request is denied because the provided API key is invalid." |
| google `IAM_PERMISSION_DENIED` | the proto; generateContent and streamGenerateContent need the same permission (`aiplatform.endpoints.predict`) on Vertex | "The request is denied because IAM permission on resource is denied." |
| google `FREE_TIER_VERIFICATION_REQUIRED` | [Verification](https://aistudio.google.com/docs/verification) | "return `403` (`FREE_TIER_VERIFICATION_REQUIRED`)", for every key of the project |
| google 402 | [Gemini API errors page](https://aistudio.google.com/docs/api-errors) | "every API key linked to that billing account stops working" |
| google `UNAUTHENTICATED` | [Vertex API errors](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/models/api-errors) | "Request isn't authenticated due to a missing, invalid, or expired OAuth token." |
| google `NOT_FOUND` | live, 404 to a model name that does not exist; the errors page | "models/... is not found for API version v1beta, or is not supported for generateContent". The page's other example, a referenced media file, cannot occur: media arrive inline. An embedding model on generateContent draws the same answer, but the gateway does not send a model to an endpoint of another mode |
| bedrock `UnrecognizedClientException`, `ExpiredTokenException`, `IncompleteSignature`, `OptInRequired` | [Bedrock Common Error Types](https://docs.aws.amazon.com/bedrock/latest/APIReference/CommonErrors.html); the first also live, 403 to an access key id that does not exist | "The X.509 certificate or AWS access key ID you provided doesn't exist in our records."; "The security token included in the request has expired."; "The request signature doesn't conform to AWS standards."; "Your AWS account needs a subscription for this service." |
| bedrock `IncompleteSignatureException` | live, 403 to an `Authorization` header without `Signature=` | "Authorization header requires 'Signature' parameter." |
| bedrock `ResourceNotFoundException` | [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html), ConverseStream; botocore `bedrock-runtime` model | "The specified resource ARN was not found." The adapter passes no guardrail, prompt, project or S3 location a caller could name |
| bedrock `InvalidClientTokenId`, `FTUFormNotFilled`, `MPAgreementBeingCreated` | [Troubleshooting API error codes](https://docs.aws.amazon.com/bedrock/latest/userguide/troubleshooting-api-error-codes.html) | "The X.509 certificate or AWS access key ID provided does not exist in our records."; "Model use case details have not been submitted for this account"; "Your AWS Marketplace subscription for this model is still being processed" |
| bedrock `InvalidSignatureException`, `MissingAuthenticationTokenException` | [aws-sdk-cpp CoreErrors.cpp](https://github.com/aws/aws-sdk-cpp/blob/main/src/aws-cpp-sdk-core/source/client/CoreErrors.cpp), codes of every AWS service | mapped to `INVALID_SIGNATURE` and `MISSING_AUTHENTICATION_TOKEN`. Live, Bedrock Runtime answered a request with no `Authorization` header with `AccessDeniedException` ("Authorization header is missing"), not the second; both stay, as the adapter always signs and no caller can cause them |
| elevenlabs `invalid_api_key` | [Errors](https://elevenlabs.io/docs/eleven-api/resources/errors); live, 401 to a key that does not exist | the live answer has `code` `unauthorized` and `status` `invalid_api_key`, so behind `unauthorized` the legacy `status` is read too (ADR-0048) |
| elevenlabs `missing_permissions` | [elevenlabs/cli, onboard/auth.rs](https://github.com/elevenlabs/cli/blob/main/cli/elevenlabs/workflow/onboard/auth.rs) | a 401 or 403 whose `detail.status` is `missing_permissions` is a valid key without a permission |

Removed, because a request can cause them or no source shows them. Each keeps the charge it had
(nothing, ADR-0044) through the adapter's own list:

- bedrock `AccessDeniedException`: Converse needs the IAM action `bedrock:InvokeModel` and
  ConverseStream `bedrock:InvokeModelWithResponseStream` (their API reference pages). With a role
  that grants one, the caller's `stream` decides whether this error comes back.
- azure_openai `PermissionDenied`: not in Microsoft's reference for Azure OpenAI, which lists a
  missing role as a 401. Chat completions and Responses are separate data actions, and the caller
  picks the endpoint.
- azure_openai `AuthenticationTypeDisabled`: [Disable local
  authentication](https://learn.microsoft.com/en-us/azure/ai-services/disable-local-auth) says the
  answer is "an HTTP 401 response", which counts by status.
- OpenAI's codes on azure_openai: no source shows Azure sending them.
- openai `unsupported_country_region_territory`: the error guide documents the 403 ("Country,
  region, or territory not supported") with no code, and the live API cannot be asked from a
  supported country.
- google: any other reason on `PERMISSION_DENIED`, and an unknown `API_KEY_*` one; the proto's
  reasons include ones that answer one request (`RATE_LIMIT_EXCEEDED`, `SECURITY_POLICY_VIOLATED`).
  These were free on Google's own host already.

Still to confirm with a live answer: `unsupported_country_region_territory` (from a supported
country it cannot be drawn), every Azure code (no resource was at hand), Bedrock
`ResourceNotFoundException`, `InvalidSignatureException` and `ExpiredTokenException` (they need real
AWS credentials), the field in which Google sends `FREE_TIER_VERIFICATION_REQUIRED`, and ElevenLabs
`missing_permissions` (a key without the text-to-speech permission). Azure Speech: the text-to-speech
page documents 401 and no 403 or 404; the short-audio speech-to-text page gives a 403 ("A resource
key or authorization token is missing.") without a body, so it stays without codes.

Read and left out: Anthropic `billing_error` and `permission_error` (a 403 can be about one
request's feature), OpenAI's 429 billing codes (a 429 cools the deployment), Google
`FAILED_PRECONDITION`, Azure `ResourceNotFound`, Bedrock `NotAuthorized`, `RequestExpired` and
`SignatureDoesNotMatch` (S3 and query APIs, not a Bedrock Runtime code by any source), and the
ElevenLabs codes ADR-0048 leaves out.
