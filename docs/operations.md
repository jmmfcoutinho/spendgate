# Operations

Day-two tasks for a running proxy: backups, upgrades and rollbacks, keys, the kill switch, usage,
retention, Postgres connections, the sweeper, draining on restart, request size and memory, ElevenLabs voices, provider failures and the circuit breaker, a ledger outage or failover, and reading metrics and logs. Setup is in [Running locally](deploy/local.md); every setting is in
the [configuration reference](configuration.md).

Commands talk to the admin API, so they need an admin key in `SPENDGATE_ADMIN_KEY`. The API's
address is `--url`, else `SPENDGATE_URL`, else the listener in `--config` (`server.admin.listen`,
or `server.listen` when the admin API shares the data port; a `0.0.0.0` listener is reached on
loopback), else `http://127.0.0.1:8080` when there is no config file. An address is taken from the
config only when it is on this machine (`127.0.0.0/8`, `::1`, `localhost` or a bind-all listener);
any other host exits with code 3: pass `--url` or set `SPENDGATE_URL` for a remote admin API. On the host that runs the
proxy, add `--local` instead: it opens the ledger from `--config` directly and needs no key (in
Compose, run it through `docker compose exec spendgate`). Add `--json` for machine output. These
three flags belong to the admin commands; `serve`, `migrate` and `check-config` take only
`--config` (plus `serve --migrate`, `serve --no-bootstrap`, `migrate --bootstrap` and `migrate --bootstrap --secrets-file PATH`), and `catalog import` (drafting an override file from LiteLLM's price file,
[catalog how-to section 6](catalog-how-to.md#6-starting-from-litellms-price-file-and-cross-checking-against-it)) takes neither; `catalog draft` (a `verified: false` stand-in priced like another model, [section 9](catalog-how-to.md#9-when-a-model-has-no-price)) takes only an optional `--config`, to read its override files. `spendgate --version` prints the installed version.
Exit codes: 0 ok, 1 refused by the server, 2 bad command line, 3 bad configuration, 4 no or wrong
admin key, 5 cannot reach the API or the ledger, or interrupted (Ctrl-C or SIGTERM) where that
must not pass for success.

## Backups

The ledger is the only state. It holds budgets, spend, call records and the hashes of your keys.
Back it up on a schedule you can live with; a restored ledger is exactly as true as the backup,
so spend after the backup point is lost from the books.

**SQLite.** The database runs in WAL mode, so do not copy the single file while the proxy is
running. Use SQLite's online backup, which is safe at any time and needs no extra tool:

```bash
python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" \
  /data/spendgate.db /backups/spendgate-$(date +%F).db
chmod 600 /backups/spendgate-*.db
```

The proxy refuses a ledger file with wider permissions than 0600, so keep the mode on a restored
copy. To restore: stop the proxy, put the file in place, start it. Or stop the proxy and copy the
`.db`, `.db-wal` and `.db-shm` files together.

**Postgres.** Use the normal tools: `pg_dump --format=custom` on a schedule, `pg_restore` to
restore, then `spendgate migrate --config spendgate.yaml` to bring the schema to the running
version.

**Also keep** the key pepper (`server.key_pepper`) with the backup, stored separately from it.
Stored key hashes depend on it: lose or change the pepper and every key stops working.

## Upgrades and rollbacks

Migrations are numbered SQL files shipped in the package. Each ledger records the ones applied to
it in `schema_migrations`, with a checksum (an applied file that changed is refused) and whether the
step is compatible with the previous release. There are no down migrations: a rollback is either
the previous release on a compatible schema, or a restore. The reasoning is in
[ADR-0018](adr/0018-migration-policy.md).

**When migrations run.** `spendgate migrate --config spendgate.yaml` applies every pending
migration and exits. `serve` applies them only with `serve --migrate` or `ledger.auto_migrate:
true`; otherwise it checks the schema and, if it is behind, refuses to start with exit code 5 and
`error: the ledger schema is at version N and this spendgate needs M: run spendgate migrate ...`.
Unset, `auto_migrate` is `true` for SQLite (one file on one host, so nothing older can be running on
it) and `false` for Postgres. The `--local` admin commands follow the same setting; library mode
(SQLite) always migrates.

**What a release accepts.** A release starts on a schema that is current, or exactly one version
ahead when that newer migration is marked compatible (an expand step: it only adds a nullable column
or one with a default, a table without foreign keys or a non-unique index). A new constraint,
`NOT VALID` or not, a unique index or a foreign key is a contract step: the previous release could
write a row it rejects and fail mid-call. Anything newer is refused with `the ledger was migrated by
a newer spendgate`. The changelog of each release says whether it has migrations and whether they
are compatible.

**Upgrade (Postgres, any number of instances):**

1. Read the release's changelog entry for migrations. If the gateway's database role does not own the
   tables, check its grants: every hold needs `UPDATE`, `DELETE` or `TRUNCATE` on `kill_switches` (any one)
   and `UPDATE` on `keys`, or it is refused `ledger_unavailable`. `GRANT UPDATE ON kill_switches, keys TO
   spendgate` is enough; a role that can lift a switch and change a key has both. Retention also needs
   `UPDATE` on `scopes`, which any hold with a session needs.
2. Back up: `pg_dump --format=custom` (see [Backups](#backups)).
3. Run the new release's `spendgate migrate --config spendgate.yaml` once, as a one-off job (in
   Compose: `docker compose --profile postgres run --rm spendgate migrate`). Migrators on several
   hosts are serialised by an advisory lock, and each migration commits on its own: if one fails,
   the schema stays at the last one that committed; fix the cause and run `migrate` again.
   Instances that start meanwhile wait for the lock, which a migrator holds until its last step,
   then check the result.
4. If every new migration is compatible, the old instances keep working: replace them one at a
   time (see [Draining on restart](#draining-on-restart)). If one is not (a contract step), stop the
   old instances before step 3 and start the new release after it. While old instances run, stop
   sessions (kill switch or `disable_scope`) through a new instance: an old one takes no lock on the
   session's row, so a stop it makes can land on a row an idle restart has just replaced. If one did,
   the session's name carries `#`: stop the running row by its path, or stop the key or the scope.

**Upgrade (SQLite):** stop the proxy, take an online backup, install the new release, run
`spendgate migrate` (or let `serve` do it: `auto_migrate` is on for SQLite), start.

**Rollback:**

- **Schema one compatible step ahead:** start the previous release; it accepts the schema. Nothing
  to undo. Run `migrate` with the newer release again when you roll forward (it has nothing left
  to apply).
- **Anything else** (a contract step, or two releases back): the previous release refuses the
  schema. Restore the backup taken in step 2 with `pg_restore` (spend booked after the backup is
  lost from the books, as with any restore), or roll forward to a fixed release.

**Writing a migration** (contributors): add `NNNN_name.sql` for both dialects with the same number
and name. Mark an expand step with the line `-- compatible_with_previous: true` in both files; a
marked migration must not drop anything but a constraint, an index or `NOT NULL`, rename, retype,
delete rows, add a `NOT NULL` column without a default, or tighten (add a constraint, a unique index
or a foreign key). On
Postgres a `CHECK` is added by name and `NOT VALID`, then validated with `VALIDATE CONSTRAINT` in a
later migration, so the table is not scanned under the lock that adding the constraint takes; a
`CHECK` on a new column goes in its own `ADD CONSTRAINT`, since a column constraint cannot be
`NOT VALID`.
`tests/unit/test_migration_lint.py` enforces these rules. A release that should stay
rollback-safe ships at most one migration, and marks it compatible.

## Keys

- **Create** (the secret is printed once and never stored in clear):
  `spendgate keys create --scope org:acme/project:app --name my-app --models gpt-6-luna`.
  Keys can also be declared under `bootstrap.keys`; `spendgate migrate --bootstrap` creates them
  (handing each secret over once, see below) and never changes them afterwards. `serve` creates
  the bootstrap scopes and budgets but never keys, so no secret reaches the server's log.
- **Admin keys (`sga-`)** are another kind: the `keys` commands below and the admin API do not list,
  change or stop them. Bootstrap creates them and the `admin-keys` commands manage them, on the host
  (see [a leaked admin key](#a-leaked-admin-key)).
- **Where a printed secret goes:** `keys create`, `keys rotate` and `migrate --bootstrap` print it
  to the terminal. Run them interactively; in containers, as a one-off
  `docker compose run --rm spendgate …` (with `--rm` the container and its log are deleted when it
  exits). Never put them in a service's command or entrypoint, where the output stays in the
  container log. If your Docker log driver ships output elsewhere (journald, a cloud log service),
  that copy holds the secret too: delete it there, or rotate the key. Ctrl-C and SIGTERM to
  `keys create` or `keys rotate` act alike and exit 5: before the request they change nothing; once
  it is sent they wait until the answer, secret included, is printed, then name the new key.
- **Bootstrap keys without a terminal** (a Kubernetes Job, CI, a Compose service): `migrate
  --bootstrap` prints a secret only when stderr is a terminal. Unattended, pass
  `--secrets-file PATH`: it writes each new key as one line of JSON to a new file created 0600,
  never over an existing file, and prints only the names and scopes
  ([ADR-0032](adr/0032-bootstrap-secrets-file.md)):

  ```bash
  spendgate migrate --bootstrap --config spendgate.yaml --secrets-file /run/bootstrap/keys.jsonl
  # bootstrap: created api key app-key (org:acme/project:app)
  # bootstrap: wrote 1 key secrets to /run/bootstrap/keys.jsonl
  jq -r 'select(.name == "app-key") | .secret' /run/bootstrap/keys.jsonl   # name, kind, scope, secret
  ```

  Put PATH on a volume only the operator can read (in a container it must be mounted to outlive
  the run), move the secrets into your secret store, then delete the file. If the file exists, the
  command refuses (exit 2) before creating anything. A bootstrap section that cannot be applied in
  full exits 3 before any row is written, and `check-config` says so too. Ctrl-C and SIGTERM wait for
  the key being made, then exit 5: run it again for the rest. Without a terminal and without the flag, a run
  that would create a key exits 2 before writing any bootstrap row and names the keys; a run that
  creates no key (only scopes and budgets, or every key already there) needs neither, so a Job can
  run `migrate --bootstrap` on every deploy and needs the file only the first time.
- **Update** limits or the model list: `spendgate keys update KEY_ID --rpm 60 --models gpt-6-luna`.
  Limits you do not name keep their value; `--models` replaces the list.
- **Rotate** gives the key a new secret and keeps everything else: id, name, scope, limits, models,
  counters, expiry and history ([ADR-0056](adr/0056-key-rotation-in-place.md)). `spendgate keys
  rotate KEY_ID` stops the old secret at once: use it when a secret leaked. For no downtime, pass a
  grace, `--grace-seconds 3600` (at most seven days, never past the key's own expiry): the old secret
  keeps working until then, so you can roll the new one out first. Rotating again is always allowed;
  a secret still in its grace keeps its own deadline, but a rotation without a grace ends every
  older secret at once, so only the newest works. A revoke, an expiry or a key kill switch applies
  to every secret of the key. Other gateway processes stop accepting an ended secret within the key
  cache TTL (5 s), as for a revoke, and accept the new one at once (within a second if a wrong
  secret on that key was tried there just before). Keys rotated before 0.8.0 were
  replaced by a new key; the old one keeps working until its expiry, and a key kill switch on it
  still stops its replacement (see [kill switch](#kill-switch)).
- **Expiry** is set, moved or cleared with `PATCH /admin/v1/keys/{key_id}` (`expires_at`, `null`
  clears it). On a key that has already expired, or one that a rotation before 0.8.0 replaced by a
  new key, the expiry can only be moved earlier: clearing or extending it is refused (`conflict`,
  409), so an old secret cannot work again by mistake. Issue a new key, or rotate the current one,
  instead. A key rotated in place is not replaced: its expiry is edited like any key's.
- **Session limits and admin scopes.** An admin key with `keys:write` may create and change keys,
  but setting, raising or clearing a key's session budget (`session_defaults.budget_nano`), raising
  `max_new_sessions_per_hour` or setting it to `null`, or dropping `session_required`, also needs
  `budgets:write`; narrowing them does not. `session_defaults` is replaced as a whole, so repeat what
  is stored. A session budget never replaces a real budget: put a budget on the key's scope or an
  ancestor, or every call on the key is refused `no_budget`
  ([ADR-0030](adr/0030-session-budgets-only-narrow.md)).
- **Keys on a session scope** cannot spend: `forbidden`, `details.reason` `key_on_session`. Up to
  0.6.1 they could be created, and nesting sessions below them hid the org's budgets and kill
  switches. Find them with `spendgate keys list --on-session --include-revoked` (or
  `GET /admin/v1/keys?on_session=true`, page by page), create a key on the scope the session is under, and revoke
  the old one. One you did not create is a sign of abuse: look for its `key.create` row in the audit
  log ([ADR-0041](adr/0041-the-whole-scope-chain.md)).
- **Revoke** now: `spendgate keys revoke KEY_ID`. List with `spendgate keys list`; secrets are
  never shown.
- **Provider keys** live in the proxy's environment or secret files (`env:` and `file:` references).
  A `file:` key is read again on `SIGHUP`, without a restart (see
  [rotating secrets](#rotating-secrets)); an `env:` key is read only at start, so rotating one
  needs a restart.
- **The pepper** protects stored key hashes. Do not rotate it casually: it invalidates every key.

### A leaked admin key

Admin keys are managed only on the gateway's host, by whoever can read its config and open its
ledger: every command needs `--local`, and no admin key can stop, replace or extend another one
([ADR-0040](adr/0040-admin-key-lifecycle.md)). In Compose, run them through
`docker compose exec spendgate`.

```bash
spendgate admin-keys list --local                    # id, name, prefix, scopes, expiry, status
spendgate admin-keys revoke KEY --local              # stop it now, for good
spendgate admin-keys rotate KEY --local              # replace it; the old one stops now too
spendgate admin-keys rotate KEY --local --grace-seconds 3600 --secrets-file /run/ops-key.jsonl
spendgate admin-keys expire KEY --local --at 7d      # or an RFC 3339 time
```

`KEY` is the key's id or its prefix, the middle part of `sga-PREFIX-...`: never paste the whole
secret. Once `revoke` has answered, nothing more is written with the key, also by a request opened
or queued before. Its requests are refused by every gateway process within 5 seconds (the key cache
TTL); until then one that has the key cached still answers its reads. `revoke` tries again by itself
while the ledger cannot take the revoke; if it cannot open the ledger or find the key it stops at
once. Whenever it exits 5, or you interrupt it, the key is not known to be revoked: run it again
until it answers. `rotate` and `expire` do not try again: if one fails, `revoke` the key first.
`rotate` keeps the name, scopes and expiry; unlike `keys rotate` it leaves no grace period unless
you ask for one. The new secret is printed only to a terminal (stderr), else written to
`--secrets-file`, a new 0600 file; with neither it refuses before changing anything. Ctrl-C and
SIGTERM to `rotate` act alike and exit 5. Before the new key is being made they end it, remove the
empty file and change nothing; from then on they wait until the secret is written or printed and the
result shown, and the command then names the new key and where its secret went. An expiry is judged
by each gateway's clock, so use `revoke` to stop a key now. On a key that expired or was replaced,
the expiry can only be moved earlier.

When one has leaked:

1. `revoke` it (or `rotate` it, if a person or job needs a replacement at once). A kill switch does
   not stop an admin key: one that names it is refused, and a global or scope switch stops provider
   calls only. Removing its entry from `bootstrap.keys` does nothing either.
2. Read what it did: `GET /admin/v1/audit?actor=KEY_ID` lists each write with before and after, dated
   when it happened. Read it after `revoke` has answered: no later row can appear.
3. Undo it. What the key made outlives it: revoke the virtual keys it created or rotated
   (`key.create`, `key.rotate`), check budgets, caps, grants and acknowledged overruns, and engage
   again any kill switch it lifted (`kill.lift`). While you look, `spendgate kill on --local --reason
   ...` stops all provider calls; `kill off --local` lifts it without an admin key.

Bootstrap never recreates or revives a stopped admin key, even if its entry stays in the config. If
none is left, `--local` commands still work; to issue one, add an entry with a new name to
`bootstrap.keys` and run `spendgate migrate --bootstrap`.

## Kill switch

Stops traffic without a deploy. A kill switch refuses new calls with `kill_switch` (503) before any
provider contact. Once the command says "engaged", no call is admitted that has not seen it. The calls in
flight are checked at each instance's heartbeat (`ledger.heartbeat_seconds`, 20 s by default): usually
the next one, the one after it for a call that was just being admitted, so within two heartbeats plus
what a slow ledger adds to them.

| The call | What happens | Charge |
|---|---|---|
| is not sent yet (a token refresh, a cooling deployment, between attempts, queued for a connection, connecting) | ends, nothing is sent | 0 |
| is buffered and was sent | finishes; no further attempt | its usage |
| is a stream that was sent and waits for its first byte | its connection is closed, it ends | full hold, or 0 if a 429 (or 529) had begun to arrive |
| is an open stream | its connection is closed, it ends | final usage if seen, else full hold |

The provider may go on with work it has begun, and bills it; a switch cannot undo that. In library mode
with a `client` of your own, a call counts as sent from the start of its attempt (nobody says when a
request leaves there). A call whose hold the sweeper had already charged costs that hold, sent or not.

```bash
spendgate kill on --reason "runaway job"                    # everything
spendgate kill on --scope org:acme/project:app --reason "investigating"
spendgate kill on --key KEY_ID --reason "leaked"            # one key; also --provider, --model
spendgate status                                            # lists switches and budget alerts
spendgate kill off SWITCH_ID
```

A provider switch stops every deployment of that provider's models: all deployments of one alias are
of one provider. A model switch (`--model CATALOG_ID`) stops every alias priced at that catalog id. A
route key may itself be a catalog id (`anthropic/claude-sonnet-5-5` routed to a LiteLLM proxy as
`openai/anthropic/claude-sonnet-5-5`): a switch on it stops that route's model too, under every name a
client can send for it (M-49). A model behind a LiteLLM proxy is stopped by `--provider openai`, not by
the provider of the model it serves.

A switch that could stop nothing is refused with an error instead of "engaged": an unknown scope or
key, an admin key, a provider spendgate has no adapter for, a model that is not in the catalog. (A
provider or model that is known but that no deployment of yours uses is accepted, and stops nothing
until one does.) So is a session that was restarted after going idle: name the running one by its path
(`org:acme/user:u1/session:KEY_ID:NAME`). A session restarts only once its calls are over (ADR-0050). A
switch on a session stops that session only. Its caller can open another one, so to stop the caller, kill the key
or the scope.

If the command fails with `ledger_unavailable`, look at `spendgate status` and repeat it if it is not
there: normally nothing was engaged, but a connection that broke during the commit leaves that open. On
Postgres the command waits for the holds that are being committed, a round trip of their gateways to
the database, and new holds wait behind it. A gateway that hangs in that moment makes the command fail
after `lock_timeout` (2 s by default), and admission is paused for that long; the database ends the
hung transaction after `idle_in_transaction_session_timeout` (10 s by default), so try again.

Never write to `kill_switches` by hand in a transaction you leave open: until it ends, every hold on every
instance waits `lock_timeout` and is refused, and lease renewals queue behind them. Use the CLI, or one
statement in autocommit. psql has no idle timeout unless you set one.

A switch written by hand on a session row takes no lock on that row, so a call that restarts the idle
session at that moment can leave the switch on the old row, where it stops nothing (ADR-0045). Check it:
if the session's name (`GET /admin/v1/scopes/{scope_id}`) now carries `#`, stop the running row by
its path, or stop the key or the scope above it.

Python code that holds the ledger can also `disable_scope`. It binds the same calls as a switch on that
scope, at once whatever time it is given; new calls are refused `forbidden` (`scope_disabled`).
There is no command that enables a scope again.

Switches stop calls to providers. They never stop the admin API, which is what lifts them, so no
switch stops an admin key: `--key` with an admin key's id is refused, and
[`admin-keys revoke`](#a-leaked-admin-key) is the command that works.

A key switch also stops every key that replaces that key by rotation, so rotating a killed key
does not lift it; lifting the one switch lifts it for the whole chain. It stops credentials, not a
scope: an admin with `keys:write` can still create a new key on the same scope. To stop a scope
whatever key it uses, kill the scope.

A kill switch, the global one included, never changes `/readyz`. The switch lives in the shared
ledger, so an unready answer would take every replica out of the load balancer at once and clients
would get the balancer's own error. Every replica stays in service and answers each call with the
`kill_switch` error itself; `GET /admin/v1/readiness` lists an engaged global switch as a warning.

## Budgets and overruns

```bash
spendgate budgets list org:acme/project:app
spendgate budgets set org:acme --cap "200 EUR" --period month
spendgate budgets grant BUDGET_ID --amount "10 EUR" --until 7d --reason "launch week"
spendgate budgets ack-overrun BUDGET_ID --reason "price page was stale; catalog fixed"
```

If a settlement exceeded the hold and breached the cap, the budget is flagged `REVIEW` and refuses
calls until `ack-overrun`; read why first (the call record shows the price entry used). A grant is
extra room that expires on its own. See [how money is protected](how-money-is-protected.md).

`--model-filter` limits a budget to some models. It is a case-sensitive glob matched against the
catalog id (`provider/model`, such as `openai/gpt-6-*`), never against the alias a client sends.
A filter that matches no routed catalog id is refused (`invalid_request`, `param: model_filter`),
since that budget would never apply; in `bootstrap.budgets` it is a `check-config` warning.
So route the model first, or declare the budget in `bootstrap.budgets` next to the new route: the
check uses the routes of the instance that serves the admin call, which during a rolling deploy
may not have the new route yet.

### Largest amounts, full budgets and repairs

The ledger stores at most 9223372036.854775807 units of its currency in one column
([ADR-0039](adr/0039-amounts-fit-int64.md)). A cap, grant, limit, rate or price above that is
refused, and so is a cap or grant that would take the effective cap above it at any moment.

**A full budget.** When a provider reports usage that does not fit on top of what a period has
spent, the period shows `spent` at that largest amount, the call is flagged
(`review_required_at`; its `charged_nano` is the exact charge), and nothing more is admitted in
that period, also after `ack-overrun` and whatever the cap. Find out what the provider reported
first. A `day` or `month` budget opens again with its next period (after `ack-overrun`, if it is
strict). For a lifetime budget (`none`), delete it and create a new one; in library mode, use
another `ledger_path`.

**A budget damaged by 0.6.1 or earlier** (SQLite only: calls refused `ledger_unavailable`, `GET
/budgets` and `/status` failing, sweeps failing on `held_nano >= 0`). Upgrade and it is readable.
A damaged `held` is put right by the next call that ends or expires on that budget, or at once by
a `PATCH` of the budget (not a grant or `ack-overrun`): set its cap to what it is
(for example `spendgate budgets set org:acme --cap "200 EUR" --period month`, with the budget's own
period and `--model-filter`, or it makes another budget), or `PATCH` it with a `note`. The audit log
then has a `budget.repair` row with the numbers before and after. Do this once after the
upgrade for a budget that ever had more than 9.2 billion units in flight, whose `held` may be
wrong without looking so. A damaged `spent` is a full budget, as above: the true sum passed the
largest amount.

## Usage queries

```bash
spendgate usage --by service,model --since 7d
spendgate usage --scope org:acme --by day,user --since 2026-11-01T00:00:00Z
spendgate usage --by tag --tag import=1 --basis usage
```

`--by` takes a comma list of at most six of `scope`, `project`, `service`, `user`, `session`, `key`,
`model`, `provider`, `deployment`, `outcome`, `tag` and `day`. A tag filter is `name=value`; a tag
from `X-Spendgate-Tags` is stored as `<tag>=1`.
`--basis charged` (default) sums the money booked to budgets; `usage` sums the cost of the usage the provider reported, so a call with no reported usage adds 0 and the total is a lower bound. The same
data is `GET /admin/v1/usage`. `CACHE_HITS` (`cache_hits` in JSON) counts the calls a LiteLLM
response cache answered at no cost ([LiteLLM upstreams](#litellm-upstreams)). One call is `GET /admin/v1/calls/{request_id}` (a streaming reply
carries its request id in `X-Spendgate-Request-Id`). Both need an admin key with `usage:read`
([admin API](admin-openapi.yaml)). On Postgres a report statement may run for 60 s (see
[Postgres connections](#postgres-connections)).

## LiteLLM upstreams

When `base_url` is a LiteLLM proxy, say so: `upstream: litellm` under `providers.openai` or
`providers.anthropic` (or on one deployment). spendgate then reads LiteLLM's headers on each answer
(M-52, [ADR-0063](adr/0063-litellm-response-cache-hits-and-upstream-headers.md)):

```yaml
providers:
  openai:
    base_url: https://litellm.internal.example
    credential: env:LITELLM_KEY
    upstream: litellm
    relay_upstream_headers: [x-litellm-model-id, x-litellm-response-cost]
```

- A response-cache hit (LiteLLM's `x-litellm-cache-key` and `x-litellm-response-cost: 0.0`) is
  settled at zero; any other answer is priced from its usage, a zero cost alone included (LiteLLM
  states 0 for a model it has no price for).
- Every call row keeps `cache_hit`, `upstream_model_id` and `upstream_cost_nano`, LiteLLM's stated
  cost, never charged. Compare it with `charged_nano` to see where LiteLLM's prices and the catalog
  drift apart.
- `relay_upstream_headers` copies the named headers to clients. Only ten LiteLLM names may be listed
  (configuration.md); any other, such as `x-litellm-model-api-base`, is refused at start, and a
  value that may hold a URL or a credential is left out.
- Only list `upstream: litellm` for a LiteLLM proxy you run, whose cache hits you are not billed
  for: such a server can make a call free by sending both headers, and a hosted LiteLLM-based
  gateway may bill cache hits that spendgate would book at zero. It is refused at start on
  `api.openai.com`, an Azure OpenAI host and `api.anthropic.com`. Check the rule again when you upgrade LiteLLM (it was read on 1.113.2).

## Retention

Call records older than `ledger.retention_days` (default 90) are deleted by a job that `serve`
runs once a day, starting at its first pass. Whole UTC days are kept or deleted together, finished
reservations and closed sessions go with them, and pending holds never do. A session no call ever
closed goes too once its own limits had ended it by then (`idle_seconds`, `max_seconds` or
`max_steps`); give keys one of the first two, or their unclosed sessions stay. On Postgres each batch
statement may run for 60 s (see [Postgres connections](#postgres-connections)). Consequences:

- Usage reports cover the retention window only; a `since` before it is refused rather than
  silently truncated.
- Budget totals do not depend on call rows, so deleting old calls never changes a balance.
- Deletion is permanent. Export what you need to keep (`usage --json`) or back up first, before
  lowering the setting.

## Postgres connections

A call waits for its hold (the one transaction that checks and reserves its budgets) for at most
10 seconds; after that it is refused with `ledger_unavailable` (503, `Retry-After: 5`) and nothing
is sent upstream. If that transaction commits later anyway, the hold is released at 0. The reads
behind a budget header are given up on after the same time (on Postgres the cancellation can take
up to about 10 s more); the answer then goes without the header. SQLite
waits up to 30 seconds for the file lock (`busy_timeout`); the 10-second bound applies to it too.

On Postgres, every pooled connection also gets these bounds, so a locked budget row or a stuck
server ends quickly instead of holding the call:

| Setting | Default | Effect |
|---|---|---|
| `lock_timeout` | `2s` | A row lock held longer by another session (an open `psql` transaction, a long admin change) fails the hold |
| `statement_timeout` | `5s`; `60s` for usage reports, call and audit lists and retention batches | A single statement that runs longer is cancelled |
| `idle_in_transaction_session_timeout` | `10s` | The server closes a connection left inside a transaction |
| `keepalives`, `keepalives_idle`, `keepalives_interval`, `keepalives_count` | `1`, `15`, `5`, `3` | TCP keepalives: a dead server or a dropped network is noticed in about 30 s |
| `tcp_user_timeout` | `30000` (ms) | Data the server never acknowledges (a `COMMIT` to a silent host) is given up after 30 s instead of the kernel's ~15 min of retransmission |

Lease renewal skips a hold whose row another transaction has locked instead of waiting for it, so
one long lock does not fail the heartbeat and stop every open stream. Such a row is being closed by
its owner, or a sweeper is expiring a lease that is already overdue (that stream is stopped as
`lease_lost`); if the sweep rolls back, the hold stays pending and a later sweep expires it.
Callers waiting for a pooled connection queue for up to `ledger.pool_timeout_seconds` (default
10 s); none is refused just for queueing, so a burst of new calls cannot block settlements or
renewals of calls already running. Reports (usage, calls, audit, scopes, keys and status) have at most
half of the connections at once and wait for a place as long (then `ledger_unavailable`). On SQLite
they have a read-only connection of their own and run one at a time; the next waits as long for its
turn, then gets `ledger_unavailable`.

**Round trips.** A budget row stays locked while the gateway waits on the network, so the
ledger keeps round trips few: a call costs five, three for its hold and two for its settlement or
release, however many budgets its scope chain has (a session adds a few to the hold). Statements that do not depend on each other
go out together (psycopg pipeline mode, libpq 14 or later; with an older libpq they go one by
one), `BEGIN` rides on the first and `COMMIT` on the last writes. The
`X-Spendgate-Budget-Remaining` header comes back with the hold or the settlement, read under its
locks; budget reports (`totals`) read without row locks, so they never queue behind holds.
Pooled connections are not pinged before use. A connection the server closed (a restart, a
failover, an idle timeout) is found by the transaction that uses it: if its `COMMIT` was not yet
sent nothing was committed, so the transaction runs again on a fresh connection (up to 3 times)
after the pool has dropped its other dead idle connections. A
connection lost while the `COMMIT` was in flight is not re-run: the call is refused with
`ledger_unavailable` and its hold, if it committed, is released at 0; a settlement is retried by
the closer and the heartbeat, which is safe because it is state-guarded.

A lock timeout (SQLSTATE 55P03) or a cancelled statement (57014) is refused as
`ledger_unavailable` and not retried: a row held for 2 s is most likely still held a moment
later. Deadlocks (40P01) and serialization failures (40001) are still retried, up to 3 times;
keep `lock_timeout` above the server's `deadlock_timeout` (1 s by default) so a deadlock is
reported as one. Migrations (`spendgate migrate`, `serve --migrate`) and the schema check at
start run without these timeouts, because they may wait for another instance's migration. The reasoning is in
[ADR-0012](adr/0012-bounded-ledger-waits.md).

**Overriding.** A value you set wins. The timeouts are applied only where the server still
reports its built-in default, so anything set in the URL, `PGOPTIONS`, `ALTER ROLE ... SET`,
`ALTER DATABASE ... SET` or `postgresql.conf` is kept, also for reports (a `statement_timeout`
you set is not raised to 60 s for them). TCP options named in the URL are kept too. In the URL,
server settings go in `options` (URL-encoded) and libpq options are plain parameters (the
password is left out of this example):

```text
postgresql://spendgate@db.internal:5432/spendgate?sslmode=verify-full&sslrootcert=/etc/spendgate/db-ca.pem&keepalives_idle=30&options=-c%20lock_timeout%3D5s%20-c%20statement_timeout%3D15s
```

**TLS.** `ledger.backend.dsn` is passed unchanged to libpq, so every libpq connection parameter
works. When the database is not on the same host or a private container network, use TLS and
verify the server with `sslmode=verify-full` and `sslrootcert`, as in the example above.
`verify-full` checks the certificate chain and the host name, so neither the password nor the
ledger traffic can be read or redirected on the way; `require` only encrypts and accepts any
certificate, and the libpq default (`prefer`) falls back to plaintext. The DSN is a secret
reference (`env:NAME` or `file:/path`), so the whole URL, password included, lives in a secret and
never in `spendgate.yaml`.

**Connection errors.** A connection that fails is reported as `cannot connect to the ledger
database (<error class>)`, with the SQLSTATE when there is one, at start and in the pool's retry
warnings. libpq's own message is left out because it quotes host, port and option values from the
URL. The usual cause of an `@` in the host, port or database name is an `@` in the password:
percent-encode it as `%40` (the message says so when it sees one).

**Pool size.** Each instance keeps `ledger.pool_min` connections open (default 1) and opens at
most `ledger.pool_max` (default 10); a call that finds none free waits
`ledger.pool_timeout_seconds` (default 10) and is then refused with `ledger_unavailable`. Size the
server's `max_connections` for `pool_max` times the number of instances, plus room for
migrations, `psql` and backups. SQLite reads only `pool_timeout_seconds`, how long an admin report
waits for the one before it. Admin reports (usage, calls, audit,
scopes, keys, `/status`) have at most half of the pool, at least one connection: with `pool_max: 1`
a running report holds up the calls, so keep it at 2 or more where the admin API is used (ADR-0046).

## Cloud identity

Where the host has a cloud identity (an AWS role, an Azure managed or workload identity, a Google
service account attached to the workload), spendgate can use it instead of a stored key for Vertex
AI, Azure OpenAI and Azure Speech, and instead of a stored password for the Postgres ledger. No new dependency: each kind uses the
library of an extra you already install for that cloud, and the `full` image has them all. The
reasoning is in [ADR-0017](adr/0017-cloud-identity.md) and, for Azure,
[ADR-0035](adr/0035-azure-entra-from-config.md).

### Vertex AI with application default credentials

Set `credential: adc` on a `google` provider or deployment with `auth: bearer_token`, instead of
a service-account JSON file:

```yaml
providers:
  google:
    base_url: "https://europe-west4-aiplatform.googleapis.com"
    auth: bearer_token
    credential: adc
    region: europe-west4
```

spendgate calls `google.auth.default()` with the `cloud-platform` scope: GKE workload identity,
the metadata server on Compute Engine and Cloud Run, a credentials file named by
`GOOGLE_APPLICATION_CREDENTIALS`, or a developer's `gcloud auth application-default login`. The
project is the one those credentials name, else the one `default()` found (for example from
`GOOGLE_CLOUD_PROJECT` or the metadata server); with neither, the call is refused. The token is
refreshed before it expires in a worker thread, as for a service-account key, and every `adc`
deployment shares it. `adc` is refused for any other provider or auth mode. The `google` extra is
needed.

The `region` also picks the Vertex price, and it must be one the catalog lists for the model you
route: a Vertex deployment is never priced at the region-less Gemini API price, so a Region no entry
lists stops `check-config` and `serve` (exit 3, naming the route, the Region and the Regions listed).
Gemini 4 Carbon is sold on `global`, `us` and `eu` only, for example, so `europe-west4` above
cannot serve it: route it through the `eu` multi-region endpoint, or price your Region in a
`catalog.paths` file
([catalog-how-to.md](catalog-how-to.md) section 11, [ADR-0034](adr/0034-vertex-unlisted-region.md)).

### Azure with Entra ID

Set `credential: entra` on an `azure_openai` or `azure_speech` provider or deployment with
`auth: bearer_token`, instead of a key:

```yaml
providers:
  azure_openai:
    base_url: "https://my-resource.openai.azure.com"
    auth: bearer_token
    credential: entra
  azure_speech:
    base_url: "https://my-speech.cognitiveservices.azure.com"
    auth: bearer_token
    credential: entra
```

spendgate asks `DefaultAzureCredential`: environment variables, AKS workload identity, the managed
identity of the VM, App Service or Container App, or a developer's `az login`. The scope is
`https://ai.azure.com/.default` for the Azure OpenAI v1 path, `https://cognitiveservices.azure.com/.default`
for a classic `api_version` and for Azure Speech. Give the identity a data-plane role on the
resource (for example *Cognitive Services OpenAI User*, or *Cognitive Services User* for Speech).
The `azure` extra is needed. `entra` is refused for any other provider or auth mode (exit 3).

For Azure OpenAI a secret reference with `auth: bearer_token` is still sent as a ready-made token,
but it expires (about an hour for an Entra token) and a `file:` is read again only on `SIGHUP`, so
prefer `entra`. Azure Speech bearer auth is Entra ID only: any other credential there stops
`check-config` and `serve` (exit 3) at the field that names it, rather than being ignored.

The Azure adapters handle Entra tokens alike:

- A token is fetched in a worker thread, one refresh at a time per scope (callers share the one
  in flight; a replacement may run beside it), and reused until 5 minutes before it expires. A token issued with less than 10
  minutes of life is reused for half of it instead, so a short-lived token is not fetched again
  on every call. The request itself never fetches a token: with none ready it fails closed
  (`500 internal_error`, nothing sent).
- A provider 401 has the token replaced in the background. An Azure OpenAI 403 does nothing to it;
  an Azure Speech 403 has it replaced too, since the Speech service answers a token it does not
  accept with 403 or 401 (a 403 for a missing role then asks Entra once every 30 seconds). See
  [rejected cloud credentials](#rejected-cloud-credentials) for which identities that helps.
- A token whose expiry is not in the future (host clock skew, a broken identity endpoint) is
  refused and not cached: the call is answered `500 internal_error`, nothing is sent, and the
  `spendgate.internal` line has `where: routing.translate` and `error_class: ExpiredTokenError`.
  Keep the host clock in sync.
- A failed fetch fails no call while the token in hand has not expired: the calls that waited for
  it go on with that token, and the fetch is tried again after 30 seconds. With none, the call fails the same way, logged
  with the credential's error class, and the next call tries again. The token is never logged.

### Rejected cloud credentials

When a provider rejects a cloud credential (a 401; for Bedrock also a 403, which is how AWS answers
an expired or revoked session, and for Azure Speech, which answers a token it does not accept with
403 or 401), spendgate asks the host's identity for a new one in the background,
through a new SDK object, because the SDKs cache what they have handed out. No call waits for it or
fails with it, and it happens at most once per credential in 30 seconds, whoever caused the answer
([ADR-0038](adr/0038-rejected-credentials-are-replaced.md)). Calls sent before the new one arrives
are still rejected, charged 0.

The new credential takes over only if it can do the same job: a usable token for the same identity,
as far as the SDK tells (Vertex AI: the same kind of credentials, account and project; AWS: found at
the same place of the chain, for the same account where it is known). Otherwise the old one stays.
So a credentials file missing while it is rewritten does not move the gateway to the instance's
role. Except for Entra ID, the identity of the first call is the one kept, even a wrong one: if the
credentials file was not there yet and the gateway took the instance's role, restart it. To change
the identity on purpose, restart too.

A replacement that hangs (an endpoint that trickles bytes, a `credential_process` that never ends,
which botocore does not time out) delays no call, but holds up that adapter's other replacements
until it ends or the gateway restarts.

**Set `AZURE_TOKEN_CREDENTIALS` wherever you use Entra ID**, to the one kind the host uses
(`ManagedIdentityCredential`, `WorkloadIdentityCredential` or `EnvironmentCredential`).
azure-identity does not say which identity answered, so this check is not possible there. Without
the variable, a metadata endpoint that times out at the moment of a 401 lets
`DefaultAzureCredential` go on to the next identity it finds, such as a developer's `az login` on
the same host, and the gateway signs in with that one until the next replacement or a restart. The
same holds for `ledger.backend.auth: {kind: entra}`. While the variable is not set, names a group
(`dev`, `prod`) or has a value azure-identity does not know, `check-config` and `serve` print one
warning that names the models and the ledger login concerned (library mode logs it for the models).
It is only a warning: they carry on, and their exit codes do not change.

Whether the new credential is really new depends on who issues it:

| Identity | After a rejection | What to do |
|---|---|---|
| Entra service principal (environment: secret or certificate), AKS workload identity | A new token from Entra | Nothing after a revoked token. After rotating or deleting a secret or certificate, put the new one in the environment and restart |
| Azure managed identity (VM, App Service, Container Apps) | The endpoint is asked again, but Azure caches the token for about 24 hours and documents no way to force a new one; a gateway restart does not help either | Grant roles to the identity directly, not through a group. After a revocation, attach another user-assigned identity, set `AZURE_CLIENT_ID` to it and restart, or use a key until the token expires |
| `az login` | `az` is run again, but it has its own cache | Sign in again |
| AWS assumed role (profile), web identity (EKS) | New credentials | Nothing |
| AWS `credential_process` | The process is run again | Nothing, unless it has a cache of its own: clear it. Make it time out by itself |
| AWS shared credentials file | The file is read again | Nothing |
| AWS instance role, ECS task role | The metadata endpoint is asked again, and may return the same credentials until AWS rotates them | After revoking sessions, replace the task, or replace or re-associate the instance profile |
| AWS keys in the environment | The same keys | Restart with new ones |
| Vertex AI service-account key, or an ADC file (service account, workload identity federation, `gcloud` login) | A new access token; an ADC file is read again | Nothing after a revoked token. A deleted key: replace the file (`SIGHUP` for a `file:` credential) |
| Google metadata server (Compute Engine, GKE, Cloud Run) | The server is asked again, but caches a token until 5 minutes before it expires | Wait for it, about an hour at most by default, or run on another identity |

The same table holds for `ledger.backend.auth`, where any failed connect counts as a rejection
(`cloudsql_iam`, `entra` and `rds_iam`; an RDS token is signed anew either way). There the login
waits for the new token, and uses the one in hand if none arrives. A static token or
key is never replaced: rotate it ([rotating secrets](#rotating-secrets)).

### Cloud identity for the database

With `ledger.backend.auth`, every new Postgres connection logs in with a short-lived token from
the host's identity instead of a password. The DSN names the user and carries no password. Start
is refused with exit code 3 if it has one, names no user, or the kind's extra is not installed:

```yaml
ledger:
  currency: USD
  backend:
    kind: postgres
    # postgresql://spendgate@ledger.abc123.eu-west-1.rds.amazonaws.com:5432/spendgate?sslmode=verify-full
    dsn: "env:SPENDGATE_DATABASE_URL"
    auth: {kind: rds_iam, region: eu-west-1}
```

| `kind` | Token | Extra | Database side |
|---|---|---|---|
| `rds_iam` | RDS IAM auth token signed locally with the standard AWS credential chain (15 minutes); `region` defaults to the chain's | `bedrock` (botocore) | IAM database authentication enabled, `GRANT rds_iam TO spendgate`, and an IAM policy allowing `rds-db:connect` for that user |
| `entra` | Microsoft Entra ID access token from `DefaultAzureCredential` for `scope` (default `https://ossrdbms-aad.database.windows.net/.default`) | `azure` | Azure Database for PostgreSQL with Entra authentication and a role for the identity |
| `cloudsql_iam` | Google access token from application default credentials (`sqlservice.login` scope) | `google` | Cloud SQL IAM database authentication and an IAM user; for a service account the user is its email without `.gserviceaccount.com` |

A token is fetched in a worker thread, one fetch at a time, and reused for every connection opened
until 5 minutes before it expires, or until a connect fails: the server may have rejected it, so
the next login asks for a new one, at most once in 30 seconds
([rejected cloud credentials](#rejected-cloud-credentials)), and uses the one in hand while it
lives if that fails. It is only needed to log in: a connection already open keeps
working after its token expires. The migration connection at start uses a token too. If a token
cannot be fetched, the call that needed a new connection is refused with `ledger_unavailable`
and the log names the kind and the error class, never the token. Use TLS (`sslmode=verify-full`,
see above): a token is a password while it lives, and RDS refuses IAM logins without TLS.

## The sweeper

A hold whose owner died (a crash, a killed container) would block budget forever, so a background
sweeper in `serve` (and in library mode) charges and releases holds whose lease expired. It runs
every `ledger.sweep_seconds` (default 30). An expired hold is charged **in full**, because a call
that may have reached the provider is paid for. After a crash, a budget therefore shows held money
for up to `ledger.lease_seconds` (default 60) plus one sweep interval, then it settles. Nothing to schedule: every instance sweeps, any of them may settle an expired hold, and a hold
still being renewed by a live instance is left alone. A failing pass is logged as `sweep_failed` and retried on the next tick, never fatal.
A hold that cannot be charged does not stop the others: the rest of the pass goes on, then
`sweep_failed` is logged with reason `StuckRows`, after one `sweep_row_failed` line for each of the
first ten (`request_id`, or `budget_id` for a budget whose expired grants could not be recorded, and
`error_class`). The hold keeps counting against its budgets. A budget the sweeper blocks is logged
as any other ([budget warnings](#metrics-and-logs)), also when the ledger stops answering later in
the pass; only a pass cut off by a shutdown or a crash, or a commit whose answer was lost, may leave
it unlogged (the budget shows `review_required_at` either way).

Each instance also runs one heartbeat every `ledger.heartbeat_seconds`: it renews the leases of
the calls it owns, streams still waiting for their provider's response head included, and stops
the calls that a kill switch, a disabled scope or a session limit now forbids (see
[Kill switch](#kill-switch) for which). A slow head (a long prompt, a reasoning
model, a loaded provider) therefore neither cuts the stream nor charges its full hold, up to
`server.max_request_seconds`, as long as the beats reach the ledger. Library mode
runs the same heartbeat and sweeps at each beat. A step that fails is logged on the
`spendgate.pipeline` logger with the step name and the error type, and runs again at the next
beat; the heartbeat only stops when the process stops it. These lines are plain text, not JSON
events: spendgate does not configure that logger, so they reach stderr through Python's default
handler (or whatever logging your application sets up in library mode). Alert on
`heartbeat step failed`, or on `spendgate_heartbeat_failures_total` (see
[Metrics and logs](#metrics-and-logs)).

If `watch_streams` is the step that fails, the switches could not be read: nobody knows whether the
calls in flight may go on. A call is ended, with `error_code` `switches_unreadable`, once its last good
check is a lease old and at least two beats in a row have failed: with the defaults at the third failed
beat, with a heartbeat above half a lease at the second. A read that works starts it again. New calls
are not affected: each hold reads the switches itself, or is refused.

The stream watch checks each call on the scope chain its hold was admitted on. A stream with a session
also needs the session's clock, which is read after its hold and before the provider is called. A
stream is never run unwatched: if that read fails it is tried once more at once (both tries within the hold's 10 s
bound), and if it fails again the call is refused `ledger_unavailable` (503, `Retry-After: 5`)
before any provider contact and its hold is released at 0. Each failed read writes a
`spendgate.internal` line with `where: pipeline.watch`; the refused call is counted in
`spendgate_requests_total` as `internal_error` (its hold existed, so it is a settled call, not a
`spendgate_ledger_unavailable_total` refusal).

Scope chains (a key's scope and its ancestors, used for the budget headers and the settled call's
`scope_path`) are cached for 30 seconds. A scope moved to a new parent shows there after that time.
Holds never use this cache: they read the chain in their own transaction, and what the heartbeat
checks a call against is the chain its hold read, until it ends.

## Draining on restart

On `SIGTERM`, `serve` closes its listener at once and waits for every call in flight, streams
included, for up to `server.graceful_shutdown_seconds` (default 30). The lease heartbeat keeps
running while it waits, so calls that finish in time are settled normally. At the deadline it stops
the calls still running and settles each one as a client cancel (M-13): the full hold once the
request was sent, unless usage was seen (for a stream, the usage so far). The client of a stopped
call gets uvicorn's plain `500 Internal Server Error` (not a spendgate JSON error), or, for a
stream already under way, a connection closed mid-stream. uvicorn logs one `Cancel N running
task(s)` line and one `Exception in ASGI application` error per stopped call; these are expected
during a drain, not bugs. Then it shuts down. A separate admin listener (`server.admin`) gets the
signal at the same moment and drains in parallel with the same deadline, so the stop takes one
deadline, not two. The settles of the stopped calls, and of streams still open, are waited for up
to 10 s (the hold's deadline). A settle the ledger has not answered by then is cut off and kept with
the closes the ledger did not take. Last, each of those is tried once more. That round also ends
after 10 s. Both bounds hold whatever the ledger does: on Postgres a silent try is then cancelled,
up to about 10 s later; on SQLite a try cannot be cancelled and goes on in its thread. A cut-off
settle is never booked twice: every close is state-guarded, so a try that did reach the ledger makes
the last round's try a no-op. If the last round cannot make it either (the ledger stayed silent),
its hold stays pending and is swept after its lease at the full hold, as after a kill: more than
the call's usage when that was below the hold. Usage above the hold is then not booked, and the
stop logs `a charge above its hold was not booked, the pipeline stopped before the ledger took it` on `spendgate.pipeline`, with `request_id` and the amount
not booked (`above_nano`, in nano-units of the ledger currency).

What comes after is the same for both signals. uvicorn (0.54) raises the signal again once that
shutdown is over; `serve` ignores that second `SIGTERM`, so after a `SIGTERM`, as after a `SIGINT`,
the ledger is closed and the exit code is 0, also when `serve` is not PID 1. On SQLite that close
waits for a try still running, up to the busy timeout (30 s). A second `SIGTERM` does nothing; one
that comes before `serve` starts serving ends the process at once (exit code 143). A `SIGINT` after
the `SIGTERM` forces an exit only while uvicorn still waits for calls in flight: the settles of
stopped calls and the last round are skipped, then the ledger is closed and the exit code is 0.
Once the calls have ended or been stopped at the deadline,
the shutdown runs to its end whatever signal comes, within the bound below. A hold that a forced exit or a kill leaves
pending expires after `ledger.lease_seconds`, and the next sweep (any instance, or this one after
restart) charges it **in full**. Size the stop so the deadline, not the kill, ends the drain:

- **Stop sending new calls first.** The listener closes as soon as `SIGTERM` arrives, so new
  connections are refused until the load balancer drops the instance, and `/readyz` does not turn
  unready before that. That gap is why the load balancer needs time before the signal: in
  Kubernetes a `preStop` hook that waits 5 to 10 seconds, with the `sleep` lifecycle action
  (Kubernetes 1.30 and later) or `exec: {command: ["sleep", "10"]}`.
- **Grace period above the whole stop.** From `SIGTERM` to exit, `serve` takes at most
  `server.graceful_shutdown_seconds` **plus 60 s**, whatever the ledger does (90 s with the
  defaults). The 60 s: 10 s for the settles still running and 10 s for the last round, on Postgres
  up to about 10 s more for each to cancel a try the database does not answer, as long to stop the
  heartbeat and the sweeper there, and the closing of the ledger (on Postgres up to 5 s; on SQLite
  up to its busy timeout, 30 s, for the one try still running: the tries queued behind it give up
  without starting). When the ledger answers or refuses, it is a few seconds. Set `terminationGracePeriodSeconds` (Compose: `stop_grace_period`, default
  10 s) to at least the `preStop` wait plus that: 100 s with the defaults and a 10 s `preStop`, which
  counts against the grace period in Kubernetes. The Kubernetes default of 30 s is too short, so raise
  it or lower the deadline. The bundled `deploy/compose/compose.yaml` sets `stop_grace_period: 50s`
  (no `preStop` in Compose), which leaves 20 s after the drain: enough when the ledger answers or
  refuses. A kill that cuts the stop short loses only the settles and retries it cut: their holds are
  swept.
- **Drain deadline against the longest call.** One call or stream runs at most
  `server.max_request_seconds` (default 900). A drain deadline below it is a choice to stop the
  longest calls on every restart and charge them as cancelled; to let every call finish, set
  `graceful_shutdown_seconds` to at least `max_request_seconds` and the grace period to match.
- **After a kill.** Held money from the killed instance shows for up to `ledger.lease_seconds`
  (default 60) plus one `ledger.sweep_seconds` (default 30), then the sweep settles it. With one
  instance that happens after it starts again; with several, a surviving one sweeps it.

**Idle connections.** `server.keep_alive_seconds` (default 75) is how long an idle client
connection stays open. Keep it above the load balancer's idle timeout (60 s on many): if the proxy
closes first, the balancer can send a request on a connection that is being closed and answer it
with a 502. Raise it when your balancer keeps idle connections longer.

## Request size and memory

**The JSON cap.** A JSON request body is at most `server.max_json_body_bytes` (default 1 MiB;
4 MiB before 0.8.0); transcription uploads have their own `server.max_body_bytes` (default 25 MiB). A larger body is
refused with 413 `request_too_large`, whose `details.max_body_bytes` is the cap, before it is read
when its `Content-Length` says so, and as soon as the read passes the cap otherwise.

0.8.0 lowered the default from 4 MiB to 1 MiB (ADR-0055). These are refused unless you raise the
cap: an inline image over about 750 KB (base64 is a third larger than the image), an agent or chat
client's request once its history is long (200,000 tokens is about 0.8 to 1 MB of JSON), a long
document in one request, a large embedding batch. To keep the cap of 0.7.3 and earlier, set it:

```yaml
server:
  max_json_body_bytes: 4194304   # 4 MiB
```

What a cap costs:

- **Event-loop time.** A JSON body is parsed, counted and rendered on the one event loop before it
  is sent, and nothing else on the process moves meanwhile. For the worst shapes measured that is
  about half a second per MiB on a laptop (ADR-0055), so up to about 2 seconds at 4 MiB; most
  bodies take far less. Run more replicas rather than one with a large cap if latency matters to
  the other clients.
- **Memory.** The gate charges a JSON body 56 times its bytes as they arrive, and refuses what it
  cannot take with 429 `rate_limited`. Its memory is
  `max(384 MiB, max_body_bytes x 3, max_json_body_bytes x 56)`: 384 MiB, under the reference
  container's 512 MiB, up to a cap of about 6.8 MiB. Above that the gate grows with the cap; give
  the container about the gate's memory plus 128 MiB. The factor is measured on the shapes the
  tests name, not proven for every body, so keep headroom.
- **Requests at once.** One key may hold a quarter of the gate (96 MiB by default), and can always
  have one request in flight. At the default 1 MiB cap a maximum-size body weighs 56 MiB: about six
  fit in the process at once, and one per key at a time. At a 4 MiB cap a maximum-size body takes
  224 of the 384 MiB, so one fits in the process at a time; requests that do not fit meanwhile get
  429. A body over about 1.7 MiB (96 MiB / 56) is admitted only when its key has nothing else in
  flight. Smaller bodies weigh in proportion: a 20 KiB chat request about 1.1 MiB.

## ElevenLabs voices

An ElevenLabs call is accepted only for a voice listed in `elevenlabs.voices`, with its credit
multiplier: what the voice costs per character on your plan against the standard rate
([ADR-0054](adr/0054-elevenlabs-voices-and-their-rates.md)). The hold and the charge are the input's
characters times the multiplier, rounded up, at the catalog price. A voice that is not listed is
refused `invalid_request` (`param` `voice`) before anything is held or sent; with no list every
ElevenLabs call is refused, and `check-config`, `serve` and library mode warn at start once per
ElevenLabs route. Every ElevenLabs deployment shares the list: with several ElevenLabs accounts on
different plans, list the highest multiplier any of them pays. The list is read at start: after a
change, restart the gateway (SIGHUP re-reads only `file:` secrets).

```yaml
elevenlabs:
  voices:
    sTaNdArDvOiCe1xRaTe0: 1         # a voice at the standard rate
    dEaRvOiCe2x25rAtE000: "2.25"    # a Voice Library voice with its own rate, on one plan
```

Finding a voice's multiplier:

- ElevenLabs documents a custom rate only for Professional Voice Clones that their owners shared in
  the Voice Library, and no longer for newly shared ones ("What are custom rates and credit
  multipliers?"). Such a voice is marked in the Voice Library, and Speech Synthesis shows a notice
  when you pick it. The multiplier depends on the voice and on your plan.
- The Voice Library API's `rate` field ("The rate multiplier of the voice") is not the multiplier
  you pay: the one voice measured had `rate` 2.0 and was billed 2.25 times the standard voice. Do not
  list `rate`; measure.
- Measure it: make the same call (same model and text) with the voice and with a voice at the
  standard rate, and divide the `character-cost` headers of the two answers (they count credits).
  Use enough text that the standard voice costs at least about 100 credits (about 500 characters on
  Flash at 0.2 credits per character): each header is a whole number, so a short text can read low.
  Round the ratio up to two decimals, and up again if in doubt. A 37-character check gave 16 and 7
  for a voice that cost 2.25 times as much.
- From the Voice Library API (`GET /v1/shared-voices` with `include_custom_rates=true`), `fiat_rate`
  is "the rate of the voice in USD per 1000 credits". The multiplier is then
  1 + `fiat_rate` / (1000 x the USD one credit costs on your plan); this agrees with the one voice
  measured, and is not stated by ElevenLabs.

ElevenLabs retires its default voices on 2026-12-31 and suggests Infinity voices as replacements
("What are Default voices?"): list the voices you move to, not only the ones you use today.

A multiplier listed far too low shows in the `character-cost` header: when its credits exceed the
characters booked, the call is booked at that count instead, past its hold as an overrun, and the
`spendgate.providers` log has a warning naming the voice. Raise its multiplier. A multiplier too low
by less than that margin is not seen, and the calls are booked low by the difference: on the plan
measured, Flash credits pass the characters only at about five times the standard rate (2.5 times on
Multilingual v2), because the header cannot be priced (a credit's price depends on the plan). List the measured
multiplier, rounded up.

## Provider failures and the circuit breaker

Each deployment has one circuit breaker, shared by every alias, key and org routed to it. Once
`routing.min_requests` attempts in `routing.window_seconds` include `failure_threshold_pct`
failures, it opens for `cooldown_seconds`: calls go to the alias's next deployment, or, when none
is left, are refused `503 upstream_unavailable` without contacting the provider. One probe then
goes through; a success closes it. A provider 429 only cools the deployment (ADR-0021).
`spendgate status` and `GET /admin/v1/status` do not show whether a deployment's breaker is open or
its cooldown runs: `spendgate_cooldowns_total{deployment}` counts the cooldowns that throttles and quota faults
start, and the `calls` rows and `spendgate_requests_total` show the failures that open the breaker
(below).

A probe that ends without saying anything about the provider (it could not be translated, its client
left, it met `max_request_seconds`) frees its place for the next call. While one does not end, one
more call is admitted beside it each `cooldown_seconds` (one that ends unsent does not count), and only
for an alias with no other deployment to use. So `cooldown_seconds` is also how long a hung or slow probe keeps everyone
else waiting: with 120 s instead of the default 5, a provider that recovers behind a hung probe can
stay refused for minutes. A streamed call counts when its head arrives, and as a failure instead if the
provider cuts the stream. An answer or stream over a size limit is never a failure: the caller's text
sets its size ([ADR-0043](adr/0043-a-half-open-probe-always-ends.md)). Look for those in the `calls`
rows with `error_code` `stream_limit_exceeded` or `response_too_large`.

While another deployment of the alias serves, one whose probe hangs is not tried again until that
probe ends, after `server.max_request_seconds` (900 s by default) at the latest. Nothing is refused for it, unless
the other deployment throttles or fails meanwhile.

What counts as a failure is what would fail for every caller ([ADR-0033](adr/0033-caller-caused-errors-do-not-open-the-breaker.md)):
a connection failure, a timeout, a 5xx or 408, any 401 (from ElevenLabs only one whose code is about
the key, [ADR-0048](adr/0048-provider-answers-read-on-the-safe-side.md)), and an answer whose provider code says
our key, account or configured model is wrong: OpenAI `invalid_api_key` or `model_not_found`,
Azure `DeploymentNotFound` (on a path that names the deployment), Anthropic `authentication_error` or `not_found_error`, Google
`API_KEY_INVALID`, `SERVICE_DISABLED` or a 402, Bedrock `ResourceNotFoundException` or a credential
or signature error, ElevenLabs `invalid_api_key` (the ADR has each adapter's full list and where each
code is documented). Any other 4xx, a 403 or 404
included, answered one caller's request and never opens the breaker. A model sent to an endpoint of
another mode (a chat alias on `/v1/embeddings`) is refused `invalid_request` before anything is sent.

So a bad or revoked provider key still opens the breaker and moves traffic to the next
deployment. A misconfiguration the provider reports with a 403 or 404 and no code spendgate
reads (an Anthropic workspace without access to the model, a Bedrock `AccessDeniedException`, an
Azure Speech 403) does not: every
call to that deployment fails at once with `502 upstream_unavailable`. It is charged 0 where, on the
provider's own host, the provider documents that (Anthropic, Google) or the answer says our
credential or deployment is wrong and nothing in it speaks of an output; the input part of the hold
for another plain rejection from that host; and the full hold where we recognise that output may
exist, where the adapter must read the error to show that it is cheaper and cannot, and from any
other host ([ADR-0044](adr/0044-rejected-calls-cost-what-they-may-be-billed.md)). Alert on a rise
of `spendgate_requests_total{outcome="client_error"}` for one model, and read the `calls` rows
(`http_status`, `error_code`, `key_id`) to tell a broken deployment from one caller's bad requests.

The breaker is shared, so one key's failing or very slow calls can weigh on the others. If
`spendgate_requests_total{outcome="unreachable"}` rises for one model while the provider reports no
incident, group that model's `calls` rows by `key_id`: one key with most of the 5xx, `timeout` or
`cancelled` rows is the one to look at. Look also at the pending holds of that model (the ledger's
`reservations` rows in state `pending`; the model is in `meta`): a slow call that still holds the
probe has no `calls` row yet. Lower the key's `rpm` or `max_concurrent`, or engage a
[kill switch](#kill-switch) on it. A second deployment behind the alias keeps the others served
meanwhile.

## Ledger outage and failover

spendgate keeps no copy of the money state, so it cannot serve without the ledger: it fails
closed. The recovery time is the ledger's own; spendgate adds no wait of its own once the ledger
answers again.

**Postgres.** While the database is down or failing over:

- Every new call is refused with `ledger_unavailable` (503, `Retry-After: 5`) before any provider
  contact (M-12). A refusal can take up to 10 s, the wait for a ledger connection.
- `/readyz` answers 503 on every replica (`ledger_unreachable` in the admin detail), or does not
  answer within the load balancer's probe timeout (the ledger wait can last up to 10 s). Once the
  load balancer marks them all unready, clients get the balancer's own error instead.
- A new stream whose session clock cannot be read after its hold is refused the same
  way, before any provider contact, and its hold is released at 0 (see the stream watch above).
- A stream whose lease renewal fails is stopped and settled from its final (end-of-stream) usage if
  that already arrived, else at the full hold (M-13). A settle the ledger refuses is retried by the
  heartbeat; if the hold's lease runs out first, the sweeper charges it in full and a later settle
  books only the excess (M-04). A settle above its hold is retried until it is booked, however long
  the outage, unless the process stops; if the ledger no longer has the hold or the swept call's
  row, an error line on `spendgate.pipeline` names the request. Each call refused meanwhile keeps
  about 330 bytes until its close is tried: after the outage, one turn in five while others wait.

When the new primary accepts connections at the DSN's address, the next call opens a fresh
connection (broken ones are checked and discarded) and succeeds, `/readyz` turns 200 at the next
probe, and the load balancer adds the replicas back after its healthy threshold. No restart is
needed. So point the DSN at an address that follows the primary (a DNS name or virtual IP your
provider moves on failover, or libpq's multi-host form with `target_session_attrs=read-write`).
With asynchronous replication, transactions the old primary committed but did not ship are lost,
as with a restored backup: spend in that window is missing from the books.

**SQLite.** There is no failover: the ledger is a file on one host. If the file or its volume is
unavailable, calls are refused with `ledger_unavailable` and `/readyz` answers 503 until it is
back; if the host is lost, recovery is restoring the backup on a new host and starting the proxy.
Spend after the backup point is lost.

## Rotating secrets

Send `SIGHUP` to `serve` (`kill -HUP <pid>`, `docker compose kill -s HUP spendgate`) after you
write a new key or password to a secret file. It reads every `file:` secret again in place, with
no restart and no drain:

- **Provider credentials** (`providers.*.credential` and per-deployment `credential`): the next
  call uses the new value; a call already in flight finishes with the one it started with.
- **The ledger DSN** (`ledger.backend.dsn`): connections the pool opens from then on log in with
  the new password; open connections keep their session. Only the password may change. A DSN that
  names another host, port, database, user or option is refused and the old one stays in use:
  moving to another ledger is a restart.
- **The budget webhook's signing secret** (`alerts.webhook.signing_secret`): the next warning is
  signed with the new value; one that is being retried keeps its signature. The webhook's URL is not
  read again: another address is a restart.

The files are read in a thread of its own, so a slow or hung mount delays only the reload, never the
calls being served, and shutdown does not wait for it; a `SIGHUP` that arrives during a reload makes
it read once more when it ends, however many arrive. A DSN that is not a valid connection string is
refused the same way as one that names another database, and the other secrets are still applied.

`env:` secrets are not read again (a process's environment cannot change), nor is anything else in
`spendgate.yaml`: routes, budgets and limits change with a restart. The key pepper is never
reloaded, because a new pepper would void every key at once. A file that cannot be read or is empty
keeps its old value, so a rotation caught half-written does not take a deployment down. Each reload
logs one `secrets_reloaded` event with the config paths it read (`reloaded`) and the ones whose
value is new (`changed`), comma-separated, never a value; a path that failed is logged as
`secret_reload_failed` at level `WARNING` with `where` and `reason`. Keep the old key valid at the
provider until the log shows the path in `changed`. A Kubernetes secret volume swaps its files at
once, after the kubelet's sync delay, so send the signal once the pod sees the new value. A Docker
Compose file secret is a bind mount of one host file: overwrite that file in place (`printf ... >
file`), because a file renamed over it is not seen inside the container.

## Metrics and logs

**Metrics** are Prometheus text at `GET /metrics`, served by the admin app only: open to whoever
can reach a separate admin port, or needing an admin key with `usage:read` on a shared port. In
Compose, scrape it from the `admin` network so the apps cannot read it
([Admin API on its own network](../deploy/compose/README.md#admin-api-on-its-own-network)).
Probes `GET /livez` and `GET /readyz` are on the data port; `/readyz` answers with the status code
and `{"status"}` only. The reasons and warnings (clock skew, a catalog older than 30 days, an
engaged global kill switch or a failed read of it) are at `GET /admin/v1/readiness` with a
`usage:read` admin key. Label values never come from the request: `model` is always the routed
catalog id (`unknown` on a refusal that names no routed model), and `scope` is the key's scope
path (`unknown` if it could not be read). Names:

| Metric | Meaning |
|---|---|
| `spendgate_requests_total{outcome,model}` | Requests by outcome |
| `spendgate_spend_nano_total{model,scope}` | Settled spend in nano-units of the ledger currency: the charge the ledger kept, or what the gateway decided when the ledger did not answer the close |
| `spendgate_budget_remaining_nano{scope}` | Remaining budget |
| `spendgate_holds_in_flight` | Pending holds right now |
| `spendgate_overruns_total{scope}` | Settlements above the hold (alert on any increase) |
| `spendgate_usage_review_required_total{model}` | Absurd provider usage, booked in full and flagged |
| `spendgate_throttles_total{model,deployment}`, `spendgate_cooldowns_total{deployment}` | Provider 429s and deployment cooldowns |
| `spendgate_upstream_latency_ms{model,deployment}`, `spendgate_time_to_first_token_ms{model,deployment}` | Latency histograms |
| `spendgate_tokens_total{kind}` | Tokens by kind; `input` and `output` count a GPT Image call's picture tokens with its text tokens, as the ledger and the `call` log line do (ADR-0065) |
| `spendgate_catalog_age_seconds`, `spendgate_catalog_info{sha}` | Age and checksum of the price catalog |
| `spendgate_alert_webhooks_total{result}` | Budget-warning webhook posts: `delivered`, `failed` (gave up after retries), `dropped` (queue full or server stopping); only with `alerts.webhook` |
| `spendgate_ledger_latency_ms{op}` | Ledger call latency: `op` is `hold`, `settle`, `release` or `renew` |
| `spendgate_ledger_errors_total{op}` | Ledger calls that failed: the ops above plus `sweep` and `retention`; a hold past its 10 s deadline counts |
| `spendgate_ledger_unavailable_total` | Requests refused as `ledger_unavailable` (key check or hold); nothing was sent |
| `spendgate_ledger_pool_wait_ms` | Time a transaction queued for a Postgres pool connection |
| `spendgate_ledger_pool_size`, `spendgate_ledger_pool_in_use`, `spendgate_ledger_pool_max` | Postgres pool connections held, lent out, and the most it opens (no series on SQLite, or before the first transaction) |
| `spendgate_sweeper_expired_total` | Expired holds the sweeper charged in full |
| `spendgate_unsettled_closes` | Closes the ledger has not taken yet: retried at each heartbeat after the renewal, else swept in full; one whose usage costs more than its hold stays until it is booked |
| `spendgate_heartbeat_failures_total{step}` | Heartbeat steps that raised (`renew_leases`, `watch_streams`); retried at the next beat |
| `spendgate_gateway_overhead_ms` | Time a held call spent outside the upstream call: pricing, hold, routing, settle and the budget read after it (the upload is not counted) |

`op` and `step` are fixed sets in the code (anything else would be counted as `other`). The pool,
unsettled and sweeper series come from `serve`; library mode publishes no metrics.

Alert on `spendgate_overruns_total`, on a growing `spendgate_holds_in_flight` that does not fall
(stuck calls) and on a large `spendgate_catalog_age_seconds` (prices may be stale). Example
Prometheus rules (tune the thresholds to your traffic):

```yaml
groups:
  - name: spendgate
    rules:
      - alert: SpendgateOverrun
        expr: increase(spendgate_overruns_total[15m]) > 0
        labels: {severity: page}
        annotations: {summary: "A settlement exceeded its hold on {{ $labels.scope }}"}
      - alert: SpendgateLedgerUnavailable
        expr: rate(spendgate_ledger_unavailable_total[5m]) > 0
        for: 2m
        labels: {severity: page}
        annotations: {summary: "Calls are refused because the ledger does not answer"}
      - alert: SpendgateLedgerErrors
        expr: sum by (op) (rate(spendgate_ledger_errors_total[5m])) > 0
        for: 5m
        annotations: {summary: "Ledger {{ $labels.op }} calls are failing"}
      - alert: SpendgateHoldSlow
        expr: histogram_quantile(0.99, sum by (le) (rate(spendgate_ledger_latency_ms_bucket{op="hold"}[5m]))) > 1000
        for: 10m
        annotations: {summary: "p99 hold latency is above 1 s (the deadline is 10 s)"}
      - alert: SpendgatePoolSaturated
        expr: spendgate_ledger_pool_in_use >= spendgate_ledger_pool_max
        for: 5m
        annotations: {summary: "Every Postgres pool connection is in use; calls queue for one"}
      - alert: SpendgateUnsettledCloses
        expr: spendgate_unsettled_closes > 0
        for: 5m
        annotations: {summary: "Closes the ledger refused; the sweeper will charge them in full"}
      - alert: SpendgateSweeperCharging
        expr: increase(spendgate_sweeper_expired_total[1h]) > 0
        annotations: {summary: "Expired holds were charged in full (a crash or a lost heartbeat)"}
      - alert: SpendgateHeartbeatFailing
        expr: increase(spendgate_heartbeat_failures_total[5m]) > 2
        annotations: {summary: "Heartbeat step {{ $labels.step }} keeps failing; streams may stop"}
      - alert: SpendgateStuckHolds
        expr: delta(spendgate_holds_in_flight[30m]) > 0 and spendgate_holds_in_flight > 50
        for: 30m
        annotations: {summary: "Holds in flight keep growing"}
```

**Traces** are optional. Install the extra (`pip install "spendgate[otel]"`) and set
`observability.otel.enabled: true`; without the extra `serve` prints a warning at start and
traces nothing. The published images do not include it: to trace from a container, build your own
image with `--extra otel` in the Dockerfile's `uv sync`. Spans go out over OTLP/HTTP, configured only by the standard variables
(`OTEL_EXPORTER_OTLP_ENDPOINT` or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `..._HEADERS`,
`..._TIMEOUT`, `..._CERTIFICATE`; `OTEL_TRACES_SAMPLER` for sampling); the default endpoint is
`http://localhost:4318`. Each call gives at most three spans: `spendgate.hold`,
`spendgate.forward` (every attempt of the call, kind client) and `spendgate.settle` (for a stream,
when it ends). The hold span starts a new trace for each call and the other two are its
children. The provider request carries a `traceparent` naming the forward span, in that trace.
`tracestate` and baggage are neither read nor passed on.
Span attributes are an allowlist: `spendgate.request_id`, `spendgate.model`, `spendgate.endpoint`,
`spendgate.deployment`, `spendgate.outcome`, `spendgate.attempts`, `spendgate.released`,
`spendgate.booked` and `error.type` (an exception's class, never its message). Never a prompt, a
key, a user, tag or session label. See [ADR-0019](adr/0019-otel-extra.md).

A caller's own `traceparent` is ignored unless you set
`observability.otel.trust_inbound_context: true` (off by default,
[ADR-0036](adr/0036-otel-inbound-trace-context.md)). Turn it on
only when the callers are your own traced services and you want the gateway's spans inside their
traces: a valid `traceparent` then becomes the parent of the three spans and its trace id reaches
the provider. Be aware of what that hands the caller. With a parent-based sampler, which is the
OpenTelemetry default (`parentbased_always_on`) and the usual way to sample by ratio
(`parentbased_traceidratio`), **the caller decides sampling**: a sampled `traceparent` gets its
call traced even at ratio 0, and an unsampled one keeps it out of your traces. With
`traceidratio` the caller's chosen trace id decides instead. Only `always_on` and `always_off`
ignore the caller. Left off, a caller can neither force nor suppress a span, and its trace id
never reaches the provider. To match a call to the caller's side, use `spendgate.request_id`: the
caller gets it in `X-Spendgate-Request-Id`, and it is also in the call log and the `calls` table.

**Logs** are one JSON object per line on the `spendgate.call` logger, written for every settled
call and for events such as `sweep_failed`. Only an allowlist of fields can appear: `event`,
`request_id`, `key_prefix`, `scope_path`, `model`, `deployment`, `outcome`, token counts, `cost`,
`currency`, `latency_ms`, `ttft_ms`, `status`, `reason`, `level`, `ts`, for internal errors
`where`, `error_class`, `frames`, `charged`, `job` (a background job that failed), the
budget-warning fields below (`budget_id`, `scope_kind`, `period`, `period_start`, `spent`, `cap`),
`reloaded` and `changed` for [secret reloads](#rotating-secrets), on the call line `cache_hit`,
`upstream_model_id` and `upstream_cost` (what an `upstream: litellm` deployment's headers said,
[LiteLLM upstreams](#litellm-upstreams)), `provider` on the `count` line (below), and the
refused-admin-request
fields below (`http_status`, `method`, `route`, `client`, `presented_prefix`, `key_id`,
`required_scope`, `suppressed`). Prompts, response bodies,
headers and secrets are never logged: a field not on the list is dropped, and strings shaped like
keys are dropped too. `spendgate serve` writes no HTTP access log: the call line replaces it, and an
access log would record each request target with its query string, where some clients put a key.
uvicorn's own start, stop and error lines stay, as plain text on stderr.
A refused request writes neither a log line nor a call row: it is counted in
`spendgate_requests_total{outcome,model}` (refusals before a model is known under
`model="unknown"`). An admin request refused with 401 or 403 writes a bounded `admin_refused`
line (below), and no metric. `fail_open` opt-outs are logged as warnings at start. A token count
sent upstream (`/v1/messages/count_tokens`, never billed, M-53) writes one `count` line:
`request_id`, `key_prefix`, `route`, `deployment`, `provider`, `status` (what the client was
answered) and `http_status` (the upstream's, absent when it did not answer); never the body.

**Refused admin requests.** An admin API request (or `/metrics` on a shared port) refused with
`401 unauthorized` or `403 forbidden` writes one `admin_refused` line at level `WARNING`:

| Field | Meaning |
|---|---|
| `request_id` | The `X-Spendgate-Request-Id` the client got (`sg_adm_...`; `sg_adm_metrics` for `/metrics`) |
| `http_status` | `401` or `403` |
| `reason` | Below |
| `method`, `route` | The HTTP method and the route template, such as `/admin/v1/keys/{key_id}/revoke`: never the path as sent, so no id or query string from the request |
| `client` | The TCP peer address: `serve` reads the client address from the connection, never from proxy headers (`X-Forwarded-For` is not read; any caller can write it), so behind a reverse proxy this is the proxy's address: match it with the proxy's own log by time and `request_id` |
| `presented_prefix` | 401 only, when the token has the shape of a key (`sga-` or `sg-`, 12 hex, 48 hex): its 12-hex public prefix, as `prefix` in the admin API's key records. Never the token or its secret |
| `key_id` | The id of the key that was let in: `no_longer_active`, `not_permitted`, and `missing_scope` when the key can be read again at that moment (the line is written without it when the ledger does not answer) |
| `required_scope` | `missing_scope` only: the scope the operation needs |

| `reason` | Status | When |
|---|---|---|
| `missing` | 401 | No `Authorization: Bearer` token |
| `malformed` | 401 | A token that is not shaped like a spendgate key |
| `not_admin_key` | 401 | A data-plane (`sg-`) key |
| `rejected` | 401 | An admin key's shape, refused: unknown prefix, wrong secret, revoked or expired |
| `no_longer_active` | 401 | The key was let in, then revoked or expired before its request ran ([ADR-0040](adr/0040-admin-key-lifecycle.md)) |
| `missing_scope` | 403 | The key lacks the operation's scope |
| `not_permitted` | 403 | The operation's own rule refused the key, such as `keys:write` alone setting a session budget ([ADR-0030](adr/0030-session-budgets-only-narrow.md)) |

Anyone who can reach the admin port can send these, so they are bounded: at most 10 lines in each
fixed minute for each status and reason. The refusals past that are counted, and the first
refused admin request after the minute writes one `admin_refused_suppressed` line with
`http_status`, `reason` and `suppressed` (how many lines were left out), before its own line. With
no later refusal the count is not written; the bound is per process. A steady trickle of
`missing_scope` or `not_permitted` usually means a tool holds a key with the wrong scopes;
`rejected` with the same `presented_prefix` is a revoked or rotated key still configured somewhere;
many `rejected` or `malformed` lines and a `suppressed` count point at a guesser, best stopped at
the network ([Admin API on its own network](../deploy/compose/README.md#admin-api-on-its-own-network)).
A data-plane refusal writes no such line.

An unexpected exception (a bug in an adapter, the pipeline or an admin handler) that a catch-all
turns away writes one `spendgate.internal` event at level `ERROR`:

| Field | Meaning |
|---|---|
| `request_id` | The request (`sg_req_...`, or `sg_adm_...` for the admin API) |
| `where` | Which catch-all caught it (table below) |
| `error_class` | The exception's class name, e.g. `KeyError` |
| `frames` | The innermost 20 frames as `module:function:line`, outermost first, joined by ` > ` |
| `charged` | `true` when the call is charged although it hit the bug: settled, or its hold was swept before it could be released |

| `where` | What the client sees | Money |
|---|---|---|
| `steps.prepare` | `400 invalid_request` | Nothing held |
| `pipeline.handle` | `500 internal_error` | One closed before the fault keeps its charge; a hold whose close the ledger did not answer is retried by the heartbeat, or left to the sweeper; any other open hold is left to the sweeper; `charged` is `false` (not known) |
| `pipeline.forward` | `500 internal_error` | Full hold if the request was sent, else released |
| `pipeline.watch` | A stream's session clock could not be read after the hold. The first failed read is retried at once and the stream goes on if that works; a second failure, or no answer within the hold's 10 s, gives `503 ledger_unavailable` (stream not started) | Never sent: released |
| `routing.translate` | `500 internal_error` | Never sent: released |
| `routing.relay` | `500 internal_error` (stream not started) | Sent: the full hold |
| `routing.usage` | `500 internal_error` | Usage unreadable: the full hold |
| `routing.response` | `500 internal_error` | The provider answered: actual usage |
| `routing.error` | `500 internal_error` | Unknown what the provider did: the full hold |
| `stream.relay` | An in-stream `error` event after the `200` (then `[DONE]` for chat) | Its final (end-of-stream) usage if that already arrived, else the full hold (M-13) |
| `stream.usage` | A normal end of the stream | Usage unreadable: the full hold |
| `admin.handler` | `500 internal_error` from the admin API | None |

The exception's message, local variables and source lines are never logged: a message can quote a
body or a secret. With `charged: true` the client got an error for a call it was charged for; the
`call` line with the same `request_id` carries the cost (when the ledger did not answer the close,
it carries what the gateway decided: the heartbeat retries that close, or the sweeper charges the
hold, and neither writes a second `call` line). `false` means released (and the hold not swept before that),
refused or not known. In library mode
the same facts (never the message) go to the `spendgate.local` logger at level `ERROR`. Alert on
any `spendgate.internal` line and report it as a bug, except `where: pipeline.watch` with a ledger
error class (such as `LedgerUnavailable` or `TimeoutError`): that is the ledger failing a read, so
check the ledger instead; and `where: routing.translate` with a credential error class (such as
`ExpiredTokenError` or `ClientAuthenticationError`): that is the cloud identity failing a token
fetch ([Azure with Entra ID](#azure-with-entra-id)).

**Budget warnings** are WARNING lines on the `spendgate.budget` logger, in the same JSON format
and through the same allowlist. Each comes from the transaction that caused it, so a repeat call
or a retried settle never writes it again. How often each can appear:

| `event` | When |
|---|---|
| `soft_threshold` | An admitted hold takes `spent + held` to `soft_pct` of the effective cap or above (once per period, recorded as `soft_alerted_at`) |
| `cap_breached` | A settlement above its hold takes `spent + held` above the effective cap. Once per crossing: only the settlement that crosses writes it, and later overruns while above the cap do not. If `spent + held` drops back within the cap (in-flight holds settle low or are released) and a later overrun crosses again, that is a new crossing and a new line, so a period can have more than one |
| `blocked` | That breach flagged a `strict_overrun` budget for review: it refuses calls until `ack-overrun`. Written again only after an ack and a new breach |

Fields: `event`, `logger`, `budget_id`, `scope_path` (the scope that owns the budget), `period`
(`day`, `month` or `none`), `period_start` (RFC 3339 UTC; absent for `none`), `spent` (`spent +
held` at the transition), `cap` (the effective cap), both decimal strings, and `currency`. A
session budget is named by the key's scope plus `scope_kind: session`: a session path would carry
the key id and the caller's session id, so neither is logged. Nothing about the request, the key
or the user is included. A budget that was already above its cap (a lowered cap or an expired
grant) when an overrun is booked logs `blocked` without `cap_breached`.
In library mode the same records go to the `spendgate.budget` standard-library logger, with the
fields also in the message text.

The lines are notices, not the record. A line can be lost when a settlement commits but its reply
never reaches the gateway: the retry finds the reservation already settled, does nothing and
reports nothing. The ledger stays authoritative: `review_required_at` (`spendgate status`, the
admin API) for a block, `soft_alerted_at` for the threshold, and the metrics above.

## Budget-warning webhook

With `alerts.webhook` set ([configuration](configuration.md#alertwebhook)), `spendgate serve` also
posts each budget warning above to one HTTPS endpoint. Library mode does not post; it only logs.

```yaml
alerts:
  webhook:
    url: env:SPENDGATE_ALERT_WEBHOOK_URL  # a secret reference: the URL often holds a token
    signing_secret: env:SPENDGATE_ALERT_WEBHOOK_SECRET
    # timeout_seconds: 5, max_attempts: 5, queue_size: 1000 (the defaults)
```

The URL comes from operator config only, as a secret reference, and must be `https://` (`http://`
only for localhost, as for a provider `base_url`). Redirects are not followed. The URL is never
logged.

**Body.** One JSON object per warning, `POST` with `Content-Type: application/json`: the fields
of the `spendgate.budget` log line (the same allowlist: `event`, `logger`, `budget_id`,
`scope_path`, `scope_kind`, `period`, `period_start`, `spent`, `cap`, `currency`) plus `event_id`
(`sg_evt_...`, unique per warning) and `ts` (RFC 3339 UTC, when the warning was raised).
Nothing about the request, the key or the user.

```json
{"budget_id":"bud_01j...","cap":"200.000000000","currency":"EUR","event":"soft_threshold",
 "event_id":"sg_evt_01j...","logger":"spendgate.budget","period":"month",
 "period_start":"2026-11-01T00:00:00Z","scope_path":"org:acme","spent":"160.250000000",
 "ts":"2026-11-23T10:04:05.120+00:00"}
```

**Signature.** `X-Spendgate-Signature: sha256=<hex>` is the HMAC-SHA256 of the exact body bytes
with `signing_secret`. Verify it over the raw body before parsing, with a constant-time compare
(Python: `hmac.compare_digest`). The id and time are inside the signed body: drop an `event_id`
already seen, and reject a `ts` older than you accept.

**Delivery.** Raising a warning only queues it; the call that raised it never waits for the
receiver and never fails because of it. One background task posts the queue in order. A network
error, a timeout (`timeout_seconds` for the whole attempt), a 429 or a 5xx is retried after 1, 2,
4, ... seconds (at most 30) up to `max_attempts`; a 2xx is delivered; any other status is final.
A warning that gives up writes one `alert_webhook_failed` line on `spendgate.call` (`reason`: the
error class or `status`, and `http_status`). When `queue_size` warnings are waiting, a new one is
dropped; warnings still queued when the server stops, or raised by the calls it settles while
stopping, are dropped too. Both count as `spendgate_alert_webhooks_total{result="dropped"}`: alert
on any increase, and on `failed`. The poster and the sweeper run side by side and neither stops
the other: if either ends on an unexpected exception it writes one `background_job_failed` line
at `ERROR` (`job`: `sweeper` or `alert_webhook`, `reason`: the exception class) and the other
keeps running. Alert on it.

The webhook is a notice, like the log line, never the record. A warning may be delivered more
than once (a retry after the receiver processed a post but its answer was lost) or not at all:
dedupe on `event_id`. A lost or dropped post changes nothing in the ledger; `spendgate status`
and the admin API still show the threshold and the block.
