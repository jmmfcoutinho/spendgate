"""Apply the config `bootstrap` section: create-only and idempotent.

A restart never changes an existing row. Scopes are found by path (missing ancestors are
created), budgets by the id `bootstrap-<config id>`, keys by name within their scope. A key's
secret exists only in the report of the run that created it. Admin keys need a scope row for
the foreign key; they live under `org:spendgate-admin`, which carries no budget and no traffic.

`serve` applies scopes and budgets but not keys (SR-08, C-17): a secret printed by a server is a
secret in the container log. Keys are created by `migrate --bootstrap`, which hands each secret
over once, to a terminal or a 0600 file; `keys_to_create` lets it refuse first when it has neither
(ADR-0032).

Whatever the configuration alone decides is checked before the first row (`problems`), by the same
types that make the rows: a later key's error must not strand an earlier key's secret.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise

from spendgate.config import Settings
from spendgate.config.schema import BootstrapBudget, BootstrapKey
from spendgate.core.budgets import Period, ScopeKind
from spendgate.core.money import INT64_MAX
from spendgate.core.sessions import LIMIT_FIELDS, SessionDefaults
from spendgate.ledger.admin_port import AdminLedger
from spendgate.ledger.key_types import AdminScope, KeyKind, KeyRecord, KeySpec
from spendgate.ledger.keys import KeyService
from spendgate.ledger.port import ConflictError, LedgerUnavailable, ScopeRow

ACTOR = "bootstrap"
ADMIN_SCOPE_PATH = "org:spendgate-admin"
LOOK_ATTEMPTS = 5
LOOK_PAUSE_S = 1.0


@dataclass(frozen=True, slots=True)
class CreatedKey:
    name: str
    kind: str
    scope: str
    secret: str = field(repr=False)
    id: str = ""


class BootstrapError(ValueError):
    """The bootstrap section cannot be applied; nothing of it was."""

    def __init__(self, problems: tuple[str, ...]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class KeyInDoubt(Exception):
    """The ledger went away while it made this key. `found` is the key if it was made all the same
    (an answer to a COMMIT can be lost); `looked` is False when the ledger did not come back."""

    def __init__(
        self, name: str, kind: KeyKind, found: KeyRecord | None, *, looked: bool, cause: str
    ) -> None:
        super().__init__(cause)
        self.name, self.kind, self.found, self.looked = name, kind, found, looked


type KeySink = Callable[[CreatedKey], None]


@dataclass(slots=True)
class BootstrapReport:
    scopes: list[str] = field(default_factory=list)
    budgets: list[str] = field(default_factory=list)
    keys: list[CreatedKey] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    existing: list[KeyRecord] = field(default_factory=list)  # live, and not made by this run
    stopped: bool = False  # asked to stop before every key was made
    on_key: KeySink | None = field(default=None, repr=False, compare=False)

    def add_key(self, key: CreatedKey) -> None:
        self.keys.append(key)
        if self.on_key is not None:  # at once: a later failure must not lose an issued secret
            self.on_key(key)


async def _ensure_scope(
    ledger: AdminLedger, path: str, now: int, report: BootstrapReport
) -> ScopeRow:
    """The scope at `path`, creating it and any missing ancestor (parents first)."""
    segments = path.split("/")
    parent: ScopeRow | None = None
    for depth in range(1, len(segments) + 1):
        current = "/".join(segments[:depth])
        found = await ledger.find_scope(current)
        if found is None:
            kind, _, name = segments[depth - 1].partition(":")
            try:
                found = await ledger.create_scope(
                    ScopeKind(kind), name, parent.id if parent else None, now=now, actor=ACTOR
                )
                report.scopes.append(current)
            except ConflictError:  # another run made it since the look above
                found = await ledger.find_scope(current)
        parent = found
    if parent is None:  # unreachable: a path has at least one segment
        raise ValueError("empty scope path")
    return parent


async def _budget(
    ledger: AdminLedger, settings: Settings, b: BootstrapBudget, now: int, report: BootstrapReport
) -> None:
    budget_id = f"bootstrap-{b.id}"
    if await ledger.get_budget(budget_id, now) is not None:
        return  # exists (possibly soft-deleted): create-only means never resurrected or changed
    scope = await _ensure_scope(ledger, b.scope, now, report)
    strict = b.strict_overrun
    if strict is None:
        strict = settings.config.defaults.strict_overrun
    with contextlib.suppress(ConflictError):  # another run made it since the look above
        await ledger.create_budget(
            scope.id,
            Period(b.period),
            b.cap.nano,
            now=now,
            soft_pct=b.soft_pct,
            model_filter=b.model_filter,
            strict_overrun=strict,
            note=f"bootstrap:{b.id}",
            actor=ACTOR,
            budget_id=budget_id,
        )
        report.budgets.append(b.id)


def _session_defaults(k: BootstrapKey) -> SessionDefaults | None:
    s = k.session_defaults
    if s is None:
        return None
    budget = None if s.budget is None else s.budget.nano
    return SessionDefaults(
        budget,
        s.max_steps,
        s.max_seconds,
        s.idle_seconds,
        s.max_new_sessions_per_hour,
        required=k.session_required,
    )


def _spec(k: BootstrapKey, scope_id: str) -> KeySpec:
    if k.models is not None and not k.models:
        raise ValueError("models must not be empty; leave it out to allow every model")
    if k.admin_scopes is not None:
        return KeySpec(
            scope_id,
            k.name,
            KeyKind.ADMIN,
            admin_scopes=frozenset(AdminScope(s) for s in k.admin_scopes),
        )
    models = None if k.models is None else tuple(k.models)
    return KeySpec(
        scope_id,
        k.name,
        KeyKind.API,
        models,
        k.max_output_tokens,
        None,
        k.limits.rpm,
        k.limits.tpm,
        k.limits.concurrency,
        _session_defaults(k),
    )


def _kind(k: BootstrapKey) -> KeyKind:
    return KeyKind.ADMIN if k.admin_scopes is not None else KeyKind.API


def _path(k: BootstrapKey) -> str:
    return k.scope if k.scope is not None else ADMIN_SCOPE_PATH


async def _key(
    ledger: AdminLedger, keys: KeyService, k: BootstrapKey, now: int, report: BootstrapReport
) -> None:
    path, kind = _path(k), _kind(k)
    scope = await _ensure_scope(ledger, path, now, report)

    async def named() -> list[KeyRecord]:
        return [r for r in await ledger.list_keys(scope.id, kind=kind) if r.name == k.name]

    existing = await named()
    made = None
    if not existing:  # a revoked key is not recreated either
        try:
            made = await keys.create_key_once(_spec(k, scope.id), actor=ACTOR, now=now)
        except LedgerUnavailable as exc:
            raise await key_in_doubt(k.name, kind, named, str(exc)) from None
        existing = [] if made is not None else await named()  # another run created it meanwhile
    if made is not None:
        report.add_key(CreatedKey(k.name, kind.value, path, made.secret, made.record.id))
    live = [r for r in existing if r.revoked_at is None and not _expired(r, now)]
    report.existing += live
    _warn_session_drift(k, path, live, report)


def _expired(rec: KeyRecord, now: int) -> bool:
    return rec.expires_at is not None and now >= rec.expires_at


async def key_in_doubt(
    name: str, kind: KeyKind, find: Callable[[], Awaitable[list[KeyRecord]]], cause: str
) -> KeyInDoubt:
    """Whether the key is there after all, as soon as the ledger answers again."""
    for attempt in range(LOOK_ATTEMPTS):
        if attempt:
            await asyncio.sleep(LOOK_PAUSE_S)
        with contextlib.suppress(LedgerUnavailable):
            found = await find()
            return KeyInDoubt(name, kind, found[0] if found else None, looked=True, cause=cause)
    return KeyInDoubt(name, kind, None, looked=False, cause=cause)


def _warn_session_drift(
    k: BootstrapKey, path: str, live: list[KeyRecord], report: BootstrapReport
) -> None:
    """Create-only would keep an old key's session settings silently; `session_required` is a
    security setting, so a difference from the config is reported, never applied. Revoked and
    expired keys (the old key after a rotation) take no calls, so they are not reported."""
    if k.admin_scopes is not None:
        return
    wanted = _session_defaults(k)
    for rec in live:
        if rec.policy.session_defaults != wanted:
            report.warnings.append(
                f"key {k.name} ({path}) exists with other session_required or session_defaults "
                f"than the config; bootstrap applies them only when it creates a key: change the "
                f"existing key with PATCH /admin/v1/keys/{rec.id}"
            )


def _path_problem(path: str) -> str | None:
    order = list(ScopeKind)
    ranks = [order.index(ScopeKind(part.partition(":")[0])) for part in path.split("/")]
    if ranks[0] != 0:
        return "a path starts with an org scope"
    if any(above >= below for above, below in pairwise(ranks)):
        return "a scope must sit below its parent (org > project > service > user)"
    return None


def _key_problem(k: BootstrapKey) -> str | None:
    try:
        spec = _spec(k, "")
    except ValueError as exc:
        return str(exc)
    sessions = spec.session_defaults
    numbers = [getattr(sessions, f) for f in LIMIT_FIELDS] if sessions is not None else []
    numbers += [spec.max_output_tokens, spec.rpm, spec.tpm, spec.max_concurrent]
    return "a limit is too large" if max(n or 0 for n in numbers) > INT64_MAX else None


def _problems(settings: Settings, *, keys: bool) -> Iterator[str]:
    cfg = settings.config.bootstrap
    for path in cfg.scopes:
        if (why := _path_problem(path)) is not None:
            yield f"bootstrap scope {path}: {why}"
    for b in cfg.budgets:
        if b.cap.nano > INT64_MAX:
            yield f"bootstrap budget {b.id}: cap is too large"
    for k in cfg.keys if keys else ():
        if (why := _key_problem(k)) is not None:
            yield f"bootstrap key {k.name}: {why}"


def problems(settings: Settings, *, keys: bool = True) -> tuple[str, ...]:
    """Why the section could not be applied in full, whatever the ledger holds. `keys` False: only
    what `serve` applies, so a key it would never create does not keep it from starting."""
    return tuple(_problems(settings, keys=keys))


async def keys_to_create(settings: Settings, ledger: AdminLedger) -> list[str]:
    """`name (scope)` of each configured key that `apply_bootstrap` would create. Reads only."""
    missing = []
    for k in settings.config.bootstrap.keys:
        scope = await ledger.find_scope(_path(k))
        rows = () if scope is None else await ledger.list_keys(scope.id, kind=_kind(k))
        if all(r.name != k.name for r in rows):  # revoked keys count: they are not recreated
            missing.append(f"{k.name} ({_path(k)})")
    return missing


async def apply_bootstrap(  # noqa: PLR0913 - the ports, then keyword-only options
    settings: Settings,
    ledger: AdminLedger,
    keys: KeyService,
    now: int,
    *,
    create_keys: bool = True,
    on_key: KeySink | None = None,
    stop: Callable[[], bool] = lambda: False,
) -> BootstrapReport:
    """`on_key` gets each new key as soon as it exists, before the next one is made, and `stop` is
    asked before each key: a key is never left half way between the two."""
    if found := problems(settings, keys=create_keys):
        raise BootstrapError(found)
    report = BootstrapReport(on_key=on_key)
    cfg = settings.config.bootstrap
    for path in cfg.scopes:
        await _ensure_scope(ledger, path, now, report)
    for budget in cfg.budgets:
        await _budget(ledger, settings, budget, now, report)
    for key in cfg.keys if create_keys else ():
        if stop():
            report.stopped = True
            break
        await _key(ledger, keys, key, now, report)
    return report
