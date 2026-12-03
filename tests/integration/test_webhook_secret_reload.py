"""T-ADM-25: SIGHUP re-reads the budget webhook's signing secret, like every other `file:` secret.

A secret that leaked and was replaced in its file kept signing until a restart, and the receiver
that had the new one refused every warning meanwhile.
"""

import io
import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from spendgate.cli import serve
from spendgate.cli.reload import SecretReload
from spendgate.cli.runtime import open_runtime
from spendgate.config import Secret, Settings, WebhookTarget, load, reread_file_secrets
from spendgate.config.schema import AlertWebhook
from spendgate.gateway.alert_webhook import SIGNATURE_HEADER, WebhookAlerts, sign
from spendgate.gateway.logs import configure_json_logging
from tests.integration.harness import Stack, async_test, open_stack, wait_until
from tests.integration.test_alert_webhook import SIGNING, Hook, absurd, breach, hooked, ok
from tests.integration.test_bootstrap_secrets import write_config

WHERE = "alerts.webhook.signing_secret"
NEW = "fake-webhook-rotated-secret"  # pragma: allowlist secret


def with_webhook(s: Stack, ref: str) -> Settings:
    spec = AlertWebhook(url="env:HOOK", signing_secret=ref)
    alerts = s.settings.config.alerts.model_copy(update={"webhook": spec})
    target = WebhookTarget(Secret("https://hooks.example.test/b"), Secret(SIGNING), 5, 3, 100)
    config = s.settings.config.model_copy(update={"alerts": alerts})
    return replace(s.settings, config=config, alert_webhook=target)


def capture() -> tuple[logging.Logger, io.StringIO]:
    """Before the webhook is attached: it takes the place of every handler there is."""
    out = io.StringIO()
    return configure_json_logging(logging.StreamHandler(out)), out


async def reloaded(
    s: Stack, settings: Settings, hook: Hook, logger: logging.Logger
) -> SecretReload:
    reload = SecretReload(settings, s.pipeline, logger, resign=hook.alerts.resign)
    reload()
    await reload.wait()
    return reload


@async_test
async def test_t_adm_25_the_next_warning_is_signed_with_the_rotated_secret(tmp_path: Path) -> None:
    key = tmp_path / "signing"
    key.write_text(NEW + "\n")
    logger, out = capture()
    async with open_stack(tmp_path, fake=absurd(), budget="1") as s, hooked(s, ok) as hook:
        reload = await reloaded(s, with_webhook(s, f"file:{key}"), hook, logger)
        logged = out.getvalue()
        await breach(s)
        await wait_until(lambda: hook.count("delivered") >= 1)
        seen = hook.seen[0]
        assert seen.headers[SIGNATURE_HEADER] == sign(NEW, seen.content)
        assert f'"changed":"{WHERE}"' in logged and NEW not in logged and SIGNING not in logged
        target = reload.settings.alert_webhook
        assert target is not None and target.signing_secret == Secret(NEW)


@pytest.mark.parametrize("case", ["env", "missing", "empty", "unchanged"])
@async_test
async def test_t_adm_25_a_secret_that_is_not_new_keeps_the_old_one(
    tmp_path: Path, case: str
) -> None:
    key = tmp_path / "signing"
    if case != "missing":
        key.write_text({"empty": "", "unchanged": SIGNING}.get(case, NEW))
    ref = "env:HOOK_KEY" if case == "env" else f"file:{key}"
    logger, out = capture()
    async with open_stack(tmp_path, fake=absurd(), budget="1") as s, hooked(s, ok) as hook:
        settings = with_webhook(s, ref)
        await reloaded(s, settings, hook, logger)
        logged = out.getvalue()
        await breach(s)
        await wait_until(lambda: hook.count("delivered") >= 1)
        seen = hook.seen[0]
        assert seen.headers[SIGNATURE_HEADER] == sign(SIGNING, seen.content)
        result = reread_file_secrets(settings)
        assert result.changed == ()
        assert [p for p, _ in result.failed] == ([WHERE] if case in {"missing", "empty"} else [])
        assert (WHERE in result.reloaded) is (case == "unchanged")
        assert ("secret_reload_failed" in logged) is (case in {"missing", "empty"})


@async_test
async def test_t_adm_25_serve_hands_the_reload_its_webhook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, given = tmp_path / "signing", list[object]()
    key.write_text(SIGNING)
    hook = f"""\
alerts:
  webhook: {{url: "env:TEST_HOOK_URL", signing_secret: "file:{key}"}}  # pragma: allowlist secret
"""
    monkeypatch.setenv("TEST_HOOK_URL", "https://hooks.example.test/b")
    config = write_config(tmp_path, monkeypatch, hook)

    class Seen(SecretReload):
        def __init__(self, *args: Any, **kw: Any) -> None:  # noqa: ANN401
            given.append(kw["resign"])
            super().__init__(*args, **kw)

    async def no_listener(*_: object) -> None:
        return None

    monkeypatch.setattr(serve, "SecretReload", Seen)
    monkeypatch.setattr(serve, "_run", no_listener)
    async with open_runtime(load(config, env=os.environ)) as rt:
        await serve._serve(rt, bootstrap=False)
    (resign,) = given
    assert getattr(resign, "__func__", None) is WebhookAlerts.resign
