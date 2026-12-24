from __future__ import annotations

from pathlib import Path

from router.engine import _build_repl_initial_payload
from router.repl.edit_apply import apply_batch
from router.repl.repo_index import MAX_INDEXED_PY_FILES, RepoGraph
from router.workspace import MAX_FILE, Workspace, files


def test_oversized_python_file_skipped_from_index_but_preserved_in_work_and_protected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "normal.py").write_text("from pkg import big_rules\nVALUE = big_rules.NUM\n", encoding="utf-8")
    big_content = "NUM = 42\n" + ("# padding\n" * 60_000)
    assert len(big_content.encode("utf-8")) > MAX_FILE
    (root / "pkg" / "big_rules.py").write_text(big_content, encoding="utf-8")

    skipped: list[str] = []
    tracked = files(root, skipped=skipped)
    assert "pkg/normal.py" in tracked
    assert "pkg/big_rules.py" not in tracked
    assert skipped == ["pkg/big_rules.py"]

    ws = Workspace(root, tmp_path / "run")
    assert ws.oversized_skipped == ["pkg/big_rules.py"]
    assert (ws.work / "pkg" / "big_rules.py").is_file()
    assert ws.changes() == []

    # Mutating or reading the oversized skipped file remains blocked.
    try:
        ws.text("pkg/big_rules.py")
        raise AssertionError("Expected ws.text to reject oversized file")
    except ValueError as err:
        assert "завеликий" in str(err).lower()

    try:
        ws.apply([{"type": "write", "path": "pkg/big_rules.py", "content": "NUM = 1\n"}])
        raise AssertionError("Expected ws.apply to reject oversized_skipped file")
    except ValueError as err:
        assert "oversized_skipped" in str(err)

    batch = apply_batch(ws, [{"type": "write", "path": "pkg/big_rules.py", "content": "NUM = 1\n"}])
    assert batch.failed == ["pkg/big_rules.py"]
    assert batch.outcomes[0].code == "E_INVALID"
    assert "oversized_skipped" in batch.outcomes[0].suggestion


def test_large_repo_over_6000_files_does_not_fail_workspace_init(tmp_path: Path) -> None:
    root = tmp_path / "big_repo"
    root.mkdir()
    for bucket in range(62):
        subdir = root / f"pkg_{bucket:02d}"
        subdir.mkdir()
        for idx in range(100):
            (subdir / f"m_{idx:02d}.py").write_text(f"V = {idx}\n", encoding="utf-8")

    tracked = files(root)
    assert len(tracked) == 6200

    ws = Workspace(root, tmp_path / "run")
    assert len(ws.before) == 6200


def test_turn1_payload_and_repograph_stay_bounded_on_large_repos(tmp_path: Path) -> None:
    many_files = [f"pkg_{i // 100:02d}/sub_{i % 10}/mod_{i}.py" for i in range(6500)]
    payload = _build_repl_initial_payload(
        goal="Fix bug",
        files_tree=many_files,
        verification_commands=[["{python}", "-m", "compileall", "-q", "."]],
        feedback="start",
        acceptance_criteria={},
        available_check_stages=["fast"],
        oversized_skipped=["sympy/rubi/sine.py"],
    )
    assert len(payload["files"]) == 200
    assert payload["files_truncated"] is True
    assert payload["files_total_count"] == 6500
    assert len(payload["top_level_dirs"]) == 30
    assert payload["oversized_skipped"] == ["sympy/rubi/sine.py"]
    assert payload["oversized_skipped_count"] == 1

    small_payload = _build_repl_initial_payload(
        goal="Fix small",
        files_tree=["a.py", "b.py"],
        verification_commands=[],
        feedback="start",
        acceptance_criteria={},
        available_check_stages=[],
    )
    assert small_payload["files"] == ["a.py", "b.py"]
    assert "files_truncated" not in small_payload

    repo = tmp_path / "graph_repo"
    repo.mkdir()
    (repo / "core.py").write_text("def core_entry():\n    return 1\n", encoding="utf-8")
    (repo / "huge.py").write_text("X = 1\n" * 120_000, encoding="utf-8")
    graph = RepoGraph(repo)
    outline = graph.render_outline(target_tokens=4000)
    assert len(outline) <= 16_000
    assert "core_entry" in outline
    assert "huge.py" not in outline
    assert graph.ranked_files() == ["core.py"]
    assert MAX_INDEXED_PY_FILES == 2500
