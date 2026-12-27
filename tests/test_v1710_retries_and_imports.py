"""Different reply failures in a row, and changed modules that need a package which is not installed here."""
from __future__ import annotations

import pytest

from router.repl.blob_store import BlobStore
from router.repl.test_tools import TestTools

from tests.test_v1710_cut_replies import DONE, READ, call, cut, run

BROKEN = call("submit_actions")
BROKEN["message"]["tool_calls"][0]["function"]["arguments"] = '{"summary": "Fix add", "actions": [{"type": "edit" "path"'


def test_a_typo_after_two_cut_replies_does_not_end_the_run(tmp_path, monkeypatch):
    report, seen = run(tmp_path, monkeypatch, [READ, cut("A"), cut("B"), BROKEN, *DONE])
    assert report["status"] == "complete" and len(seen) == 7


@pytest.mark.parametrize("replies, requests", [
    ([cut("A")], 3),
    ([BROKEN, cut("A"), BROKEN, cut("A"), BROKEN], 5),
])
def test_repeated_failures_still_end_the_run(tmp_path, monkeypatch, replies, requests):
    report, seen = run(tmp_path, monkeypatch, replies)
    assert report["status"] != "complete" and len(seen) == requests


def tools(tmp_path, code: str, project: str = "") -> TestTools:
    root, folder = tmp_path / "project", tmp_path / "run"
    root.mkdir()
    folder.mkdir()
    (root / "module.py").write_text(code, encoding="utf-8")
    (root / "pyproject.toml").write_text(project, encoding="utf-8")
    return TestTools(root, folder, BlobStore(folder / "blobs"))


def test_a_declared_package_that_is_not_installed_is_not_the_fault_of_the_change(tmp_path):
    project = '[project.optional-dependencies]\nspark = ["lf-missing.package>=3"]\n'
    assert tools(tmp_path, "import lf_missing_package\n", project).smoke_imports(["module.py"]) == ["module"]


@pytest.mark.parametrize("code, project, reason", [
    ("import lf_missing_package\n", '[project]\ndependencies = ["lf-missing-package-extra"]\n', "No module named 'lf_missing_package'"),
    ("import module.other\n", 'name = "module"\n', "'module' is not a package"),
    ("raise ValueError('bad table')\n", "", "bad table"),
])
def test_other_import_errors_fail_and_name_the_reason(tmp_path, code, project, reason):
    with pytest.raises(RuntimeError, match=reason):
        tools(tmp_path, code, project).smoke_imports(["module.py"])
