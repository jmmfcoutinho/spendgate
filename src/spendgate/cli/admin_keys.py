"""`spendgate admin-keys`: list, rotate, expire and revoke admin keys, on the host only (ADR-0040).

These commands open the ledger in `--config` directly and have no counterpart in the admin API, so
no admin key, leaked or not, can stop, replace or extend another one. A change is audited under the
actor `cli` and every gateway process follows it within the key cache TTL. A rotated key's secret
goes only to a terminal or to a new 0600 file, as in ADR-0032.
"""

import argparse
import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Awaitable, Callable

from spendgate.cli import serve
from spendgate.cli.bootstrap import SecretsFile, Signals, in_doubt
from spendgate.cli.client import (
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNAVAILABLE,
    EXIT_USAGE,
    CliError,
    Json,
)
from spendgate.cli.commands import until
from spendgate.cli.render import dash, table
from spendgate.cli.runtime import LOCAL_ACTOR, Runtime, open_runtime
from spendgate.config import Settings
from spendgate.gateway.admin_http import ApiError, iso, iso_or_none, parse_time
from spendgate.gateway.bootstrap import CreatedKey, key_in_doubt
from spendgate.ledger.admin_reads import FAR_FUTURE
from spendgate.ledger.key_types import KeyKind, KeyRecord, NewKey
from spendgate.ledger.keys import CACHE_TTL_MS
from spendgate.ledger.port import ConflictError, LedgerUnavailable, NotFoundError

MAX_GRACE_SECONDS = 604_800  # as for virtual keys
REVOKE_ATTEMPTS = 15
REVOKE_PAUSE_S = 0.2
_NOTHING_CHANGED = "no key was changed"
_WITHIN = f"it writes nothing more, and every gateway refuses it within {CACHE_TTL_MS // 1_000} s"
_BY_CLOCK = "by each gateway's clock; to stop it now: spendgate admin-keys revoke"

type Output = tuple[Json, str]


def add_parser(
    top: "argparse._SubParsersAction[argparse.ArgumentParser]", common: argparse.ArgumentParser
) -> None:
    group = top.add_parser("admin-keys", help="admin keys, on the gateway's host only (--local)")
    sub = group.add_subparsers(dest="action", required=True)

    def leaf(name: str, help_: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], help=help_)

    def key(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        parser.add_argument("key", help="the key's id, or its prefix: the middle of sga-PREFIX-...")
        return parser

    leaf("list", "list admin keys, revoked and expired ones too (never shows secrets)")
    key(leaf("revoke", "revoke an admin key now"))
    rotate = key(leaf("rotate", "issue a replacement; the old key stops at once unless told"))
    rotate.add_argument("--grace-seconds", type=int, default=0)
    rotate.add_argument(
        "--secrets-file",
        metavar="PATH",
        help="write the new secret to PATH (a new 0600 file) instead of the terminal",
    )
    expire = key(leaf("expire", "set when an admin key stops working"))
    expire.add_argument("--at", required=True, help="RFC 3339 time, or a duration from now like 7d")


# --- lookups ---------------------------------------------------------------------------------


def _status(rec: KeyRecord, now: int) -> str:
    if rec.revoked_at is not None:
        return "revoked"
    return "expired" if rec.expires_at is not None and now >= rec.expires_at else "active"


def _scopes(rec: KeyRecord) -> str:
    return ",".join(sorted(s.value for s in rec.admin_scopes))


def key_json(rec: KeyRecord, now: int) -> Json:
    return {
        "id": rec.id,
        "prefix": rec.prefix,
        "name": rec.name,
        "admin_scopes": sorted(s.value for s in rec.admin_scopes),
        "status": _status(rec, now),
        "created_at": iso(rec.created_at),
        "expires_at": iso_or_none(rec.expires_at),
        "revoked_at": iso_or_none(rec.revoked_at),
        "replaces_key_id": rec.replaces_key_id,
    }


async def _find(rt: Runtime, ref: str) -> KeyRecord:
    """`ref` is never echoed: someone may have pasted a whole secret."""
    for rec in await rt.ledger.list_keys(kind=KeyKind.ADMIN):
        if ref in (rec.id, rec.prefix):
            return rec
    raise CliError(
        EXIT_REFUSED,
        "not_found: no admin key has that id or prefix (see `spendgate admin-keys list --local`; "
        "virtual keys are managed with `spendgate keys`)",
    )


async def _live(rt: Runtime, ref: str) -> KeyRecord:
    rec = await _find(rt, ref)
    if rec.revoked_at is not None:
        raise CliError(EXIT_REFUSED, f"conflict: key {rec.id} is revoked; {_NOTHING_CHANGED}")
    return rec


async def _warn_if_none_left(rt: Runtime) -> None:
    """The change is made by now: no failure here may be reported in its place."""
    now = rt.now()
    try:
        keys = await rt.ledger.list_keys(kind=KeyKind.ADMIN)
    except LedgerUnavailable as exc:
        _note(f"warning: could not look whether an admin key is left: {exc}")
        return
    if not any(_status(rec, now) == "active" for rec in keys):
        _note(
            "warning: no admin key is active now; --local commands still work, and a new name "
            "under bootstrap.keys with `spendgate migrate --bootstrap` creates one"
        )


def _note(text: str) -> None:
    """For a person, if one still reads stderr: never a reason to stop."""
    with contextlib.suppress(OSError):
        print(text, file=sys.stderr, flush=True)


# --- commands --------------------------------------------------------------------------------


async def list_(rt: Runtime, _: argparse.Namespace) -> Output:
    now = rt.now()
    keys = await rt.ledger.list_keys(kind=KeyKind.ADMIN)
    rows = [
        (k.id, k.name, k.prefix, _scopes(k), dash(iso_or_none(k.expires_at)), _status(k, now))
        for k in keys
    ]
    text = table(("ID", "NAME", "PREFIX", "SCOPES", "EXPIRES", "STATUS"), rows)
    return {"data": [key_json(k, now) for k in keys]}, text


async def revoke(rt: Runtime, a: argparse.Namespace) -> Output:
    found = await _find(rt, a.key)
    rec = await _revoke(rt, found.id)
    await _warn_if_none_left(rt)
    return key_json(rec, rt.now()), f"revoked {rec.id} ({rec.name}); {_WITHIN}"


async def _revoke(rt: Runtime, key_id: str) -> KeyRecord:
    """Tried again while the ledger cannot take it: on Postgres it waits at most 2 s for the key's
    row, and the writes it must stop may hold that row for longer. Revoking twice is harmless."""
    for attempt in range(1, REVOKE_ATTEMPTS + 1):
        try:
            return await rt.keys.revoke_key(key_id, actor=LOCAL_ACTOR, now=rt.now())
        except LedgerUnavailable as exc:
            if attempt == REVOKE_ATTEMPTS:
                raise CliError(
                    EXIT_UNAVAILABLE,
                    f"key {key_id} is NOT known to be revoked after {attempt} attempts ({exc}); "
                    "run it again until it answers",
                ) from None
            _note(f"not revoked yet, trying again ({attempt} of {REVOKE_ATTEMPTS}): {exc}")
            await asyncio.sleep(REVOKE_PAUSE_S)
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises


async def expire(rt: Runtime, a: argparse.Namespace) -> Output:
    try:
        at = parse_time(until(a.at), rt.now(), "at")
    except (ApiError, OverflowError):
        raise CliError(
            EXIT_REFUSED, f"--at needs a time with an offset or a duration; {_NOTHING_CHANGED}"
        ) from None
    found = await _live(rt, a.key)
    rec = await rt.ledger.set_key_expiry(found.id, at, actor=LOCAL_ACTOR, now=rt.now())
    await _warn_if_none_left(rt)
    return key_json(rec, rt.now()), f"{rec.id} ({rec.name}) expires at {iso(at)}, {_BY_CLOCK}"


async def rotate(
    rt: Runtime,
    a: argparse.Namespace,
    signals: Signals | None = None,
    show: Callable[[Output], None] | None = None,
) -> Output:
    """The place for the secret is settled before the old key is touched. A signal before then
    ends the command; from the secrets file on it is only noted until the secret is out and the
    result shown (`show`), so it cannot cut either short (#170)."""
    if not 0 <= a.grace_seconds <= MAX_GRACE_SECONDS:
        raise CliError(EXIT_USAGE, f"--grace-seconds is 0 to {MAX_GRACE_SECONDS}")
    if a.secrets_file is None and not sys.stderr.isatty():
        raise CliError(
            EXIT_USAGE,
            "stderr is not a terminal, so the new secret would land in a log; pass "
            f"--secrets-file PATH (created 0600) or run it in a terminal; {_NOTHING_CHANGED}",
        )
    old = await _live(rt, a.key)
    scope = await rt.ledger.get_scope(old.scope_id)
    signals = signals or Signals()
    with signals.noted() as stopped:
        made = await _replace(rt, a, old, old.scope_id if scope is None else scope.path, stopped)
        ended = _old_key(old, made.record.created_at, a.grace_seconds)
        text = f"new admin key {made.record.id}; {ended}"
        if a.secrets_file is not None:
            text += f"\nwrote its secret to {a.secrets_file}"
        result = key_json(made.record, rt.now()), text
        if show is not None and not stopped():
            show(result)
    if stopped():
        raise CliError(EXIT_UNAVAILABLE, f"interrupted once the rotation was done: {text}")
    return result


async def _replace(
    rt: Runtime, a: argparse.Namespace, old: KeyRecord, scope: str, stopped: Callable[[], bool]
) -> NewKey:
    path = a.secrets_file
    sink = None if path is None else SecretsFile(path, refused=_NOTHING_CHANGED)
    made, now = None, rt.now()

    async def replacement() -> list[KeyRecord]:  # this run's: an older one has another time
        keys = await rt.ledger.list_keys(kind=KeyKind.ADMIN)
        return [k for k in keys if k.replaces_key_id == old.id and k.created_at == now]

    try:
        if stopped():  # a signal as the file was made: the old key is not touched yet
            raise CliError(EXIT_UNAVAILABLE, f"interrupted; {_NOTHING_CHANGED}")
        made = await rt.keys.rotate_key(
            old.id,
            grace_ms=a.grace_seconds * 1_000,
            actor=LOCAL_ACTOR,
            now=now,
            revoke_old=a.grace_seconds == 0,
        )
        _hand_over(made, scope, sink)
    except LedgerUnavailable as exc:
        doubt = await key_in_doubt(f"replacing {old.id}", KeyKind.ADMIN, replacement, str(exc))
        raise in_doubt(doubt, again="look with `spendgate admin-keys list --local`") from None
    except OSError as exc:
        raise _lost(made, old, exc, sink) from None
    finally:
        if sink is not None:
            sink.close()
    return made


def _hand_over(made: NewKey, scope: str, sink: SecretsFile | None) -> None:
    if sink is not None:
        sink.write(CreatedKey(made.record.name, KeyKind.ADMIN.value, scope, made.secret))
    else:
        print(f"secret (shown once, store it now): {made.secret}", file=sys.stderr, flush=True)


def _lost(made: NewKey | None, old: KeyRecord, exc: OSError, sink: SecretsFile | None) -> CliError:
    """The keys were changed before the secret could be stored: say what is live and what to do."""
    if made is None:
        return CliError(EXIT_REFUSED, f"{type(exc).__name__}; {_NOTHING_CHANGED}")
    new, where = made.record.id, "and is lost"
    if sink is not None and os.path.exists(sink.path) and os.path.getsize(sink.path):
        where = f"for certain: look in {sink.path}"  # written, then syncing it failed
    return CliError(
        EXIT_REFUSED,
        f"the secret of the new key {new} could not be stored ({type(exc).__name__}) {where}; "
        f"{old.id} was replaced all the same. Get a usable key with `spendgate admin-keys rotate "
        f"{new} --local`",
    )


def _old_key(old: KeyRecord, now: int, grace_seconds: int) -> str:
    if grace_seconds == 0:
        return f"revoked the old key {old.id}; {_WITHIN}"
    end = min(now + grace_seconds * 1_000, old.expires_at or FAR_FUTURE)
    return f"the old key {old.id} works until {iso(end)}, {_BY_CLOCK}"


COMMANDS: dict[str, Callable[[Runtime, argparse.Namespace], Awaitable[Output]]] = {
    "list": list_,
    "revoke": revoke,
    "rotate": rotate,
    "expire": expire,
}


def run(args: argparse.Namespace) -> int:
    if not args.local:
        raise CliError(
            EXIT_USAGE,
            "admin keys are managed on the gateway's host, not through the admin API: add --local "
            "(it opens the ledger in --config directly)",
        )
    signals = Signals()
    try:
        with signals.handled():  # SIGTERM as SIGINT: no signal may look like success
            settings = serve.load_settings(args.config)
            if isinstance(settings, int):
                return settings
            return asyncio.run(_run(settings, args, signals))
    except KeyboardInterrupt:  # elsewhere a quiet exit 0; here it must not look like success
        if args.action == "rotate" and not signals.began:  # before the secrets file and the key
            raise CliError(EXIT_UNAVAILABLE, f"interrupted; {_NOTHING_CHANGED}") from None
        raise CliError(
            EXIT_UNAVAILABLE,
            "interrupted: it may or may not have been done; look with `spendgate admin-keys list "
            "--local` and run it again (a new key whose secret you did not get: rotate it)",
        ) from None


async def _run(settings: Settings, args: argparse.Namespace, signals: Signals) -> int:
    def show(output: Output) -> None:
        data, text = output
        print(json.dumps(data, indent=2) if args.json else text, flush=True)

    async with open_runtime(settings) as rt:
        try:
            if args.action == "rotate":  # it shows its result itself, before a signal ends it
                await rotate(rt, args, signals, show)
                return EXIT_OK
            output = await COMMANDS[args.action](rt, args)
        except (ConflictError, NotFoundError) as exc:  # e.g. revoked by someone else meanwhile
            code = "conflict" if isinstance(exc, ConflictError) else "not_found"
            raise CliError(EXIT_REFUSED, f"{code}: {exc}; {_NOTHING_CHANGED}") from None
        except ValueError as exc:  # a rule the ledger keeps, e.g. no key on a session scope
            raise CliError(EXIT_REFUSED, f"invalid_request: {exc}; {_NOTHING_CHANGED}") from None
    show(output)
    return EXIT_OK
