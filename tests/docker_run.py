# ruff: noqa: S603, S607  (every subprocess is the docker CLI, or this Python, with a fixed argv)
"""Names, labels and cleanup for the Docker objects of one test run, so runs cannot meet.

A run is one pytest process. Its id (a hash of the checkout's path, then random) is in every Compose
project name and image tag, and on every container, network, volume and image as a label. Removal
goes by that label: for networks and volumes alone, for containers with the run's name, for images
with the run's own tag.

A run holds a lock on `var/docker-tests/<id>.lock` in its checkout, and so do the Compose commands
it started. The kernel drops the lock when they are gone, however they ended, so the next run of the
checkout can tell a crashed run (remove what it left) from a live one (leave it alone). A run with
no file there, or whose id has another checkout's hash, is never touched. The exception: a copy of
the checkout put back at the old path while a run of it is alive has the file without the lock.
"""

import contextlib
import hashlib
import ipaddress
import json
import os
import random
import secrets
import shutil
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from itertools import islice
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
REQUIRE_DOCKER = "SPENDGATE_TEST_REQUIRE_DOCKER"  # "1": a missing Docker fails the tests
RUN_LABEL = "dev.spendgate.test-run"  # on containers, networks and volumes
# On images, under another name: a container inherits its image's labels.
BUILD_LABEL = "dev.spendgate.test-build"
SOURCE_LABEL = "dev.spendgate.test-source"
PROJECT_LABEL = "com.docker.compose.project"  # Compose's own
IMAGE = "spendgate-test"
PRODUCT_IMAGE = "spendgate:"  # what the reference stack calls its image

# Docker's own address pools hold about 30 networks in all and a stack needs up to four, so parallel
# runs would use them up. The tests' networks are /28s of a range set aside for benchmarks (RFC
# 2544). Other software may use that range all the same (a proxy or VPN, say): a /28 then hides
# part of its route while the run lasts. Only the subnets of other Docker networks are avoided.
SUBNETS = list(ipaddress.IPv4Network("198.18.0.0/15").subnets(new_prefix=28))

# Digest of the package: at argv[1], or where Python finds it (inside the image, no argument).
_DIGEST = """
import hashlib, importlib.util, pathlib, sys
where = sys.argv[1:] or importlib.util.find_spec("spendgate").submodule_search_locations
root, out = pathlib.Path(where[0]), hashlib.sha256()
for path in sorted(p for p in root.rglob("*") if p.is_file() and p.suffix != ".pyc"):
    data = path.read_bytes()
    out.update(f"{path.relative_to(root).as_posix()} {len(data)} ".encode() + data)
print(out.hexdigest())
"""


def _out(*cmd: str, check: bool = True) -> str:
    done = subprocess.run(cmd, capture_output=True, text=True, check=check, timeout=300)
    return done.stdout.strip()


def _lock(fd: int, *, wait: bool) -> None:
    import fcntl  # noqa: PLC0415 - not on Windows, which must still import this module

    fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)


def docker_ready() -> bool:
    """True when the docker CLI, its daemon and the compose plugin all answer."""
    if shutil.which("docker") is None:
        return False
    for args in (["info"], ["compose", "version"]):
        done = subprocess.run(["docker", *args], capture_output=True, check=False, timeout=60)
        if done.returncode != 0:
            return False
    return True


def check_docker(
    markexpr: str, env: Mapping[str, str], ready: Callable[[], bool] = docker_ready
) -> None:
    """Skip unless the run asked for the Docker tests and Docker answers. Where they are required
    (`REQUIRE_DOCKER=1`: `make test-docker`, CI's docker job), a missing Docker fails instead, so a
    run of nothing but skips cannot pass."""
    if "docker" not in markexpr.replace("not docker", ""):
        pytest.skip("run with -m docker to use Docker")
    if not ready():
        missing = "docker (with the compose plugin) is not available"
        if env.get(REQUIRE_DOCKER) == "1":
            pytest.fail(f"{missing}, and {REQUIRE_DOCKER}=1 requires it")
        pytest.skip(missing)


def project_name(run_id: str, kind: str) -> str:
    return f"sg-test-{run_id}-{kind}"


def remove(run_id: str, kind: str | None = None) -> bool:
    """Remove what the run made; True when none of it is left: the containers with its label and
    name, the networks and volumes with its label, the images with its label and its own tag.
    Anything derived from them (a committed copy, a second tag) or untagged stays.

    With `kind`, only that stack: its Compose project's containers, networks and volumes, and its
    image. The next stack of that kind builds the tag again; a store that keeps the replaced image
    untagged (Docker's classic one) would otherwise leave it out of reach of the run's removal.
    """
    project = None if kind is None else project_name(run_id, kind)
    left = False
    for noun, options, label in (
        ("container", ["--force", "--volumes"], RUN_LABEL),
        ("network", [], RUN_LABEL),
        ("volume", [], RUN_LABEL),
        ("image", [], BUILD_LABEL),
    ):
        ls = ["docker", noun, "ls", "--filter", f"label={label}={run_id}"]
        if noun == "image":
            # By our own tag and without --force: an image made from ours has its labels.
            ls += [
                "--filter",
                f"reference={IMAGE}:{run_id}-{kind or '*'}",
                "--format",
                "{{.Repository}}:{{.Tag}}",
            ]
        else:
            ls.append("-q")
        if noun == "container":
            ls += ["--all", "--filter", f"name=sg-test-{run_id}-"]
        if project is not None and noun != "image":
            ls += ["--filter", f"label={PROJECT_LABEL}={project}"]
        if found := sorted(set(_out(*ls).split())):
            _out("docker", noun, "rm", *options, *found, check=False)
            left |= bool(_out(*ls))
    return not left


def networks_in_use() -> list[str]:
    """The subnets of every Docker network now (one may vanish while they are being read)."""
    ids = _out("docker", "network", "ls", "-q").split()
    fmt = "{{range .IPAM.Config}}{{.Subnet}} {{end}}"
    return _out("docker", "network", "inspect", "--format", fmt, *ids, check=False).split()


def _service_shares(service: Mapping[str, Any], image: str) -> Iterator[str]:
    pinned = "@sha256:" in service["image"] and "build" not in service
    if service["image"] != image and not pinned:
        yield f"image {service['image']}"
    if (service.get("build") or {}).get("tags"):
        yield "build.tags"
    for key in ("ports", "container_name", "volumes_from", "external_links"):
        if service.get(key):
            yield key
    for key in ("network_mode", "pid", "ipc", "uts", "userns_mode", "cgroup"):
        if str(service.get(key, "")).startswith(("host", "container:")):
            yield f"{key} {service[key]}"
    for mount in service.get("volumes") or []:
        if "docker.sock" in mount.get("source", ""):
            yield "docker.sock"


def shared(config: Mapping[str, Any], project: str, image: str) -> list[str]:
    """What a rendered `docker compose config` would share with anything outside the run."""
    found = [f"project {config['name']}"] if config["name"] != project else []
    for name, service in config["services"].items():
        found += [f"{name}: {problem}" for problem in _service_shares(service, image)]
    for section in ("networks", "volumes"):
        for name, entry in (config.get(section) or {}).items():
            if entry.get("external") or not entry["name"].startswith(f"{project}_"):
                found.append(f"{section}: {name}")
    return found


def foreign_containers(
    boxes: Sequence[Mapping[str, Any]],
    images: Mapping[str, Mapping[str, str]],
    run_id: str,
    source: str,
) -> list[str]:
    """Containers on an image the run did not build (`images`: image id to labels).

    An image named by digest (Postgres) cannot be stale, so only the others need the labels.
    """
    return [
        f"{box['Name']} runs {box['Config']['Image']} ({box['Image']})"
        for box in boxes
        if "@sha256:" not in box["Config"]["Image"]
        and (
            images[box["Image"]].get(BUILD_LABEL) != run_id
            or images[box["Image"]].get(SOURCE_LABEL) != source
        )
    ]


class DockerRun:
    """The Docker objects of this pytest process, from its id to their removal."""

    def __init__(
        self,
        checkout: Path = REPO,
        remove: Callable[[str], bool] = remove,
        in_use: Callable[[], list[str]] = networks_in_use,
    ) -> None:
        self._state, self._remove, self._in_use = checkout / "var/docker-tests", remove, in_use
        self._checkout = hashlib.sha256(str(checkout).encode()).hexdigest()[:8]
        self.id = f"{self._checkout}-{secrets.token_hex(4)}"
        self.source = _out(sys.executable, "-I", "-c", _DIGEST, str(REPO / "src" / "spendgate"))
        self._state.mkdir(parents=True, exist_ok=True)
        # Locked before it gets the name the sweep looks for, so no other run can think it is dead.
        draft = self._state / f"{self.id}.new"
        self.lock = os.open(draft, os.O_CREAT | os.O_RDWR, 0o600)
        _lock(self.lock, wait=True)
        draft.rename(self._state / f"{self.id}.lock")
        self._sweep()

    def _sweep(self) -> None:
        """Remove what dead runs of this checkout left behind; a live run holds its lock."""
        for path in self._state.glob(f"{self._checkout}-*.lock"):
            try:
                fd = os.open(path, os.O_RDWR)
            except FileNotFoundError:  # another run swept it first
                continue
            try:
                _lock(fd, wait=False)
                if self._remove(path.stem):
                    path.unlink(missing_ok=True)
                else:
                    warnings.warn(f"test run {path.stem} left Docker objects", stacklevel=2)
            except BlockingIOError:
                continue
            finally:
                os.close(fd)

    def close(self) -> None:
        """Remove what this run made, then sweep: after a Ctrl-C a docker command may still be
        ending. It then still holds the lock, and the next run repeats the removal."""
        try:
            self._remove(self.id)
        finally:
            os.close(self.lock)
        self._sweep()

    def project(self, kind: str) -> str:
        return project_name(self.id, kind)

    def image(self, kind: str) -> str:
        return f"{IMAGE}:{self.id}-{kind}"

    def env(self, extra: Mapping[str, str]) -> dict[str, str]:
        """The environment without its Compose and spendgate settings, and without the
        `.env` file Compose would read from the project directory."""
        kept = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "SPENDGATE_"))}
        return {**kept, "COMPOSE_DISABLE_ENV_FILE": "1", **extra}

    def overlay(self, kind: str, files: Sequence[Path], path: Path) -> Path:
        """A Compose file to layer over `files`: this run's image names and labels."""
        mine = {RUN_LABEL: self.id}
        built = {BUILD_LABEL: self.id, SOURCE_LABEL: self.source}
        out: dict[str, dict[str, Any]] = {"services": {}, "networks": {}, "volumes": {}}
        for layer in (yaml.safe_load(file.read_text()) for file in files):
            for name, service in (layer.get("services") or {}).items():
                entry = out["services"].setdefault(name, {"labels": mine})
                if str(service.get("image", "")).startswith(PRODUCT_IMAGE):
                    # `never`: a missing image is an error, not a pull from a registry.
                    entry |= {"image": self.image(kind), "pull_policy": "never"}
                if "build" in service:
                    entry["build"] = {"labels": built}
            for section in ("networks", "volumes"):
                out[section] |= {name: {"labels": mine} for name in layer.get(section) or {}}
        subnets = list(islice(self._free_subnets(), len(out["networks"])))
        for network, subnet in zip(out["networks"].values(), subnets, strict=True):
            network |= {"ipam": {"config": [{"subnet": subnet}]}}
        path.write_text(yaml.safe_dump(out))
        return path

    def _free_subnets(self) -> Iterator[str]:
        taken = []
        for net in self._in_use():
            with contextlib.suppress(ValueError):  # IPv6, or not a subnet: it cannot overlap
                taken.append(ipaddress.IPv4Network(net, strict=False))
        for free in random.sample(SUBNETS, len(SUBNETS)):  # random: another run may be choosing too
            if not any(free.overlaps(other) for other in taken):
                yield str(free)

    def check(self, kind: str, rendered: str) -> None:
        """Before anything is created: `docker compose config --format json` shares nothing."""
        found = shared(json.loads(rendered), self.project(kind), self.image(kind))
        assert found == [], found

    def discard(self, kind: str) -> None:
        """Remove one stack of this run. Not `docker compose down`: that goes by names."""
        remove(self.id, kind)

    def prove(self, kind: str) -> None:
        """Fail unless every container of the project runs an image this run built from this
        checkout: by the labels, then by the package inside the image (the build cache is shared
        with every other checkout)."""
        label = f"label={PROJECT_LABEL}={self.project(kind)}"
        ids = _out("docker", "container", "ls", "-aq", "--filter", label).split()
        assert ids, f"no container in {self.project(kind)}"
        boxes = json.loads(_out("docker", "container", "inspect", *ids))
        used = sorted({box["Image"] for box in boxes})
        found = json.loads(_out("docker", "image", "inspect", *used))
        images = {image["Id"]: image["Config"].get("Labels") or {} for image in found}
        assert (bad := foreign_containers(boxes, images, self.id, self.source)) == [], bad
        inside = _out(
            "docker", "run", "--rm", "--name", f"{self.project(kind)}-prove",
            "--network", "none", "--label", f"{RUN_LABEL}={self.id}",
            "--entrypoint", "python", self.image(kind), "-I", "-c", _DIGEST,
        )  # fmt: skip
        assert inside == self.source, "the image does not hold this checkout's src/spendgate"
