"""The names, labels and cleanup of `tests.docker_run`, with no Docker: removal is a list here."""

import fnmatch
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

from tests import docker_run
from tests.docker_run import (
    BUILD_LABEL,
    PRODUCT_IMAGE,
    PROJECT_LABEL,
    REPO,
    RUN_LABEL,
    SOURCE_LABEL,
    DockerRun,
    remove,
    shared,
)
from tests.docker_run import foreign_containers as foreign

COMPOSE = REPO / "deploy" / "compose"


class Runs:
    """Runs of one checkout (one state directory); `removed` records what each removal named."""

    def __init__(self, checkout: Path) -> None:
        self.checkout, self.state = checkout, checkout / "var/docker-tests"
        self.removed, self.clean = list[str](), True
        self.made: list[DockerRun] = []

    def start(self) -> DockerRun:
        self.made.append(DockerRun(self.checkout, self._remove, self._networks))
        return self.made[-1]

    def _remove(self, run_id: str) -> bool:
        self.removed.append(run_id)
        return self.clean

    def _networks(self) -> list[str]:
        # Half the tests' range is taken (by a subnet written with host bits).
        return ["172.17.0.0/16", "fd00::/64", "not-a-subnet", "198.18.0.1/16"]

    def crash(self, run: DockerRun) -> None:
        os.close(run.lock)  # what the kernel does, whatever ended the process
        self.made.remove(run)


@pytest.fixture
def runs(tmp_path: Path) -> Iterator[Runs]:
    runs = Runs(tmp_path / "checkout")
    yield runs
    for run in runs.made:
        os.close(run.lock)


def test_two_runs_of_one_checkout_share_no_name(runs: Runs) -> None:
    one, two = runs.start(), runs.start()
    assert one.project("sqlite") != two.project("sqlite")
    assert one.image("sqlite") != two.image("sqlite")
    assert one.project("sqlite") != one.project("admin")
    assert one.image("sqlite") != one.image("admin")
    assert not one.image("sqlite").startswith(PRODUCT_IMAGE)


def test_a_live_run_is_never_swept(runs: Runs) -> None:
    runs.start()
    runs.start()
    assert runs.removed == []


def test_a_crashed_run_is_removed_by_the_next_run_of_the_checkout(runs: Runs) -> None:
    dead, live = runs.start(), runs.start()
    runs.crash(dead)
    runs.start()
    assert runs.removed == [dead.id]
    assert {p.stem for p in runs.state.iterdir()} == {live.id, runs.made[-1].id}


def test_a_copied_checkout_does_not_sweep_the_originals_live_run(
    runs: Runs, tmp_path: Path
) -> None:
    runs.start()
    copy = Runs(tmp_path / "copy")
    shutil.copytree(runs.checkout, copy.checkout)  # the lock file too, but not the lock
    run = copy.start()
    os.close(run.lock)
    assert copy.removed == []


def test_a_run_is_not_dead_while_a_command_it_started_is_running(runs: Runs) -> None:
    run = runs.start()
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", "input()"], stdin=subprocess.PIPE, pass_fds=(run.lock,)
    )
    runs.crash(run)
    runs.start()
    assert runs.removed == []
    child.communicate(b"\n", timeout=30)
    runs.start()
    assert runs.removed == [run.id]


def test_a_run_that_could_not_be_removed_is_tried_again(runs: Runs) -> None:
    dead = runs.start()
    runs.crash(dead)
    runs.clean = False
    with pytest.warns(UserWarning, match=dead.id):
        runs.start()
    runs.clean = True
    runs.start()
    assert runs.removed == [dead.id, dead.id]


def test_close_removes_this_run_and_no_other(runs: Runs) -> None:
    other, run = runs.start(), runs.start()
    runs.made.remove(run)
    run.close()
    assert set(runs.removed) == {run.id}
    assert [p.stem for p in runs.state.iterdir()] == [other.id]


def test_the_overlay_renames_every_product_image_and_labels_everything(
    runs: Runs, tmp_path: Path
) -> None:
    run = runs.start()
    files = [COMPOSE / f"compose{part}.yaml" for part in ("", ".test", ".admin")]
    layers = [yaml.safe_load(file.read_text()) for file in files]
    out = yaml.safe_load(run.overlay("admin", files, tmp_path / "run.yaml").read_text())
    assert set(out["services"]) == {
        "spendgate", "demo", "db", "app", "fake-provider", "operator",
    }  # fmt: skip
    for section in ("services", "networks", "volumes"):
        assert set(out[section]) == set().union(*(layer.get(section) or {} for layer in layers))
        assert all(entry["labels"] == {RUN_LABEL: run.id} for entry in out[section].values())
    subnets = {n["ipam"]["config"][0]["subnet"] for n in out["networks"].values()}
    assert len(subnets) == 4 and all(subnet.startswith("198.19.") for subnet in subnets)
    for name, service in out["services"].items():
        assert service.get("image") == (None if name == "db" else run.image("admin")), name
        assert service.get("pull_policy") == (None if name == "db" else "never"), name
    labels = {BUILD_LABEL: run.id, SOURCE_LABEL: run.source}
    assert out["services"]["spendgate"]["build"] == {"labels": labels}


def test_compose_and_spendgate_settings_around_a_run_do_not_change_its_stacks(
    runs: Runs, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("COMPOSE_PROJECT_NAME", "COMPOSE_PROFILES", "SPENDGATE_VARIANT"):
        monkeypatch.setenv(name, "theirs")
    env = runs.start().env({"SPENDGATE_LEDGER": "postgres"})
    assert "theirs" not in env.values()
    assert env["COMPOSE_DISABLE_ENV_FILE"] == "1"  # nor does a `.env` file
    assert env["SPENDGATE_LEDGER"] == "postgres" and env["PATH"] == os.environ["PATH"]


def one(**settings: object) -> dict[str, object]:
    return {"services": {"a": {"image": "i", **settings}}}


def test_a_rendered_stack_that_shares_anything_is_refused() -> None:
    db = {"image": "postgres:17-alpine@sha256:00"}
    ours = {
        "name": "p",
        "services": {"spendgate": {"image": "i", "build": {}}, "db": db},
        "networks": {"apps": {"name": "p_apps"}},
        "volumes": {"ledger": {"name": "p_ledger"}},
    }
    assert shared(ours, "p", "i") == []
    assert shared({**ours, **one(network_mode="service:spendgate")}, "p", "i") == []
    port = [{"target": 8080, "published": "8080"}]
    for part, problem in (
        ({"name": "spendgate"}, "project spendgate"),
        ({"services": {"a": {"image": "spendgate:core"}}}, "a: image spendgate:core"),
        ({"services": {"a": {"image": "i", "ports": port}}}, "a: ports"),
        ({"services": {"a": {"image": "i", "container_name": "x"}}}, "a: container_name"),
        (one(build={"tags": ["spendgate:core"]}), "a: build.tags"),
        (one(volumes_from=["container:x"]), "a: volumes_from"),
        (one(external_links=["x"]), "a: external_links"),
        (one(network_mode="host"), "a: network_mode host"),
        (one(network_mode="container:x"), "a: network_mode container:x"),
        (one(pid="host"), "a: pid host"),
        (one(volumes=[{"type": "bind", "source": "/var/run/docker.sock"}]), "a: docker.sock"),
        ({"services": {"a": {**db, "build": {}}}}, f"a: image {db['image']}"),
        ({"networks": {"n": {"name": "px_n"}}}, "networks: n"),
        ({"networks": {"n": {"name": "fixed"}}}, "networks: n"),
        ({"networks": {"n": {"name": "p_n", "external": True}}}, "networks: n"),
        ({"volumes": {"v": {"name": "fixed"}}}, "volumes: v"),
    ):
        assert shared({**ours, **part}, "p", "i") == [problem]


def test_a_container_on_an_image_the_run_did_not_build_is_reported() -> None:
    def box(name: str, tag: str, image: str) -> dict[str, object]:
        return {"Name": name, "Config": {"Image": tag}, "Image": image}

    ours = {BUILD_LABEL: "run", SOURCE_LABEL: "src"}
    images = {
        "ours": ours,
        "stale": {},  # what `spendgate:core` from another checkout looks like
        "other-run": {**ours, BUILD_LABEL: "other"},
        "other-source": {**ours, SOURCE_LABEL: "other"},
    }
    boxes = [box(f"/{i}", "spendgate-test:x", i) for i in images]
    boxes.append(box("/db", "postgres:17-alpine@sha256:00", "stale"))
    found = foreign(boxes, images, "run", "src")
    assert [line.split()[0] for line in found] == ["/stale", "/other-run", "/other-source"]


# --- removal, against a recorder in place of the docker CLI ------------------------------------


@dataclass
class Daemon:
    """Answers `ls` and `rm` from a table of (noun, name) to labels, and records every `rm`."""

    objects: dict[tuple[str, str], dict[str, str]]
    stuck: tuple[str, ...] = ()
    removals: list[tuple[str, ...]] = field(default_factory=list)

    def __call__(self, *cmd: str, check: bool = True) -> str:
        docker, noun, verb, *rest = cmd
        assert docker == "docker" and verb in ("ls", "rm"), cmd
        if verb == "ls":
            filters = [rest[i + 1] for i, word in enumerate(rest) if word == "--filter"]
            found = [k[1] for k, v in self.objects.items() if k[0] == noun and _all(filters, k, v)]
            # Without --all, `docker container ls` shows the running ones only.
            return "" if noun == "container" and "--all" not in rest else "\n".join(found)
        self.removals.append((noun, *(word for word in rest if word.startswith("-"))))
        for name in rest:
            if not name.startswith("-") and name not in self.stuck:
                del self.objects[noun, name]
        return ""


def _all(filters: list[str], key: tuple[str, str], labels: dict[str, str]) -> bool:
    def matches(text: str) -> bool:
        kind, _, rest = text.partition("=")
        if kind == "reference":
            return fnmatch.fnmatchcase(key[1], rest)
        if kind == "name":
            return rest in key[1]
        name, has_value, value = rest.partition("=")
        return name in labels and (not has_value or labels[name] == value)

    return all(matches(text) for text in filters)


def _run_objects(run_id: str) -> dict[tuple[str, str], dict[str, str]]:
    """What a run with the stacks `a` and `b` has."""
    found: dict[tuple[str, str], dict[str, str]] = {}
    for kind in ("a", "b"):
        labels = {RUN_LABEL: run_id, PROJECT_LABEL: f"sg-test-{run_id}-{kind}"}
        for noun in ("container", "network", "volume"):
            found[noun, f"sg-test-{run_id}-{kind}-{noun}"] = labels
        project = labels[PROJECT_LABEL]  # Compose labels what it builds too
        image = f"spendgate-test:{run_id}-{kind}"
        found["image", image] = {BUILD_LABEL: run_id, PROJECT_LABEL: project}
    return found


# Nobody's, another project's, another run's, what was made from one of ours (its labels came with
# it), and an image with our tag that we did not build: none of it may go.
OTHERS = {
    **{(noun, f"bare-{noun}"): dict[str, str]() for noun in ("container", "network", "volume")},
    ("container", "app"): {PROJECT_LABEL: "app"},
    ("image", "spendgate:core"): {},
    ("image", "derived:1"): {BUILD_LABEL: "mine"},
    ("image", "spendgate-test:mine-foreign"): {},
    ("container", "copied"): {RUN_LABEL: "mine", PROJECT_LABEL: "sg-test-mine-a"},
    **_run_objects("other"),
}


def test_remove_takes_every_object_of_the_run_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon = Daemon({**OTHERS, **_run_objects("mine")})
    monkeypatch.setattr(docker_run, "_out", daemon)
    assert remove("mine") is True
    assert daemon.objects == OTHERS
    assert daemon.removals == [
        ("container", "--force", "--volumes"), ("network",), ("volume",), ("image",),
    ]  # fmt: skip


def test_remove_says_so_when_something_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    for _, name in _run_objects("mine"):
        daemon = Daemon({**OTHERS, **_run_objects("mine")}, stuck=(name,))
        monkeypatch.setattr(docker_run, "_out", daemon)
        assert remove("mine") is False, name


def test_discard_takes_one_project_of_the_run_and_its_image_and_keeps_the_rest(
    runs: Runs, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = runs.start()
    mine = _run_objects(run.id)
    copied = {("container", "copied-2"): mine["container", f"sg-test-{run.id}-a-container"]}
    daemon = Daemon({**OTHERS, **mine, **copied})
    monkeypatch.setattr(docker_run, "_out", daemon)
    run.discard("a")
    gone = {(noun, f"sg-test-{run.id}-a-{noun}") for noun in ("container", "network", "volume")}
    # Its image too, by its own tag: the next stack of that kind builds the tag again, and a store
    # that keeps a replaced image untagged would keep it out of reach of `remove`.
    gone.add(("image", f"spendgate-test:{run.id}-a"))
    kept = {k: v for k, v in {**OTHERS, **mine, **copied}.items() if k not in gone}
    assert daemon.objects == kept


# --- the proof that a stack runs this checkout's image ------------------------------------------


@pytest.mark.parametrize(
    ("answers", "problem"),
    [
        ({}, None),
        ({"ids": ""}, "no container"),
        ({"build": "other"}, "/c1"),
        ({"inside": "other"}, "does not hold"),
    ],
)
def test_prove_refuses_a_stack_that_is_not_on_this_checkouts_image(
    runs: Runs, monkeypatch: pytest.MonkeyPatch, answers: dict[str, str], problem: str | None
) -> None:
    run = runs.start()
    say = {"ids": "c1", "build": run.id, "inside": run.source} | answers
    labels = {BUILD_LABEL: say["build"], SOURCE_LABEL: run.source}
    box = {"Name": "/c1", "Image": "i1", "Config": {"Image": run.image("sqlite")}}

    def out(*cmd: str, check: bool = True) -> str:
        match cmd[1:3]:
            case ("container", "ls"):
                return say["ids"]
            case ("container", "inspect"):
                return json.dumps([box])
            case ("image", "inspect"):
                return json.dumps([{"Id": "i1", "Config": {"Labels": labels}}])
        assert cmd[1:3] == ("run", "--rm") and run.image("sqlite") in cmd
        name = cmd[cmd.index("--name") + 1]  # or `remove` would not find it
        assert name.startswith(f"sg-test-{run.id}-")
        return say["inside"]

    monkeypatch.setattr(docker_run, "_out", out)
    if problem is None:
        run.prove("sqlite")
    else:
        with pytest.raises(AssertionError, match=problem):
            run.prove("sqlite")


def test_check_refuses_what_shared_finds(runs: Runs) -> None:
    run = runs.start()
    config = {"name": run.project("a"), "services": {"a": {"image": run.image("a")}}}
    run.check("a", json.dumps(config))
    with pytest.raises(AssertionError, match="project"):
        run.check("b", json.dumps(config))


def test_the_source_digest_sees_a_change_of_content_and_of_name(tmp_path: Path) -> None:
    seen = set()
    for name, text in (("a.py", "1"), ("a.py", "2"), ("b.py", "2")):
        root = tmp_path / f"{name}{text}"
        root.mkdir()
        (root / name).write_text(text)
        seen.add(docker_run._out(sys.executable, "-I", "-c", docker_run._DIGEST, str(root)))
    assert len(seen) == 3


# --- when Docker is missing ---------------------------------------------------------------------


def test_a_run_that_requires_docker_fails_without_it() -> None:
    # `make test-docker` (CI's docker job) sets the variable: all skipped there would pass the job.
    with pytest.raises(pytest.fail.Exception, match="not available"):
        docker_run.check_docker("docker", {docker_run.REQUIRE_DOCKER: "1"}, ready=lambda: False)


def test_a_run_that_does_not_require_docker_skips_without_it() -> None:
    for env in ({}, {docker_run.REQUIRE_DOCKER: ""}, {docker_run.REQUIRE_DOCKER: "0"}):
        with pytest.raises(pytest.skip.Exception, match="not available"):
            docker_run.check_docker("docker", env, ready=lambda: False)


def test_without_m_docker_docker_is_not_asked_even_where_it_is_required() -> None:
    def ready() -> bool:
        raise AssertionError("Docker was asked")

    for markexpr in ("", "not live", "not docker"):
        with pytest.raises(pytest.skip.Exception, match="-m docker"):
            docker_run.check_docker(markexpr, {docker_run.REQUIRE_DOCKER: "1"}, ready=ready)


def test_a_run_with_docker_goes_on() -> None:
    docker_run.check_docker("docker", {docker_run.REQUIRE_DOCKER: "1"}, ready=lambda: True)
