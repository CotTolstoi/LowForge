import json
from pathlib import Path

from benchmarks.fixtures_v16.generate_fixtures import generate_stress_repo
from router.engine import _with_first_turn_repo_outline
from router.repl.repo_index import RepoGraph, build_pagerank_repo_map
from router.repl.source_reader import read_files
from router.repl.tool_registry import ToolHistory, validate
from router.schemas import repl_tool_surface, tool_surface_digest


def test_pagerank_ranks_core_module_with_compound_and_private_weights(tmp_path: Path) -> None:
    (tmp_path / "core_engine.py").write_text(
        "def process_transaction_batch(items):\n    return len(items)\n",
        encoding="utf-8",
    )
    (tmp_path / "helper.py").write_text(
        "def _internal_helper():\n    return 1\n",
        encoding="utf-8",
    )
    for i in range(4):
        (tmp_path / f"consumer_{i}.py").write_text(
            "from core_engine import process_transaction_batch\n"
            "from helper import _internal_helper\n"
            "def run():\n"
            "    _internal_helper()\n"
            "    return process_transaction_batch([1, 2])\n",
            encoding="utf-8",
        )

    graph = RepoGraph(tmp_path)
    scores = graph.scores
    assert scores["core_engine.py"] > scores["helper.py"]
    assert scores["core_engine.py"] > scores["consumer_0.py"]


def test_pagerank_outline_is_4k_bounded_task_independent_and_precedes_task_prompt(tmp_path: Path) -> None:
    repo = tmp_path / "stress"
    generate_stress_repo(repo, module_count=200)

    map_a = build_pagerank_repo_map(repo, target_tokens=4000)
    map_b = build_pagerank_repo_map(repo, target_tokens=4000)
    assert map_a == map_b
    assert 0 < len(map_a) <= 16_000
    assert "[repository AST index truncated]" in map_a

    session_like = type(
        "FirstTurn",
        (),
        {"repository_ast_index": map_a, "history": ToolHistory()},
    )()
    payload = _with_first_turn_repo_outline({"goal": "TASK_PROMPT_XYZ"}, session_like)
    encoded = json.dumps(payload)
    assert encoded.index("repository_ast_index") < encoded.index("TASK_PROMPT_XYZ")


def test_repograph_incremental_update_reflects_edits_and_deletions(tmp_path: Path) -> None:
    (tmp_path / "alpha.py").write_text("def old_fn(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "beta.py").write_text("from alpha import old_fn\n\ndef use():\n    return old_fn(1)\n", encoding="utf-8")

    graph = RepoGraph(tmp_path)
    assert graph.query_symbols(["old_fn"])[0]["path"] == "alpha.py"
    assert graph.query_symbols(["new_fn"]) == []

    (tmp_path / "alpha.py").write_text("def new_fn(x, y):\n    return x + y\n", encoding="utf-8")
    (tmp_path / "gamma.py").write_text("from alpha import new_fn\n\ndef call():\n    return new_fn(1, 2)\n", encoding="utf-8")
    graph.update(["alpha.py", "gamma.py"])

    res = graph.query_symbols(["new_fn"])
    assert len(res) == 1
    assert res[0]["signature"] == "def new_fn(x, y)"
    assert "gamma.py" in res[0]["callers"]
    assert graph.query_symbols(["old_fn"]) == []

    (tmp_path / "gamma.py").unlink()
    graph.update(["gamma.py"])
    res_after = graph.query_symbols(["new_fn"])
    assert "gamma.py" not in res_after[0]["callers"]


def test_read_files_symbol_queries_and_grep_pattern_preserve_4_tool_surface(tmp_path: Path) -> None:
    (tmp_path / "billing.py").write_text(
        "class InvoiceLedger:\n    def settle_invoice(self, amount: int) -> int:\n        return amount\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "from billing import InvoiceLedger\n\ndef handle():\n    return InvoiceLedger().settle_invoice(10)\n",
        encoding="utf-8",
    )
    graph = RepoGraph(tmp_path)

    validated_sym = validate("read_files", {"paths": [], "symbol_queries": ["settle_invoice"]})
    assert validated_sym["symbol_queries"] == ["settle_invoice"]

    sym_out = read_files(tmp_path, [], symbol_queries=["settle_invoice"], repo_graph=graph)
    assert "billing.py:2-3" in sym_out
    assert "InvoiceLedger.settle_invoice" in sym_out
    assert "api.py" in sym_out

    validated_grep = validate("read_files", {"grep_pattern": r"settle_invoice\("})
    assert validated_grep["grep_pattern"] == r"settle_invoice\("

    grep_out = read_files(tmp_path, ["api.py"], grep_pattern=r"settle_invoice\(", repo_graph=graph)
    assert "api.py:4|" in grep_out
    assert "billing.py" not in grep_out

    surface = repl_tool_surface()
    assert [t["function"]["name"] for t in surface] == ["read_files", "submit_actions", "py_repl", "py_poll"]
    assert len(tool_surface_digest()) == 64


def test_documentation_inside_a_signature_does_not_crowd_out_the_other_answers(tmp_path: Path) -> None:
    doc = "A long explanation of this parameter. " * 300
    (tmp_path / "app.py").write_text(
        "class App:\n"
        f"    def __init__(self, path, /, title: Annotated[str, Doc({doc!r})] = 'x', *args, debug: Annotated[bool, Doc({doc!r})],"
        f" tags: Annotated[list, Doc({doc!r})] = None, **extra) -> None:\n        pass\n\n"
        "    def add_route(self, path: str) -> None:\n        pass\n\n"
        "def run(app: App) -> int:\n    return 0\n", encoding="utf-8")

    out = read_files(tmp_path, [], symbol_queries=["App.__init__", "App.add_route", "run"])

    assert "def __init__(self, path, /, title=..., *args, debug, tags=..., **extra) |" in out
    assert "def add_route(self, path: str) -> None" in out and "def run(app: App) -> int" in out
    assert len(out) < 1000
    assert "def __init__(self, path, /, title=..., *args" in RepoGraph(tmp_path).render_outline()
