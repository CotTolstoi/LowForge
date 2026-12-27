"""Find existing tests that a change broke: they fail now and pass on the original project. Costs no model tokens."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import time
import warnings
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from .repo_index import ImportGraph

TIME_LIMIT = 20  # seconds for the tests of the change; 60 found nothing more on 26 saved solutions
REPEAT_EXTRA = 10  # the failed files are repeated with more time, so that a slower second run still reaches the same tests
MAX_FILES = 20
MAX_RELATED = 30  # with 100 files, large projects spent all of the time on loading them
MAX_SOURCES = 6000  # reading the imports of a larger project takes too long
MAX_RECORD = 64 * 1024 * 1024

# Writes every result at once, so a run that is stopped at its time limit still names the finished tests.
PLUGIN = '''import json, os
_out = open(os.environ["LF_RESULTS"], "a", buffering=1, encoding="utf-8")
_root = [os.getcwd()]
def pytest_configure(config):
    _root[0] = str(config.rootpath)
def _write(kind, nodeid):
    name, sep, test = nodeid.partition("::")
    try:
        name = os.path.relpath(os.path.join(_root[0], name)).replace(os.sep, "/")
    except ValueError:
        pass
    _out.write(json.dumps([kind, name, sep + test]) + "\\n")
def pytest_runtest_logreport(report):
    if report.failed:
        _write("failed", report.nodeid)
    elif report.passed and report.when == "call":
        _write("passed", report.nodeid)
def pytest_collectreport(report):
    if report.failed:
        _write("failed", report.nodeid)
'''

RUN = '''import os as _lf_os
_lf_old = dict(_lf_os.environ)
_lf_dir = _lf_os.path.join(str(lf.test.run_dir), {name!r})
_lf_os.makedirs(_lf_dir, exist_ok=True)
with open(_lf_os.path.join(_lf_dir, "lf_result_writer.py"), "w", encoding="utf-8") as _lf_file:
    _lf_file.write({plugin!r})
_lf_os.environ["LF_RESULTS"] = _lf_os.path.join(_lf_dir, "results.jsonl")
_lf_os.environ["PYTHONPATH"] = _lf_os.pathsep.join(filter(None, [_lf_old.get("PYTHONPATH"), _lf_dir]))
_lf_os.environ["PYTEST_ADDOPTS"] = (_lf_old.get("PYTEST_ADDOPTS", "") + " -p lf_result_writer --continue-on-collection-errors" + {options!r}).strip()
try:
    lf.test.run(targets={files!r}, maxfail=50, timeout={limit})
finally:
    for _lf_key in ("LF_RESULTS", "PYTHONPATH", "PYTEST_ADDOPTS"):
        _lf_os.environ.pop(_lf_key, None)
        if _lf_key in _lf_old:
            _lf_os.environ[_lf_key] = _lf_old[_lf_key]
'''


# For projects that turn warnings into errors: a newer library then stops every test file here, with or without the change.
KEEP_WARNINGS = " -W default -o filterwarnings=default"


def enabled() -> bool:
    return os.environ.get("LOWFORGE_REGRESSION_CHECK", "1").strip().lower() not in ("0", "false", "off", "no")


@dataclass
class Results:
    passed: set[str] = field(default_factory=set)
    failed: dict[str, str] = field(default_factory=dict)  # test id -> its file
    options: str = ""  # more pytest options for these runs

    def add(self, lines: str) -> None:
        for line in lines.splitlines():
            try:
                kind, name, test = json.loads(line)
            except (TypeError, ValueError):
                continue  # The last line may be cut off.
            if isinstance(name, str) and isinstance(test, str):
                if kind == "passed":
                    self.passed.add(name + test)
                    self.failed.pop(name + test, None)  # The tests were repeated in a writable copy of the project.
                elif kind == "failed":
                    self.failed[name + test] = name


def _read(path: Path) -> str:
    """Read a file written by the sandbox without following a link out of it."""
    try:
        handle = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return ""
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        return ""
    with os.fdopen(handle, "rb") as file:
        return file.read(MAX_RECORD).decode("utf-8", "replace")


def _run(container: Any, revision: str, files: list[str] | None, limit: int, results: Results) -> float:
    """Run tests in a sandbox without telling the model or the verification state. Returns the seconds it took."""
    began, name = time.monotonic(), "regression-" + uuid4().hex
    container.request("exec", code=RUN.format(name=name, plugin=PLUGIN, files=files, limit=limit,
                                               options=results.options),
                      workspace_rev=revision, timeout_sec=limit + 30)
    if not (container.artifacts / name).is_symlink():
        results.add(_read(container.artifacts / name / "results.jsonl"))
    return time.monotonic() - began


def _related_tests(workspace: Any) -> list[str]:
    """Existing test files that import the changed code, the most direct ones first."""
    if sum(name.endswith(".py") for name in workspace.before) > MAX_SOURCES:
        return []
    changed = [name for name in workspace.changes() if name.endswith(".py")]
    if not changed:
        return []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # e.g. invalid escape sequences in the project's own code
        tests = ImportGraph(Path(workspace.work)).dependent_tests(changed, nearest_first=True)
    return [name for name in tests if name in workspace.before
            and (name.rsplit("/", 1)[-1].startswith("test") or name.endswith("_test.py"))][:MAX_RELATED]


def _project(workspace: Any, related: list[str]) -> str:
    """Folder of the changed project in a monorepo ("libs/core/"), or "" for the whole workspace.

    Tests of several projects usually cannot run together: their "tests" packages have the same name.
    """
    found: Counter[str] = Counter()
    for name in workspace.changes():
        if name.endswith(".py"):
            folders = [folder.as_posix() for folder in PurePosixPath(name).parents]
            found[next((folder for folder in folders if any(
                (Path(workspace.work) / folder / mark).is_file() for mark in ("pyproject.toml", "setup.py"))), ".")] += 1
    folder = found.most_common(1)[0][0] if found else "."
    return folder + "/" if folder != "." and any(name.startswith(folder + "/") for name in related) else ""


def _overlays(workspace: Any, folder: Path) -> dict[str, Path] | None:
    """Original contents of the changed files, and empty files in place of the added ones."""
    result = {}
    for index, name in enumerate(workspace.changes()):
        if not (Path(workspace.work) / name).is_file():
            return None  # A deleted file cannot be put back into the read-only project folder.
        copy = folder / str(index)
        copy.write_bytes((Path(workspace.root) / name).read_bytes() if name in workspace.before else b"")
        copy.chmod(0o644)
        result[name] = copy
    return result


def broken_tests(session: Any, workspace: Any, revision: str) -> list[str] | None:
    """Ids of existing tests broken by the change; None when nothing could be compared."""
    limit = TIME_LIMIT
    if window := getattr(session, "run_window", None):
        started, total = window
        limit = min(limit, int((started + total - time.monotonic()) / 6))
    if limit < 10 or (Path(workspace.work) / "tests" / "runtests.py").is_file():
        return None  # Django's own test runner does not load the pytest plugin that writes the results.
    now = Results()
    related = _related_tests(workspace)
    project = _project(workspace, related)
    related = [name for name in related if name.startswith(project)]
    everything = [project] if project else None
    left = limit - _run(session.container, revision, related or everything, limit, now)
    if now.failed and not now.passed and not any("::" in test for test in now.failed) and left >= 5:  # no file could be loaded
        now = Results(options=KEEP_WARNINGS)
        left -= _run(session.container, revision, related or everything, int(left), now)
    if related and left >= 10:
        _run(session.container, revision, everything, int(left), now)
    files = list(dict.fromkeys(name for name in now.failed.values() if name in workspace.before))[:MAX_FILES]
    if not files:
        return [] if now.passed else None
    before = Results(options=now.options)
    with tempfile.TemporaryDirectory(dir=session.container.session, prefix="baseline-") as name:
        folder = Path(name)
        folder.chmod(0o755)
        overlays = _overlays(workspace, folder)
        if overlays is None:
            return None
        baseline = type(session.container)(session.container.workspace, session.container.skills, folder / "run",
                                           session.container.image, overlays=overlays)
        try:
            baseline.start()
            _run(baseline, revision, files, limit + REPEAT_EXTRA, before)
        finally:
            try:
                baseline.close()
            finally:
                baseline.release_sockets()

    def used_to_pass(test: str) -> bool:
        # A test file that can no longer be imported is reported by its name alone.
        return test not in before.failed and (
            test in before.passed or "::" not in test and any(item.startswith(test + "::") for item in before.passed))

    suspects = {test: name for test, name in now.failed.items() if name in files and used_to_pass(test)}
    if not suspects:
        return [] if before.passed or now.passed else None
    # Run them once more in the same way as on the original project: a flaky or order-dependent test proves nothing.
    again = Results(options=now.options)
    _run(session.container, revision, list(dict.fromkeys(suspects.values())), limit + REPEAT_EXTRA, again)
    if not (again.passed or again.failed):
        return None
    return sorted(suspects.keys() & again.failed.keys())
