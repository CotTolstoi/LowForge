import json
import time
from pathlib import Path

from router.providers import json_object
from router.repl.edit_apply import apply_batch, render_envelope
from router.repl.parallel import SKIPPED_DUE_TO_EDIT_FAILURE, execute_parallel_tool_calls
from router.repl.pytest_digest import filter_pytest_log
from router.repl.tool_registry import ToolHistory, decode_tool_turn
from router.schemas import repl_tool_surface, tool_surface_digest
from router.workspace import Workspace


def test_decode_tool_turn_supports_multi_call_and_rejects_missing_id() -> None:
    assistant = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_b", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["a.py"]}'}},
            {"id": "call_a", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["b.py"]}'}},
        ],
    }
    decoded = decode_tool_turn(assistant, json_object, native=True)
    assert "_repl_calls" in decoded
    assert [c["id"] for c in decoded["_repl_calls"]] == ["call_b", "call_a"]

    bad = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["a.py"]}'}},
            {"id": "", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["b.py"]}'}},
        ],
    }
    try:
        decode_tool_turn(bad, json_object, native=True)
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError for empty tool_call id")


def test_parallel_read_files_and_deterministic_tool_call_id_order() -> None:
    calls = [
        {"id": "call_first", "tool": "read_files", "args": {"paths": ["slow.py"]}},
        {"id": "call_second", "tool": "read_files", "args": {"paths": ["fast.py"]}},
    ]

    def read_fn(c):
        if c["id"] == "call_first":
            time.sleep(0.05)
            return "SLOW_OUT"
        return "FAST_OUT"

    ordered, meta = execute_parallel_tool_calls(
        calls,
        read_fn=read_fn,
        submit_fn=lambda _: ("", False, {}),
        repl_fn=lambda _: "",
    )
    assert ordered == [("call_first", "SLOW_OUT"), ("call_second", "FAST_OUT")]
    assert meta["read_count"] == 2

    history = ToolHistory()
    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal"}]
    assistant = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_first", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["slow.py"]}'}},
            {"id": "call_second", "type": "function", "function": {"name": "read_files", "arguments": '{"paths":["fast.py"]}'}},
        ],
    }
    # Pass out-of-order list to verify ToolHistory.commit strictly uses assistant tool_calls order.
    history.commit(initial, assistant, list(reversed(ordered)), native=True, responses=False)
    msgs = history.request("sys", "goal")
    assert msgs[-2]["tool_call_id"] == "call_first"
    assert msgs[-2]["content"] == "SLOW_OUT"
    assert msgs[-1]["tool_call_id"] == "call_second"
    assert msgs[-1]["content"] == "FAST_OUT"


def test_sequential_submit_actions_then_py_repl_and_sibling_abort(tmp_path: Path) -> None:
    src = tmp_path / "repo"
    src.mkdir()
    (src / "a.py").write_text("VAL = 1\n", encoding="utf-8")
    (src / "b.py").write_text("OTHER = 1\n", encoding="utf-8")
    ws = Workspace(src, tmp_path / "run")

    events: list[str] = []
    seq = 0

    # Case 1: submit succeeds -> workspace_seq++ -> py_repl runs
    calls_ok = [
        {"id": "c_read", "tool": "read_files", "args": {"paths": ["a.py"]}},
        {"id": "c_sub", "tool": "submit_actions", "payload": {"actions": [{"type": "edit", "path": "a.py", "old": "VAL = 1", "new": "VAL = 2"}], "finish": False}},
        {"id": "c_repl", "tool": "py_repl", "args": {"code": "print(1)"}},
    ]

    def submit_ok(c):
        nonlocal seq
        res = apply_batch(ws, c["payload"]["actions"], workspace_seq=seq)
        seq = res.workspace_seq
        events.append(f"submit:{seq}")
        return render_envelope(res), bool(res.failed), {}

    def repl_ok(c):
        events.append(f"repl:{seq}")
        return "REPL_OK"

    ordered_ok, meta_ok = execute_parallel_tool_calls(
        calls_ok,
        read_fn=lambda c: (events.append("read"), "READ_OK")[1],
        submit_fn=submit_ok,
        repl_fn=repl_ok,
    )
    assert events == ["read", "submit:1", "repl:1"]
    assert meta_ok["aborted_siblings"] == []
    assert [cid for cid, _ in ordered_ok] == ["c_read", "c_sub", "c_repl"]

    # Case 2: partial batch failure (a.py succeeds, b.py fails) -> Sibling Abort cancels py_repl!
    repl_invoked = False

    def submit_partial_fail(c):
        nonlocal seq
        res = apply_batch(ws, c["payload"]["actions"], workspace_seq=seq)
        seq = res.workspace_seq
        return render_envelope(res), bool(res.failed), {}

    def repl_should_not_run(c):
        nonlocal repl_invoked
        repl_invoked = True
        return "SHOULD_NOT_RUN"

    calls_fail = [
        {"id": "c_sub2", "tool": "submit_actions", "payload": {"actions": [
            {"type": "edit", "path": "a.py", "old": "VAL = 2", "new": "VAL = 3"},
            {"type": "edit", "path": "b.py", "old": "MISSING", "new": "OTHER = 2"},
        ], "finish": False}},
        {"id": "c_repl2", "tool": "py_repl", "args": {"code": "print(2)"}},
    ]
    ordered_fail, meta_fail = execute_parallel_tool_calls(
        calls_fail,
        read_fn=lambda _: "",
        submit_fn=submit_partial_fail,
        repl_fn=repl_should_not_run,
    )
    assert repl_invoked is False
    assert meta_fail["edit_failed"] is True
    assert meta_fail["aborted_siblings"] == ["c_repl2"]
    assert ordered_fail[1] == ("c_repl2", SKIPPED_DUE_TO_EDIT_FAILURE)


def test_filter_pytest_log_collapses_passes_and_runs_under_25ms(tmp_path: Path) -> None:
    passed_lines = [f"tests/test_big.py::test_case_{i} PASSED" for i in range(4950)]
    failure_block = [
        "================================== FAILURES ===================================",
        "_______________________________ test_edge_case ________________________________",
        "tests/test_big.py:42: in test_edge_case",
        "    assert compute(0) == 1",
        "E   AssertionError: assert 0 == 1",
        "=========================== short test summary info ===========================",
        "FAILED tests/test_big.py::test_edge_case - AssertionError: assert 0 == 1",
        "======================== 1 failed, 4950 passed in 0.45s =======================",
    ]
    raw_log = "\n".join([*passed_lines, *failure_block])
    archive_dir = tmp_path / "obs_archive"

    t0 = time.perf_counter()
    filtered = filter_pytest_log(raw_log, obs_archive_dir=archive_dir, turn_id="turn_7")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 25.0
    assert "1 failed, 4950 passed" in filtered
    assert "E   AssertionError: assert 0 == 1" in filtered
    assert "test_case_0 PASSED" not in filtered
    assert ".lowforge/obs_archive/pytest_turn_7.log" in filtered
    assert (archive_dir / "pytest_turn_7.log").is_file()

    surface = repl_tool_surface()
    assert [t["function"]["name"] for t in surface] == ["read_files", "submit_actions", "py_repl", "py_poll"]
    assert len(tool_surface_digest()) == 64
