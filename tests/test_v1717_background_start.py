"""The sandbox starts beside the first requests to the model; only `docker`, the sandbox's answers and the model are replaced."""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from router.engine import Engine
from router.providers import ProviderError, Router
from router.repl import container as container_mod
from router.runner import HeadlessRunConfig, run_headless
from router.store import Store
from tests.test_router import model

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the sandbox needs Unix sockets")

READ = ("read_files", {"paths": ["app.py"]})
PY = ("py_repl", {"code": "print(40 + 2)"})
EDIT = ("submit_actions", {"summary": "s", "verify": False, "finish": False, "actions": [
    {"type": "edit", "path": "app.py", "old": "return 1", "new": "return 2"}]})
BLOCKED = ("submit_actions", {"summary": "s", "verify": False, "finish": False, "actions": [], "blocked": "no idea"})


class World:
    """Docker with its containers, the sandbox's answers, and a model that plays a script."""

    def __init__(self, root: Path, script: list) -> None:
        self.root, self.script = root, script
        self.containers: set[str] = set()
        self.requests: list[str] = []
        self.engine: Engine | None = None  # of the latest run
        self.counted: list[str] = []
        self.create = self.count = lambda check_stop=None: None  # what `docker run` and the counting of the tests wait for
        self.image_missing = self.gave_up = False

    def wait_for(self, number: int):
        """A wait until the model has been asked that many times."""
        def wait(check_stop=lambda: None) -> None:
            end = time.monotonic() + 10
            while len(self.requests) < number and time.monotonic() < end:
                check_stop()
                time.sleep(0.01)
            self.gave_up = self.gave_up or len(self.requests) < number
        return wait

    def docker(self, command: str, *args: str, **_options: object) -> SimpleNamespace:
        if command == "run":
            self.create()
            if self.image_missing:
                return SimpleNamespace(returncode=125, stdout="", stderr="docker: no such image")
            self.containers.add(args[args.index("--name") + 1])
        elif command == "rm":
            self.containers.discard(args[-1])
        return SimpleNamespace(returncode=0, stdout="true", stderr="")

    def sandbox(self, client: object, op: str, code: str = "", **_options: object) -> dict:
        client.check_stop()
        if "lf.test.collect" in code:
            self.counted.append((client.workspace / "app.py").read_text(encoding="utf-8"))
            self.count(client.check_stop)
        return {"status": "ok", "job_id": None, "stdout": "7 \n" if "lf.test.collect" in code else "sandbox ran\n", "stderr": "",
                "error": None, "blobs_created": [], "duration_ms": 1, "repl_restarted": False}

    def transport(self, _base, _route, _key, body, _timeout) -> dict:
        self.requests.append(json.dumps(body["messages"], ensure_ascii=False))
        turn = self.script.pop(0) if self.script else BLOCKED
        return {"usage": {"prompt_tokens": 100, "completion_tokens": 10}, "choices": [{
            "finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
                {"id": f"c{len(self.requests)}", "type": "function",
                 "function": {"name": turn[0], "arguments": json.dumps(turn[1])}}]}}]}

    def build(self, store: Store) -> Engine:
        self.engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, self.transport))
        return self.engine

    def run(self) -> dict:
        outcome = run_headless(HeadlessRunConfig(
            workspace=self.root, goal="Fix app.py", commands="{python} -m compileall -q .", models=[model(code_protocol="native")],
            max_steps=8, max_calls=8, cleanup_data_dir=False, data_dir=self.root.parent / "data"), engine_cls=self.build)
        return outcome["run_record"]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    made = World(tmp_path / "repo", [])

    class Client:
        def __init__(self, _path: Path) -> None:
            self.check_stop = lambda: None
            self.workspace = None

        def request(self, op: str, **options: object) -> dict:
            self.workspace = made.engine.repl_session.workspace
            return made.sandbox(self, op, **options)

    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    monkeypatch.setattr(container_mod, "_docker", made.docker)
    monkeypatch.setattr(container_mod, "ReplClient", Client)
    yield made
    assert made.containers == set()
    assert not [thread.name for thread in threading.enumerate() if thread.name.startswith("lf-sandbox-start")]


def test_files_are_read_while_the_sandbox_starts_and_the_first_command_waits_for_it(world: World) -> None:
    world.script = [READ, READ, PY]
    world.create = world.wait_for(3)
    world.run()
    assert not world.gave_up
    assert "return 1" in world.requests[1] and "pytest collected" not in world.requests[2]
    assert "sandbox ran" in world.requests[3] and "pytest collected 7 tests" in world.requests[3]


def test_the_tests_are_counted_before_the_first_edit(world: World) -> None:
    world.script = [EDIT]
    world.create = lambda: time.sleep(0.3)  # the model answers first
    world.run()
    assert world.counted == ["def value():\n    return 1\n"]
    assert "pytest collected 7 tests" in world.requests[1]


@pytest.mark.parametrize("first", [READ, PY, BLOCKED])
def test_a_sandbox_that_does_not_start_ends_the_run_with_its_own_error(world: World, first) -> None:
    world.script, world.image_missing = [first], True
    world.create = world.wait_for(1)
    run = world.run()
    assert (run["status"], run["error_type"], run["termination_kind"]) == ("failed", "RuntimeError", "internal_error")
    assert run["error"] == "Could not start REPL container: docker: no such image"
    assert len(world.requests) <= 2


def test_a_run_whose_sandbox_did_not_start_can_be_resumed(world: World) -> None:
    world.script, world.image_missing = [PY], True
    run = world.run()
    world.script, world.image_missing = [PY], False
    store = Store(world.root.parent / "data")
    try:
        engine = world.build(store)
        engine.start(run["project"], resume_id=run["id"])
        engine.thread.join(20)
        assert "sandbox ran" in world.requests[-1]
    finally:
        engine.close()
        store.close()


@pytest.mark.parametrize("phase", ["create", "count"])
def test_a_stop_during_the_start_leaves_no_container(world: World, phase: str) -> None:
    def stop(check_stop=lambda: None) -> None:
        world.engine.stop()
        check_stop()
        time.sleep(0.5)  # `docker run` goes on, although the run is over

    setattr(world, phase, stop)
    world.script = [READ] * 8
    assert world.run()["status"] == "stopped"


def test_a_run_that_ends_early_does_not_wait_until_the_tests_are_counted(world: World) -> None:
    counting = threading.Event()

    def count(check_stop) -> None:
        counting.set()
        world.wait_for(99)(check_stop)

    world.count = count
    world.create = world.wait_for(1)
    refused = ProviderError("The key was refused", False, kind="auth")

    def transport(*_args: object) -> dict:
        world.requests.append("")
        counting.wait(5)
        raise refused

    world.transport = transport
    run = world.run()
    assert counting.is_set() and run["error"].endswith("The key was refused")
    assert not world.gave_up


def test_a_sandbox_that_did_not_start_is_noticed_while_the_model_only_reads(world: World) -> None:
    world.script, world.image_missing = [READ] * 6, True
    answer = world.transport

    def slow(*args: object) -> dict:
        time.sleep(0.3)
        return answer(*args)

    world.transport = slow
    assert world.run()["error"] == "Could not start REPL container: docker: no such image"
    assert len(world.requests) <= 2


def test_concurrent_close_removes_the_container_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    skills = tmp_path / "skills"
    skills.mkdir()
    c = container_mod.ReplContainer(tmp_path, skills, tmp_path / "sess", "test-repl")
    c.started = True
    alive = {"on": True}
    removed = []

    def fake_docker(command: str, *args: str, check: bool = False, **_opts: object) -> SimpleNamespace:
        if command == "rm":
            if not alive["on"]:
                if check:
                    raise subprocess.CalledProcessError(1, ["docker", command, *args])
                return SimpleNamespace(returncode=1, stdout="", stderr="No such container")
            time.sleep(0.1)
            alive["on"] = False
            removed.append(args[-1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(container_mod, "_docker", fake_docker)
    errors = []
    threads = [threading.Thread(target=lambda: _capture(c.close, errors)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert errors == [] and len(removed) == 1


def _capture(fn, errors: list) -> None:
    try:
        fn()
    except BaseException as exc:
        errors.append(exc)


def test_stopping_before_docker_run_does_not_create_a_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skills = tmp_path / "skills"
    skills.mkdir()
    c = container_mod.ReplContainer(tmp_path, skills, tmp_path / "sess", "test-repl")
    c.client.check_stop = lambda: (_ for _ in ()).throw(RuntimeError("stopped"))
    commands = []
    monkeypatch.setattr(container_mod, "_docker", lambda command, *args, **_opts: commands.append(command) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    try:
        with pytest.raises(RuntimeError, match="stopped"):
            c.start()
    finally:
        c.release_sockets()
    assert "run" not in commands


def test_closing_before_start_runtime_does_not_start_rpc_or_docker(world: World, tmp_path: Path) -> None:
    from router.repl.session import Session
    session = Session(world.root, tmp_path / "sess", "test-repl", None, [], {}, 5)
    session._closing = True
    try:
        with pytest.raises(RuntimeError, match="ended before its sandbox was ready"):
            session._start_runtime()
        assert not session._rpc_started
    finally:
        session.close()
