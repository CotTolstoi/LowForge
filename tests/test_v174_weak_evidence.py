"""A passing run is not reported as verified when the change may have hidden or broken the tests behind it."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from router.repl.pytest_digest import FailureGroup, TestDigest
from router.repl.session import Session
from router.repl.verification_state import VerificationState
from router.verification import changed_tests_evidence
from tests.test_v174_run_lifecycle import (  # noqa: F401  (drive is a fixture)
    COMPILE, FINISH, GOOD, PATCH, PYTEST, SUITE, drive, edit, py, submit)

OTHER = "def test_b():\n    assert True\n"
FAILING = {"tests/test_a.py": "from app import value\ndef test_a():\n    assert value() == 3\n", "tests/test_b.py": OTHER}


def write(path, content):
    return {"type": "write", "path": path, "content": content}


def evidence(tmp_path: Path, before: dict[str, str], after: dict[str, str]) -> dict:
    for folder, files in (("root", before), ("work", {**before, **after})):
        for name, text in files.items():
            path = tmp_path / folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    workspace = SimpleNamespace(root=tmp_path / "root", work=tmp_path / "work", before=dict.fromkeys(before))
    return changed_tests_evidence(workspace, sorted(after))


HOOK = ("import pytest\ndef pytest_collection_modifyitems(items):\n"
        "    items[:] = [item for item in items if 'test_a' not in item.name]\n")


@pytest.mark.parametrize("commands", [COMPILE, PYTEST])
@pytest.mark.parametrize("name, content", [
    ("conftest.py", HOOK), ("pytest.ini", "[pytest]\naddopts = --ignore=tests/test_a.py\n")])
def test_filtering_out_a_failing_test_is_not_verification(drive, commands, name, content) -> None:  # noqa: F811
    result = drive([submit(edit("return 1", "return 2"), write(name, content)), SUITE, FINISH, FINISH], FAILING, commands=commands)
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_evidence"]["tests_passed"] == 1
    assert result.run["verification_evidence"]["tests_may_be_hidden"] == [name]
    assert result.run["verification_status"] == "unverified"


def test_a_fixture_in_a_new_conftest_stays_verified_and_is_named(drive) -> None:  # noqa: F811
    fixture = "import pytest\n@pytest.fixture\ndef sample():\n    return 2\n"
    result = drive([submit(edit("return 1", "return 2"), write("conftest.py", fixture)), SUITE, FINISH])
    assert result.run["verification_status"] == "verified"
    assert result.run["verification_evidence"] == {
        "tests_passed": 1, "test_scope": "all", "own_check": "none", "old_tests_passed": 1,
        "test_setup_changed": ["conftest.py"]}


def test_only_skipped_tests_are_not_counted_as_passed(drive) -> None:  # noqa: F811
    skip = "import pytest\n@pytest.mark.skip\ndef test_a():\n    assert False\n"
    result = drive([PATCH, SUITE, submit(verify=True), FINISH], {"tests/test_a.py": skip}, commands=PYTEST)
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_evidence"]["tests_passed"] == 0
    assert result.run["verification_evidence"]["tests_skipped"] == 1


@pytest.mark.parametrize("name, before, after, hidden", [
    ("pyproject.toml", '[project]\nversion = "1"\n', '[project]\nversion = "2"\n', None),
    ("pyproject.toml", '[project]\n', '[project]\n[tool.pytest.ini_options]\nmarkers = ["slow: slow"]\n', False),
    ("pyproject.toml", '[project]\n', '[project]\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', False),
    ("pyproject.toml", '[project]\n', "[project]\n[tool.pytest.ini_options]\naddopts = \"-q -m 'not slow'\"\n", True),
    ("setup.cfg", "[tool:pytest]\naddopts = -q\n", "[tool:pytest]\naddopts = -q\n    --deselect tests/test_a.py::test_x\n", True),
    ("setup.cfg", "[tool:pytest]\ntestpaths = tests\n[flake8]\n", "[tool:pytest]\ntestpaths = tests\n[flake8]\nignore = E1\n", None),
    ("tox.ini", "[testenv]\ncommands = pytest\n", "[testenv]\ncommands = pytest -k fast\n", None),
    ("conftest.py", "collect_ignore = []\n", "collect_ignore = []\nX = 1\n", False),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {"test": "jest", "build": "tsc"}}', None),
    ("package.json", '{"scripts": {"test": "jest"}}', '{"scripts": {"test": "exit 0"}}', True),
    ("package.json", "{}", '{"scripts": {"test": "node --test"}}', False),
    ("jest.config.js", "module.exports = {}\n", "module.exports = {\n  testPathIgnorePatterns: ['a'],\n}\n", True),
])
def test_only_test_settings_that_can_hide_tests_count(tmp_path, name, before, after, hidden) -> None:
    facts = evidence(tmp_path, {"tests/test_a.py": OTHER, name: before}, {name: after})
    assert facts == ({} if hidden is None else
                     {"test_setup_changed": [name], **({"tests_may_be_hidden": [name]} if hidden else {})})


def test_a_project_without_tests_has_nothing_to_hide(tmp_path) -> None:
    facts = evidence(tmp_path, {"app.py": ""}, {"pytest.ini": "[pytest]\ntestpaths = tests\n", "tests/test_a.py": OTHER})
    assert facts == {"test_setup_changed": ["pytest.ini"]}


def test_edited_existing_tests_are_named(tmp_path) -> None:
    facts = evidence(tmp_path, {"tests/test_a.py": OTHER}, {"tests/test_a.py": "", "tests/test_new.py": OTHER})
    assert facts == {"existing_tests_changed": ["tests/test_a.py"]}


@pytest.mark.parametrize("app, wanted, status, cause", [
    ("def value():\n    return 2\n", 1, "unverified", "change"),
    ("def value():\n    return 2\nhelper = 0\n", 1, "unverified", "unknown"),  # the regression check finds it
    ("def value():\n    return 2\nhelper = 1\n", 2, "verified", "unknown"),  # test_b failed before the change too
])
def test_targeted_pass_after_a_failed_full_run(drive, app, wanted, status, cause) -> None:  # noqa: F811
    files = {"app.py": "def value():\n    return 1\nhelper = 1\n", **{f"m{i}.py": "x = 1\n" for i in range(80)},
             "tests/test_b.py": f"from app import helper\ndef test_b():\n    assert helper == {wanted}\n"}
    result = drive([submit(edit("def value():\n    return 1\nhelper = 1\n", app)), SUITE, py("print(lf.test.run(targets=['tests/test_a.py']))"), GOOD, FINISH, FINISH],
                   files)
    assert result.run["status"] == "done", result.run.get("error")
    assert result.run["verification_evidence"]["full_run_failed"]["cause"] == cause
    assert result.run["verification_status"] == status


def test_a_flaky_test_that_passes_again_resolves_the_full_run() -> None:
    def digest(scope, **values):
        return TestDigest(**{**dict(workspace_rev="r", scope=scope, passed=9, failed=0, errors=0, skipped=0, duration_sec=1), **values})

    session = object.__new__(Session)
    session.verification = VerificationState(collected=200)
    group = FailureGroup("AssertionError", "tests/test_b.py:3", "", "tests.test_b::test_b")
    session.verification.record_digest(digest("all", failed=1, failure_groups=[group]))
    assert session.failed_full_run("r") == {"failed": 1, "errors": 0, "cause": "unknown"}
    assert session.failed_full_run("other") is None
    session.verification.record_digest(digest("selected", passed_nodeids=["tests.test_b::test_b"]))
    assert session.failed_full_run("r") is None
