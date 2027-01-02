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


def test_a_change_that_breaks_an_existing_subtest_is_not_verified(drive) -> None:  # noqa: F811
    test = ("import unittest\nfrom app import helper\nclass TestB(unittest.TestCase):\n    def test_b(self):\n"
            "        for i in (0, 1):\n            with self.subTest(i=i):\n                self.assertEqual(helper * i, i)\n")
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], {**FILES, "tests/test_b.py": test})
    assert checks(result) == [["tests/test_b.py::TestB::test_b"]]
    assert result.run["verification_status"] == "unverified"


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


def test_a_run_that_is_stopped_names_the_finished_tests(tmp_path, monkeypatch) -> None:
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
    monkeypatch.setattr(regression, "HANGING", 90)  # not what this test is about; its limit of 5 s is as long
    for limit in (5, 40):  # a busy machine may need much longer to start pytest
        results = regression.Results()
        regression._run(container, "r", ["pkg/test_slow.py"], limit, results)
        if results.failed:
            break
    assert results.passed == {"pkg/test_slow.py::test_a"}
    assert results.failed == {"pkg/test_slow.py::test_b": "pkg/test_slow.py"}
    assert dict(os.environ) == environment


def test_a_passed_subtest_does_not_hide_a_failed_one() -> None:
    """What pytest 9 and pytest-subtests report for unittest's subTest(): every subtest, and then the test itself as passed."""
    def lines(*kinds: str) -> str:
        return "".join(f'["{kind}", "a.py", "::T::test_x"]\n' for kind in kinds)
    results = regression.Results()
    failed = lines("started", "passed", "failed", "passed", "finished")
    results.add(failed)
    assert results.failed == {"a.py::T::test_x": "a.py"}
    results = regression.Results()
    results.add(failed + lines("started", "passed", "passed", "finished"))  # repeated in a writable copy, in the same run
    assert not results.failed and results.passed == {"a.py::T::test_x"}


def test_a_second_run_stopped_after_starting_does_not_erase_a_failure() -> None:
    def lines(*kinds: str) -> str:
        return "".join(f'["{kind}", "a.py", "::test_x"]\n' for kind in kinds)
    results = regression.Results()
    results.add(lines("started", "failed", "finished"))
    results.running.clear()
    results.add(lines("started"))
    assert results.failed == {"a.py::test_x": "a.py"}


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


def test_the_tests_named_like_the_changed_file_run_first(tmp_path) -> None:
    """Every test imports the package, whose __init__ imports everything: the order of the alphabet left the right file out."""
    names = {"pkg/__init__.py": "from .sub_pages import x\nfrom .users import y\n", "pkg/sub_pages.py": "x = 1\n", "pkg/users/__init__.py": "y = 1\n",
             **{f"tests/test_a{i:02}.py": "import pkg\n" for i in range(40)},
             "tests/test_sub_pages.py": "import pkg\n", "tests/test_users.py": "import pkg\n"}
    for name, text in names.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    for changed, first in (("pkg/sub_pages.py", "tests/test_sub_pages.py"), ("pkg/users/__init__.py", "tests/test_users.py")):
        workspace = SimpleNamespace(work=tmp_path, before=names, changes=lambda: [changed])
        found = regression._related_tests(workspace)
        assert found[:3] == [first, "tests/test_a00.py", "tests/test_a01.py"] and len(found) == regression.MAX_RELATED


def test_many_older_failures_do_not_hide_a_broken_test(drive) -> None:  # noqa: F811
    """For example tests that need a network: pytest used to stop after 50 failures, before the broken test."""
    network = "import app, pytest\n@pytest.mark.parametrize('n', range(60))\ndef test_net(n):\n    assert 0\n"
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], {**FILES, "tests/test_a_net.py": network})
    assert checks(result) == [["tests/test_b.py::test_b"]]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_a_changed_script_stays_executable_in_the_original_project(tmp_path) -> None:
    """Otherwise a test that starts the script fails on the original project too, and a broken one goes unnoticed."""
    (tmp_path / "copies").mkdir()
    for name, mode in (("tool", 0o755), ("app.py", 0o644)):
        (tmp_path / name).write_text("x", encoding="utf-8")
        (tmp_path / name).chmod(mode)
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before={"tool": "h", "app.py": "h"}, changes=lambda: ["tool", "app.py"])
    overlays = regression._overlays(workspace, tmp_path / "copies")
    assert overlays["tool"].stat().st_mode & 0o111 and not overlays["app.py"].stat().st_mode & 0o111


def test_what_the_model_left_in_its_sandbox_is_not_blamed_on_the_change(tmp_path, monkeypatch) -> None:
    """A check of the model set a variable, so the test fails in its sandbox, and only there."""
    ran = []

    class Used(Sandbox):
        def request(self, op, code="", **options):
            fresh = self.session != tmp_path
            ran.append((fresh, self.overlays))
            self.answers.insert(0, digest(["tests/test_a.py::x"]) if fresh else digest(failed=["tests/test_a.py::x"]))
            super().request(op, code, **options)

        def __init__(self, *args, overlays=None, **options):
            super().__init__(*args, **options)
            self.overlays = overlays

    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, root=tmp_path, before={"app.py": "h", "tests/test_a.py": "h"}, changes=lambda: ["app.py"])
    session = SimpleNamespace(run_window=None, container=Used(session=tmp_path))
    assert regression.broken_tests(session, workspace, "r") == []
    assert [fresh for fresh, _ in ran] == [False, True, True]
    assert list(ran[1][1]) == ["app.py"] and ran[2][1] == {}  # the original file is shown only in the second run
