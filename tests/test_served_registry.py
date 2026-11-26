from pathlib import Path

from router.repl.edit_apply import apply_batch
from router.repl.session import ServedFileRegistry
from router.repl.source_reader import read_files
from router.repl.tool_registry import ToolHistory, validate
from router.workspace import Workspace


def test_second_read_returns_stub(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    reg = ServedFileRegistry()
    first = read_files(tmp_path, ["mod.py"], registry=reg, turn=1, epoch=0, workspace_rev="r1")
    assert "--- mod.py rev:" in first
    assert "1|x = 1" in first
    second = read_files(tmp_path, ["mod.py"], registry=reg, turn=2, epoch=0, workspace_rev="r1")
    assert second.startswith("[UNCHANGED_IN_CONTEXT: mod.py@rev=")
    assert "loaded at turn 1" in second
    assert "1|x = 1" not in second


def test_force_true_returns_full(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    reg = ServedFileRegistry()
    read_files(tmp_path, ["mod.py"], registry=reg, turn=1, epoch=0)
    forced = read_files(tmp_path, ["mod.py"], registry=reg, force=True, turn=2, epoch=0)
    assert "1|x = 1" in forced
    assert "[UNCHANGED_IN_CONTEXT" not in forced
    assert validate("read_files", {"paths": ["mod.py"], "force": True})["force"] is True


def test_small_change_returns_diff(tmp_path: Path) -> None:
    lines = [f"v_{i} = {i}" for i in range(1, 31)]
    (tmp_path / "mod.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    reg = ServedFileRegistry()
    read_files(tmp_path, ["mod.py"], registry=reg, turn=1, epoch=0)

    lines[10] = "v_11 = 999"
    (tmp_path / "mod.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    diff_out = read_files(tmp_path, ["mod.py"], registry=reg, turn=2, epoch=0)
    assert "(diff vs turn 1)" in diff_out
    assert "-v_11 = 11" in diff_out
    assert "+v_11 = 999" in diff_out
    assert "1|v_1 = 1" not in diff_out


def test_large_change_returns_full(tmp_path: Path) -> None:
    lines = [f"v_{i} = {i}" for i in range(1, 11)]
    (tmp_path / "mod.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    reg = ServedFileRegistry()
    read_files(tmp_path, ["mod.py"], registry=reg, turn=1, epoch=0)

    new_lines = [f"changed_{i} = {i * 2}" for i in range(1, 11)]
    (tmp_path / "mod.py").write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    full_out = read_files(tmp_path, ["mod.py"], registry=reg, turn=2, epoch=0)
    assert "(diff vs turn" not in full_out
    assert "1|changed_1 = 2" in full_out


def test_epoch_bump_forces_full(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    reg = ServedFileRegistry()
    read_files(tmp_path, ["mod.py"], registry=reg, turn=1, epoch=0)
    fresh = read_files(tmp_path, ["mod.py"], registry=reg, turn=18, epoch=1)
    assert "1|x = 1" in fresh
    assert "[UNCHANGED_IN_CONTEXT" not in fresh


def test_partial_range_then_uncovered_range_served(tmp_path: Path) -> None:
    content = "\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n"
    (tmp_path / "mod.py").write_text(content, encoding="utf-8")
    reg = ServedFileRegistry()
    read_files(tmp_path, ["mod.py"], start_line=1, end_line=5, registry=reg, turn=1, epoch=0)
    covered = read_files(tmp_path, ["mod.py"], start_line=2, end_line=4, registry=reg, turn=2, epoch=0)
    assert "[UNCHANGED_IN_CONTEXT:" in covered
    uncovered = read_files(tmp_path, ["mod.py"], start_line=10, end_line=15, registry=reg, turn=3, epoch=0)
    assert "10|line_10 = 10" in uncovered


def test_post_edit_window_does_not_stub_full_read(tmp_path: Path) -> None:
    src = tmp_path / "repo"
    src.mkdir()
    lines = "\n".join(f"line_{i} = {i}" for i in range(1, 31)) + "\n"
    (src / "mod.py").write_text(lines, encoding="utf-8")
    ws = Workspace(src, tmp_path / "run")
    reg = ServedFileRegistry()

    res = apply_batch(
        ws,
        [{"type": "edit", "path": "mod.py", "old": "line_2 = 2", "new": "line_2 = 200"}],
        registry=reg,
        turn=1,
        epoch=0,
    )
    assert res.committed == ["mod.py"]
    full_read = read_files(ws.work, ["mod.py"], registry=reg, turn=2, epoch=0)
    assert "25|line_25 = 25" in full_read
    assert "[UNCHANGED_IN_CONTEXT" not in full_read


def test_obs_archive_virtual_read_safe_and_rejects_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "artifacts" / "obs_archive"
    archive.mkdir(parents=True)
    (archive / "turn_3.log").write_text("full pytest trace\nline2\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("do not leak", encoding="utf-8")

    out = read_files(tmp_path, [".lowforge/obs_archive/turn_3.log"], obs_archive_dir=archive)
    assert "1|full pytest trace" in out

    for bad in (
        ".lowforge/obs_archive/../secret.txt",
        ".lowforge/obs_archive/sub/turn_3.log",
        ".lowforge/obs_archive/..\\secret.txt",
    ):
        try:
            read_files(tmp_path, [bad], obs_archive_dir=archive)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected traversal rejection for {bad}")


def test_request_prefix_bytes_identical_across_dedup(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("a = 1\n", encoding="utf-8")
    reg = ServedFileRegistry()
    hist = ToolHistory()
    initial = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"}]

    r1 = read_files(tmp_path, ["mod.py"], registry=reg, turn=1, epoch=0)
    hist.commit(
        initial,
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": "{}"}},
        ]},
        r1,
        native=True,
        responses=False,
    )
    prefix_1 = hist.request("sys", "task")[:2]

    r2 = read_files(tmp_path, ["mod.py"], registry=reg, turn=2, epoch=0)
    hist.commit(
        hist.request("sys", "task"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "read_files", "arguments": "{}"}},
        ]},
        r2,
        native=True,
        responses=False,
    )
    prefix_2 = hist.request("sys", "task")[:2]
    assert prefix_1 == prefix_2
