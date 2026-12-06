"""The loopback servers the README and guide tests start.

Ports come from the operating system, and a test uses one only once the process it started has
itself reported that it listens there.
"""

import os
import re
import socket
import subprocess
import time
from pathlib import Path

_LOOPBACK_PORT = re.compile(r"(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]):(\d+)")


def free_port() -> int:
    with socket.socket() as s:  # bind, not connect: the suite's guard only blocks connect
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def clean_env() -> dict[str, str]:
    """The environment without `SPENDGATE_*`, API keys and proxies."""
    kept = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("SPENDGATE_") and not k.lower().endswith(("_api_key", "_proxy"))
    }
    return {**kept, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}  # both spellings are read


def only_own_ports(text: str, *ports: int) -> str:
    """`text`, which must name no loopback port except the test's own."""
    foreign = {int(p) for p in _LOOPBACK_PORT.findall(text)} - set(ports)
    assert not foreign, f"the text reaches loopback ports that are not the test's: {foreign}"
    return text


def started(proc: "subprocess.Popen[bytes] | subprocess.Popen[str]", log: Path, port: int) -> None:
    """Wait until `proc` logs that it listens on `port`.

    uvicorn writes the line after the bind succeeded and exits when it fails, as it does when
    another process took the port meanwhile.
    """
    line = f"Uvicorn running on http://127.0.0.1:{port} "
    end = time.monotonic() + 60
    while line not in (said := log.read_text(errors="replace")):
        assert time.monotonic() < end, f"no listener on {port}:\n{said}"
        try:
            code = proc.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            continue
        raise AssertionError(f"the server on {port} exited ({code}):\n{log.read_text()}")
