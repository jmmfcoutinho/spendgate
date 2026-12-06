# ruff: noqa: S603, S607  (every subprocess is the docker CLI with an argv built from constants)
"""A thin driver for the reference Compose stack under test (no host ports; names and labels from
`tests.docker_run`, so two runs never share a project or an image).

Everything goes through the `docker` CLI so the tests exercise the same artefacts a user runs.
App-side actions (HTTP calls, DNS and TCP probes) run *inside* the `app` container with `exec`,
because the data port is deliberately not published on the host.
"""

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from tests.docker_run import REPO, DockerRun

COMPOSE_DIR = REPO / "deploy" / "compose"
GUARD = "http://spendgate:8080"
ADMIN_OVERLAY = COMPOSE_DIR / "compose.admin.yaml"
ADMIN_HOST, ADMIN_PORT = "spendgate-admin", 8081  # the guard's name on the `admin` network only

# Runs inside the app container: argv = path, key ("" for none), body ("" for GET). Prints one JSON
# line with the HTTP status and the error code (None on success), never the response body.
_REQUEST_SCRIPT = f"""
GUARD = {GUARD!r}
import json, sys, urllib.error, urllib.request
path, key, body = sys.argv[1:4]
headers = {{"content-type": "application/json"}}
if key:
    headers["authorization"] = "Bearer " + key
req = urllib.request.Request(GUARD + path, data=body.encode() if body else None, headers=headers)
try:
    resp = urllib.request.urlopen(req, timeout=60)
    status, text = resp.status, resp.read().decode()
except urllib.error.HTTPError as exc:
    status, text = exc.code, exc.read().decode()
try:
    code = json.loads(text)["error"]["code"]
except (ValueError, KeyError, TypeError):
    code = None
print(json.dumps({{"status": status, "code": code}}))
"""


@dataclass(frozen=True, slots=True)
class Reply:
    status: int
    code: str | None


@dataclass(slots=True)
class Compose:
    """One compose project. `files` are layered in order; `env` feeds ${VARS} in them."""

    docker: DockerRun
    kind: str  # names the project and the image within the run
    files: list[Path]
    env: Mapping[str, str]
    profiles: Sequence[str] = ()
    started: bool = field(default=False, init=False)

    @property
    def project(self) -> str:
        return self.docker.project(self.kind)

    def _base(self) -> list[str]:
        cmd = ["docker", "compose", "-p", self.project, "--project-directory", str(COMPOSE_DIR)]
        for profile in self.profiles:
            cmd += ["--profile", profile]
        for file in self.files:
            cmd += ["-f", str(file)]
        return cmd

    def run(
        self, *args: str, timeout: int = 600, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            [*self._base(), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=self.docker.env(self.env),
            pass_fds=(self.docker.lock,),  # the run lives as long as its docker commands
        )
        if check and done.returncode != 0:
            raise RuntimeError(
                f"docker compose {' '.join(args)} failed ({done.returncode}):\n"
                f"{done.stdout}\n{done.stderr}"
            )
        return done

    # --- lifecycle -------------------------------------------------------------------------

    def up(self, *services: str, extra: Sequence[str] = ()) -> None:
        self.started = True  # even a half-started stack must be torn down
        self.run("up", "-d", "--wait", *extra, *services)

    def replace_app(self) -> None:
        """A new `app` container. Not `up --force-recreate`: that hands the old one's anonymous
        volume to the new one, and then no removal of a container takes the volume with it."""
        self.run("rm", "--stop", "--force", "--volumes", "app")
        self.up("app", extra=("--no-deps",))

    def start_stack(self, *, postgres: bool) -> None:
        """Migrate as the README does, then everything that should stay up, then the demo app,
        which runs once and exits."""
        self.started = True
        every = replace(self, profiles=("*",))  # `operator` is started too, by `run_python`
        self.docker.check(self.kind, every.run("config", "--format", "json").stdout)
        self.run("build", "spendgate")
        self.run("run", "--rm", "spendgate", "migrate")  # `serve` on Postgres does not migrate
        db = ("db",) if postgres else ()
        self.up("spendgate", "app", "fake-provider", *db)
        self.run("up", "-d", "--no-deps", "demo")  # no --wait: it exits by design
        self.docker.prove(self.kind)

    def exit_code(self, service: str) -> int:
        """Exit code of a one-shot service, waiting for it to finish."""
        done = subprocess.run(
            ["docker", "wait", f"{self.project}-{service}-1"],
            capture_output=True, text=True, check=True, timeout=60,
        )  # fmt: skip
        return int(done.stdout.strip())

    def down(self) -> None:
        # Always runs, even when `up` failed part-way; the ledger volume goes too.
        try:  # best effort: never stop the removal itself from running
            anonymous = self._anonymous_volumes()
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, AssertionError):
            anonymous = []
        self.docker.discard(self.kind)
        if anonymous:  # see _anonymous_volumes: removing the container keeps the ones it inherited
            subprocess.run(
                ["docker", "volume", "rm", *anonymous],
                capture_output=True, check=False, timeout=60,
            )  # fmt: skip
        self.started = False

    def _anonymous_volumes(self) -> list[str]:
        """Anonymous volumes (the image's `VOLUME /data`) mounted by this project's containers.

        A container that Compose recreates (`up --force-recreate`, or a second stack on the same
        project) inherits its predecessor's anonymous volume as an explicit mount, and removing
        it (`docker rm --volumes`, `down -v`) then leaves that volume behind. Only volumes Docker
        labelled anonymous and that our containers mount are listed, so nothing else is touched.
        """
        mounted: set[str] = set()
        for box in self.inspect_all():
            mounts = box.get("Mounts")
            if isinstance(mounts, list):
                mounted |= {str(m["Name"]) for m in mounts if m.get("Type") == "volume"}
        if not mounted:
            return []
        labelled = subprocess.run(
            ["docker", "volume", "ls", "-q", "--filter", "label=com.docker.volume.anonymous"],
            capture_output=True, text=True, check=False, timeout=60,
        ).stdout.split()  # fmt: skip
        return sorted(mounted.intersection(labelled))

    # --- inside the stack ------------------------------------------------------------------

    def exec_python(self, service: str, code: str, *argv: str) -> str:
        return self.run("exec", "-T", service, "python", "-c", code, *argv).stdout

    def run_python(self, service: str, code: str, *argv: str) -> str:
        """Python in a one-off container of `service`, for a service that is not kept running."""
        args = ("run", "--rm", "--no-deps", "-T", "--entrypoint", "python", service, "-c", code)
        return self.run(*args, *argv).stdout

    def request(
        self, path: str, *, key: str = "", body: Mapping[str, object] | None = None
    ) -> Reply:
        """An HTTP call to the guard from the app container."""
        text = json.dumps(body) if body is not None else ""
        out = self.exec_python("app", _REQUEST_SCRIPT, path, key, text)
        data = json.loads(out)
        return Reply(int(data["status"]), data["code"])

    def upstream_calls(self) -> int:
        """How many requests have reached the fake provider since it started."""
        code = "import urllib.request as u; print(u.urlopen('http://127.0.0.1:9000/__log').read().decode())"
        return int(json.loads(self.exec_python("fake-provider", code))["count"])

    def cli(self, *args: str) -> str:
        """The spendgate CLI against the ledger directly (--local), as the README documents."""
        return self.run("exec", "-T", "spendgate", "spendgate", *args, "--local").stdout

    def create_key(self, scope: str, name: str, *extra: str) -> str:
        out = self.cli("keys", "create", "--scope", scope, "--name", name, "--json", *extra)
        secret = json.loads(out)["secret"]
        assert isinstance(secret, str)
        return secret

    # --- inspection ------------------------------------------------------------------------

    def addresses(self, service: str) -> dict[str, str]:
        """IPv4 address of the running `service` container on each network, by short name."""
        for box in self.inspect_all():
            labels = box["Config"]["Labels"]  # type: ignore[index]
            if labels.get("com.docker.compose.oneoff") == "True" or (
                labels["com.docker.compose.service"] != service
            ):
                continue
            networks = box["NetworkSettings"]["Networks"]  # type: ignore[index]
            return {
                str(name).removeprefix(f"{self.project}_"): str(net["IPAddress"])
                for name, net in networks.items()
            }
        raise AssertionError(f"no running {service} container")

    def inspect_all(self) -> list[dict[str, object]]:
        """`docker inspect` of every container of the project, one-off runs included."""
        ids = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}"],
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout.split()  # fmt: skip
        if not ids:
            return []
        out = subprocess.run(
            ["docker", "inspect", *ids],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout
        found = json.loads(out)
        assert isinstance(found, list)
        return found
