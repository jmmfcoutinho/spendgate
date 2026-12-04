"""`migrate --bootstrap`: hand each new key's secret over once, to a terminal or to a 0600 file.

A secret printed to a stream that is not a terminal (a Kubernetes Job, CI, a Compose service whose
output is collected) lands in log storage (C-17). So secrets go to stderr only when it is a
terminal, or to `--secrets-file`; with neither, the bootstrap refuses before it writes any row, so
no key exists whose secret nobody saw (ADR-0032). A run that creates no key needs neither.
"""

import contextlib
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from types import FrameType

from spendgate.cli.client import (
    EXIT_CONFIG,
    EXIT_REFUSED,
    EXIT_UNAVAILABLE,
    EXIT_USAGE,
    CliError,
)
from spendgate.cli.runtime import Runtime
from spendgate.gateway.bootstrap import (
    BootstrapError,
    BootstrapReport,
    CreatedKey,
    KeyInDoubt,
    KeySink,
    apply_bootstrap,
    keys_to_create,
    problems,
)
from spendgate.ledger.key_types import KeyKind

NOTHING_CREATED = "no bootstrap row was created"


def print_bootstrap(report: BootstrapReport, *, secrets_file: str | None = None) -> None:
    """Created rows on stderr (stdout may be a pipe); `on_key` has handed the secrets over."""
    out = sys.stderr
    for path in report.scopes:
        print(f"bootstrap: created scope {path}", file=out)
    for budget in report.budgets:
        print(f"bootstrap: created budget {budget}", file=out)
    if secrets_file is not None:
        for key in report.keys:
            print(f"bootstrap: created {key.kind} key {key.name} ({key.scope})", file=out)
        print(f"bootstrap: wrote {len(report.keys)} key secrets to {secrets_file}", file=out)
    if report.existing:
        print("bootstrap: no secret is shown for keys that existed; if nobody has one:", file=out)
    for rec in report.existing:
        print(f"bootstrap:   {rec.name}: {rotate_command(rec.kind, rec.id)}", file=out)
    for warning in report.warnings:
        print(f"warning: bootstrap: {warning}", file=out)


def rotate_command(kind: KeyKind, key_id: str) -> str:
    group = "admin-keys" if kind is KeyKind.ADMIN else "keys"
    return f"spendgate {group} rotate {key_id} --local"


class SecretsFile:
    """A new file at `path`, mode 0600, never one that exists (nor a symlink): one JSON object per
    key, synced as each key is created. Removed again if nothing was written to it."""

    def __init__(self, path: str, *, refused: str = NOTHING_CREATED) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(path, flags, 0o600)  # the umask can only narrow 0600
        except FileExistsError:
            message = f"--secrets-file {path} exists; refusing to overwrite it"
            raise CliError(EXIT_USAGE, f"{message}; {refused}") from None
        except OSError as exc:
            message = f"cannot create --secrets-file {path} ({type(exc).__name__})"
            raise CliError(EXIT_CONFIG, f"{message}; {refused}") from None
        self.path = path
        self._file = os.fdopen(fd, "w", encoding="utf-8")
        _sync_directory(path)

    def write(self, key: CreatedKey) -> None:
        entry = {"name": key.name, "kind": key.kind, "scope": key.scope, "secret": key.secret}
        self._file.write(json.dumps(entry) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())

    def close(self) -> None:
        with contextlib.suppress(OSError):  # unflushed bytes of a `write` that has raised already
            self._file.close()
        # An empty file would only block the next run's O_EXCL. One with anything in it stays, also
        # when syncing it failed: it may be the only copy of a live key's secret.
        with contextlib.suppress(FileNotFoundError):  # someone took it away already
            if os.stat(self.path).st_size == 0:
                os.unlink(self.path)


def _sync_directory(path: str) -> None:
    """The new file's name too must outlive a crash, where the platform can sync a directory."""
    with contextlib.suppress(OSError):
        fd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _to_terminal(key: CreatedKey) -> None:
    line = f"bootstrap: created {key.kind} key {key.name} ({key.scope}): {key.secret}"
    print(line, file=sys.stderr, flush=True)


def _or_say_so(sink: KeySink, where: str) -> KeySink:
    """`sink`, with a failure reported as what it is: a live key whose secret may be lost."""

    def hand_over(key: CreatedKey) -> None:
        try:
            sink(key)
        except OSError as exc:
            raise CliError(
                EXIT_REFUSED,
                f"{key.kind} key {key.name} ({key.id}) was created but its secret could not be "
                f"stored in {where} ({type(exc).__name__}) and no later run shows it: use what "
                f"{where} has, or get another with `{rotate_command(KeyKind(key.kind), key.id)}`",
            ) from None

    return hand_over


class Signals:
    """SIGINT and SIGTERM end the command as an interrupt, until keys are being made (`note`): from
    then on they are only noted, as a key that is being created must get its secret out and an
    empty secrets file must go. `began`: keys were being made, so an interrupt that ends the
    command after that cannot say that nothing was changed."""

    def __init__(self) -> None:
        self.seen, self._noting, self.began = False, False, False

    @contextlib.contextmanager
    def handled(self) -> Iterator["Signals"]:
        before = []
        if threading.current_thread() is threading.main_thread():  # only there can it be set
            before = [(n, signal.signal(n, self._on)) for n in (signal.SIGINT, signal.SIGTERM)]
        try:
            yield self
        finally:
            for number, handler in before:
                signal.signal(number, handler)

    @contextlib.contextmanager
    def noted(self) -> Iterator[Callable[[], bool]]:
        self._noting = self.began = True
        try:
            yield lambda: self.seen
        finally:
            self._noting = False

    def _on(self, _: int, __: FrameType | None) -> None:
        self.seen = True
        if not self._noting:
            raise KeyboardInterrupt


def in_doubt(exc: KeyInDoubt, *, again: str) -> CliError:
    """The ledger went away while it made a key: what is there now, and what to do about it."""
    if exc.found is not None:
        command = rotate_command(exc.kind, exc.found.id)
        return CliError(
            EXIT_REFUSED,
            f"the ledger went away ({exc}) and key {exc.name} ({exc.found.id}) exists; its secret "
            f"is lost, unless another run made it. Get a usable one with `{command}`",
        )
    what = "was not created" if exc.looked else "may or may not have been created"
    return CliError(
        EXIT_UNAVAILABLE, f"the ledger went away ({exc}); key {exc.name} {what}: {again}"
    )


async def migrate_bootstrap(
    rt: Runtime, *, secrets_file: str | None, interactive: bool, signals: Signals
) -> None:
    """`interactive`: stderr is a terminal, so a printed secret reaches a person, not a log."""
    if found := problems(rt.settings):
        raise BootstrapError(found)
    pending = await keys_to_create(rt.settings, rt.ledger)
    if pending and secrets_file is None and not interactive:
        raise CliError(
            EXIT_USAGE,
            f"bootstrap would create keys {', '.join(pending)}, but stderr is not a terminal, so "
            f"their secrets would land in a log; pass --secrets-file PATH (created 0600) or run "
            f"it in a terminal; {NOTHING_CREATED}",
        )
    with signals.noted() as stop:
        if pending and secrets_file is not None:
            sink = SecretsFile(secrets_file)  # before any row: an existing file refuses the run
            try:
                report = await _apply(rt, _or_say_so(sink.write, secrets_file), stop)
            finally:
                sink.close()
            print_bootstrap(report, secrets_file=secrets_file)
        else:
            report = await _apply(rt, _or_say_so(_to_terminal, "the terminal"), stop)
            print_bootstrap(report)
            if secrets_file is not None:
                print(f"bootstrap: no key to create; {secrets_file} not written", file=sys.stderr)
    if report.stopped:
        raise CliError(EXIT_UNAVAILABLE, "interrupted before every key was created; run it again")


async def _apply(rt: Runtime, on_key: KeySink, stop: Callable[[], bool]) -> BootstrapReport:
    try:
        return await apply_bootstrap(
            rt.settings, rt.ledger, rt.keys, rt.now(), on_key=on_key, stop=stop
        )
    except KeyInDoubt as exc:
        raise in_doubt(exc, again="run it again") from None
