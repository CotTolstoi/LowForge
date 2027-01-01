"""Tests that write into the project folder run in a temporary copy, because the sandbox keeps the project read-only."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from router.repl import test_tools
from router.repl.blob_store import BlobStore
from router.repl.regression import Results

CONFTEST = '''import os, pathlib, pytest
@pytest.fixture(scope="session", autouse=True)
def work_folder():
    # Stands for the read-only mount of the sandbox.
    if os.path.realpath(os.getcwd()) == {root!r}:
        raise OSError(30, "Read-only file system", "work")
    pathlib.Path("work").mkdir()
'''


def make(tmp_path: Path, test: str = "def test_value():\n    from pkg import VALUE\n    assert VALUE == 2\n", src: bool = False):
    root, run = tmp_path / "project", tmp_path / "run"
    package = (root / "src" if src else root) / "pkg"
    package.mkdir(parents=True)
    run.mkdir()
    (package / "__init__.py").write_text("VALUE = 2\n", encoding="utf-8")
    (root / "conftest.py").write_text(CONFTEST.format(root=os.path.realpath(root)), encoding="utf-8")
    (root / "test_pkg.py").write_text(test, encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    return test_tools.TestTools(root, run, BlobStore(run / "blobs")), root, run


@pytest.mark.parametrize("src", [False, True])
def test_the_tests_pass_in_a_copy_and_the_project_stays_untouched(tmp_path, src):
    tools, root, run = make(tmp_path, src=src)
    before = sorted(path for path in root.rglob("*"))
    digest = tools._run(["test_pkg.py"], None, 5, 60, "rev", "t1")
    assert (digest.passed, digest.failed, digest.errors) == (1, 0, 0)
    assert "temporary copy" in tools.blobs.slice(digest.full_log_blob_id)
    assert sorted(path for path in root.rglob("*")) == before
    assert not list(run.glob("project-*"))


def test_the_next_run_goes_straight_to_the_copy(tmp_path, monkeypatch):
    tools, root, _ = make(tmp_path)
    folders, real = [], tools._start
    monkeypatch.setattr(tools, "_start", lambda args, timeout, folder, **rest: folders.append(folder) or real(args, timeout, folder, **rest))
    tools._run(["test_pkg.py"], None, 5, 60, "rev", "t1")
    tools._run(["test_pkg.py"], None, 5, 60, "rev", "t2")
    assert [folder == root for folder in folders] == [True, False, False]


def test_a_real_failure_in_the_copy_is_still_a_failure(tmp_path):
    tools, _, _ = make(tmp_path, "def test_value():\n    from pkg import VALUE\n    assert VALUE == 3\n")
    digest = tools._run(["test_pkg.py"], None, 5, 60, "rev", "t1")
    assert (digest.passed, digest.failed) == (0, 1)
    assert digest.failure_groups[0].location.startswith("test_pkg.py")


def test_the_time_limit_does_not_discard_what_passed_in_the_copy(tmp_path):
    slow = "import time\ndef test_value(): pass\ndef test_other(): assert 0\ndef test_slow(): time.sleep(99)\n"
    tools, _, _ = make(tmp_path, slow)
    digest = tools._run(["test_pkg.py"], None, 5, 20, "rev", "t1")
    assert (digest.passed, digest.failed) == (1, 1) and "Until then 1 passed and 1 failed" in digest.filtered_log
    assert "Run them again" not in digest.filtered_log


def test_a_copy_that_did_not_get_further_is_not_used(tmp_path):
    tools, _, _ = make(tmp_path, "import time\ndef test_value(): time.sleep(99)\n")
    digest = tools._run(["test_pkg.py"], None, 5, 15, "rev", "t1")
    assert digest.passed == 0 and digest.only_missing_files and "the next run starts in one" in digest.filtered_log


def test_a_project_that_is_too_large_is_not_copied(tmp_path, monkeypatch):
    tools, _, run = make(tmp_path)
    monkeypatch.setattr(test_tools, "MAX_COPY_FILES", 1)
    for turn in ("t1", "t2"):
        digest = tools._run(["test_pkg.py"], None, 5, 60, "rev", turn)
        assert (digest.passed, digest.errors) == (0, 1)
    assert not list(run.glob("project-*"))


def test_other_failures_do_not_make_a_copy(tmp_path, monkeypatch):
    tools, root, _ = make(tmp_path, "def test_value():\n    assert False\n")
    (root / "conftest.py").unlink()
    monkeypatch.setattr(tools, "_copy_workspace", lambda target: pytest.fail("no copy is needed"))
    assert tools._run(["test_pkg.py"], None, 5, 60, "rev", "t1").failed == 1


def test_the_regression_check_uses_the_result_from_the_copy():
    results = Results()
    results.add('["failed", "test_a.py", "::test_x"]\n["failed", "test_a.py", "::test_y"]\n["passed", "test_a.py", "::test_x"]\n')
    assert results.passed == {"test_a.py::test_x"} and list(results.failed) == ["test_a.py::test_y"]
