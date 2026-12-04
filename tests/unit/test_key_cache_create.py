"""T-ADM-23 for a new key (#171): a create or a rotation counts as a change to the lookup cache.

A lookup of the new key's prefix that overlaps the change read the ledger before the key existed,
so its "not found" must not be remembered: the new key would be refused for up to 1 s. The fake
ledger chooses the prefix, so the lookup can ask for it before the key exists.
"""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, cast

import pytest

from spendgate.core.errors import Refusal
from spendgate.core.policy import KeyPolicy
from spendgate.ledger.admin_port import AdminLedger
from spendgate.ledger.key_types import KeyKind, KeyRecord, KeySpec, NewKey, Principal, StoredKey
from spendgate.ledger.keys import KeyService, format_key, hash_secret

PEPPER = b"p" * 32
PREFIX, SECRET = "0123456789ab", "c" * 48
RAW = format_key(KeyKind.API, PREFIX, SECRET)
T0 = 1_767_225_600_000


class HeldLedger:
    """The key calls `KeyService` makes, with a lookup or a write that waits for the test."""

    def __init__(self) -> None:
        self.rows: dict[str, StoredKey] = {}
        self.hold_lookup = self.hold_write = False
        self.has_read, self.reply = asyncio.Event(), asyncio.Event()
        self.writing, self.commit = asyncio.Event(), asyncio.Event()

    async def find_key(self, prefix: str) -> StoredKey | None:
        row = self.rows.get(prefix)
        if self.hold_lookup:
            self.has_read.set()
            await self.reply.wait()
        return row

    async def _write(self, scope_id: str, name: str, now: int) -> NewKey:
        if self.hold_write:
            self.writing.set()
            await self.commit.wait()
        record = KeyRecord(
            "key-new", PREFIX, KeyKind.API, name, now, KeyPolicy("key-new", scope_id)
        )
        self.rows[PREFIX] = StoredKey(record, hash_secret(SECRET, PEPPER))
        return NewKey(record, RAW)

    async def create_key(self, spec: KeySpec, *, pepper: bytes, actor: str, now: int) -> NewKey:
        return await self._write(spec.scope_id, spec.name, now)

    async def create_key_once(
        self, spec: KeySpec, *, pepper: bytes, actor: str, now: int
    ) -> NewKey | None:
        return await self._write(spec.scope_id, spec.name, now)

    async def rotate_key(  # noqa: PLR0913 - the port's signature
        self, key_id: str, *, grace_ms: int, pepper: bytes, actor: str, now: int, revoke_old: bool
    ) -> NewKey:
        return await self._write("s1", "app", now)


Change = Callable[[KeyService], Coroutine[Any, Any, object]]
SPEC = KeySpec("s1", "app")
CREATES: dict[str, Change] = {
    "create_key": lambda keys: keys.create_key(SPEC, actor="a", now=T0),
    "create_key_once": lambda keys: keys.create_key_once(SPEC, actor="a", now=T0),
}
CHANGES: dict[str, Change] = CREATES | {
    "rotate_key": lambda keys: keys.rotate_key("key-old", grace_ms=0, actor="a", now=T0),
}


async def held_lookup_across(change: Change) -> tuple[Principal | Refusal, Principal | Refusal]:
    """A lookup reads before `change` and returns after it; then the next call, 1 ms later."""
    ledger = HeldLedger()
    keys = KeyService(cast(AdminLedger, ledger), PEPPER)
    ledger.hold_lookup = True
    under_way = asyncio.create_task(keys.verify_api(RAW, T0))
    await ledger.has_read.wait()
    await change(keys)
    ledger.reply.set()
    first = await under_way
    ledger.hold_lookup = False
    return first, await keys.verify_api(RAW, T0 + 1)


async def lookup_during(change: Change) -> tuple[Principal | Refusal, Principal | Refusal]:
    """A whole lookup runs while `change` waits for its commit; then the next call, 1 ms later."""
    ledger = HeldLedger()
    keys = KeyService(cast(AdminLedger, ledger), PEPPER)
    ledger.hold_write = True
    writing = asyncio.create_task(change(keys))
    await ledger.writing.wait()
    first = await keys.verify_api(RAW, T0)
    ledger.commit.set()
    await writing
    return first, await keys.verify_api(RAW, T0 + 1)


@pytest.mark.parametrize("change", CREATES.values(), ids=CREATES.keys())
def test_t_adm_23_a_new_key_is_accepted_after_a_lookup_held_open_across_its_create(
    change: Change,
) -> None:
    first, after = asyncio.run(held_lookup_across(change))
    assert isinstance(first, Refusal)  # it read the ledger before the key existed
    assert isinstance(after, Principal)
    assert after.key_id == "key-new"


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_t_adm_23_a_new_key_is_accepted_after_a_lookup_made_while_it_was_being_written(
    change: Change,
) -> None:
    first, after = asyncio.run(lookup_during(change))
    assert isinstance(first, Refusal)
    assert isinstance(after, Principal)
    assert after.key_id == "key-new"
