"""Find existing tests that a change broke: they fail now and pass on the original project. Costs no model tokens."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import time
import warnings
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from .repo_index import ImportGraph
from .verification_state import _is_test_file, _test_file_from_nodeid

TIME_LIMIT = 20  # seconds for the tests of the change; 60 found nothing more on 26 saved solutions
SEEN_LIMIT = 15  # seconds more for files that already failed in the model's own runs and were not reached
REPEAT_EXTRA = 10  # the failed files are repeated with more time, so that a slower second run still reaches the same tests
HANGING = 5  # seconds without a result after which a stopped test counts as failed
MAX_FILES = 20
MAX_LEFT_OUT = 20  # tests that the model excluded by name and that are compared on their own
MAX_OLDER_RUNS = 3  # how often one run may ask whether failed tests also failed before the change
MAX_RELATED = 30  # with 100 files, large projects spent all of the time on loading them
MAX_DOCUMENTED = 8  # changed source files whose examples are run, in projects that test their documentation
MAX_SOURCES = 6000  # reading the imports of a larger project takes too long
MAX_RECORD = 64 * 1024 * 1024

# Writes every result at once, so a run that is stopped at its time limit still names the finished tests.
PLUGIN = '''import json, os
_out = open(os.environ["LF_RESULTS"], "a", buffering=1, encoding="utf-8")
_start = os.getcwd()  # a test may change the folder later
_root = [_start]
_collect_failed = [False]
def pytest_configure(config):
    _root[0] = str(config.rootpath)
    config.option.maxfail = 0  # many older failures must not keep the run from reaching a new one
def _write(kind, nodeid):
    name, sep, test = nodeid.partition("::")
    try:
        name = os.path.relpath(os.path.join(_root[0], name), _start).replace(os.sep, "/")
    except ValueError:
        pass
    _out.write(json.dumps([kind, name, sep + test]) + "\\n")
def pytest_runtest_logstart(nodeid, location):
    _write("started", nodeid)
def pytest_runtest_logfinish(nodeid, location):
    _write("finished", nodeid)
def pytest_runtest_logreport(report):
    if report.failed:
        _write("failed", report.nodeid)
    elif report.passed and report.when == "call":
        _write("passed", report.nodeid)
def pytest_collectreport(report):
    if report.failed:
        _collect_failed[0] = True
        _write("failed", report.nodeid)
def pytest_sessionfinish(session, exitstatus):
    if exitstatus in (0, 1) and not (session.shouldfail or session.shouldstop or _collect_failed[0]):
        open(_out.name + ".ended", "w").close()
'''

RUN = '''import os as _lf_os
_lf_old = dict(_lf_os.environ)
_lf_dir = _lf_os.path.join(str(lf.test.run_dir), {name!r})
_lf_os.makedirs(_lf_dir, exist_ok=True)
if {copied!r}:
    open(_lf_os.path.join(str(lf.test.run_dir), "tests-write-into-project"), "a").close()
with open(_lf_os.path.join(_lf_dir, "lf_result_writer.py"), "w", encoding="utf-8") as _lf_file:
    _lf_file.write({plugin!r})
_lf_os.environ["LF_RESULTS"] = _lf_os.path.join(_lf_dir, "results.jsonl")
_lf_os.environ["PYTHONPATH"] = _lf_os.pathsep.join(filter(None, [_lf_old.get("PYTHONPATH"), _lf_dir]))
_lf_os.environ["PYTEST_ADDOPTS"] = (_lf_old.get("PYTEST_ADDOPTS", "") + " -p lf_result_writer --continue-on-collection-errors" + {options!r}).strip()
try:
    _lf_digest = lf.test.run(targets={files!r}, maxfail=50{only}, timeout={limit})
    if _lf_digest.full_log_blob_id and not _lf_os.path.exists(_lf_os.environ["LF_RESULTS"]):  # not run by pytest
        with open(_lf_os.path.join(_lf_dir, "unittest.log"), "w", encoding="utf-8", errors="replace") as _lf_file:
            _lf_file.write(lf.blobs._content(_lf_digest.full_log_blob_id))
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
    running: dict[str, str] = field(default_factory=dict)  # started, but not finished
    ended: bool = False  # the last run reached all of its tests
    options: str = ""  # more pytest options for these runs
    only: str = ""  # the tests to run, as pytest's -k expects them

    def add(self, lines: str) -> None:
        attempt_failed: set[str] = set()
        attempt_passed: set[str] = set()
        earlier = set(self.failed)  # A pass in another run, after other tests, does not undo these; a repeat of the test decides.
        for line in lines.splitlines():
            try:
                kind, name, test = json.loads(line)
            except (TypeError, ValueError):
                continue  # The last line may be cut off.
            if isinstance(name, str) and isinstance(test, str):
                key = name + test
                if kind == "passed":  # a running test may still have failed, in another of its subtests
                    self.passed.add(key)
                    attempt_passed.add(key)
                    if key not in self.running and key not in earlier:
                        self.failed.pop(key, None)  # Unittest log or older record without started/finished.
                elif kind == "failed":
                    self.failed[key] = name
                    attempt_failed.add(key)
                elif kind == "started":
                    self.running[key] = name
                    attempt_failed.discard(key)
                    attempt_passed.discard(key)
                elif kind == "finished":
                    self.running.pop(key, None)
                    if key in attempt_passed and key not in attempt_failed and key not in earlier:
                        self.failed.pop(key, None)  # Repeated in a writable copy and passed without subtest failures.


_UNITTEST_NAME = re.compile(r"^\s*(?:(?:FAIL|ERROR): )?(\S+) \(([\w.]+)\)")
# The result is on a line of its own when the test wrote something, for example a log message.
_UNITTEST_RESULT = re.compile(r"(?:^|\.\.\. )(ok|FAIL|ERROR|skipped .*)$")


def _unittest_results(log: str, workspace: Path) -> str:
    """Results from the log of "unittest -v" or Django's test runner, in the form that the pytest plugin writes."""
    files: dict[str, tuple[str, str]] = {}

    def locate(label: str) -> tuple[str, str]:
        if label not in files:
            parts = label.split(".")
            files[label] = next(((name, "".join("::" + part for part in parts[size:]))
                                 for size in range(len(parts), 0, -1) for folder in ("", "tests/", "test/")
                                 if (workspace / (name := folder + "/".join(parts[:size]) + ".py")).is_file()), ("", ""))
        return files[label]

    lines, current = [], ("", "")
    for line in log.splitlines():
        if match := _UNITTEST_NAME.match(line):
            name, place = match.groups()
            previous = current
            if place.startswith("unittest.loader._FailedTest"):  # a test file that cannot be imported
                current = (locate(name)[0], "")
            elif name in ("setUpClass", "tearDownClass", "setUpModule", "tearDownModule"):  # stands for all tests in that place
                current = locate(place)
            else:  # Python 3.11 and later repeat the name of the test after its class
                current = locate(place if place.endswith("." + name) else f"{place}.{name}")
            if not current[0] and " ... " not in line and not line.startswith(("FAIL: ", "ERROR: ")):
                current = previous  # output of the test that only looks like a name
        result = _UNITTEST_RESULT.search(line)
        skipped = bool(result) and result[1].startswith("skipped")
        failed = line.startswith(("FAIL: ", "ERROR: ")) or bool(result) and result[1] in ("FAIL", "ERROR")
        if current[0] and not skipped and (failed or result):
            lines.append(json.dumps(["failed" if failed else "passed", *current]))
        if result:
            current = ("", "")
    return "\n".join(lines)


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


def _run(container: Any, revision: str, files: list[str] | None, limit: int, results: Results, copied: bool = False) -> float:
    """Run tests in a sandbox without telling the model or the verification state. Returns the seconds it took."""
    began, name = time.monotonic(), "regression-" + uuid4().hex
    container.request("exec", code=RUN.format(name=name, plugin=PLUGIN, files=files, limit=limit,
                                               options=results.options, copied=copied,
                                               only=f", k={results.only!r}" if results.only else ""),
                      workspace_rev=revision, timeout_sec=limit + 30)
    if not (container.artifacts / name).is_symlink():
        record = container.artifacts / name / "results.jsonl"
        results.running.clear()
        results.ended = record.with_name(record.name + ".ended").is_file()
        results.add(_read(record))
        # The run ended inside a test. It hangs if it had enough time, and it stopped Python itself if the time was not over.
        # The original project decides whether it always did.
        if results.running and (time.time() - record.lstat().st_mtime >= HANGING or time.monotonic() - began < limit):
            results.failed.update(results.running)
        if log := _read(container.artifacts / name / "unittest.log"):
            results.add(_unittest_results(log, Path(container.workspace)))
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
    tests = [name for name in tests if name in workspace.before
             and (name.rsplit("/", 1)[-1].startswith("test") or name.endswith("_test.py"))]
    # Often all tests import the whole package. Those named like a changed file tell the most in the short time.
    stems = {_stem(name) for name in changed}
    return sorted(tests, key=lambda test: not any(stem == _stem(test) or len(stem) > 3 and stem in _stem(test)
                                                  or len(_stem(test)) > 3 and _stem(test) in stem for stem in stems))[:MAX_RELATED]


def _stem(name: str) -> str:
    """"users" for app/users.py, app/users/__init__.py and tests/test_users.py."""
    path = PurePosixPath(name)
    return (path.parent.name if path.stem == "__init__" else path.stem).lower().removeprefix("test_").removesuffix("_test")


def _documented(workspace: Any) -> list[str]:
    """Changed source files whose examples pytest runs too, because the project asks for it."""
    names = [name for name in workspace.changes() if name.endswith(".py") and name in workspace.before
             and not name.rsplit("/", 1)[-1].startswith(("test", "conftest")) and (Path(workspace.work) / name).is_file()]
    found = []
    for name in names:
        for folder in PurePosixPath(name).parents:
            settings = [file for mark in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
                        if (file := Path(workspace.work) / folder / mark).is_file()]
            if any("--doctest-modules" in file.read_text(encoding="utf-8", errors="replace") for file in settings):
                found.append(name)
            if settings:
                break
    return [name for name in found if ">>>" in (Path(workspace.work) / name).read_text(encoding="utf-8", errors="replace")][:MAX_DOCUMENTED]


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
    """Original contents of the changed files; None when files were added or deleted, which cannot be shown this way."""
    result = {}
    for index, name in enumerate(workspace.changes()):
        if name not in workspace.before or not (Path(workspace.work) / name).is_file():
            return None
        copy = folder / str(index)
        source = Path(workspace.root) / name
        copy.write_bytes(source.read_bytes())
        copy.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)
        result[name] = copy
    return result


def _original_copy(workspace: Any, folder: Path) -> Path:
    """A copy of the work folder with the original project files: without the added ones and with the deleted ones."""
    copy = folder / "project"
    shutil.copytree(workspace.work, copy, symlinks=True)
    for name in workspace.changes():
        target, source = copy / name, Path(workspace.root) / name
        if name in workspace.before:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            target.write_bytes(source.read_bytes())
            target.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)
            continue
        target.unlink(missing_ok=True)
        for parent in PurePosixPath(name).parents:  # a test may go through the folders too
            if (Path(workspace.root) / parent).is_dir() or any((copy / parent).iterdir()):
                break
            (copy / parent).rmdir()
    return copy


def _time_limit(session: Any) -> int:
    if window := getattr(session, "run_window", None):
        started, total = window
        return min(TIME_LIMIT, int((started + total - time.monotonic()) / 6))
    return TIME_LIMIT


@contextmanager
def _own_sandbox(session: Any, workspace: Any, original: bool = True) -> Iterator[Any]:
    """A new sandbox with the original project, or with the changed one."""
    with tempfile.TemporaryDirectory(dir=session.container.session, prefix="baseline-") as name:
        folder = Path(name)
        folder.chmod(0o755)
        overlays = _overlays(workspace, folder) if original else {}
        project = session.container.workspace if overlays is not None else _original_copy(workspace, folder)
        baseline = type(session.container)(project, session.container.skills, folder / "run",
                                           session.container.image, overlays=overlays)
        baseline.project_root = getattr(workspace, "root", None)
        client = getattr(session.container, "client", None)
        if client is not None and getattr(baseline, "client", None) is not None:
            baseline.client.check_stop = client.check_stop  # so that cancelling the run also stops this check
        try:
            baseline.start()
            yield baseline
        finally:
            try:
                baseline.close()
            finally:
                baseline.release_sockets()


def _run_before(session: Any, workspace: Any, revision: str, files: list[str], limit: int, results: Results,
                original: bool = True) -> None:
    """Run test files on the original project, or on the changed one in the same way."""
    with _own_sandbox(session, workspace, original) as baseline:
        # Tests known to write into the project start in a writable copy at once. Trying the read-only one first
        # doubles their time, and slow tests then gave no result before the time limit.
        _run(baseline, revision, files, limit, results, (session.container.artifacts / "tests-write-into-project").is_file())


IMPORTS = """import json as _lf_json
_lf_errors = {{}}
for _lf_name in {paths!r}:
    try:
        lf.test.smoke_imports([_lf_name])
    except RuntimeError as _lf_error:
        _lf_text = str(_lf_error)
        _lf_errors[_lf_name] = "timeout" if "(exit 124," in _lf_text else (_lf_text.partition("): ")[2] or "no message")
print(_lf_json.dumps(_lf_errors))
"""


def imports_failed_before(session: Any, workspace: Any, revision: str, paths: list[str]) -> bool:
    """Whether every failing changed file cannot be imported for the same reason as on the original project."""
    def errors(container: Any, names: list[str]) -> dict[str, str] | None:
        response = container.request("exec", code=IMPORTS.format(paths=names), workspace_rev=revision, timeout_sec=120)
        if response.get("status") != "ok":
            return None
        lines = str(response.get("stdout", "")).splitlines()
        try:
            data = json.loads(lines[-1] if lines else "{}")
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    now = errors(session.container, paths)
    if not now or any(name not in workspace.before or reason == "timeout" for name, reason in now.items()):
        return False
    with _own_sandbox(session, workspace) as baseline:
        before = errors(baseline, list(now))
    return before is not None and all(before.get(name) == reason for name, reason in now.items())


# The parameters of a test, as in "test_x[a - b]", may contain spaces.
FAILED_LINE = re.compile(r"(?m)^(?:FAILED|ERROR) ([^\s:]+\.py)(::(?:[^\s\[]+\[.*?\](?= - |$)|\S+))?")


def failed_before(session: Any, workspace: Any, revision: str, log: str, known: dict[str, Results]) -> tuple[list[str], bool]:
    """Failed tests of a pytest log that also fail on the original project, and whether these are all of its failures.

    known keeps the results of the original project, which never change during a run.
    """
    changed = set(workspace.changes())
    failed = {name + test: name for name, test in FAILED_LINE.findall(log)}
    files = list(dict.fromkeys(name for name in failed.values() if name in workspace.before and name not in changed))
    limit = _time_limit(session) if len({id(results) for results in known.values()}) < MAX_OLDER_RUNS else 0
    if changed and limit >= 10 and (new := [name for name in files if name not in known][:5]):
        results = Results()
        _run_before(session, workspace, revision, new, limit, results)
        known.update(dict.fromkeys(new, results))
    old = [test for test, name in failed.items() if name in known and test in known[name].failed]
    return old, len(old) == len(failed)


def _not_reached(session: Any, workspace: Any, revision: str, now: Results) -> list[str]:
    """Existing test files that failed or hung in the model's own runs, but that the time limit kept out of this one."""
    state, known = getattr(session, "verification", None), getattr(session, "_results_before", {})
    names = []
    for digest in (getattr(state, "digest", None), getattr(state, "failed_selected_digest", None)):
        for group in digest.failure_groups if digest is not None and digest.workspace_rev == revision else ():
            file, _, test = group.sample_nodeid.partition("::")
            name = file if file.endswith(".py") else _test_file_from_nodeid(group.sample_nodeid)
            if name not in known or not any(old.endswith("::" + test) for old in known[name].failed):
                names.append(name)
    # A test that had just begun when the time was up says nothing yet.
    begun = {name for test, name in now.running.items() if test not in now.failed}
    reached = {test.partition("::")[0] for test in (*now.passed, *now.failed)} - begun
    return [name for name in dict.fromkeys(names) if name in workspace.before and name not in reached][:3]


def _broken_and_left_out(session: Any, workspace: Any, revision: str, limit: int, now: Results) -> list[str]:
    """The model often excludes a test because it fails. Such a test is run on its own when the comparison did not reach it."""
    reached: dict[str, set[str]] = {}
    for test in (*now.passed, *now.failed):
        file, _, rest = test.partition("::")
        reached.setdefault(file, set()).update(re.findall(r"\w+", rest))
    names = list(getattr(getattr(session, "verification", None), "left_out_tests", ()))[-MAX_LEFT_OUT:]
    if not names:
        return []
    defined = re.compile(r"\bdef ((?:%s)\w*)" % "|".join(name if name.startswith("test") else r"(?=test)\w*" + name for name in names))
    files = [name for name in sorted(workspace.before) if name.endswith(".py") and _is_test_file(name)
             and set(defined.findall(_read(Path(workspace.work) / name))) - reached.get(name, set())][:MAX_FILES]
    if not files:
        return []
    alone = Results(options=now.options, only=" or ".join(names))
    _run(session.container, revision, files, min(SEEN_LIMIT, limit), alone)
    return _compare(session, workspace, revision, limit, alone) or []


def broken_tests(session: Any, workspace: Any, revision: str) -> list[str] | None:
    """Ids of existing tests broken by the change; None when nothing could be compared.

    session.old_tests gets the revision, how many unchanged existing tests pass, and whether all of them were reached.
    """
    limit = _time_limit(session)
    if limit < 10:
        return None
    now = Results()
    related = _related_tests(workspace)
    if (django := (Path(workspace.work) / "tests" / "runtests.py").is_file()) and not related:
        return None  # Django's own test runner has to be told which tests to run.
    related = _documented(workspace) + related
    project = _project(workspace, related)
    related = [name for name in related if name.startswith(project)]
    everything = [project] if project else None
    left = limit - _run(session.container, revision, related or everything, limit, now)
    batches = [related] if django and not (now.passed or now.failed) else []
    while batches and left >= 5:  # one folder that needs e.g. another database stops a whole run of Django's tests
        files, seen = batches.pop(0), len(now.passed) + len(now.failed)
        if files is not related:
            left -= _run(session.container, revision, files, int(left), now)
        if len(files) > 1 and seen == len(now.passed) + len(now.failed):
            batches[:0] = [files[:len(files) // 2], files[len(files) // 2:]]
    if now.failed and not now.passed and not any("::" in test for test in now.failed):  # no file could be loaded
        now = Results(options=KEEP_WARNINGS)
        left = limit - _run(session.container, revision, related or everything, limit, now)
    whole = not related and not project
    if related and left >= 10 and not django:
        _run(session.container, revision, everything, int(left), now)
        whole = not project
    whole = whole and now.ended
    if seen := _not_reached(session, workspace, revision, now):
        _run(session.container, revision, seen, min(SEEN_LIMIT, limit), now)
        whole = whole and now.ended
    unchanged = workspace.before.keys() - set(workspace.changes())
    session.old_tests = revision, sum(test.partition("::")[0] in unchanged for test in now.passed), whole
    broken = _compare(session, workspace, revision, limit, now)
    more = _broken_and_left_out(session, workspace, revision, limit, now)
    return sorted({*(broken or ()), *more}) if more else broken


def _loads_a_folder(name: str) -> bool:
    """A conftest.py, or the folder itself: newer versions of pytest name only that when they cannot load the conftest.py."""
    return name.rpartition("/")[2] == "conftest.py" or not name.endswith(".py")


def _compare(session: Any, workspace: Any, revision: str, limit: int, now: Results) -> list[str] | None:
    """Those failures of `now` that repeat and that the original project does not have."""
    files = list(dict.fromkeys(name for name in now.failed.values() if name in workspace.before or (
        name == "." or name.rstrip("/") + "/conftest.py" in workspace.before) and name in now.failed))[:MAX_FILES]
    if not files:
        return [] if now.passed else None
    before = Results(options=now.options, only=now.only)

    def folder(name: str) -> str:
        return (name.rpartition("/")[0] if name.endswith(".py") else name) or "."

    def to_run(names: Any) -> list[str]:  # A conftest.py has no tests of its own: it is the tests of its folder that need it.
        return list(dict.fromkeys(folder(name) if _loads_a_folder(name) else name for name in names))

    _run_before(session, workspace, revision, to_run(files), limit + REPEAT_EXTRA, before)

    def used_to_pass(test: str) -> bool:
        # A test file that can no longer be imported, or a class that cannot be set up, is reported by its name alone.
        return test not in before.failed and (
            test in before.passed or any(item.startswith(test + "::") for item in before.passed)
            or "::" not in test and _loads_a_folder(test) and any(folder(test) == "." or item.startswith(folder(test) + "/")
                                                                  for item in before.passed))

    suspects = {test: name for test, name in now.failed.items() if name in files and used_to_pass(test)}
    if not suspects:
        return [] if before.passed or now.passed else None
    # Run them once more in the same way as on the original project: a flaky or order-dependent test proves nothing,
    # and the model's own checks may have left variables, files or a server behind in its sandbox.
    again = Results(options=now.options, only=now.only)
    _run_before(session, workspace, revision, to_run(suspects.values()), limit + REPEAT_EXTRA, again, original=False)
    if not (again.passed or again.failed):
        # Pytest gives up before the first test when it cannot load the conftest.py of the folder it was started for.
        return None if again.running else sorted(test for test in suspects if "::" not in test and _loads_a_folder(test)) or None
    return sorted(suspects.keys() & again.failed.keys())
