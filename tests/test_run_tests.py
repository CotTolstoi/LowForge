"""tools/dev/run_tests.py: a part of the suite that fails, crashes or runs nothing must fail the whole run."""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "dev" / "run_tests.py"
GOOD = "def test_one():\n    pass\n"


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    (tmp_path / "tests").mkdir()

    def run(files: dict[str, str], *args: str) -> tuple[int, str, str]:
        for name, text in files.items():
            (tmp_path / "tests" / name).write_text(text, encoding="utf-8")
        done = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=tmp_path, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)
        totals = re.findall(r"^\d+ passed, \d+ skipped, \d+ failed$", done.stdout, re.M)
        assert len(totals) == (done.returncode != 2), done.stdout + done.stderr
        return done.returncode, "".join(totals), done.stdout + done.stderr

    return run


def test_counts_of_all_files_are_added_up(run):
    code, total, output = run({
        "test_a.py": GOOD + "\ndef test_two():\n    pass\n",
        "test_b.py": "import unittest\n\nclass Case(unittest.TestCase):\n    def test_parts(self):\n"
                     "        for n in range(3):\n            with self.subTest(n=n):\n                pass\n",
        "test_c.py": "import pytest\n\n@pytest.mark.skip\ndef test_later():\n    pass\n",
        "test_d.py": "import pytest\n\npytest.skip('not on this system', allow_module_level=True)\n",
        "check_other.py": "def test_not_selected():\n    assert False\n",
    }, "-j", "2")
    assert (code, total) == (0, "3 passed, 2 skipped, 0 failed"), output


@pytest.mark.parametrize("bad, total, shown", [
    ("def test_red():\n    assert False, 'BROKEN-' + 'HERE'\n\ndef test_fine():\n    pass\n",
     "2 passed, 0 skipped, 1 failed", "BROKEN-HERE"),
    ("import pytest\n\n@pytest.fixture\ndef tool():\n    yield\n    raise OSError('NOT-' + 'CLEANED')\n\n"
     "def test_red(tool):\n    pass\n", "1 passed, 0 skipped, 1 failed", "NOT-CLEANED"),
    ("import no_such_module\n\ndef test_never():\n    pass\n", "1 passed, 0 skipped, 1 failed", "no_such_module"),
    ("def test_never(:\n    pass\n", "1 passed, 0 skipped, 1 failed", "SyntaxError"),
    ("import os\n\ndef test_dies():\n    os._exit(0)\n", "1 passed, 0 skipped, 0 failed", "did not finish, exit code 0"),
    ("import os\n\ndef test_dies():\n    os.abort()\n", "1 passed, 0 skipped, 0 failed", "did not finish"),
    ("import atexit, os\n\natexit.register(os._exit, 3)\n\ndef test_fine():\n    pass\n",
     "2 passed, 0 skipped, 0 failed", "exit code 3"),
    ("def helper():\n    pass\n", "1 passed, 0 skipped, 0 failed", "no tests ran"),
    ("", "1 passed, 0 skipped, 0 failed", "no tests ran"),
], ids=["failure", "error after the test", "import error", "syntax error", "exit 0", "crash", "crash at the end",
        "no tests", "empty file"])
def test_one_bad_file_fails_the_run_and_is_shown(run, bad, total, shown):
    code, counted, output = run({"test_bad.py": bad, "test_good.py": GOOD}, "-j", "2")
    assert (code, counted) == (1, total), output
    assert shown in output and "1 of 2 files did not pass" in output, output


@pytest.mark.parametrize("conftest, total, shown", [
    ("import os\n\ndef pytest_unconfigure(config):\n    os.truncate(config.option.xmlpath, 60)\n",
     "0 passed, 0 skipped, 0 failed", "did not finish"),
    ("def pytest_sessionfinish(session):\n    session.exitstatus = 0\n", "0 passed, 0 skipped, 1 failed", "BROKEN"),
], ids=["report cut off", "exit code 0 after a failure"])
def test_report_and_exit_code_must_both_be_good(run, tmp_path, conftest, total, shown):
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    code, counted, output = run({"test_a.py": "def test_red():\n    assert False, 'BROKEN'\n"})
    assert (code, counted) == (1, total) and shown in output, output


def test_other_arguments_go_to_pytest(run):
    files = {"test_a.py": GOOD + "\ndef test_drop():\n    assert False\n", "test_b.py": "def test_drop():\n    assert False\n"}
    code, total, output = run(files, "-k", "one", "-j2", "-q")
    assert (code, total) == (0, "1 passed, 0 skipped, 0 failed"), output  # test_b.py has nothing to do


@pytest.mark.parametrize("files, args", [
    ({}, []), ({"test_a.py": GOOD}, ["-k", "misspelled"]), ({"test_a.py": GOOD}, ["--collect-only"]),
    ({"test_a.py": GOOD}, ["--no-such-option"])], ids=["no files", "nothing selected", "only collected", "wrong option"])
def test_a_run_without_any_test_fails(run, files, args):
    code, total, output = run(files, *args)
    assert (code, total) == (1, "0 passed, 0 skipped, 0 failed"), output


@pytest.mark.parametrize("jobs", ["0", "-1", "many"])
def test_a_wrong_number_of_processes_is_refused(run, jobs):
    assert run({"test_a.py": GOOD}, "-j", jobs)[0] == 2


@pytest.mark.parametrize("jobs", [1, 3])
def test_every_file_has_its_own_process_and_j_is_the_limit(run, tmp_path, jobs):
    record = """
import os, tempfile, time
from pathlib import Path

def test_record():
    flags = Path(__file__).resolve().parents[1]
    mine, most = flags / f"{os.getpid()}.live", 0
    mine.write_text("")
    until = time.monotonic() + 30
    while time.monotonic() < until and most < JOBS:  # as many as allowed meet here
        most = max(most, len(list(flags.glob("*.live"))))
        time.sleep(0.01)
    time.sleep(0.5)
    most = max(most, len(list(flags.glob("*.live"))))
    (flags / f"{os.getpid()}.seen").write_text(
        f"{most} {tempfile.gettempdir()} {os.environ.get('TEMP')} {os.environ.get('TMP')} {os.environ.get('TMPDIR')}")
    mine.unlink()
"""
    code, _, output = run({f"test_{n}.py": record.replace("JOBS", str(jobs)) for n in range(jobs * 2)}, "-j", str(jobs))
    seen = [file.read_text().split(" ", 1) for file in tmp_path.glob("*.seen")]
    assert code == 0 and len(seen) == jobs * 2, output
    assert max(int(most) for most, _ in seen) == jobs
    folders = {parts.split()[0] for _, parts in seen}
    assert len(folders) == jobs * 2 and not any(map(os.path.exists, folders))  # no shared temp folder, nothing left
    assert all(len(set(parts.split())) == 1 for _, parts in seen), seen


@pytest.mark.skipif(os.name != "posix", reason="a process left behind locks its files on Windows")
def test_a_process_left_behind_does_not_hold_up_the_run(run):
    started = time.monotonic()
    code, total, output = run({"test_a.py": "import subprocess\n\ndef test_starts():\n"
                                            "    subprocess.Popen(['sleep', '30'])\n"}, "-s")
    assert (code, total) == (0, "1 passed, 0 skipped, 0 failed"), output
    assert time.monotonic() - started < 30


def test_deselected_text_in_output_does_not_hide_an_empty_file(run):
    code, total, output = run({"test_empty.py": "print('1 deselected')\n", "test_good.py": GOOD}, "-j", "2")
    assert (code, total) == (1, "1 passed, 0 skipped, 0 failed") and "no tests ran" in output, output


def test_qq_with_k_still_passes_when_a_file_has_no_match(run):
    files = {"test_a.py": GOOD + "\ndef test_drop():\n    assert False\n", "test_b.py": "def test_drop():\n    assert False\n"}
    code, total, output = run(files, "-k", "one", "-j", "2", "-qq")
    assert (code, total) == (0, "1 passed, 0 skipped, 0 failed"), output


@pytest.mark.parametrize("args", [["tests/test_a.py"], ["-q", "tests/test_a.py"], ["tests"], ["--", "tests/test_a.py"]])
def test_a_test_path_argument_is_refused(run, args):
    assert run({"test_a.py": GOOD}, *args)[0] == 2


def test_a_file_that_takes_too_long_fails_with_a_timeout(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("run_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    slow = tmp_path / "test_slow.py"
    slow.write_text("import time\n\ndef test_hang():\n    time.sleep(5)\n", encoding="utf-8")
    counts, problem, _ = module.run_file(slow, [], timeout=1)
    assert counts == (0, 0, 0) and problem == "timed out after 1 s", problem
