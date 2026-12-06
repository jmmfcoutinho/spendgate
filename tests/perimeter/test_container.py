# ruff: noqa: S603, S607  (every subprocess is the docker CLI with an argv built from constants)
"""The guard container's own hardening (C-26, TH-16), tested on the image and the running stack.

Test the claim, not the config: the image is run without Compose to see its default user, and
the running guard is inspected and probed from inside.
"""

import json
import subprocess

import pytest

from tests.docker_run import RUN_LABEL
from tests.perimeter.conftest import Stack

pytestmark = pytest.mark.docker

# Runs inside the guard. Reads the guard process itself (PID 1, the same user, so readable): its
# identity, capability sets and the root mount's options; then what this user can write.
_PROBE = """
import json, os
status = dict(
    line.split(":", 1) for line in open("/proc/1/status").read().splitlines() if ":" in line
)
keys = ("Uid", "Gid", "CapEff", "CapPrm", "CapBnd", "NoNewPrivs")
out = {key: status[key].split() for key in keys}
mounts = [line.split() for line in open("/proc/1/mounts").read().splitlines()]
out["root"] = [m[3].split(",") for m in mounts if m[1] == "/"]
out["writes"] = {}
for path in ("/app/probe", "/etc/probe", "/probe", "/data/probe"):
    try:
        with open(path, "w") as fh:
            fh.write("x")
        os.remove(path)
        out["writes"][path] = "ok"
    except OSError as exc:
        out["writes"][path] = type(exc).__name__
print(json.dumps(out))
"""


# Runs as root in a throwaway container, so every directory is readable. Walks the root filesystem
# only (not /proc, /sys or /dev): regular files with a setuid or setgid bit, or writable by anyone.
_MODES = """
import json, os, stat
root, found = os.stat("/").st_dev, {"setid": [], "world_writable": []}
for top, dirs, files in os.walk("/"):
    dirs[:] = [d for d in dirs if os.lstat(os.path.join(top, d)).st_dev == root]
    for name in files:
        st = os.lstat(path := os.path.join(top, name))
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_mode & (stat.S_ISUID | stat.S_ISGID):
            found["setid"].append(path)
        if st.st_mode & stat.S_IWOTH:
            found["world_writable"].append(path)
print(json.dumps(found))
"""


def _guard(stack: Stack) -> dict[str, object]:
    """`docker inspect` of the long-running guard container (not a one-off `run`)."""
    found = [
        c for c in stack.compose.inspect_all()
        if c["Config"]["Labels"]["com.docker.compose.service"] == "spendgate"  # type: ignore[index]
        and c["Config"]["Labels"].get("com.docker.compose.oneoff") != "True"  # type: ignore[index]
    ]  # fmt: skip
    assert len(found) == 1, [c["Name"] for c in found]
    return found[0]


def test_t_ctr_01_the_image_runs_as_uid_10001_without_being_told(sqlite_stack: Stack) -> None:
    run = sqlite_stack.compose.docker
    image = run.image("sqlite")  # built by the fixture from this checkout, and proved to be
    configured = subprocess.run(
        ["docker", "image", "inspect", image, "--format", "{{.Config.User}}"],
        capture_output=True, text=True, check=True, timeout=60,
    ).stdout.strip()  # fmt: skip
    assert configured == "10001:10001"
    # No --user: what the image does on its own, with no network and nothing mounted.
    ran = subprocess.run(
        ["docker", "run", "--rm", "--name", f"{run.project('sqlite')}-uid",
         "--network", "none", "--label", f"{RUN_LABEL}={run.id}",
         "--entrypoint", "python", image, "-c",
         "import os; print(os.getuid(), os.getgid(), os.geteuid())"],
        capture_output=True, text=True, check=True, timeout=120,
    ).stdout.split()  # fmt: skip
    assert ran == ["10001", "10001", "10001"]
    guard = json.loads(sqlite_stack.compose.exec_python("spendgate", _PROBE))
    assert guard["Uid"] == guard["Gid"] == ["10001"] * 4  # real, effective, saved, filesystem


def test_t_ctr_02_the_guard_runs_read_only_with_no_capabilities(sqlite_stack: Stack) -> None:
    host = _guard(sqlite_stack)["HostConfig"]
    assert isinstance(host, dict)
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"] and not host.get("CapAdd")
    assert "no-new-privileges:true" in host["SecurityOpt"]
    assert host["Privileged"] is False
    assert host["Memory"] == 512 * 1024 * 1024 and host["PidsLimit"] == 128
    guard = json.loads(sqlite_stack.compose.exec_python("spendgate", _PROBE))
    no_caps = ["0000000000000000"]
    assert guard["CapEff"] == guard["CapPrm"] == guard["CapBnd"] == no_caps
    assert guard["NoNewPrivs"] == ["1"]
    assert guard["root"] and all("ro" in options for options in guard["root"])
    writes = guard["writes"]
    assert writes.pop("/data/probe") == "ok"  # the ledger volume is the one writable place
    assert set(writes.values()) <= {"OSError", "PermissionError"}, writes  # EROFS or EACCES


def test_t_ctr_03_the_image_has_no_setuid_setgid_or_world_writable_file(
    sqlite_stack: Stack,
) -> None:
    """Nothing in the image can raise a process's privileges, and no file is writable by anyone."""
    run = sqlite_stack.compose.docker
    image = run.image("sqlite")  # built by the fixture from this checkout
    out = subprocess.run(
        ["docker", "run", "--rm", "--name", f"{run.project('sqlite')}-modes",
         "--network", "none", "--label", f"{RUN_LABEL}={run.id}", "--user", "0",
         "--entrypoint", "python", image, "-c", _MODES],
        capture_output=True, text=True, check=True, timeout=120,
    ).stdout  # fmt: skip
    assert json.loads(out) == {"setid": [], "world_writable": []}
