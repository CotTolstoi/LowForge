"""Offline unit tests for LowForge v1.7.2 Research efficiency and telemetry optimizations."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from router import VERSION
from router.engine import Engine, _build_repl_initial_payload, validate_project
from router.providers import Router
from router.repl import session as session_mod
from router.repl.blob_store import BlobStore
from router.repl.hooks import CompletionLoop, Progress
from router.repl.pytest_digest import TestDigest
from router.repl.repo_index import LAZY_PY_FILE_THRESHOLD, RepoGraph
from router.repl.session import Session
from router.repl.source_reader import READ_BUDGET, read_files
from router.repl.test_tools import LARGE_REPO_PY_THRESHOLD, suggest_candidate_tests
from router.repl.tool_registry import ToolHistory, retry_guidance
from router.repl.verification_state import VerificationState
from router.schemas import PROFILES, tool_surface_digest
from router.store import Store
from tests.test_router import model


def test_p1_proportional_outline_and_hint_prioritization(tmp_path: Path) -> None:
    repo = tmp_path / "mono_repo"
    (repo / "pkg").mkdir(parents=True)

    # Monolithic file (>20k chars of AST signatures) must not starve other modules.
    methods = "\n".join(f"    def method_{i:03d}(self, arg_{i}: int) -> int:\n        return arg_{i}\n" for i in range(420))
    (repo / "pkg" / "monolith.py").write_text(f"class MegaClass:\n{methods}", encoding="utf-8")
    for idx in range(30):
        (repo / "pkg" / f"mod_{idx:02d}.py").write_text(
            f"from pkg.monolith import MegaClass\nclass Worker{idx}:\n    def run(self):\n        return MegaClass()\n",
            encoding="utf-8",
        )
    (repo / "pkg" / "mock_target.py").write_text(
        "class MockRenderer:\n    def render_qualname(self, obj):\n        return str(obj)\n",
        encoding="utf-8",
    )

    graph = RepoGraph(repo)
    outline_plain = graph.render_outline(target_tokens=4000)
    assert len(outline_plain) <= 16_000
    assert "more symbols]" in outline_plain
    included_mods = sum(1 for idx in range(30) if f"pkg/mod_{idx:02d}.py:" in outline_plain)
    assert included_mods >= 20

    # Goal hint promotes matching module even if followed by long doc/HTML paths.
    outline_hinted = graph.render_outline(
        target_tokens=4000,
        query_text=(
            "Bug in MockRenderer.render_qualname when mocked classes render bases\n"
            "See requirements/docs.txt and doc/_build/html/api/example.html\n"
        ),
    )
    assert "pkg/mock_target.py:" in outline_hinted
    assert outline_hinted.index("pkg/mock_target.py:") < outline_hinted.index("pkg/mod_00.py:")

    # Lazy outline and _build_repl_initial_payload also promote hinted files.
    lazy_repo = tmp_path / "lazy_repo"
    lazy_repo.mkdir()
    for i in range(LAZY_PY_FILE_THRESHOLD + 40):
        sub = lazy_repo / f"p_{i // 50:02d}"
        sub.mkdir(exist_ok=True)
        (sub / f"f_{i:03d}.py").write_text(f"X = {i}\n", encoding="utf-8")
    (lazy_repo / "deep" / "sub" / "pkg").mkdir(parents=True)
    (lazy_repo / "deep" / "sub" / "pkg" / "autodetector.py").write_text("class MigrationAutodetector: pass\n", encoding="utf-8")

    lazy_graph = RepoGraph(lazy_repo)
    assert lazy_graph.lazy is True
    lazy_outline = lazy_graph.render_outline(
        target_tokens=4000,
        query_text="MigrationAutodetector fails on through model",
    )
    assert "deep/sub/pkg/autodetector.py" in lazy_outline
    assert len(lazy_graph._parsed_files) == 0

    many_files = [f"a_{i:03d}.py" for i in range(250)] + ["deep/sub/pkg/autodetector.py"]
    payload = _build_repl_initial_payload(
        goal="Fix MigrationAutodetector dependency resolution",
        files_tree=many_files,
        verification_commands=[],
        feedback="start",
        acceptance_criteria={},
        available_check_stages=[],
    )
    assert "deep/sub/pkg/autodetector.py" in payload["files"]
    assert payload["files"][0] == "deep/sub/pkg/autodetector.py"


def test_p2_directory_listing_dir_grep_and_bounded_test_hits(tmp_path: Path) -> None:
    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    (tmp_path / "pkg" / "core.py").write_text("def target_token():\n    return 'core'\n", encoding="utf-8")
    (tmp_path / "pkg" / "sub" / "helper.py").write_text("def helper_fn():\n    return target_token()\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_core.py").write_text("def test_target():\n    assert 'target_token'\n", encoding="utf-8")

    # Many entries in a directory are bounded to 80 + [+N more entries]
    big_dir = tmp_path / "many"
    big_dir.mkdir()
    for i in range(95):
        (big_dir / f"item_{i:03d}.py").write_text("X = 1\n", encoding="utf-8")

    graph = RepoGraph(tmp_path)

    # 1. Directory listing without grep_pattern
    dir_out = read_files(tmp_path, ["pkg"], repo_graph=graph)
    assert "--- dir: pkg/" in dir_out
    assert "sub/" in dir_out
    assert "core.py" in dir_out

    many_out = read_files(tmp_path, ["many"], repo_graph=graph)
    assert "[+15 more entries]" in many_out

    # 2. Recursive directory grep (including test directory when scoped)
    pkg_grep = read_files(tmp_path, ["pkg"], grep_pattern="target_token", repo_graph=graph)
    assert "pkg/core.py:1|" in pkg_grep
    assert "pkg/sub/helper.py:2|" in pkg_grep
    assert "tests/test_core.py" not in pkg_grep

    test_dir_grep = read_files(tmp_path, ["tests"], grep_pattern="target_token", repo_graph=graph)
    assert "tests/test_core.py:2|" in test_dir_grep

    # 3. Repo-wide grep includes bounded test hits separately from prod hits
    wide_grep = read_files(tmp_path, [], grep_pattern="target_token", repo_graph=graph)
    assert "--- grep: target_token ---" in wide_grep
    assert "pkg/core.py:1|" in wide_grep
    assert "--- grep (tests): target_token ---" in wide_grep
    assert "tests/test_core.py:2|" in wide_grep

    # 4. Path traversal and obs_archive directory remain protected
    obs_dir = tmp_path / "obs_archive"
    obs_dir.mkdir()
    with pytest.raises(ValueError):
        read_files(tmp_path, ["../outside"], obs_archive_dir=obs_dir, repo_graph=graph)
    with pytest.raises(ValueError):
        read_files(tmp_path, [".lowforge/obs_archive"], obs_archive_dir=obs_dir, repo_graph=graph)


def test_p3_progress_research_batching_and_post_edit_signals(tmp_path: Path) -> None:
    prog = Progress(max_turns=30, exploration_limit=5, research_limit=8)

    # Parallel batch and line-range pagination do NOT trigger consecutive_single_reads
    for _ in range(4):
        prog.turn(repl=False)
        prog.record_read_files(1, has_line_range=True)
    assert prog.consecutive_single_reads == 0

    for _ in range(4):
        prog.turn(repl=False)
        prog.record_read_files(1, parallel_batch=True)
    assert prog.consecutive_single_reads == 0
    assert prog.research_turns_since_patch == 8
    assert any("8 research turns without a patch" in n for n in prog.notices())

    # Patch resets research counter; synthetic 0-test error does NOT clear tests_run_since_patch == 0
    prog.patch_applied(suggested_test="tests/test_mod.py")
    assert prog.research_turns_since_patch == 0
    prog.test_completed(1, frozenset({"err"}), passed=0, synthetic_error=True)
    assert prog.tests_run_since_patch == 0

    for _ in range(3):
        prog.turn(repl=True)
    notices = prog.notices()
    assert any("3 post-edit py_repl turns without a passing test run" in n for n in notices)
    assert any("print(lf.test.run(targets=['tests/test_mod.py']))" in n for n in notices)

    # Passing test clears post_patch_repl_turns
    prog.test_completed(0, frozenset(), passed=10)
    assert prog.passing_test_since_patch is True
    assert prog.post_patch_repl_turns == 0
    assert not any("post-edit py_repl turns" in n for n in prog.notices())

    # Session.turn counts parallel py_repl in _repl_calls
    sess = object.__new__(Session)
    sess.progress = Progress(max_turns=20)
    sess.pending = None
    sess.turn({
        "_tool_exchange": ([{"role": "user", "content": "g"}], {"role": "assistant", "content": ""}, True, False),
        "_repl_calls": [{"tool": "read_files", "args": {"paths": ["a.py"]}}, {"tool": "py_repl", "args": {"code": "1"}}],
    }, 1)
    assert sess.progress.repl_turns_since_patch == 1
    assert sess.progress.research_turns_since_patch == 1


def test_p4_candidate_tests_filtering_and_actionable_after_patch(tmp_path: Path) -> None:
    ws = tmp_path / "dj_like"
    (ws / "django" / "db" / "models").mkdir(parents=True)
    (ws / "django" / "db" / "models" / "expressions.py").write_text("class When: pass\n", encoding="utf-8")
    (ws / "django" / "test").mkdir(parents=True)
    for helper in ("html.py", "utils.py", "client.py", "runner.py"):
        (ws / "django" / "test" / helper).write_text("class Helper: pass\n", encoding="utf-8")
    (ws / "pkg" / "testing").mkdir(parents=True)
    (ws / "pkg" / "testing" / "util.py").write_text("def make_app(): pass\n", encoding="utf-8")
    (ws / "tests" / "expressions_case").mkdir(parents=True)
    (ws / "tests" / "expressions_case" / "tests.py").write_text("def test_when(): pass\n", encoding="utf-8")
    (ws / "tests" / "expressions_case" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "tests" / "conftest.py").write_text("", encoding="utf-8")
    (ws / "tests" / "runtests.py").write_text("", encoding="utf-8")
    for i in range(LARGE_REPO_PY_THRESHOLD + 5):
        (ws / f"pad_{i:03d}.py").write_text("X = 1\n", encoding="utf-8")

    cands = suggest_candidate_tests(ws, ["django/db/models/expressions.py"], limit=5)
    assert cands[0] == "tests/expressions_case/tests.py"
    assert not any(c.startswith("django/test/") for c in cands)
    assert not any("/testing/" in c for c in cands)
    assert not any(c.endswith(("__init__.py", "conftest.py")) for c in cands)

    blobs = BlobStore(tmp_path / "blobs.db")
    sess = object.__new__(Session)
    sess.workspace = ws
    sess.blobs = blobs
    sess.obs_archive_dir = None
    sess.phase = 0
    sess.progress = Progress(max_turns=20)
    sess.verification = VerificationState(collected=0, allow_scoped=True, collection_deferred=True, detected_runner="django_runtests")
    sess.behavioral_smoke_revision = None
    sess.patch_notice = ""
    sess.repo_graph = None
    sess.after_patch(["django/db/models/expressions.py"], "rev2", batch_report={"ok": True})
    assert "Next: call print(lf.test.run(targets=['tests/expressions_case/tests.py']))" in sess.patch_notice
    assert "Suggested targeted test files: tests/expressions_case/tests.py" in sess.patch_notice
    assert sess.progress.suggested_test_target == "tests/expressions_case/tests.py"


def test_p5_p6_guidance_truncation_hint_telemetry_and_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. retry_guidance(True) no longer tells native mode to use py_repl for all inspection
    assert "Use read_files for repository inspection" in retry_guidance(True)
    assert "Use py_repl for all repository inspection." not in retry_guidance(True)
    assert "Use py_repl for all repository inspection." in retry_guidance(False)

    # 2. >32k truncation includes symbol_queries / grep_pattern navigation hint
    big_file = tmp_path / "big.py"
    big_file.write_text("".join(f"def fn_{i}():\n    return {i}\n" for i in range(1600)), encoding="utf-8")
    partial = read_files(tmp_path, ["big.py"])
    assert len(partial) <= READ_BUDGET + 512
    assert "remaining_lines: big.py" in partial
    assert "symbol_queries" in partial and "grep_pattern" in partial

    # 3. Telemetry records bounded paths/flags on read_files and repl_output on parallel py_repl
    class LocalSession(session_mod.Session):
        maybe_compact = None

        def __init__(self, workspace, run_dir, *args, **kwargs):
            self.workspace = workspace
            self.blobs = BlobStore(run_dir / "blobs.db")
            self.history = ToolHistory()
            self.repo_graph = RepoGraph(workspace)
            self.repository_ast_index = "app.py:"
            self.verification = VerificationState(
                collected=10,
                allow_scoped=True,
                digest=TestDigest(session_mod.repl_revision(workspace), "all", 10, 0, 0, 0, 0.1),
            )
            self.low_coverage = session_mod.LowCoverageGuard()
            self.progress = Progress(10, 5)
            self.completion_loop = CompletionLoop()
            self.phase = 0
            self.pending = None
            self.patch_notice = ""
            self.batch_reads = ""
            self.collection_notice = ""
            self.active_skills = []
            self.profile = SimpleNamespace(mode="standard", reason="test", escalated_turn=None)
            self.behavioral_smoke_revision = None
            self.audit_rounds = 0
            self.workspace_seq = 0
            self.edit_failure_counts = {}
            self.current_epoch = 0
            self.line_style = "plain"
            self.served = session_mod.ServedFileRegistry()
            self._served_lock = threading.Lock()
            self.phase_start_python = session_mod._snapshot_python_sources(workspace)
            self._phase_offload_count = 0
            self.container = SimpleNamespace(
                request=lambda op, **kw: {"status": "ok", "stdout": "hi\n", "stderr": "", "error": None, "blobs_created": []}
            )

        def start(self):
            return None

        def close(self):
            return None

        def enter_phase(self, phase, revision, remaining_calls=None):
            self.phase = phase

        def sync_completion(self, revision):
            self.completion_loop.sync(revision, (revision, "all", 10, 0, 0))
            return self.completion_loop

        def finish_blocker(self, revision, smoke_paths):
            return None

    monkeypatch.setattr(session_mod, "Session", LocalSession)
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")

    root = tmp_path / "repo_tel"
    root.mkdir()
    (root / "app.py").write_text("VAL = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    store = Store(tmp_path / "store")
    store.put("model", model(code_protocol="native"))
    store.put(
        "project",
        validate_project(
            {
                "id": "p_tel",
                "name": "Telemetry",
                "root": str(root),
                "goal": "Inspect and finish",
                "max_calls": 6,
                "max_steps": 6,
                "review": False,
                "commands": "{python} -B -c \"import app\"",
                "model_preflight": False,
            },
            store.folder,
        ),
    )

    turn = {"n": 0}

    def transport(base, route, key, body, timeout):
        turn["n"] += 1
        if turn["n"] == 1:
            return {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"], "grep_pattern": "VAL"})}},
                        ],
                    }
                }]
            }
        if turn["n"] == 2:
            return {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c2", "type": "function", "function": {"name": "read_files", "arguments": json.dumps({"paths": ["app.py"]})}},
                            {"id": "c3", "type": "function", "function": {"name": "py_repl", "arguments": json.dumps({"code": "print('hi')"})}},
                        ],
                    }
                }]
            }
        return {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "c4", "type": "function", "function": {"name": "submit_actions", "arguments": json.dumps({"summary": "Done", "actions": [], "finish": True})}},
                    ],
                }
            }]
        }

    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        run = engine.start("p_tel")
        engine.thread.join(10)
        assert not engine.thread.is_alive()
        saved = store.get("run", run["id"])
        assert saved["status"] == "done"
        events = saved["repl_completion_events"]
        rf_evs = [e for e in events if e.get("event") == "tool_executed" and e.get("tool") == "read_files"]
        assert len(rf_evs) == 2
        assert rf_evs[0]["paths"] == ["app.py"]
        assert rf_evs[0]["has_grep"] is True
        assert rf_evs[1]["paths"] == ["app.py"]
        assert rf_evs[1]["has_grep"] is False
        assert any(e.get("event") == "repl_output" and e.get("stdout_chars") == 3 for e in events)
    finally:
        engine.close()
        store.close()

    # 4. Invariants preserved
    assert tool_surface_digest() == "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"
    assert VERSION == "1.7.16"
    assert PROFILES["fast_low_reasoning"].t_high == 95_000


def test_symbol_queries_without_a_definition_are_named(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("class Base:\n    def run(self):\n        pass\n\nclass Child(Base):\n    pass\n", encoding="utf-8")
    text = read_files(tmp_path, symbol_queries=["Base.run", "Child.run"])
    assert "| Base.run |" in text and "outside test directories: Child.run;" in text
    assert "outside test directories" not in read_files(tmp_path, symbol_queries=["Base.run"])
