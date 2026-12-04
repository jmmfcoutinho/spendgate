# ADR-0038: A rejected credential is replaced in the background, never dropped

**Status:** Accepted (amends [ADR-0017](0017-cloud-identity.md) and
[ADR-0035](0035-azure-entra-from-config.md): what a rejected credential causes)
**Date:** 2026-11-30

## Context

0.6.0 (#140, #144) cleared the cached Entra tokens whenever Azure answered 401 or 403. Bedrock had
long cleared its credentials snapshot the same way, and the Postgres ledger its login token on any
failed connect. That had two faults:

- **It took the token from other calls.** The cache is shared by every key. A 401 or 403 that
  arrived after one call's token fetch finished and before that call was built left it with no
  token, so it failed with `500 internal_error`, charged 0 (a regression of 0.6.0). On Bedrock the
  same window made `translate` ask the AWS chain on the event loop. A 403 can answer one caller's
  request (ADR-0033), so it must not affect the others.
- **It did not replace the token.** azure-identity and botocore keep credentials of their own until
  they near expiry. Asking the same SDK object again returned the rejected credential, so after a
  revocation calls kept failing until it expired. The test passed because its fake credential
  minted a new token on every call, which the real one does not.

## Decision

- **An error answer never takes a credential away.** It is replaced only by one that has arrived
  and can do the same job, or refused because it expired. A call that has a usable credential keeps
  one until it is sent, whatever other calls are answered.
- **A rejection starts a replacement in the background**: a 401 for Azure and Vertex AI (which had
  no handling at all); a 401 or 403 for Bedrock, because AWS answers 403 to expired, invalid and
  revoked sessions alike. A 403 from Azure OpenAI or Google denies one request and does nothing.
  Azure Speech is like Bedrock (since #159): Microsoft says a request without a valid key or token
  is rejected "with a status of 403 or 401" (speech-service/troubleshooting). A 403 that a missing
  role causes asks Entra again too, at most once per pause. No call waits for a replacement or fails
  with it; if it fails, the credential in hand stays.
- **On a thread of their own**: one daemon thread per adapter, replacements in turn. asyncio's
  default executor serves the SQLite ledger and DNS, and a hung identity endpoint must not fill it.
  The thread is not joined at exit. A replacement that hangs holds up the adapter's other
  replacements, and only those, until the SDK gives up. The SDKs' HTTP timeouts are per read, so an
  endpoint that sends a byte now and then is not bounded by them, and botocore waits for a
  `credential_process` without any timeout: a hung one ends replacements for that adapter until the
  process ends or the gateway restarts. Whatever a replacement raises ends only itself, and when no
  thread can be started none is made: mapping the provider's answer never fails for it, so a free
  answer stays free (M-13).
- **At most one replacement per credential in 30 seconds**, and never two at once, so it does not
  matter who provoked the answer. The answer does not say which credential was rejected, so every
  cached one of that adapter is replaced. A Vertex AI key that no call has used for 15 minutes was
  probably rotated out: it is not replaced. Once its token has expired too, the next token refresh,
  new key or 401 of that adapter drops it, secret included, unless a call is waiting for its
  refresh; a replacement still under way does not bring it back. Application default credentials
  are never dropped: they would be looked up again, perhaps as another identity.
- **A replacement asks a new SDK object**: a new `DefaultAzureCredential`, a new botocore session
  (the sessions of one adapter share botocore's data loader, so its service and endpoint files are
  parsed once, #175), a new google-auth credentials object (its file or environment read again). A
  refresh that was asking the old one does not overwrite it.
- **A replacement takes over only if it can do the job of what is in hand.** It resolves the chain
  again, and one look at the wrong moment (a credentials file missing while it is rewritten, a
  metadata lookup that times out) can give less, or give another identity. So it must have given a
  usable token (Entra: with more than 30 seconds left; Vertex AI: one google-auth calls valid) and:
  - **Vertex AI and `cloudsql_iam`:** the same kind of google-auth credentials, and the same service
    account email, account, client id and audience where the kind has them. Vertex AI also the same
    project.
  - **Bedrock and `rds_iam`:** the same botocore `method` (where in the chain they were found); for
    Bedrock also the same account, where botocore knows both.
  - **Entra ID (both Azure adapters and the `entra` login): no check.** azure-identity has no public
    way to say which identity of its chain answered. See Consequences.
- **A failed refresh costs no call a token that has not expired** (Azure, Vertex AI, the database
  login). While there is one, a provider refresh is tried again after 30 seconds, not on every
  call. With none, the call fails closed and the next one asks at once, one refresh at a time. Two
  limits: a call inside the refresh margin still waits for a slow refresh, and Bedrock is not
  covered, because botocore gives no expiry to check: a call whose snapshot is over 30 seconds old
  fails if the chain does (botocore keeps its own credentials until 10 minutes before they expire).
- **An expired Entra, Vertex AI or database token is never sent.** For Bedrock this rests on
  botocore's refresh window and the snapshot's age.
- **A start-up warning when Entra ID is not narrowed to one identity.** `check-config` and `serve`
  print one `warning:` line when a routed Azure deployment has `credential: entra` or
  `ledger.backend.auth` is `entra`, and `AZURE_TOKEN_CREDENTIALS` does not name exactly one kind as
  azure-identity reads it (`dev` and `prod` are groups, and it takes no lists). Library mode logs it
  for the deployments only: it never signs in to the configured database. The line names the config
  keys, what can happen and what to set, never the variable's value; nothing is refused and exit
  codes do not change. Admin commands that open the ledger themselves also sign in with Entra ID,
  but are short-lived and print no warning.
- **The database login** (`ledger.backend.auth`) makes its identity client anew after a failed
  connect, at most once per 30 seconds: a failed connect is mostly the database, not the token.
  The login waits for it; an error, an empty or an expired answer falls back to the token in hand.

What this cannot do: an endpoint with a cache of its own can hand out the rejected credential
again. These are Azure managed identity (about 24 hours; Microsoft documents no way to force it),
the Google metadata server, the EC2 and ECS metadata endpoints, the `az` CLI and a
`credential_process` that caches. A key that was deleted, not just a token that was revoked, gives
no new token. Environment variables cannot change in a running process. The documents no longer
claim a recovery there and say what to do
([operations.md](../operations.md#rejected-cloud-credentials)).

## Alternatives considered

- **Give `translate` the token `prepare` returned**, and keep dropping. It closes the window, but
  changes the provider contract of every adapter, and a drop would still make every other call wait
  for a fetch one caller provoked, and fail if it fails.
- **Let the next call wait for the replacement.** One less rejected call after a revocation, but one
  provoked answer would then hold every other key's calls for as long as the identity endpoint
  takes, with a good token in hand.
- **Force a refresh inside the same SDK object.** azure-identity offers only `claims`, which is sent
  to Entra and not supported by every kind; botocore and the managed identity clients offer only
  private methods.
- **Match the answer to the credential it was sent with.** Exact, but `error` would need the
  request; the pause bounds the cost of not knowing to one extra fetch.
- **Revert to 0.5.0's handling.** It has no window, but a revoked token stays in use.

## Consequences

- After a real revocation, calls sent before the replacement arrives (usually well under a second)
  are still rejected, charged 0. A 401, and a Bedrock 403 whose code names a credential fault,
  still counts towards the breaker.
- **Accepted risk: an Entra replacement can move to another identity.** `DefaultAzureCredential`
  asks the instance metadata once, with a short timeout. If that fails at the moment of a 401, the
  chain goes on, for example to a developer's `az login` on the same host, and the gateway signs in
  with that until the next replacement or a restart. The caller does not choose the identity and
  gains no access with it, but calls can fail or be attributed to it. Set
  `AZURE_TOKEN_CREDENTIALS` to the one kind the host uses: the chain then has no other. Until it is
  set, every start warns. Requiring it would stop gateways that work today; comparing identities by
  azure-identity's private state, or by reading the token, which Microsoft says clients must not
  do, was not taken either.
- A replacement for another identity is refused even when an operator changed it on purpose (another
  service account in the ADC file, another kind of AWS credentials): restart to change identity. A
  new key in the same AWS file takes over, whatever account it belongs to, unless botocore knows
  both accounts (`aws_account_id` in the file) and they differ: that is refused.
- Except for Entra ID, the identity first used is the one kept, right or wrong, as far as it can be
  compared (the AWS file above). If the first call found another one than intended (the credentials
  file not there yet, so the instance's role), no replacement corrects it: restart.
- A credential object injected by library code cannot be made again: it is only asked once more.
- No new config key, error code, endpoint, log field, ledger change or dependency. A refresh that
  fails with no usable credential still fails the call in `prepare`, before anything is sent.
- A replacement runs off the event loop but uses its CPU: building an SDK object holds Python's
  interpreter lock for around a tenth of a second, at most once per credential in 30 seconds.
