from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from router.engine import _build_repl_initial_payload
from router.repl.blob_store import BlobStore
from router.repl.edit_apply import apply_batch
from router.repl.repo_index import MAX_INDEXED_PY_FILES, RepoGraph
from router.repl.session import Session
from router.repl.test_tools import TestTools
from router.schemas import ExecutionProfile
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


def test_pytest_collect_handles_filterwarnings_error_and_degrades_gracefully(tmp_path: Path) -> None:
    ws = tmp_path / "pylint_like"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nfilterwarnings = ["error"]\naddopts = "-W error"\n',
        encoding="utf-8",
    )
    (ws / "test_mod.py").write_text(
        "import warnings\n"
        "warnings.warn('legacy api', DeprecationWarning)\n\n"
        "def test_ok():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    run_dir = tmp_path / "run_ok"
    tools = TestTools(ws, run_dir, BlobStore(run_dir / "blobs.db"))
    tools.revision = "r1"
    collected = tools.collect()
    assert collected == 1
    assert tools.last_collection_warning == ""

    digest = tools.run(targets=["test_mod.py"])
    assert digest.scope == "selected"
    assert digest.passed == 1 and digest.failed == 0 and digest.errors == 0

    # Broken conftest (exit 2/4) or collection timeout degrades to 0 without raising RuntimeError.
    broken = tmp_path / "broken_collect"
    broken.mkdir()
    (broken / "conftest.py").write_text("raise RuntimeError('plugin missing')\n", encoding="utf-8")
    (broken / "test_good.py").write_text("def test_pass():\n    assert True\n", encoding="utf-8")
    run_dir2 = tmp_path / "run_broken"
    tools2 = TestTools(broken, run_dir2, BlobStore(run_dir2 / "blobs.db"))
    assert tools2.collect() == 0
    assert "pytest collection degraded" in tools2.last_collection_warning

    # Session.enter_phase degrades cleanly when REPL collect fails.
    session = object.__new__(Session)
    session.workspace = broken
    session.phase = None
    session.max_turns = 20
    session.exploration_limit = 5
    session.profile = ExecutionProfile(mode="standard", reason="default")
    session.container = SimpleNamespace(
        request=lambda op, **kw: {"status": "error", "stdout": "", "error": {"type": "RuntimeError", "message": "boom"}}
    )
    session.enter_phase(0, "rev-broken")
    assert session.verification.collected == 0
    assert "collection degraded" in session.collection_notice
