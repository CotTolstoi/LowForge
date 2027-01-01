"""A test run names every failure at once instead of stopping after the fifth."""
import inspect

from router.engine import REPL_CODE_PROMPT
from router.repl.test_tools import TestTools
from test_v1715_wasted_calls import tools  # noqa: F401


def test_a_run_does_not_stop_after_the_fifth_failure(tools):  # noqa: F811
    (tools.workspace / "tests/test_rules.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', range(9))\ndef test_old(n):\n    assert n < 0\ndef test_last():\n    pass\n", encoding="utf-8")
    digest = tools.run(targets=["tests/test_rules.py"])
    assert (digest.passed, digest.failed) == (1, 9) and "INCOMPLETE" not in digest.filtered_log


def test_the_prompt_names_the_real_default():
    assert f"maxfail={inspect.signature(TestTools.run).parameters['maxfail'].default}," in REPL_CODE_PROMPT


def test_a_run_cut_off_by_its_failures_says_so(tools, monkeypatch):  # noqa: F811
    (tools.workspace / "tests/test_rules.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', range(55))\ndef test_old(n):\n    assert n < 0\n", encoding="utf-8")
    default, few = tools.run(targets=["tests/test_rules.py"]), tools.run(targets=["tests/test_rules.py"], maxfail=3)
    assert "stopped after 50 failures" in default.filtered_log and "maxfail=50" not in default.filtered_log
    assert "stopped after 3 failures" in few.filtered_log and "or pass maxfail=50" in few.filtered_log


def test_windows_line_ends_of_a_command_are_removed(tools):  # noqa: F811
    code = r"import sys; sys.stdout.buffer.write(b'one\r\ntwo\r\n')"
    assert tools._command(["-c", code], 20, pytest=False)[1] == "one\ntwo\n"
