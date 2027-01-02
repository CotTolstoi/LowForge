"""What the code printed and tested before its time limit still reaches the model."""
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the sandbox worker runs on Linux")


@pytest.fixture
def run(tmp_path):
    from router.repl.fork_server import ForkServerClient
    for name in ("ws", "skills", "run"):
        (tmp_path / name).mkdir()
    worker = ForkServerClient(tmp_path / "ws", tmp_path / "skills", tmp_path / "run", tmp_path / "host.sock")
    yield lambda code, timeout: worker.request({"op": "exec", "workspace_rev": "r1", "code": code, "timeout_sec": timeout})
    worker.close()


def test_output_and_finished_test_runs_survive_the_time_limit(run):
    # A missing file gives a finished run without starting pytest.
    answer = run("import time\nprint('before')\nlf.test.run(targets=['test_missing.py'])\ndef wait():\n    time.sleep(60)\nwait()", 4)
    assert answer["status"] == "timeout" and answer["error"]["type"] == "ExecutionTimeout"
    assert answer["stdout"] == "before\n" and "line 5, in wait" in answer["error"]["tb"]
    assert [digest["only_missing_files"] for digest in answer["test_digests"]] == [True]
    assert run("time", 5)["error"]["type"] == "NameError"  # a fresh interpreter, as before


@pytest.mark.parametrize("code", [
    "while True:\n    try:\n        import time; time.sleep(60)\n    except BaseException:\n        pass",
    "import signal, time; signal.signal(signal.SIGUSR2, signal.SIG_IGN); time.sleep(60)",
    "import signal, time; signal.signal(signal.SIGUSR2, signal.SIG_DFL); time.sleep(60)",
])
def test_code_that_does_not_stop_is_killed(run, code):
    began = time.monotonic()
    answer = run(code, 1)
    assert answer["status"] == "timeout" and "exceeded 1" in answer["error"]["message"]
    assert time.monotonic() - began < 5 and run("1", 5)["stdout"] == "1\n"
