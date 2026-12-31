"""The comparison with the original project also works for tests that change the folder or write into the project."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from router.repl import regression
from test_v174_run_lifecycle import FINISH, GOOD, drive, edit, py, submit  # noqa: F401
from test_v179_regression_check import BREAK, FILES, SELECTED, checks

MOVES = "import os\nfrom app import helper\nos.chdir(os.path.dirname(os.path.abspath(__file__)))\ndef test_b():\n    assert helper == 1\n"


def test_a_broken_test_that_changes_the_folder_is_found(drive) -> None:  # noqa: F811
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], {**FILES, "tests/test_b.py": MOVES})
    assert checks(result) == [["tests/test_b.py::test_b"]]
    assert result.run["verification_status"] == "unverified"


def test_results_are_named_from_the_folder_the_run_began_in(tmp_path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_m.py").write_text(
        "import os\nos.chdir(os.path.dirname(os.path.abspath(__file__)))\ndef test_x():\n    assert 0\n", encoding="utf-8")
    (tmp_path / "lf_result_writer.py").write_text(regression.PLUGIN, encoding="utf-8")
    record = tmp_path / "results.jsonl"
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "lf_result_writer", "tests"], cwd=tmp_path, capture_output=True,
                   env={**os.environ, "LF_RESULTS": str(record), "PYTHONPATH": str(tmp_path)}, timeout=60)
    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert ["failed", "tests/test_m.py", "::test_x"] in rows
    assert {row[1] for row in rows} == {"tests/test_m.py"}


def test_the_original_project_starts_in_a_copy_when_the_tests_need_one(tmp_path, monkeypatch) -> None:
    class Container:
        def __init__(self, workspace, skills, session, image, overlays=None):
            self.workspace, self.skills, self.session, self.image = workspace, skills, Path(session), image
            self.artifacts = self.session / "artifacts"
            self.artifacts.mkdir(parents=True, exist_ok=True)

        start = close = release_sockets = lambda self: None

    seen = []
    monkeypatch.setattr(regression, "_overlays", lambda *_: {})
    monkeypatch.setattr(regression, "_run", lambda container, revision, files, limit, results, copied=False: seen.append(copied))
    session = SimpleNamespace(container=Container(tmp_path, None, tmp_path / "s", "image"))
    regression._run_before(session, None, "r", ["test_a.py"], 20, regression.Results())
    (session.container.artifacts / "tests-write-into-project").touch()
    regression._run_before(session, None, "r", ["test_a.py"], 20, regression.Results())
    assert seen == [False, True]


def test_the_mark_reaches_the_test_tool(tmp_path) -> None:
    from router.repl.blob_store import BlobStore
    from router.repl.test_tools import TestTools

    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    run = tmp_path / "run"
    run.mkdir()
    tools, folders = TestTools(tmp_path / "project", run, BlobStore(run / "blobs")), []
    real = tools._start
    tools._start = lambda args, timeout, folder, **rest: folders.append(folder) or real(args, timeout, folder, **rest)
    lf = SimpleNamespace(test=SimpleNamespace(run_dir=run, run=lambda targets, maxfail, timeout: tools._run(targets, None, maxfail, timeout, "r", "t")),
                         blobs=tools.blobs)
    exec(regression.RUN.format(name="regression-x", plugin=regression.PLUGIN, files=["test_a.py"], limit=60, options="", only="", copied=True), {"lf": lf})
    assert len(folders) == 1 and folders[0] != tmp_path / "project"


DOCUMENTED = 'def value():\n    """\n    >>> helper\n    1\n    """\n    return 1\nhelper = 1\n'


def test_a_broken_example_counts_when_the_project_tests_its_documentation(drive) -> None:  # noqa: F811
    files = {**FILES, "app.py": DOCUMENTED, "tests/test_b.py": "def test_c():\n    pass\n"}
    settings = {"pytest.ini": "[pytest]\naddopts = --doctest-modules\n"}
    result = drive([BREAK, SELECTED, GOOD, FINISH, FINISH], {**files, **settings})
    assert checks(result) == [["app.py::app.value"]]
    assert result.run["verification_status"] == "unverified"


def test_examples_are_left_alone_in_other_projects(tmp_path) -> None:
    before = {}
    for name, text in {"app.py": DOCUMENTED, "plain.py": "x = 1\n", "sub/pyproject.toml": "[tool.pytest.ini_options]\naddopts = '--doctest-modules'\n",
                       "sub/lib/doc.py": DOCUMENTED, "sub/lib/plain.py": "x = 1\n", "sub/tests/test_doc.py": DOCUMENTED}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
        before[name] = "hash"
    (tmp_path / "sub" / "lib" / "new.py").write_text(DOCUMENTED, encoding="utf-8")
    workspace = SimpleNamespace(work=tmp_path, before=before, changes=lambda: [*before, "sub/lib/new.py", "sub/lib/gone.py"])
    assert regression._documented(workspace) == ["sub/lib/doc.py"]
