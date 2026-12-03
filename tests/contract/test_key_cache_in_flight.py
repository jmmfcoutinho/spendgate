"""T-ADM-23: a key change made through this process is never undone by a lookup that was under way.

The lookup read the key's row before the change and stores it after the change dropped the entry,
so the old row would be served again for the whole cache TTL.
"""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from spendgate.core.errors import Refusal
from spendgate.ledger.key_types import KeyChange, KeySpec, NewKey, Principal, StoredKey
from spendgate.ledger.keys import KeyService
from tests.contract.rig import T0, Rig

PEPPER = b"p" * 32


def new_key(rig: Rig) -> NewKey:
    spec = KeySpec(rig.world("10").scope.id, "app")
    return rig.run(rig.ledger.create_key(spec, pepper=PEPPER, actor="a", now=T0))


async def around(
    rig: Rig, keys: KeyService, raw: str, change: Callable[[], Coroutine[Any, Any, object]]
) -> Principal | Refusal:
    """`change` runs while a lookup has read the row and not yet returned; what that call gets."""
    real, has_read, go_on = rig.ledger.find_key, asyncio.Event(), asyncio.Event()

    async def slow(prefix: str) -> StoredKey | None:
        row = await real(prefix)
        has_read.set()
        await go_on.wait()
        return row

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rig.ledger, "find_key", slow)
        call = asyncio.create_task(keys.verify_api(raw, T0))
        await has_read.wait()
        await change()
        go_on.set()
        return await call


@pytest.mark.parametrize("through", [False, True], ids=["itself", "a view of it"])
def test_t_adm_23_a_revoke_is_seen_by_the_next_call(rig: Rig, through: bool) -> None:
    """`through`: an admin request writes through a view of the service that shares its caches."""
    key, keys = new_key(rig), KeyService(rig.ledger, PEPPER)
    writer = keys.through(rig.ledger) if through else keys

    def revoke() -> Coroutine[Any, Any, object]:
        return writer.revoke_key(key.record.id, actor="a", now=T0)

    rig.run(around(rig, keys, key.secret, revoke))
    assert isinstance(rig.run(keys.verify_api(key.secret, T0 + 1)), Refusal)


def test_t_adm_23_a_changed_policy_and_expiry_are_seen_by_the_next_call(rig: Rig) -> None:
    key, keys = new_key(rig), KeyService(rig.ledger, PEPPER)

    def update() -> Coroutine[Any, Any, object]:
        change = KeyChange(None, None, True, T0 + 1)
        return keys.update_key(key.record.id, lambda _: change, actor="a", now=T0)

    rig.run(around(rig, keys, key.secret, update))
    assert isinstance(rig.run(keys.verify_api(key.secret, T0 + 1)), Refusal)


def test_t_adm_23_a_rotation_without_grace_is_seen_by_the_next_call(rig: Rig) -> None:
    key, keys = new_key(rig), KeyService(rig.ledger, PEPPER)

    def rotate() -> Coroutine[Any, Any, object]:
        return keys.rotate_key(key.record.id, grace_ms=0, actor="a", now=T0)

    rig.run(around(rig, keys, key.secret, rotate))
    assert isinstance(rig.run(keys.verify_api(key.secret, T0 + 1)), Refusal)


def test_t_adm_23_the_lookup_still_answers_and_is_cached_the_next_time(rig: Rig) -> None:
    """A change of another key costs the lookup under way its cache entry and nothing else."""
    key, keys = new_key(rig), KeyService(rig.ledger, PEPPER)
    other = rig.run(
        rig.ledger.create_key(
            KeySpec(key.record.scope_id, "other"), pepper=PEPPER, actor="a", now=T0
        )
    )
    revoke = keys.revoke_key(other.record.id, actor="a", now=T0)
    found = rig.run(around(rig, keys, key.secret, lambda: revoke))
    assert isinstance(found, Principal)
    reads, real = list[str](), rig.ledger.find_key

    async def counted(prefix: str) -> StoredKey | None:
        reads.append(prefix)
        return await real(prefix)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rig.ledger, "find_key", counted)
        for _ in range(3):
            assert isinstance(rig.run(keys.verify_api(key.secret, T0 + 1)), Principal)
    assert len(reads) == 1
