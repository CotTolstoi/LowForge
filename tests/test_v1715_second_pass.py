"""The optional second pass: a fresh conversation checks the finished change; the first result is never lost."""
import json
import time

import pytest

from router import second_pass
from router.engine import Engine, validate_project
from router.repl.hooks import Progress
from test_v174_run_lifecycle import APP, FINISH, GOOD, PATCH, SUITE, WRONG, drive, edit, py, submit  # noqa: F401

FIRST = [PATCH, SUITE, FINISH]
TWICE = submit(edit("return 2", "return 1 + 1"))
READ = ("read_files", {"paths": ["app.py"]})


def run(drive, second, files=None, **options):  # noqa: F811
    return drive(FIRST + second, files, second_pass=True, **options)


def test_it_is_off_by_default(drive):  # noqa: F811
    result = drive(FIRST)
    assert "second_pass" not in result.run and len(result.requests) == 3


def test_a_fresh_conversation_repairs_the_change(drive):  # noqa: F811
    result = run(drive, [READ, TWICE, SUITE, FINISH])
    assert result.run["status"] == "done" and result.left == []
    assert "return 1 + 1" in result.app and result.run["second_pass"]["state"] == "delivered"
    assert result.run["verification_status"] == "verified" and result.run["changed"] == ["app.py"]
    second = json.loads(result.requests[3])
    assert len(second) == 2  # nothing of the first conversation
    assert "State of the work" in result.requests[3] and "+    return 2" in second[0]["content"]
    assert result.run["calls"] == 7
    assert "State of the work" not in result.requests[2]


def test_nothing_to_repair_delivers_the_first_result_at_once(drive):  # noqa: F811
    result = run(drive, [READ, FINISH])
    assert result.run["status"] == "done" and result.left == []
    assert result.run["second_pass"]["reason"] == "nothing to repair"
    assert result.run["verification_status"] == "verified" and "return 2" in result.app


BLOCKED = ("submit_actions", {"summary": "s", "actions": [], "finish": False, "verify": False, "blocked": "no idea"})


@pytest.mark.parametrize("second", [
    [submit(edit("return 2", "return 3")), BLOCKED, BLOCKED],
    [submit({"type": "write", "path": "new.py", "content": "x = 1\n"}, edit("def test_a", "def test_b", "tests/test_a.py")), BLOCKED, BLOCKED],
    [submit(edit("return 2", "return 1")), SUITE, BLOCKED, BLOCKED],
    [submit(edit("return 2", "return 1")), py("print(1)"), FINISH, FINISH, FINISH, FINISH, FINISH, FINISH],
])
def test_a_failed_second_pass_leaves_the_first_result(drive, second):  # noqa: F811
    result = run(drive, second)
    assert result.run["status"] == "done", result.run["error"]
    assert result.run["second_pass"]["state"] == "first_kept" and result.run["second_pass"]["reason"]
    assert result.app == APP.replace("1", "2") and not (result.root / "new.py").exists()
    assert "def test_a" in (result.root / "tests/test_a.py").read_text()
    assert result.run["verification_status"] == "verified" and result.run["changed"] == ["app.py"]
    assert not result.run.get("termination_kind") and not result.run["error"]
    assert result.outcome["exit_code"] == 0


def test_new_and_deleted_files_of_the_first_result_come_back(drive):  # noqa: F811
    first = [submit(edit("return 1", "return 2"), {"type": "write", "path": "pkg/new.py", "content": "x = 1\n"}, {"type": "delete", "path": "old.py"}),
             SUITE, FINISH]
    undo = submit({"type": "delete", "path": "pkg/new.py"}, {"type": "write", "path": "old.py", "content": "y = 2\n"})
    result = drive(first + [undo, BLOCKED, BLOCKED], {"old.py": "y = 1\n"}, second_pass=True)
    if result.run["second_pass"]["state"] != "first_kept":
        pytest.fail(str(result.run["second_pass"]))
    assert (result.root / "pkg/new.py").read_text() == "x = 1\n" and not (result.root / "old.py").exists()


def test_the_second_pass_has_its_own_number_of_calls(drive):  # noqa: F811
    result = run(drive, [READ, READ, TWICE, SUITE, FINISH], max_calls=5, max_steps=5)
    assert result.run["second_pass"]["state"] == "delivered", result.run["second_pass"]
    assert result.run["calls"] == 8


def test_an_exhausted_second_pass_leaves_the_first_result(drive):  # noqa: F811
    result = run(drive, [READ, py("print(1)"), READ, py("print(2)")], max_calls=4, max_steps=4)
    assert result.run["second_pass"]["state"] == "first_kept" and "return 2" in result.app
    assert result.run["status"] == "done"


def test_no_time_left_means_no_second_pass(drive):  # noqa: F811
    result = drive(FIRST, second_pass=True, run_timeout=60)
    assert result.run["second_pass"] == {"state": "skipped", "reason": "there is not enough time left"}
    assert result.run["status"] == "done" and "return 2" in result.app


def test_the_first_result_is_delivered_before_the_deadline(drive, monkeypatch):  # noqa: F811
    monkeypatch.setattr(second_pass, "MIN_SECONDS", 0)
    ends = []

    def deadline(window):  # counted from the end of the first pass
        ends.append(time.monotonic() + 6)
        return ends[0]

    monkeypatch.setattr(second_pass, "deadline", deadline)
    slow = py("import time\ntime.sleep(3)")
    result = run(drive, [submit(edit("return 2", "return 3")), slow, slow, slow, slow, slow], run_timeout=60)
    assert result.run["status"] == "done" and "return 2" in result.app
    assert result.run["second_pass"]["state"] == "first_kept" and result.run["second_pass"]["reason"] == "the time ran out"


def test_the_option_is_checked(tmp_path):
    project = {"name": "n", "goal": "g", "root": str(tmp_path / "p"), "commands": ""}
    assert validate_project(project, tmp_path / "d")["second_pass"] is False
    for bad in ({"second_pass": "yes"}, {"second_pass": True, "fast_path": True}):
        with pytest.raises(ValueError):
            validate_project({**project, **bad}, tmp_path / "d")


def test_research_without_an_edit_is_the_work_of_a_second_pass():
    normal, reviewing = Progress(max_turns=60), Progress(max_turns=60, reviewing=True, patch_gate_enabled=False)
    for progress in (normal, reviewing):
        for _ in range(50):
            progress.turn(repl=True)
    assert normal.is_pre_edit_stalled() and "without a patch" in " ".join(normal.notices())
    assert not reviewing.is_pre_edit_stalled() and not reviewing.notices()


def test_a_second_result_that_fails_the_final_checks_is_not_delivered(drive):  # noqa: F811
    files = {"check.py": "import app\nassert app.value() == 2\n"}
    three = [submit(edit("return 2", "return 3")), py("import app\nassert app.value() == 3")]
    result = drive(FIRST + three + [FINISH] * 8, files, commands="{python} check.py", second_pass=True)
    assert result.run["status"] == "done", result.run["error"]
    assert result.run["second_pass"]["state"] == "first_kept" and "return 2" in result.app


@pytest.mark.parametrize("state", ["pending", "running"])
def test_a_run_that_was_interrupted_later_goes_on_with_the_second_pass(state, monkeypatch):
    calls = []
    engine = Engine.__new__(Engine)
    engine.lock, engine.active, engine.run_window = __import__("threading").RLock(), "r", None
    monkeypatch.setattr(engine, "_execute_pass", lambda run, models, stop, resume, reopened=None: calls.append((run["second_pass"]["state"], resume)))
    monkeypatch.setattr(engine, "_end_second_pass", lambda run, workspace, stop: calls.append("end"))
    engine._execute({"id": "r", "second_pass": {"state": state}}, [], None, True)
    assert calls == [("running", True), "end"] and engine.active is None


@pytest.mark.parametrize("approve", [True, False])
def test_the_user_decides_about_the_result_of_the_second_pass(drive, monkeypatch, approve):  # noqa: F811
    from router import engine as engine_module
    original, asked = engine_module.validate_project, []
    monkeypatch.setattr(engine_module, "validate_project", lambda data, folder: {**original(data, folder), "publish_approval": True})

    def decide(self, run, workspace, stop, log, real=Engine._publication_allowed):
        asked.append(workspace.text("app.py"))
        self.publication_approved = approve
        self.publication_decision.set()
        return real(self, run, workspace, stop, log)

    monkeypatch.setattr(Engine, "_publication_allowed", decide)
    result = run(drive, [TWICE, SUITE, FINISH])
    assert len(asked) == 1 and "return 1 + 1" in asked[0]
    assert (result.run["status"], result.run["second_pass"]["state"]) == (("done", "delivered") if approve else ("stopped", "rejected"))
    assert ("return 1 + 1" in result.app) is approve
