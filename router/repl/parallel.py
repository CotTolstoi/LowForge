"""Partitioned concurrent read-only and sequential mutating tool execution."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

SKIPPED_DUE_TO_EDIT_FAILURE = "[SKIPPED_DUE_TO_EDIT_FAILURE]"


def execute_parallel_tool_calls(
    calls: list[dict[str, Any]],
    *,
    read_fn: Callable[[dict[str, Any]], str],
    submit_fn: Callable[[dict[str, Any]], tuple[str, bool, dict[str, Any]]],
    repl_fn: Callable[[dict[str, Any]], str],
) -> tuple[list[tuple[str, str]], dict[str, Any]]:
    """Run read_files concurrently, then submit_actions -> py_repl/py_poll sequentially with Sibling Abort."""
    read_calls = [c for c in calls if c.get("tool") == "read_files"]
    submit_calls = [c for c in calls if c.get("tool") == "submit_actions"]
    repl_calls = [c for c in calls if c.get("tool") in ("py_repl", "py_poll")]

    results: dict[str, str] = {}
    aborted_siblings: list[str] = []
    submit_metas: list[dict[str, Any]] = []
    edit_failed = False

    if len(read_calls) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(read_calls)), thread_name_prefix="lf-read") as pool:
            futures = [(c["id"], pool.submit(read_fn, c)) for c in read_calls]
            for cid, fut in futures:
                results[cid] = fut.result()
    elif read_calls:
        c = read_calls[0]
        results[c["id"]] = read_fn(c)

    for c in submit_calls:
        text, failed_flag, meta = submit_fn(c)
        results[c["id"]] = text
        submit_metas.append(meta)
        if failed_flag:
            edit_failed = True

    for c in repl_calls:
        if edit_failed:
            results[c["id"]] = SKIPPED_DUE_TO_EDIT_FAILURE
            aborted_siblings.append(c["id"])
        else:
            results[c["id"]] = repl_fn(c)

    ordered = [(c["id"], results[c["id"]]) for c in calls]
    return ordered, {
        "aborted_siblings": aborted_siblings,
        "edit_failed": edit_failed,
        "read_count": len(read_calls),
        "submit_count": len(submit_calls),
        "repl_count": len(repl_calls),
        "submit_metas": submit_metas,
    }
