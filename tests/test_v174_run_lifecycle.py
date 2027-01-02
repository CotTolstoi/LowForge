"""Run lifecycle with the real engine, session and pytest runner; only the model and the container are replaced."""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from router import checks
from router import engine as engine_mod
from router.engine import Engine
from router.providers import Router
from router.repl import container as container_mod
from router.repl import lf_repl_daemon as daemon_mod
from router.repl import session as session_mod
from router.repl.pytest_digest import TestDigest
from router.repl.test_tools import _parse_unittest_output
from router.repl.verification_state import VerificationState
from router.runner import HeadlessRunConfig, run_headless
from router.verification import is_test
from tests.test_router import model

APP = "def value():\n    return 1\n"
TEST_A = "from app import value\ndef test_a():\n    assert value() == 2\n"
COMPILE = "{python} -m compileall -q ."
PYTEST = "{python} -m pytest -q -p no:cacheprovider"


class InProcessContainer(container_mod.ReplContainer):
    """Runs the sandbox daemon in this process instead of Docker."""

    daemon = None

    def start(self):
        self.started = False
        if self.overlays:
            merged = self.session / "merged"
            shutil.copytree(self.workspace, merged)
            for name, source in self.overlays.items():
                shutil.copyfile(source, merged / name)
            self.workspace = merged
        self.daemon = daemon_mod.Daemon(self.workspace, self.skills, self.artifacts, self.sockets / "x.sock")
        self.daemon.sdk.__dict__["test"].run_dir = self.artifacts

    def ensure_started(self):
        if self.daemon is None:
            self.start()

    def request(self, op, **kwargs):
        self.ensure_started()
        if op in ("poll", "cancel"):
            return self.daemon.dispatch({"op": op, **kwargs})
        cwd = os.getcwd()
        os.chdir(self.workspace)
        try:
            return self.daemon.run_job(daemon_mod.Job({"op": op, **kwargs}))
        finally:
            os.chdir(cwd)

    def close(self):
        return None


def py(code):
    return ("py_repl", {"code": code})


def submit(*actions, finish=False, verify=False):
    return ("submit_actions", {"summary": "s", "verify": verify, "finish": finish, "actions": list(actions)})


def edit(old, new, path="app.py"):
    return {"type": "edit", "path": path, "old": old, "new": new}


PATCH = submit(edit("return 1", "return 2"))
BAD = edit("no such text", "x")
SUITE = py("print(lf.test.run())")
GOOD = py("import app\nassert app.value() == 2")
WRONG = py("import app\nassert app.value() == 1")
FINISH = submit(finish=True, verify=True)


@pytest.fixture
def drive(tmp_path, monkeypatch):
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    monkeypatch.setattr(daemon_mod, "signal", SimpleNamespace(
        SIGALRM=0, ITIMER_REAL=0, setitimer=lambda *a: None, signal=lambda *a: None))
    monkeypatch.setattr(session_mod, "ReplContainer", InProcessContainer)
    monkeypatch.setattr(session_mod, "LazyReplProxy", InProcessContainer)
    monkeypatch.setattr(engine_mod, "run_checks", lambda root, commands, timeout, stop, log, sandbox=None:
                        checks.run_checks(root, commands, timeout, stop, log))

    def run(turns, files=None, commands=COMPILE, model_options=None, **config):
        root = tmp_path / "repo"
        for name, text in {"app.py": APP, "tests/test_a.py": TEST_A, **(files or {})}.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        script, requests = iter(turns), []
        sys.modules.pop("app", None)  # the in-process sandbox shares this interpreter's modules

        def transport(base, route, key, body, timeout):
            requests.append(json.dumps(body["messages"], ensure_ascii=False))
            turn = next(script)
            if turn[0] == "text":
                return {"choices": [{"finish_reason": "stop", "message": {"content": turn[1]}}]}
            turn = turn if isinstance(turn, list) else [turn]
            return {"usage": {"prompt_tokens": 100, "completion_tokens": 10}, "choices": [{
                "finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
                    {"id": f"c{len(requests)}_{i}", "type": "function",
                     "function": {"name": name, "arguments": json.dumps(arguments)}}
                    for i, (name, arguments) in enumerate(turn)]}}]}

        options = {"max_steps": 30, "max_calls": 30, "cleanup_data_dir": False, "data_dir": tmp_path / "data", **config}
        outcome = run_headless(
            HeadlessRunConfig(workspace=root, goal="Fix app.py", commands=commands,
                              models=[model(code_protocol="native", **(model_options or {}))], **options),
            engine_cls=lambda store: Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport)))
        return SimpleNamespace(outcome=outcome, run=outcome["run_record"], requests=requests, root=root,
                               app=(root / "app.py").read_text(encoding="utf-8"), left=list(script))
    return run


def test_partly_failed_batch_is_reported_even_when_intermediate_checks_pass(drive) -> None:
    bad = edit("no such text", "x", "other.py")
    result = drive([submit(edit("return 1", "return 2"), bad, verify=True), SUITE, FINISH], {"other.py": "y = 1\n"})
    assert "E_NO_MATCH" in result.requests[1]
    assert result.app == "def value():\n    return 2\n"


def test_a_file_that_the_task_names_may_be_deleted(drive, monkeypatch) -> None:
    real = HeadlessRunConfig
    monkeypatch.setitem(globals(), "HeadlessRunConfig", lambda **options: real(
        **{**options, "goal": "value() must return 2. Delete `old.py`, nothing uses it any more."}))
    change = submit(edit("return 1", "return 2"), {"type": "delete", "path": "old.py"})
    result = drive([change, SUITE, GOOD, FINISH], {"old.py": "def legacy():\n    return 0\n"})
    assert "old.py: required file is missing" not in "".join(result.requests)
    assert result.run["verification_status"] == "verified" and not (result.root / "old.py").exists()


def test_finish_is_not_accepted_together_with_a_failed_edit(drive) -> None:
    result = drive([PATCH, SUITE, submit(BAD, finish=True, verify=True), FINISH])
    assert result.run["status"] == "done" and result.left == []
    assert "E_NO_MATCH" in result.requests[3]


def test_repeated_failed_edits_with_other_work_in_between_do_not_end_the_run(drive) -> None:
    read = ("read_files", {"paths": ["app.py"]})
    result = drive([PATCH, SUITE, submit(BAD), read, submit(BAD), GOOD, FINISH])
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_status"] == "verified"


def test_parallel_edit_with_finish_is_applied_once_and_the_rejection_reaches_the_model(drive) -> None:
    both = [("read_files", {"paths": ["tests/test_a.py"]}),
            submit(edit("    return 1\n", "    x = 1\n    return x + 1\n"), finish=True)]
    result = drive([both, SUITE, FINISH], model_options={"parallel_tool_calls": True})
    assert result.app == "def value():\n    x = 1\n    return x + 1\n"
    assert "Phase Done Guard" in result.requests[1]


def test_own_unrelated_failure_does_not_discard_a_checked_change(drive) -> None:
    files = {"tests/test_b.py": "def test_b():\n    assert 1 == 2\n"}
    result = drive([PATCH, SUITE, py("print(lf.test.run(k='not test_b'))"), GOOD, FINISH, FINISH, FINISH],
                   files, commands=PYTEST)
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_status"] == "unverified"
    assert result.app == "def value():\n    return 2\n"


def test_unresolved_own_check_is_published_as_unverified_in_a_larger_repo(drive) -> None:
    files = {f"m{i}.py": "x = 1\n" for i in range(5)}
    result = drive([PATCH, SUITE, WRONG, FINISH, FINISH], files)
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_status"] == "unverified" and result.left == []


WRITES = "from pathlib import Path\n\ndef test_out():\n    raise PermissionError('project folder is read-only')\n"


def test_a_file_whose_tests_all_fail_in_the_sandbox_does_not_discard_a_checked_change(drive) -> None:
    run = "print(lf.test.run(targets=['tests/test_b.py']{}))"
    result = drive([PATCH, py(run.format("")), py(run.format(", k='not test_out'")), GOOD, FINISH, FINISH, FINISH],
                   {"tests/test_b.py": WRITES})
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_status"] == "unverified"
    assert result.app == "def value():\n    return 2\n"


@pytest.mark.parametrize("calls", [
    ["k='not test_out'"],                                      # no behavioral check
    ["k='test_other'", GOOD],                                  # not an exclusion
    ["k='not test_out'", GOOD, ""],                            # the same test failed again afterwards
])
def test_excluding_every_test_is_not_enough_on_its_own(drive, calls) -> None:
    run = "print(lf.test.run(targets=['tests/test_b.py'], {}))"
    steps = [py(run.format(call)) if isinstance(call, str) else call for call in ["", *calls]]
    result = drive([PATCH, *steps, FINISH], {"tests/test_b.py": WRITES}, max_calls=len(steps) + 4)  # not on the last calls
    assert result.run["status"] != "done"
    assert result.app == APP


@pytest.mark.parametrize("second", [
    "print(lf.test.run(targets=['tests/test_a.py'])); print(lf.test.run(targets=['tests/test_b.py']))",
    "print(lf.test.run(targets=['tests/test_a.py::test_ok']))",
])
def test_an_unrelated_pass_does_not_clear_a_failure(drive, second) -> None:
    files = {"tests/test_a.py": TEST_A.replace("== 2", "== 3") + "def test_ok():\n    assert True\n",
             "tests/test_b.py": "def test_b():\n    assert True\n"}
    result = drive([PATCH, py("print(lf.test.run(targets=['tests/test_a.py']))"), py(second), FINISH], files, max_calls=6)  # not on the last calls
    assert result.run["status"] != "done"
    assert result.app == APP


@pytest.mark.parametrize("limit", [16_000, 32_768, 64_000])
def test_long_history_is_compacted_before_the_router_refuses_the_request(drive, limit) -> None:
    files = {f"pkg/m{i}.py": "".join(f"value_{i}_{j} = {j}\n" for j in range(500)) for i in range(20)}
    reads = [("read_files", {"paths": [f"pkg/m{i}.py"]}) for i in range(20)]
    result = drive([PATCH, *reads, SUITE, GOOD, FINISH], files,
                   model_options={"max_input_tokens": limit, "context_chars": 400_000})
    events = [event["event"] for event in result.run["repl_completion_events"]]
    assert "compaction_tier1" in events
    assert result.run["status"] == "done", result.run.get("error")


def test_a_history_filled_by_the_agents_own_edits_does_not_end_the_run(drive) -> None:
    body = "".join(f"value_{j} = {j}\n" for j in range(900))
    writes = [submit({"type": "write", "path": f"pkg/new{i}.py", "content": body}) for i in range(10)]
    result = drive([PATCH, *writes, SUITE, GOOD, FINISH], model_options={"max_input_tokens": 32_768, "context_chars": 400_000})
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_status"] == "verified" and result.left == []
    assert "compaction_tier2" in [event["event"] for event in result.run["repl_completion_events"]]
    assert all((result.root / f"pkg/new{i}.py").is_file() for i in range(10))


def test_failed_run_keeps_the_unfinished_changes(drive) -> None:
    result = drive([PATCH, SUITE], max_calls=2, cleanup_data_dir=True)
    assert result.outcome["exit_code"] == 1 and result.app == APP
    assert result.run["unpublished_changes"] == ["app.py"]
    kept = Path(result.outcome["unpublished_work_dir"])
    assert (kept / "app.py").read_text(encoding="utf-8") == "def value():\n    return 2\n"
    assert not Path(result.outcome["data_dir"]).exists()


def test_successful_run_leaves_no_files_behind(drive, tmp_path) -> None:
    result = drive([PATCH, SUITE, FINISH], cleanup_data_dir=True)
    assert result.run["status"] == "done" and result.outcome["unpublished_work_dir"] is None
    assert [path.name for path in tmp_path.iterdir()] == ["repo"]


def test_timeout_releases_a_worker_blocked_in_the_sandbox(tmp_path) -> None:
    released, closed = threading.Event(), []
    engine = object.__new__(Engine)
    engine.active, engine.store = None, SimpleNamespace(log=lambda *a: None)
    engine.stop = lambda: None
    engine.repl_session = SimpleNamespace(container=SimpleNamespace(close=lambda: (closed.append(1), released.set())))

    class Worker:
        def join(self, timeout=None):
            return None

        def is_alive(self):
            return not released.is_set()

    engine.thread = Worker()
    engine.close()
    assert closed == [1]


def test_failure_locations_are_relative_to_the_workspace(tmp_path) -> None:
    path = tmp_path / "tests" / "test_q.py"
    output = ("E\n" + "=" * 70 + "\nFAIL: test_x (test_q.T.test_x)\n" + "-" * 70 +
              f'\nTraceback (most recent call last):\n  File "{path}", line 7, in test_x\n    self.assertEqual(1, 2)\n'
              "AssertionError: 1 != 2\n\n" + "-" * 70 + "\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n")
    digest = _parse_unittest_output(output, 1, "r", "all", 0.1, "", tmp_path)
    assert [group.location for group in digest.failure_groups] == ["tests/test_q.py:7"]


@pytest.mark.parametrize("name, expected", [
    ("app/tests.py", True), ("pkg/util_test.go", True), ("lib/user_spec.rb", True), ("src/UserTests.cs", True),
    ("src/UserTest.java", True), ("src/Latest.java", False), ("src/Contests.cs", False), ("app/attests.py", False),
])
def test_test_file_names_of_other_ecosystems(name, expected) -> None:
    assert is_test(name) is expected


def test_digest_from_an_older_image_has_no_selector() -> None:
    assert TestDigest(workspace_rev="r", scope="all", passed=1, failed=0, errors=0, skipped=0, duration_sec=0).targets is None


def text(content):
    return ("text", content)


def test_narration_before_any_edit_is_not_a_finished_run(drive) -> None:
    result = drive([text("I will start by reading app.py."), PATCH, SUITE, FINISH],
                   {"tests/test_a.py": "def test_a():\n    assert True\n"})
    assert result.run["status"] == "done" and result.run["changed"] == ["app.py"]
    assert "no tool call" in result.requests[1]


def test_narration_after_a_wrong_edit_does_not_end_the_run(drive) -> None:
    result = drive([submit(edit("return 1", "return 3")), text("That is wrong, I will correct it."),
                    submit(edit("return 3", "return 2")), SUITE, FINISH])
    assert result.run["status"] == "done", result.run.get("error")
    assert result.app == "def value():\n    return 2\n"


def test_a_run_without_changes_is_never_verified(drive) -> None:
    passing = {"tests/test_a.py": "def test_a():\n    assert True\n"}
    result = drive([SUITE, py("import app\nassert app.value() == 1"), FINISH], passing)
    assert result.run["status"] == "done" and result.run["changed"] == []
    assert result.run["verification_status"] == "unverified"


def test_skipped_tests_do_not_count_as_verification() -> None:
    state = VerificationState(collected=2, detected_runner="node")
    state.record_host_pass("rev", "ok 1 # SKIP\n# pass 0\n# skipped 2\n")
    assert state.only_skipped_rev == "rev"


def test_src_layout_is_importable_in_the_tests(drive) -> None:
    files = {"src/pkg/__init__.py": "", "tests/test_a.py": "import pkg\nfrom app import value\ndef test_a():\n    assert value() == 2\n"}
    result = drive([PATCH, py("print(lf.test.run(targets=['tests/test_a.py']))"), FINISH], files)
    assert result.run["status"] == "done" and result.run["verification_status"] == "verified"


def test_src_layout_is_importable_in_the_final_check(tmp_path) -> None:
    (tmp_path / "src").mkdir()
    command = checks.sandbox_command(tmp_path, ["{python}", "-m", "pytest"], {"backend": "docker", "image": "test-repl"})
    assert "PYTHONPATH=/workspace/src" in command


def test_interrupt_returns_a_stopped_result_and_keeps_the_changes(drive, monkeypatch) -> None:
    from router import runner

    def interrupted(engine, deadline, **kwargs):
        while not engine.store.get("run", engine.active or "").get("changed") if engine.active else False:
            time.sleep(0.02)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "wait_for_engine", interrupted)
    result = drive([PATCH, *[py(f"print({i})") for i in range(25)]], cleanup_data_dir=True)
    assert result.outcome["exit_code"] == 130 and result.outcome["status"] == "stopped"
    assert result.app == APP


def test_reply_without_tool_call_does_not_archive_the_unread_result(drive):
    big = {f"pkg/m{i}.py": "".join(f"value_{j} = {j}  # some words that a real line has\n" for j in range(600))
           for i in range(4)}
    reads = [("read_files", {"paths": [name]}) for name in big]
    result = drive([("text", "I will look at the files now."), *reads, PATCH, SUITE, GOOD, FINISH], big,
                   max_calls=30, max_steps=30,
                   model_options={"max_input_tokens": 16_000, "context_chars": 48_000})
    assert any(e["event"] == "compaction_tier1" for e in result.run["repl_completion_events"])
    assert not [r for r in result.requests if "ARCHIVED_OBSERVATION" in json.loads(r)[-1]["content"]]
