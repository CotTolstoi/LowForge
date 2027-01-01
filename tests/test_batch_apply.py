import json
import threading
from pathlib import Path

from router.repl.edit_apply import apply_batch, render_envelope
from router.repl.tool_registry import ToolHistory
from router.verification import Verification
from router.workspace import Workspace


def _make_workspace(tmp_path: Path, files_map: dict[str, str]) -> Workspace:
    src = tmp_path / "repo"
    src.mkdir()
    for rel, content in files_map.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return Workspace(src, tmp_path / "run")


def test_valid_file_commits_when_sibling_has_syntax_error(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {
        "models.py": "class Item:\n    pass\n",
        "service.py": "def run():\n    return 1\n",
    })
    res = apply_batch(
        ws,
        [
            {"type": "write", "path": "models.py", "content": "class Item(\n    pass\n"},
            {"type": "edit", "path": "service.py", "old": "return 1", "new": "return 2"},
        ],
    )
    assert res.committed == ["service.py"]
    assert res.failed == ["models.py"]
    assert res.workspace_seq == 1
    assert "return 2" in (ws.work / "service.py").read_text(encoding="utf-8")
    assert "class Item:\n" in (ws.work / "models.py").read_text(encoding="utf-8")
    by_path = {o.path: o for o in res.outcomes}
    assert by_path["models.py"].code == "E_SYNTAX"
    assert by_path["service.py"].status == "ok"


def test_two_edits_same_file_second_fails_file_unchanged(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {"mod.py": "a = 1\nb = 2\n"})
    res = apply_batch(
        ws,
        [
            {"type": "edit", "path": "mod.py", "old": "a = 1", "new": "a = 10"},
            {"type": "edit", "path": "mod.py", "old": "missing_line", "new": "x"},
        ],
    )
    assert res.committed == []
    assert res.failed == ["mod.py"]
    assert res.workspace_seq == 0
    assert (ws.work / "mod.py").read_text(encoding="utf-8") == "a = 1\nb = 2\n"


def test_an_edit_that_changes_nothing_says_so(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {"a.py": "a = 1\n", "b.py": "b = 1\nc = 1\n", "c.py": "c = 1\n"})
    res = apply_batch(ws, [
        {"type": "edit", "path": "a.py", "old": "a = 1", "new": "a = 1"},
        {"type": "edit", "path": "b.py", "old": "b = 1", "new": "b = 2"},
        {"type": "edit", "path": "b.py", "old": "c = 1", "new": "c = 1"},
        {"type": "edit", "path": "c.py", "old": "c = 1", "new": "c = 2"},
        {"type": "write", "path": "new.py", "content": ""},
    ])
    notes = {item["path"]: item.get("note", "") for item in json.loads(render_envelope(res))["files"]}
    assert res.committed == ["b.py", "c.py", "new.py"]  # a.py is refused: none of its edits changes anything
    assert notes["b.py"].startswith("Change 2 of 2 to this file did nothing")
    assert not notes["c.py"] and not notes["new.py"]


def test_reindented_and_edit_lines_noops_and_unicode_normalization(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {
        "trim.py": "def f():\n    return 1\n    return 2\n",
        "lines.py": "a = 1\nb = 2\n",
        "uni.py": "msg = “hi”\nother = 1\n",
    })
    res = apply_batch(ws, [
        {"type": "edit", "path": "trim.py", "old": "return 1", "new": "return 1"},
        {"type": "edit", "path": "trim.py", "old": "return 2", "new": "return 3"},
        {"type": "edit_lines", "path": "lines.py", "edits": [{"start_line": 1, "end_line": 1, "new_lines": "a = 1"}]},
        {"type": "edit_lines", "path": "lines.py", "edits": [{"start_line": 2, "end_line": 2, "new_lines": "b = 3"}]},
        {"type": "edit", "path": "uni.py", "old": 'msg = "hi"', "new": 'msg = "hi"'},
        {"type": "edit", "path": "uni.py", "old": "other = 1", "new": "other = 2"},
    ])
    notes = {item["path"]: item.get("note", "") for item in json.loads(render_envelope(res))["files"]}
    assert notes["trim.py"].startswith("Change 1 of 2 to this file did nothing")
    assert not notes["lines.py"]  # applied together as one edit, which did change the file
    assert not notes["uni.py"]


def test_placeholder_ellipsis_write_rejected(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {"mod.py": "def f():\n    return 42\n"})
    res = apply_batch(
        ws,
        [{"type": "write", "path": "mod.py", "content": "# ... existing code ...\ndef g():\n    return 1\n"}],
    )
    assert res.committed == []
    assert res.outcomes[0].code == "E_PLACEHOLDER"
    assert "return 42" in (ws.work / "mod.py").read_text(encoding="utf-8")


def test_second_consecutive_failure_suggests_write(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {"mod.py": "x = 1\n"})
    counts: dict[str, int] = {}
    r1 = apply_batch(ws, [{"type": "edit", "path": "mod.py", "old": "nope", "new": "x = 2"}], failure_counts=counts)
    assert 'type="write"' not in r1.outcomes[0].suggestion
    r2 = apply_batch(ws, [{"type": "edit", "path": "mod.py", "old": "nope", "new": "x = 2"}], failure_counts=counts)
    assert 'type="write"' in r2.outcomes[0].suggestion


def test_envelope_shape_and_fresh_window_line_count(tmp_path: Path) -> None:
    lines = "\n".join(f"line_{i} = {i}" for i in range(1, 41)) + "\n"
    ws = _make_workspace(tmp_path, {"mod.py": lines})
    res = apply_batch(ws, [{"type": "edit", "path": "mod.py", "old": "missing", "new": "y"}])
    env = json.loads(render_envelope(res))
    assert env["failed"] == ["mod.py"]
    fw = env["files"][0]["fresh_window"]
    assert fw.startswith("rev:")
    window_lines = [ln for ln in fw.splitlines()[1:] if "|" in ln]
    assert 15 <= len(window_lines) <= 25


def test_protected_test_file_rejected_per_file(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {
        "tests/test_hidden.py": "def test_ok():\n    assert True\n",
        "app.py": "VAL = 1\n",
    })
    ver = Verification(ws, {"commands": "", "editable_test_files": []}, threading.Event(), lambda _: None)
    res = apply_batch(
        ws,
        [
            {"type": "write", "path": "tests/test_hidden.py", "content": "def test_ok():\n    assert False\n"},
            {"type": "edit", "path": "app.py", "old": "VAL = 1", "new": "VAL = 2"},
        ],
        guard=ver.guard_actions,
    )
    assert res.committed == ["app.py"]
    assert res.failed == ["tests/test_hidden.py"]
    by_path = {o.path: o for o in res.outcomes}
    assert by_path["tests/test_hidden.py"].code == "E_PROTECTED"
    assert by_path["tests/test_hidden.py"].retryable is False


def test_obs_archive_write_explicitly_blocked(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {"app.py": "VAL = 1\n"})
    res = apply_batch(
        ws,
        [{"type": "write", "path": ".lowforge/obs_archive/turn_1.log", "content": "forged"}],
    )
    assert res.committed == []
    assert res.outcomes[0].code == "E_PROTECTED"
    assert res.outcomes[0].retryable is False


def test_caused_by_advisory_from_static_ast_imports(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {
        "models.py": "class User:\n    pass\n",
        "service.py": "from models import User\n\ndef make():\n    return User()\n",
    })
    res = apply_batch(
        ws,
        [
            {"type": "write", "path": "models.py", "content": "class User(:\n    pass\n"},
            {"type": "edit", "path": "service.py", "old": "return User()", "new": "return User() or None"},
        ],
    )
    assert res.committed == ["service.py"]
    assert res.failed == ["models.py"]
    svc_outcome = next(o for o in res.outcomes if o.path == "service.py")
    assert svc_outcome.caused_by == "models.py"


def test_history_prefix_unchanged_after_failed_batch(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, {"mod.py": "x = 1\n"})
    hist = ToolHistory()
    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]
    assistant = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "submit_actions", "arguments": "{}"}},
    ]}
    res = apply_batch(ws, [{"type": "edit", "path": "mod.py", "old": "bad", "new": "good"}])
    hist.commit(initial, assistant, render_envelope(res), native=True, responses=False)
    req = hist.request("sys", "task")
    assert req[:2] == initial
    assert req[-1]["role"] == "tool"
