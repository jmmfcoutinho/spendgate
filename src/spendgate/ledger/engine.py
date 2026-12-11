"""The backend-independent half of a ledger: port methods expressed as flows.

A backend subclasses `LedgerEngine` and implements one method, `_run`, which executes a flow
in a transaction (SQLite: a worker thread with `BEGIN IMMEDIATE`; Postgres: an async pool with
deadlock retry). Every money decision lives in the flows, so both backends behave alike.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Collection
from dataclasses import replace
from functools import partial

from spendgate.core.budgets import Budget, Period, ScopeKind
from spendgate.core.policy import KeyPolicy, KillSwitch
from spendgate.ledger import admin_flow as admin
from spendgate.ledger import admin_reads, key_flow, key_rotation, usage_flow
from spendgate.ledger.admin_engine import AdminReadsMixin
from spendgate.ledger.common import Ctx, normalise_budgets
from spendgate.ledger.grant_expiry import stale_excess_flow
from spendgate.ledger.hold_flow import hold_flow
from spendgate.ledger.ids import new_id as default_new_id
from spendgate.ledger.key_types import AdminScope, KeyKind, KeyRecord, KeySpec, NewKey, StoredKey
from spendgate.ledger.lease_flow import FIRST_PAGE, due_flow, expire_flow, renew_flow
from spendgate.ledger.port import (
    AttemptRecord,
    BudgetTotals,
    CallRow,
    Expired,
    FailedRow,
    Held,
    HoldRequest,
    NumberTooLarge,
    Refused,
    ReservationRow,
    ScopeRow,
    Settlement,
    StopQuery,
    SweepResult,
    SweepStopped,
)
from spendgate.ledger.settle_flow import release_flow, settle_flow
from spendgate.ledger.sql import Flow
from spendgate.ledger.stops import stopped_flow
from spendgate.ledger.usage import RetentionResult, UsageQuery, UsageResult, retention_boundary


def _swept(done: dict[str, Expired], changed: list[str], failed: list[FailedRow]) -> SweepResult:
    alerts = tuple(a for row in done.values() for a in row.alerts)
    full = tuple(rid for rid, row in done.items() if row.full)
    return SweepResult(tuple(done), tuple(changed), tuple(failed), alerts, full)


class LedgerEngine(AdminReadsMixin, ABC):
    def __init__(self, currency: str = "USD", new_id: Callable[[], str] = default_new_id) -> None:
        self._ctx = Ctx(currency, new_id)

    @abstractmethod
    async def _run[T](
        self, make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        """Run a fresh flow in one transaction. A factory, so a backend may retry it.

        `slow` marks a report or batch over the call tables (usage, call and audit lists,
        retention) that may legitimately run longer than a money transition.
        """

    def acting(
        self, actor_key: str | None, clock: Callable[[], int], request_id: str | None = None
    ) -> "ActingLedger":
        return ActingLedger(self, actor_key, clock, request_id)

    # --- money transitions ---

    async def hold(self, request: HoldRequest) -> Held | Refused:
        return await self._run(partial(hold_flow, self._ctx, request))

    async def settle(
        self, request_id: str, charge_nano: int, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        return await self._run(partial(settle_flow, request_id, charge_nano, attempts, now))

    async def release(
        self, request_id: str, attempts: tuple[AttemptRecord, ...], now: int
    ) -> Settlement:
        return await self._run(partial(release_flow, request_id, attempts, now))

    async def renew_all(
        self, instance: str, ids: Collection[str], now: int, lease_ms: int
    ) -> tuple[str, ...]:
        if not ids:
            return ()
        return await self._run(partial(renew_flow, instance, tuple(sorted(ids)), now + lease_ms))

    async def sweep_expired(self, now: int, batch: int = 100) -> SweepResult:
        """The only path that charges expired holds: one transaction per reservation.

        At least `batch` holds when that many can be charged: one that cannot is reported in
        `failed` and passed over, however many there are and however old. Only a ledger that does
        not answer ends the pass, with its error: `SweepStopped` if rows were committed before.
        """
        done: dict[str, Expired] = {}
        failed: list[FailedRow] = []
        changed: list[str] = []
        try:
            await self._expire_due(now, batch, done, failed)
            await self._normalise_expired(now, failed, changed)
        except Exception as exc:
            if not (done or failed or changed):
                raise
            raise SweepStopped(_swept(done, changed, failed), exc) from exc
        return _swept(done, changed, failed)

    async def _expire_due(
        self, now: int, batch: int, done: dict[str, Expired], failed: list[FailedRow]
    ) -> None:
        after = FIRST_PAGE
        while len(done) < batch:
            due = await self._run(partial(due_flow, now, batch, after), write=False)
            for _, rid in due:
                row = await self._try(partial(expire_flow, rid, now), FailedRow(rid, ""), failed)
                if row is not None:
                    done[rid] = row
            if len(due) < batch:
                break
            after = due[-1]

    async def _try[T](
        self, make_flow: Callable[[], Flow[T]], row: FailedRow, failed: list[FailedRow]
    ) -> T | None:
        """Run one row's transaction; if it fails and the ledger still answers, `row` joins `failed`
        with what went wrong."""
        try:
            return await self._run(make_flow)
        except Exception as exc:  # whatever is wrong with this row, the others are still due
            await self._run(admin_reads.global_kill_flow, write=False)  # raises when it is down
            cause = f"({type(exc.__cause__).__name__})" if exc.__cause__ else ""
            failed.append(replace(row, error=type(exc).__name__ + cause))
            return None

    async def _normalise_expired(
        self, now: int, failed: list[FailedRow], changed: list[str]
    ) -> None:
        """Record the excess expired grants left, each budget in its own transaction (M-37)."""
        for budget_id in await self._run(partial(stale_excess_flow, now), write=False):
            one = partial(normalise_budgets, [budget_id], now)
            changed += await self._try(one, FailedRow(budget_id, "", budget=True), failed) or []

    # --- admin side ---

    async def create_scope(  # noqa: PLR0913 - mirrors the admin ScopeCreate body
        self,
        kind: ScopeKind,
        name: str,
        parent_id: str | None,
        *,
        now: int,
        actor: str = "system",
        display_name: str | None = None,
    ) -> ScopeRow:
        flow = partial(
            admin.create_scope_flow,
            self._ctx,
            kind,
            name,
            parent_id,
            now,
            actor=actor,
            display_name=display_name,
        )
        return await self._run(flow)

    async def create_budget(  # noqa: PLR0913 - mirrors the admin BudgetCreate body
        self,
        scope_id: str,
        period: Period,
        cap_nano: int,
        *,
        now: int,
        soft_pct: int = 80,
        model_filter: str | None = None,
        strict_overrun: bool = True,
        note: str | None = None,
        actor: str = "system",
        budget_id: str | None = None,
    ) -> Budget:
        flow = partial(
            admin.create_budget_flow,
            self._ctx,
            scope_id=scope_id,
            period=period,
            cap_nano=cap_nano,
            now=now,
            soft_pct=soft_pct,
            model_filter=model_filter,
            strict_overrun=strict_overrun,
            note=note,
            actor=actor,
            budget_id=budget_id,
        )
        return await self._run(flow)

    async def update_budget(  # noqa: PLR0913 - mirrors the admin BudgetUpdate body
        self,
        budget_id: str,
        *,
        actor: str,
        now: int,
        cap_nano: int | None = None,
        soft_pct: int | None = None,
        strict_overrun: bool | None = None,
        note: str | None = None,
    ) -> Budget:
        flow = partial(
            admin.update_budget_flow,
            self._ctx,
            budget_id=budget_id,
            actor=actor,
            now=now,
            cap_nano=cap_nano,
            soft_pct=soft_pct,
            strict_overrun=strict_overrun,
            note=note,
        )
        return await self._run(flow)

    async def create_grant(  # noqa: PLR0913 - mirrors the admin GrantCreate body
        self,
        budget_id: str,
        *,
        amount_nano: int,
        valid_from: int,
        valid_until: int,
        actor: str,
        reason: str,
        now: int,
    ) -> str:
        flow = partial(
            admin.create_grant_flow,
            self._ctx,
            budget_id=budget_id,
            amount_nano=amount_nano,
            valid_from=valid_from,
            valid_until=valid_until,
            actor=actor,
            reason=reason,
            now=now,
        )
        return await self._run(flow)

    async def ack_overrun(self, budget_id: str, *, actor: str, reason: str, now: int) -> None:
        await self._run(partial(admin.ack_overrun_flow, self._ctx, budget_id, actor, reason, now))

    async def engage_kill_switch(
        self, switch: KillSwitch, *, actor: str, reason: str, now: int
    ) -> str:
        flow = partial(admin.engage_kill_switch_flow, self._ctx, switch, actor, reason, now)
        return await self._run(flow)

    async def lift_kill_switch(self, switch_id: str, *, actor: str, now: int) -> None:
        await self._run(partial(admin.lift_kill_switch_flow, self._ctx, switch_id, actor, now))

    async def delete_budget(self, budget_id: str, *, actor: str, now: int) -> None:
        await self._run(partial(admin.delete_budget_flow, self._ctx, budget_id, actor, now))

    async def disable_scope(self, scope_id: str, *, actor: str, now: int) -> None:
        await self._run(partial(admin.disable_scope_flow, self._ctx, scope_id, actor, now))

    async def add_key_record(self, key_id: str, scope_id: str, *, now: int) -> None:
        await self._run(partial(admin.add_key_record_flow, key_id, scope_id, now))

    # --- keys ---

    async def create_key(self, spec: KeySpec, *, pepper: bytes, actor: str, now: int) -> NewKey:
        return await self._run(
            partial(key_flow.create_key_flow, self._ctx, spec, pepper, actor, now)
        )

    async def create_key_once(
        self, spec: KeySpec, *, pepper: bytes, actor: str, now: int
    ) -> NewKey | None:
        return await self._run(
            partial(key_flow.create_key_once_flow, self._ctx, spec, pepper, actor, now)
        )

    async def create_admin_key(  # noqa: PLR0913 - an admin key's whole definition
        self,
        scope_id: str,
        name: str,
        admin_scopes: frozenset[AdminScope],
        *,
        pepper: bytes,
        actor: str,
        now: int,
        expires_at: int | None = None,
    ) -> NewKey:
        spec = KeySpec(
            scope_id, name, KeyKind.ADMIN, admin_scopes=admin_scopes, expires_at=expires_at
        )
        return await self.create_key(spec, pepper=pepper, actor=actor, now=now)

    async def list_keys(
        self,
        scope_id: str | None = None,
        *,
        kind: KeyKind = KeyKind.API,
    ) -> tuple[KeyRecord, ...]:
        flow = partial(key_flow.list_flow, kind, scope_id)
        return await self._run(flow, write=False)

    async def get_key(self, key_id: str) -> KeyRecord | None:
        return await self._run(partial(key_flow.get_flow, key_id), write=False)

    async def find_key(self, prefix: str) -> StoredKey | None:
        return await self._run(partial(key_flow.find_flow, prefix), write=False)

    async def revoke_key(self, key_id: str, *, actor: str, now: int) -> KeyRecord:
        return await self._run(partial(key_flow.revoke_flow, self._ctx, key_id, actor, now))

    async def rotate_key(  # noqa: PLR0913 - the admin rotate body plus pepper and actor
        self,
        key_id: str,
        *,
        grace_ms: int,
        pepper: bytes,
        actor: str,
        now: int,
        revoke_old: bool = False,
    ) -> NewKey:
        flow = partial(
            key_rotation.rotate_flow,
            self._ctx,
            key_id,
            grace_ms,
            pepper,
            actor,
            now,
            revoke_old=revoke_old,
        )
        return await self._run(flow)

    async def set_key_policy(
        self, policy: KeyPolicy, *, name: str | None = None, actor: str, now: int
    ) -> KeyRecord:
        flow = partial(key_flow.set_policy_flow, self._ctx, policy, name, actor, now)
        return await self._run(flow)

    # --- reads ---

    async def totals(self, scope_id: str, now: int) -> tuple[BudgetTotals, ...]:
        return await self._run(partial(admin.totals_flow, scope_id, now), write=False)

    async def get_scope(self, scope_id: str) -> ScopeRow | None:
        return await self._run(partial(admin.get_scope_flow, scope_id), write=False)

    async def stopped(self, query: StopQuery) -> Refused | None:
        return await self._run(partial(stopped_flow, query), write=False)

    async def active_kill_switches(self, scope_ids: Collection[str] = ()) -> tuple[KillSwitch, ...]:
        flow = partial(admin_reads.active_kill_switches_flow, scope_ids)
        return await self._run(flow, write=False)

    async def find_scope(self, path: str) -> ScopeRow | None:
        return await self._run(partial(admin_reads.find_scope_flow, path), write=False)

    async def get_reservation(self, request_id: str) -> ReservationRow | None:
        return await self._run(partial(admin_reads.get_reservation_flow, request_id), write=False)

    async def get_calls(self, request_id: str) -> tuple[CallRow, ...]:
        return await self._run(partial(admin_reads.get_calls_flow, request_id), write=False)

    # --- usage and retention ---

    async def usage(
        self, query: UsageQuery, *, now: int, retention_days: int | None = None
    ) -> UsageResult:
        flow = partial(usage_flow.usage_flow, query, self._ctx.currency, now, retention_days)
        try:
            return await self._run(flow, write=False, slow=True)
        except NumberTooLarge:  # a sum passed int64: add up halves, twice the work
            return await self._run(partial(flow, exact=True), write=False, slow=True)

    async def delete_calls_older_than(
        self, days: int, now: int, batch: int = 1_000
    ) -> RetentionResult:
        """Delete whole UTC days older than `days`, `batch` rows per transaction."""
        boundary = retention_boundary(now, days)
        await self._run(partial(usage_flow.boundary_flow, boundary), slow=True)
        calls = await self._drain(usage_flow.calls_batch_flow, boundary, batch)
        reservations = await self._drain(usage_flow.reservations_batch_flow, boundary, batch)
        sessions = await self._drain(usage_flow.sessions_batch_flow, boundary, batch)
        read = [""]
        while read:
            flow = partial(usage_flow.sessions_over_flow, boundary, batch, read[-1])
            read, purged = await self._run(flow, slow=True)
            sessions += purged
        return RetentionResult(boundary, calls, reservations, sessions)

    async def _drain(self, flow: Callable[[int, int], Flow[int]], boundary: int, batch: int) -> int:
        """Repeat a batch transaction until it comes back short; returns the rows removed."""
        total = 0
        while (done := await self._run(partial(flow, boundary, batch), slow=True)) > 0:
            total += done
            if done < batch:
                break
        return total


class ActingLedger(LedgerEngine):
    """The same ledger as one admin request sees it (ADR-0040): every write starts by checking the
    request's key under a lock, and is dated by `clock` when it runs. Wrapping `_run`, not each
    write, so a new write cannot forget it. `actor_key` None is the host (`--local`): no key."""

    def __init__(
        self,
        inner: LedgerEngine,
        actor_key: str | None,
        clock: Callable[[], int],
        request_id: str | None,
    ) -> None:
        self._ctx = replace(
            inner._ctx, clock=clock, api_keys_only=actor_key is not None, request_id=request_id
        )
        self._inner, self._actor, self._clock = inner, actor_key, clock

    async def _run[T](
        self, make_flow: Callable[[], Flow[T]], *, write: bool = True, slow: bool = False
    ) -> T:
        actor = self._actor
        if not write or actor is None:
            return await self._inner._run(make_flow, write=write, slow=slow)

        def guarded() -> Flow[T]:
            not_expired = yield from key_flow.check_actor_flow(actor, self._clock)
            done = yield from make_flow()
            not_expired()  # nothing is committed yet: raising here rolls the write back
            return done

        return await self._inner._run(guarded, slow=slow)

    async def db_now_ms(self) -> int:
        return await self._inner.db_now_ms()
