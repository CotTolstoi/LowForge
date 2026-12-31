"""The optional second pass: a fresh conversation checks the finished change; the first result is never lost."""
import json
import threading
import time
from pathlib import Path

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


BLOCKED = ("submit_actions", {"summary": "s", "actions": [], "finish": False, "verify": False, "blocked": "no idea"})
ELSEWHERE = {"tests/test_b.py": "import app\ndef test_b():\n    assert app.value() == 3\n"}
READ = ("read_files", {"paths": ["app.py"]})
TEST_A, TEST_B = (py(f"print(lf.test.run(targets=['tests/test_{x}.py']))") for x in "ab")


@pytest.mark.parametrize("found, options", [
    ([WRONG, *[FINISH] * 4], {}),
    ([TEST_B, BLOCKED, BLOCKED, BLOCKED], {}),
    ([TEST_B, *[FINISH] * 5], {}),
    ([TEST_B, *[READ] * 5], {"max_calls": 5, "max_steps": 5}),
    ([[TEST_B, READ], submit(edit("return 2", "return 4")), BLOCKED, BLOCKED], {}),
    ([TEST_B, submit(edit("return 2", "return 4")), submit(edit("return 4", "return 2")), *[FINISH] * 4], {}),
    ([WRONG, submit(edit("return 2", "return 4")), submit(edit("return 4", "return 2")), BLOCKED, BLOCKED], {}),
])
def test_what_the_second_pass_finds_out_about_the_first_result_counts(drive, found, options):  # noqa: F811
    first = [PATCH, TEST_A, GOOD, FINISH]
    result = drive([*first, *found], ELSEWHERE, second_pass=True, **options)
    assert result.run["status"] == "done" and result.app == "def value():\n    return 2\n"
    assert result.run["verification_status"] == result.run["completion_status"] == "unverified"
    assert result.run["published_unverified"] and result.run["verification_evidence"]["second_pass_found"]


def test_a_failed_full_run_is_reported_with_the_first_result(drive):  # noqa: F811
    result = drive([PATCH, TEST_A, GOOD, FINISH, py("print(lf.test.run())"), *[FINISH] * 5], ELSEWHERE, second_pass=True)
    assert result.run["status"] == "done" and result.run["verification_evidence"]["full_run_failed"]["cause"] == "unknown"


@pytest.mark.parametrize("scope, cause, status", [("selected", "unknown", "verified"), ("selected", "change", "unverified"),
                                                  ("all", "unknown", "unverified")])
def test_a_failed_full_run_counts_as_without_a_second_pass(scope, cause, status):
    first = {"verification_status": "verified", "verification_evidence": {"test_scope": scope}}
    outcome = second_pass.first_outcome({"first": first, "found": {"full_run": {"failed": 1, "errors": 0, "cause": cause}}})
    assert outcome["verification_status"] == status and outcome["verification_evidence"]["full_run_failed"]
    assert first["verification_evidence"] == {"test_scope": scope}


def test_an_excluded_older_failure_is_no_doubt(drive):  # noqa: F811
    narrowed = py("print(lf.test.run(targets=['tests/test_a.py', 'tests/test_b.py'], k='not test_b'))")
    both = py("print(lf.test.run(targets=['tests/test_a.py', 'tests/test_b.py']))")
    result = drive([PATCH, TEST_A, GOOD, FINISH, both, narrowed, GOOD, FINISH, FINISH, FINISH], ELSEWHERE, second_pass=True)
    assert result.run["status"] == "done" and result.run["verification_status"] == "verified", result.run["second_pass"]


@pytest.mark.parametrize("end", [[BLOCKED, BLOCKED], [SUITE, FINISH, FINISH]])
def test_a_file_that_the_user_saves_meanwhile_does_not_lose_the_first_result(drive, monkeypatch, end):  # noqa: F811
    from router.providers import Router
    from router.workspace import Workspace
    roots, calls, real, init = [], [], Router.complete, Workspace.__init__

    def opened(self, root, *args, **options):
        roots.append(Path(root))
        init(self, root, *args, **options)

    def complete(self, *args, **options):
        calls.append(1)
        if len(calls) == 5:
            (roots[0] / "other.py").write_text("y = 'user'\n", encoding="utf-8")
        return real(self, *args, **options)
    monkeypatch.setattr(Workspace, "__init__", opened)
    monkeypatch.setattr(Router, "complete", complete)
    result = drive([PATCH, SUITE, FINISH, submit(edit("y = 1", "y = 2", "other.py")), *end], {"other.py": "y = 1\n"}, second_pass=True)
    assert result.run["status"] == "done" and result.run["changed"] == ["app.py"], result.run["error"]
    assert (result.root / "other.py").read_text(encoding="utf-8") == "y = 'user'\n"


def test_an_answer_about_the_second_result_is_none_about_the_first(drive, monkeypatch):  # noqa: F811
    from router import engine as engine_module
    original, asked = engine_module.validate_project, []
    monkeypatch.setattr(engine_module, "validate_project", lambda data, folder: {**original(data, folder), "publish_approval": True})
    real = Engine._publication_allowed

    def allowed(self, run, workspace, stop, log):
        def user():
            while self.store.get("run", run["id"])["status"] != "awaiting_approval":
                time.sleep(0.02)
            asked.append(workspace.changes())
            (Path(workspace.root) / "new.py").write_text("mine\n", encoding="utf-8")
            self.decide_publication(run["id"], len(asked) == 1)
        threading.Thread(target=user, daemon=True).start()
        return real(self, run, workspace, stop, log)
    monkeypatch.setattr(Engine, "_publication_allowed", allowed)
    second = submit(edit("return 2", "return 1 + 1"), {"type": "write", "path": "new.py", "content": "x = 1\n"})
    result = drive([PATCH, SUITE, FINISH, second, SUITE, FINISH], second_pass=True)
    assert asked == [["app.py", "new.py"], ["app.py"]]
    assert result.run["status"] == "stopped" and result.app == APP


def stop_and_go_on(drive, tmp_path, monkeypatch, turns, prepare=lambda store, run: None):  # noqa: F811
    """Stop a run in its second pass, let the user do something, and go on."""
    from router.providers import Router
    from router.store import Store
    real, calls = Router.complete, []

    def complete(self, *args, **options):
        calls.append(1)
        answer = real(self, *args, **options)
        if len(calls) == 8:
            self.stop.outer.set()
        return answer
    monkeypatch.setattr(Router, "complete", complete)
    before = [PATCH, SUITE, READ, READ, FINISH, submit(edit("return 2", "return 3")), READ, READ, READ]
    stopped = drive(before, second_pass=True, max_calls=12, max_steps=12)
    assert stopped.run["status"] == "stopped" and stopped.app == APP
    assert (Path(stopped.run["staged_run_dir"]) if stopped.run.get("staged_run_dir")
            else tmp_path / "data/runs" / stopped.run["id"]).joinpath("work/app.py").read_text() == "def value():\n    return 2\n"
    store, script, sent = Store(tmp_path / "data"), iter(turns), []
    prepare(store, stopped.run)

    def transport(base, route, key, body, timeout):
        name, args = next(script)
        sent.append(json.dumps(body, ensure_ascii=False))
        call = {"id": f"r{len(sent)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        return {"usage": {"prompt_tokens": 100, "completion_tokens": 10},
                "choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [call]}}]}
    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    engine.start(stopped.run["project"], stopped.run["id"])
    engine.thread.join(60)
    run = store.get("run", stopped.run["id"])
    engine.close()
    store.close()
    return run, sent, (stopped.root / "app.py").read_text(encoding="utf-8")


def test_a_run_stopped_in_the_second_pass_goes_on_with_the_first_result(drive, tmp_path, monkeypatch):  # noqa: F811
    run, sent, app = stop_and_go_on(drive, tmp_path, monkeypatch, [SUITE, FINISH, READ, FINISH])
    assert run["status"] == "done" and run["verification_status"] == "verified", run["error"]
    assert app == "def value():\n    return 2\n" and len(sent) == 4  # and a new second pass with calls of its own


def test_a_new_task_after_a_stop_is_done_by_the_model(drive, tmp_path, monkeypatch):  # noqa: F811
    def change_goal(store, run):
        store.put("project", {**store.get("project", run["project"]), "goal": "value() returns 5"})
    turns = [submit(edit("return 2", "return 5")), py("import app\nassert app.value() == 5"), SUITE, FINISH, FINISH, FINISH, FINISH]
    run, sent, app = stop_and_go_on(drive, tmp_path, monkeypatch, turns, change_goal)
    assert app.endswith("return 5\n") and "value() returns 5" in sent[0], run["error"]


@pytest.mark.parametrize("state, after", [("running", "ended"), ("pending", "ended"), ("first_kept", "first_kept")])
def test_another_task_or_a_roll_back_ends_an_interrupted_second_pass(state, after):
    run = {"calls": 12, "step": 9, "second_pass": {"state": state, "calls_before": 5, "steps_before": 4}}
    second_pass.forget(run)
    assert run["second_pass"]["state"] == after
    assert run["second_pass"]["calls_before"] == (7 if after == "ended" else 5)  # the run goes on with what the first pass left
    second_pass.forget({})


def test_a_check_that_builds_does_not_lose_the_first_result(drive):  # noqa: F811
    files = {"dist/index.txt": "old\n", "dist/tool.py": "x = 1\n", "make.py": "import pathlib\npathlib.Path('dist/index.txt').write_text('built')\n"}
    second = submit(edit("built", "mine", "dist/index.txt"))
    result = drive([PATCH, SUITE, FINISH, SUITE, FINISH, second, BLOCKED, BLOCKED], files, second_pass=True, commands="{python} make.py")
    assert result.run["status"] == "done" and result.run["changed"] == ["app.py"], result.run["error"]
    assert result.run["second_pass"]["state"] == "first_kept"
    assert (result.root / "dist/index.txt").read_text(encoding="utf-8") == "old\n"


def test_after_the_second_pass_a_run_has_the_calls_that_the_first_one_left():
    run = {"calls": 17, "step": 12, "second_pass": {"state": "running", "calls_before": 10, "steps_before": 9}}
    second_pass.close(run, "first_kept", reason="r")
    assert run["second_pass"] == {"state": "first_kept", "calls_before": 7, "steps_before": 3, "reason": "r"}
