"""A change that the model called finished is delivered as unverified, however the loop gives up on it."""
import pytest

from router.repl.session import Session
from test_v174_run_lifecycle import APP, FINISH, PATCH, PYTEST, SUITE, drive, edit, py, submit  # noqa: F401

NO_TESTS = {"tests/test_a.py": ""}
HEAD = "import a_missing_package\n"  # a new import that cannot run in the sandbox
BROKEN = {"tests/test_a.py": "import a_missing_package\n"}
RUN = py("print(lf.test.run(targets=['tests/test_a.py']))")
IMPORTS = submit(edit("return 1", "return 2"), edit("def value", "import a_missing_package\n\n\ndef value"))
SAME = py("print(1)")
BLOCKED = ("submit_actions", {"summary": "c", "actions": [], "finish": False, "verify": False, "blocked": "a package is missing here"})


def write(finish, head=""):
    return submit({"type": "write", "path": "app.py", "content": head + APP.replace("1", "2")}, finish=finish)


@pytest.fixture(autouse=True)
def no_comparison(monkeypatch):
    monkeypatch.setattr(Session, "_older_failures", lambda *_: ("", False))


@pytest.mark.parametrize("steps, files, reason", [
    ([IMPORTS, *[FINISH] * 5], NO_TESTS, "Smoke imports failed"),
    ([IMPORTS, FINISH, BLOCKED, BLOCKED], NO_TESTS, "Smoke imports failed"),
    ([PATCH, *[FINISH] * 5], {}, "to record verification"),  # nothing was ever tested
    ([PATCH, RUN, FINISH, *[SAME] * 7], BROKEN, "Targeted pytest run has failures"),
    ([PATCH, RUN, FINISH, *[submit(edit("no such text", "x"))] * 6], BROKEN, "Targeted pytest run has failures"),
    ([PATCH, RUN, FINISH, write(False), write(False)], BROKEN, "Targeted pytest run has failures"),
    ([PATCH, *[write(True, HEAD)] * 5], NO_TESTS, "Smoke imports failed"),
])
def test_a_refused_finish_is_not_lost(drive, steps, files, reason):  # noqa: F811
    result = drive(steps, files)
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_status"] == "unverified" and not result.run.get("termination_kind")
    assert "return 2" in result.app and result.run["changed"] == ["app.py"]
    assert reason in result.run["verification_evidence"]["finish_refusal"]


@pytest.mark.parametrize("steps", [[PATCH, SUITE, FINISH, BLOCKED, BLOCKED], [PATCH, FINISH, BLOCKED, BLOCKED]])
def test_a_blocker_after_failed_final_checks_delivers_the_change(drive, steps):  # noqa: F811
    result = drive(steps, BROKEN, commands=PYTEST)
    assert result.run["status"] == "done" and "return 2" in result.app and result.left == []
    assert result.run["verification_evidence"]["reported_blocker"] == "a package is missing here"


@pytest.mark.parametrize("steps, kind", [
    ([PATCH, RUN, *[SAME] * 7], "loop_detected"),  # never called finished
    ([PATCH, RUN, FINISH, submit(edit("return 2", "return 3")), *[SAME] * 7], "loop_detected"),  # changed since
    ([PATCH, write(False), write(False)], "no_progress"),
    ([PATCH, FINISH, BLOCKED, BLOCKED], "model_blocker"),  # no test was run or failed
])
def test_an_unfinished_change_is_still_not_delivered(drive, steps, kind):  # noqa: F811
    result = drive(steps, BROKEN if RUN in steps else {})
    assert result.run["termination_kind"] == kind and result.app == APP
    assert result.run["unpublished_changes"] == ["app.py"]


def test_a_provider_failure_after_a_refused_finish_can_still_be_resumed(drive, monkeypatch):  # noqa: F811
    result = drive([PATCH, RUN, FINISH], BROKEN)  # the script ends here, like a provider that fails for good
    assert result.run["status"] == "failed" and result.app == APP


def test_refused_finish_never_publishes_a_changed_protected_test(drive):  # noqa: F811
    corrupt_test = py("from pathlib import Path\nPath('tests/test_a.py').write_text('def test_a(): assert 0\\n', encoding='utf-8')\nprint(1)")
    result = drive([PATCH, corrupt_test, RUN, FINISH, *[SAME] * 7], BROKEN)
    assert result.run["status"] != "done"
    assert "return 1" in result.app
    assert "import a_missing_package" in (result.root / "tests/test_a.py").read_text(encoding="utf-8")


def test_refused_finish_never_publishes_an_unparseable_file(drive, monkeypatch):  # noqa: F811
    from router.repl import edit_apply

    monkeypatch.setattr(edit_apply, "syntax_check", lambda *a, **k: None)
    result = drive([write(True, "def broken(:\n"), *[FINISH] * 6], {"app.py": APP})
    assert result.run["status"] != "done" and "return 1" in result.app


def test_refused_finish_keeps_earlier_verification_evidence(drive, monkeypatch):  # noqa: F811
    from router.store import Store

    real_put, seeded = Store.put, False

    def put_with_evidence(self, kind, record):
        nonlocal seeded
        if kind == "run" and not seeded and record.get("changed"):
            seeded = True
            record["verification_evidence"] = {"own_check_missing": True}
        return real_put(self, kind, record)

    monkeypatch.setattr(Store, "put", put_with_evidence)
    result = drive([PATCH, RUN, FINISH, *[SAME] * 7], BROKEN)
    assert result.run["status"] == "done" and result.run["verification_status"] == "unverified"
    ev = result.run["verification_evidence"]
    assert ev.get("own_check_missing") is True and "Targeted pytest run has failures" in ev.get("finish_refusal", "")
