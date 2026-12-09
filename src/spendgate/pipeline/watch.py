"""Why a call in flight must stop (protocol 2.8): a kill switch, a disabled scope, its session.

Admission checked them once. A call can run for minutes, so the heartbeat asks again with the facts
its hold returned. The decision is pure; `Leases` applies it by aborting the call, which then
settles like any other abort (usage if seen, else the full hold; unsent, nothing).

A stream's session clock is read from the ledger after the hold, before anything is sent. A stream
whose clock cannot be read is never run unwatched (M-12, T-BLK-07): the read is tried once more at
once, both tries inside the hold's deadline, and if that fails too the call ends
`ledger_unavailable`.
"""

import asyncio
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field, replace

from spendgate.core.failures import StopReason
from spendgate.core.policy import KeyPolicy, KillSwitch, matching_kill_switch
from spendgate.ledger.port import Held, LedgerError, MoneyLedger
from spendgate.pipeline.closing import Call
from spendgate.pipeline.faults import Fault, InternalEvent, fault_of
from spendgate.pipeline.model import Observer, report_internal

_MS_PER_S = 1000
WATCH_FAULT = "pipeline.watch"  # the tag on a failed facts read in the internal-error log


@dataclass(frozen=True, slots=True)
class StreamFacts:
    """What the admission rules need again for one call in flight."""

    key: KeyPolicy
    chain_scope_ids: tuple[str, ...]  # its session, the key's scope, the ancestors (as admitted)
    model: str  # catalog id
    provider: str  # the one serving it: a provider switch on it stops the stream
    session_ends_at: int | None  # epoch ms after which `max_seconds` has passed (streams only)
    key_lineage: tuple[str, ...] = ()  # keys this key replaced (as at admission; never changes)
    # Every route key to `model`: a model switch on one stops it (M-49). Required, by name: a
    # default of none would let a builder that forgets it miss such a switch.
    route_keys: tuple[str, ...] = field(kw_only=True)


def stop_reason(
    facts: StreamFacts, switches: Collection[KillSwitch], now: int
) -> StopReason | None:
    """`kill_switch`, `session_time`, or None while the stream may go on."""
    if matching_kill_switch(
        switches,
        facts.key,
        facts.chain_scope_ids,
        facts.model,
        (facts.provider,),
        key_lineage=facts.key_lineage,
        route_keys=facts.route_keys,
    ):
        return StopReason.KILL_SWITCH
    if facts.session_ends_at is not None and now > facts.session_ends_at:
        return StopReason.SESSION_TIME  # same strict comparison as admission (`core.sessions`)
    return None


async def session_ends_at(ledger: MoneyLedger, held: Held) -> int | None:
    """When the held call's session runs out of wall-clock time, if it has such a limit."""
    if held.session_scope_id is None:
        return None
    row = await ledger.get_scope(held.session_scope_id)
    if row is None:  # a session with a hold open is never deleted: do not run it unclocked
        raise LedgerError("the session of this hold cannot be read")
    if row.started_at is None or row.max_seconds is None:
        return None
    return row.started_at + row.max_seconds * _MS_PER_S


def facts_of(call: Call, held: Held, provider: str) -> StreamFacts:
    """What the hold already said: the chain it was admitted on, the keys its key replaced."""
    prepared = call.prepared
    return StreamFacts(
        call.principal.policy,
        held.scope_ids,
        prepared.route.catalog_id,
        provider,
        None,
        held.key_lineage,
        route_keys=prepared.route_keys,
    )


async def facts_at_open(facts: StreamFacts, held: Held, ledger: MoneyLedger) -> StreamFacts:
    """The same with the session's clock, which a stream may outrun."""
    return replace(facts, session_ends_at=await session_ends_at(ledger, held))


async def read_facts(
    read: Callable[[], Awaitable[StreamFacts]],
    deadline_s: float,
    observer: Observer,
    request_id: str,
) -> StreamFacts | Fault:
    """The facts, or the redacted trace of the failed read: the caller then fails closed.

    Tried twice with no wait between (a blink is retried at once); one deadline bounds both, so this
    read waits for a stuck ledger as long as a hold does (on Postgres, up to about 10 s more for the
    cancellation); the header of the refusal may then wait as long again. A failed first try is
    logged as an internal error at once, else it would leave no trace when the second one works; the
    last failure is the caller's to report, once it knows whether the call was charged.
    """
    try:
        async with asyncio.timeout(deadline_s):
            first = await _try(read)
            if not isinstance(first, Fault):
                return first
            report_internal(observer, InternalEvent(request_id, first))
            return await _try(read)
    except TimeoutError as exc:  # the deadline; a read's own errors are caught in `_try`
        return fault_of(WATCH_FAULT, exc)


async def _try(read: Callable[[], Awaitable[StreamFacts]]) -> StreamFacts | Fault:
    try:
        return await read()
    except Exception as exc:
        return fault_of(WATCH_FAULT, exc)
