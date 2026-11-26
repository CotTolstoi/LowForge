import ast
from pathlib import Path

from benchmarks.fixtures_v16.generate_fixtures import generate_micro_suite, generate_stress_repo
from router.repl.blob_store import BlobStore
from router.repl.lite import classify
from router.repl.test_tools import TestTools


def test_micro_suite_generates_7_lite_and_3_escalation_tasks(tmp_path: Path) -> None:
    manifest = generate_micro_suite(tmp_path / "micro_suite")
    assert len(manifest) == 10

    lite_count = 0
    std_count = 0
    for item in manifest:
        task_dir = Path(item["path"])
        profile, _preload = classify(task_dir, item["goal"], {"lite_host_checks": True})
        assert profile.mode == item["expected_mode"]
        if profile.mode == "lite":
            lite_count += 1
            blobs = BlobStore(tmp_path / f"blobs_{item['id']}.db")
            tools = TestTools(task_dir, tmp_path / f"run_{item['id']}", blobs)
            digest = tools.run()
            assert digest.passed >= 1 and digest.failed == 0 and digest.errors == 0
        else:
            std_count += 1

    assert lite_count == 7
    assert std_count == 3


def test_stress_repo_generator_produces_200_valid_ast_modules(tmp_path: Path) -> None:
    info = generate_stress_repo(tmp_path / "stress_repo", module_count=200)
    assert info["module_count"] == 200
    assert len(info["modules"]) == 200
    for rel in info["modules"]:
        src = (tmp_path / "stress_repo" / rel).read_text(encoding="utf-8")
        ast.parse(src, filename=rel)
