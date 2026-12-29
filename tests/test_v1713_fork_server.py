"""Cancelling jobs in the sandbox worker, and running the agent's code without the worker's own settings."""
import socket
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the sandbox worker runs on Linux")


@pytest.fixture
def client(tmp_path):
    from router.repl.fork_server import ForkServerClient
    for name in ("ws", "skills", "run"):
        (tmp_path / name).mkdir()
    worker = ForkServerClient(tmp_path / "ws", tmp_path / "skills", tmp_path / "run", tmp_path / "host.sock")
    yield worker
    worker.close()


def run(client, code, job="", timeout=10):
    return client.request({"op": "exec", "workspace_rev": "r1", "code": code, "timeout_sec": timeout, "job_id": job})


def test_a_cancel_that_arrives_before_its_job_stops_only_that_job(client):
    assert run(client, "value = 42", "a")["status"] == "ok"
    client.cancel("b")
    late = run(client, "while True: pass", "b")
    assert late["error"]["type"] == "ExecutionCancelled"
    assert run(client, "value", "c")["stdout"].strip() == "42"


def test_classes_defined_in_the_code_belong_to_a_module_that_python_can_find(client):
    code = ("from __future__ import annotations\nimport pickle, typing\nfrom dataclasses import dataclass, field\n"
            "@dataclass\nclass Item:\n    name: str\n    more: list[Item] = field(default_factory=list)\n")
    assert run(client, code)["error"] is None
    later = run(client, "print(pickle.loads(pickle.dumps(Item('a'))) == Item('a'), typing.get_type_hints(Item)['name'], lf.test is not None)")
    assert later["stdout"].split() == ["True", "<class", "'str'>", "True"], later["error"]


def test_a_cancel_for_a_finished_job_leaves_the_running_one_alone(client):
    assert run(client, "value = 1", "a")["status"] == "ok"
    results = []
    worker = threading.Thread(target=lambda: results.append(run(client, "import time; time.sleep(1); print(value)", "b")))
    worker.start()
    client.cancel("a")
    worker.join(10)
    assert results[0]["status"] == "ok" and results[0]["stdout"].strip() == "1"


def test_a_running_job_is_still_cancelled(client):
    results = []
    worker = threading.Thread(target=lambda: results.append(run(client, "while True: pass", "a", 30)))
    worker.start()
    time.sleep(.5)
    client.cancel("a")
    worker.join(10)
    assert results[0]["error"]["type"] == "ExecutionCancelled"
    assert run(client, "print('next')", "b")["stdout"].strip() == "next"


def test_events_read_during_a_request_are_not_read_again(tmp_path):
    from router.repl.fork_server import ForkServer, recv_frame, send_frame
    (tmp_path / "run").mkdir()
    ctrl, ctrl_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    cancel, cancel_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    server = ForkServer(ctrl_child, cancel_child, tmp_path, tmp_path, tmp_path / "run", tmp_path / "host.sock")
    try:
        # All messages wait before the server looks, and it sees them in the order that used to block it.
        send_frame(ctrl, {"op": "exec", "workspace_rev": "r", "code": "while True: pass", "timeout_sec": 5, "job_id": "a"})
        send_frame(cancel, {"op": "cancel", "job_id": "a"})
        send_frame(ctrl, {"op": "shutdown"})
        real = server.selector.select
        server.selector.select = lambda timeout=None: sorted(real(timeout), key=lambda event: event[0].data != "ctrl")
        cancel_child.settimeout(10)  # a second read of the cancel fails here instead of blocking the tests
        server.serve()
        assert [recv_frame(sock)["status"] for sock in (ctrl, cancel, ctrl)] == ["error", "ok", "ok"]
    finally:
        server.close()
        for sock in (ctrl, ctrl_child, cancel, cancel_child):
            sock.close()


CLASS = """
class Item:
    size: int
    def scale(self, by: float) -> float: ...
print(Item.__annotations__['size'] is int, Item.scale.__annotations__['by'] is float)
"""


def test_annotations_are_types_as_in_a_normal_session(client):
    assert run(client, CLASS + "Item.__annotations__['size']")["stdout"].split() == ["True", "True", "<class", "'int'>"]
    assert run(client, CLASS)["stdout"].split() == ["True", "True"]
    assert run(client, "from __future__ import annotations\n" + CLASS)["stdout"].split() == ["False", "False"]
