"""Before a run is reported as verified, LowForge compares the project's tests with the original project."""
from __future__ import annotations

import json
import os
import re
import time
from types import SimpleNamespace

import pytest

from router.repl import regression
from router.repl.blob_store import BlobStore
from router.repl.test_tools import TestTools
from test_v174_run_lifecycle import FINISH, GOOD, PATCH, SUITE, TEST_A, drive, edit, py, submit  # noqa: F401

HELPER = "def value():\n    return 1\nhelper = 1\n"
FILES = {"app.py": HELPER, **{f"m{i}.py": "x = 1\n" for i in range(80)},
         "tests/test_b.py": "from app import helper\ndef test_b():\n    assert helper == 1\ndef test_c():\n    pass\n"}
BREAK = submit(edit("return 1\nhelper = 1", "return 2\nhelper = 0"))
SELECTED = py("print(lf.test.run(targets=['tests/test_a.py']))")


def checks(result) -> list:
    return [event["broken"] for event in result.run["repl_completion_events"] if event["event"] == "regression_check"]


def test_a_change_that_breaks_an_existing_test_is_not_verified(drive) -> None:  # noqa: F811
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], FILES)
    assert "tests/test_b.py::test_b" in result.requests[4] and "Regression check" in result.requests[4]
    assert result.run["status"] == "done" and result.left == []
    assert result.run["verification_status"] == "unverified"
    assert result.run["verification_evidence"]["broken_tests"] == ["tests/test_b.py::test_b"]


def test_a_repaired_change_is_verified(drive) -> None:  # noqa: F811
    result = drive([BREAK, SELECTED, GOOD, FINISH, submit(edit("helper = 0", "helper = 1")), SELECTED, GOOD, FINISH], FILES)
    assert checks(result) == [["tests/test_b.py::test_b"], []]
    assert result.run["verification_status"] == "verified" and result.left == []
    assert "broken_tests" not in result.run["verification_evidence"]


def test_a_test_file_that_cannot_be_imported_any_more_counts(drive) -> None:  # noqa: F811
    result = drive([submit(edit("return 1\nhelper = 1", "return 2")), SELECTED, GOOD, FINISH, FINISH], FILES)
    assert checks(result) == [["tests/test_b.py"]]
    assert result.run["verification_status"] == "unverified"


def test_older_failures_and_new_failing_tests_do_not_count(drive) -> None:  # noqa: F811
    files = {**FILES, "tests/test_old.py": "def test_old():\n    assert 0\n"}
    new = {"type": "write", "path": "tests/test_new.py", "content": "def test_new():\n    assert 0\n"}
    result = drive([submit(edit("return 1", "return 2"), new), SELECTED, GOOD, FINISH], files)
    assert checks(result) == [[]]
    assert result.run["verification_status"] == "verified" and result.left == []


def test_the_check_can_be_switched_off(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("LOWFORGE_REGRESSION_CHECK", "0")
    result = drive([BREAK, SELECTED, GOOD, FINISH], FILES)
    assert checks(result) == [] and result.run["verification_status"] == "verified"


def test_a_failure_of_the_check_itself_does_not_cost_the_run(drive, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(regression, "_overlays", lambda *_: 1 / 0)
    result = drive([BREAK, SELECTED, GOOD, FINISH], FILES)
    assert checks(result) == [None]
    assert result.run["status"] == "done" and result.run["verification_status"] == "verified"


def test_a_project_with_an_unimportable_test_file_is_compared_too(drive) -> None:  # noqa: F811
    files = {**FILES, "tests/test_env.py": "import a_package_that_is_not_installed\n"}
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], files)
    assert checks(result) == [["tests/test_b.py::test_b"]]


def test_warnings_that_stop_every_test_file_do_not_hide_a_broken_one(drive) -> None:  # noqa: F811
    """The project turns warnings into errors, and a library installed here warns on import."""
    files = {**FILES, "pytest.ini": "[pytest]\nfilterwarnings = error\n",
             "library.py": "import warnings\nwarnings.warn('old', DeprecationWarning)\n",
             "tests/test_b.py": "import library\nfrom app import helper\ndef test_b():\n    assert helper == 1\ndef test_c():\n    pass\n",
             "tests/test_a.py": "import library\n" + TEST_A}
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], files)
    assert checks(result) == [["tests/test_b.py::test_b"]]


def test_a_run_that_is_stopped_names_the_finished_tests(tmp_path) -> None:
    """The slow test also refuses to stop, so the results must not depend on a clean end of pytest."""
    work, run_dir = tmp_path / "w", tmp_path / "run"
    (work / "pkg").mkdir(parents=True)
    run_dir.mkdir()
    (work / "pkg" / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")  # so pytest names the tests relative to pkg
    (work / "pkg" / "test_slow.py").write_text(
        "import signal, time\ndef test_a():\n    pass\ndef test_b():\n    assert 0\ndef test_c():\n"
        "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n    time.sleep(90)\n", encoding="utf-8")
    tools = TestTools(work, run_dir, BlobStore(tmp_path / "blobs.db"))
    environment = dict(os.environ)
    container = SimpleNamespace(artifacts=run_dir, request=lambda op, code, **_: exec(code, {"lf": SimpleNamespace(test=tools)}))
    for limit in (5, 40):  # a busy machine may need much longer to start pytest
        results = regression.Results()
        regression._run(container, "r", ["pkg/test_slow.py"], limit, results)
        if results.failed:
            break
    assert results.passed == {"pkg/test_slow.py::test_a"}
    assert results.failed == {"pkg/test_slow.py::test_b": "pkg/test_slow.py"}
    assert dict(os.environ) == environment


def test_results_written_by_the_sandbox_are_read_with_care(tmp_path) -> None:
    results = regression.Results()
    results.add('["passed", "a.py", "::x"]\n[1, 2]\n{}\n["failed", 3, "::y"]\n["failed", "b.py", ""]\n["passed", "c')
    assert results.passed == {"a.py::x"} and results.failed == {"b.py": "b.py"}
    assert regression._read(tmp_path / "missing") == "" and regression._read(tmp_path) == ""
    if os.name == "posix":
        (tmp_path / "secret").write_text("x", encoding="utf-8")
        (tmp_path / "link").symlink_to(tmp_path / "secret")
        os.mkfifo(tmp_path / "pipe")
        assert regression._read(tmp_path / "link") == "" and regression._read(tmp_path / "pipe") == ""


class Sandbox:
    """Writes prepared results: the sandbox of the run first, then the one with the original project."""

    answers: list = []

    def __init__(self, workspace="w", skills="s", session=None, image="i", overlays=None):
        self.workspace, self.skills, self.session, self.image = workspace, skills, session, image
        self.artifacts = session / "artifacts"

    def request(self, op, code="", **options):
        answer = self.answers.pop(0)
        if answer is not None:
            folder = self.artifacts / re.search(r"regression-[0-9a-f]+", code)[0]
            folder.mkdir(parents=True)
            (folder / "results.jsonl").write_text("\n".join(answer), encoding="utf-8")

    start = close = release_sockets = lambda self: None


def digest(passed=(), failed=()):
    return [json.dumps([kind, *re.fullmatch(r"([^:]+)(.*)", test).groups()])
            for kind, tests in (("passed", passed), ("failed", failed)) for test in tests]


@pytest.mark.parametrize("answers, expected", [
    ([digest(["tests/test_a.py::x"])], []),
    ([digest(failed=["tests/test_a.py::x"]), digest(["tests/test_a.py::x"]), digest(["tests/test_a.py::x"])], []),  # flaky
    ([digest(failed=["tests/test_a.py::x"]), digest(["tests/test_a.py::x"]), digest(failed=["tests/test_a.py::x"])], ["tests/test_a.py::x"]),
    ([digest()], None),  # the suite did not run
    ([None], None),
    ([digest(failed=["tests/test_a.py::x"]), digest(failed=["tests/test_a.py::x"])], None),  # no test works here at all
    ([digest(["tests/test_a.py::y"], ["tests/test_a.py::x"]), digest(["tests/test_a.py::y"], ["tests/test_a.py::x"])], []),
    ([digest(failed=["tests/test_a.py::x"]), None], None),
])
def test_only_repeatable_differences_count(tmp_path, monkeypatch, answers, expected) -> None:
    monkeypatch.setattr(Sandbox, "answers", list(answers))
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before={"app.py": "h", "tests/test_a.py": "h"}, changes=lambda: ["app.py"])
    session = SimpleNamespace(run_window=None, container=Sandbox(session=tmp_path))
    assert regression.broken_tests(session, workspace, "r") == expected
    session.run_window = (time.monotonic(), 30)
    assert regression.broken_tests(session, workspace, "r") is None  # too little time is left


def test_related_tests_run_first_and_all_tests_only_if_time_is_left(tmp_path, monkeypatch) -> None:
    ran, clock = [], [0.0]
    monkeypatch.setattr(regression, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    class Recorder(Sandbox):
        def request(self, op, **options):
            ran.append(re.search(r"targets=(.*?), maxfail", options["code"])[1])
            clock[0] += 5
            return super().request(op, **options)

    names = {"app.py": "", "user.py": "import app\n", "tests/test_a_far.py": "import user\n",
             "tests/test_near.py": "import app\n", "tests/test_other.py": ""}
    for name, text in names.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before=dict.fromkeys(names, "h"), changes=lambda: ["app.py"])
    session = SimpleNamespace(run_window=None, container=Recorder(session=tmp_path))
    monkeypatch.setattr(Sandbox, "answers", [digest(["tests/test_near.py::x"]), digest(["tests/test_other.py::x"])])
    assert regression.broken_tests(session, workspace, "r") == []
    assert ran == ["['tests/test_near.py', 'tests/test_a_far.py']", "None"]
    ran.clear()
    monkeypatch.setattr(regression, "TIME_LIMIT", 14)  # nine seconds are left after the related tests
    monkeypatch.setattr(Sandbox, "answers", [digest(["tests/test_near.py::x"])])
    assert regression.broken_tests(session, workspace, "r") == [] and len(ran) == 1


def test_tests_of_a_monorepo_project_are_found(tmp_path) -> None:
    names = {"libs/core/pkg/__init__.py": "", "libs/core/pkg/sub/__init__.py": "", "libs/core/pkg/sub/mod.py": "",
             "libs/core/tests/__init__.py": "", "libs/core/tests/test_mod.py": "from pkg.sub.mod import x\n",
             "libs/other/tests/test_mod2.py": "import json\n"}
    for name, text in names.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, before=names, changes=lambda: ["libs/core/pkg/sub/mod.py"])
    assert regression._related_tests(workspace) == ["libs/core/tests/test_mod.py"]


def test_only_the_changed_project_of_a_monorepo_is_tested(tmp_path, monkeypatch) -> None:
    names = {"libs/core/pyproject.toml": "", "libs/core/pkg/__init__.py": "", "libs/core/pkg/mod.py": "",
             "libs/core/tests/test_mod.py": "from pkg.mod import x\n",
             "libs/other/pyproject.toml": "", "libs/other/tests/test_mod2.py": "from pkg.mod import x\n"}
    for name, text in names.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    ran = []
    monkeypatch.setattr(regression, "_run", lambda container, revision, files, limit, results: ran.append(files) or 0)
    workspace = SimpleNamespace(work=tmp_path, before=names, changes=lambda: ["libs/core/pkg/mod.py"])
    session = SimpleNamespace(run_window=None, container=None)
    assert regression.broken_tests(session, workspace, "r") is None  # nothing ran
    assert ran == [["libs/core/tests/test_mod.py"], ["libs/core/"]]
    (tmp_path / "libs/core/pyproject.toml").unlink()  # an ordinary project: all tests may run together
    assert regression.broken_tests(session, workspace, "r") is None
    assert ran[2:] == [["libs/core/tests/test_mod.py", "libs/other/tests/test_mod2.py"], None]


def test_changed_files_are_shown_with_their_original_contents(tmp_path) -> None:
    for folder, text in (("root", "old"), ("work", "new")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.py").write_text(text, encoding="utf-8")
    (tmp_path / "work" / "added.py").write_text("new", encoding="utf-8")
    (tmp_path / "copies").mkdir()
    (tmp_path / "work" / "new" / "sub").mkdir(parents=True)
    (tmp_path / "work" / "new" / "sub" / "mod.py").write_text("new", encoding="utf-8")
    (tmp_path / "root" / "deleted.py").write_text("gone", encoding="utf-8")
    names = ["a.py"]
    workspace = SimpleNamespace(work=tmp_path / "work", root=tmp_path / "root", before={"a.py": "h", "deleted.py": "h"},
                                changes=lambda: names)
    overlays = regression._overlays(workspace, tmp_path / "copies")
    assert {name: path.read_text(encoding="utf-8") for name, path in overlays.items()} == {"a.py": "old"}
    names += ["added.py", "deleted.py", "new/sub/mod.py"]
    assert regression._overlays(workspace, tmp_path / "copies") is None
    copy = regression._original_copy(workspace, tmp_path / "copies")
    assert {path.name: path.read_text(encoding="utf-8") for path in copy.iterdir()} == {"a.py": "old", "deleted.py": "gone"}
    assert (tmp_path / "work" / "a.py").read_text(encoding="utf-8") == "new"
