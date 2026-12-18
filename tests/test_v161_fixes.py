"""Unit tests for v1.6.1 fixes: bin/ preservation, node --test, LowCoverageGuard, Auto Fast Gate."""
import json
from pathlib import Path
import tempfile
import unittest

from router.checks import detect
from router.repl.repo_index import unmatched_prompt_symbols
from router.repl.session import Session
from router.schemas import tool_surface_digest
from router.repl.verification_state import LowCoverageGuard, VerificationState
from router.workspace import Workspace, files, private, safe


class BinWorkspaceAndJsDetectTests(unittest.TestCase):
    def test_nodejs_bin_entrypoint_is_tracked_and_copied(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / "bin").mkdir(parents=True)
            (root / "src").mkdir()
            (root / "package.json").write_text('{"name":"cfg","type":"module"}\n', encoding="utf-8")
            (root / "bin" / "cfg.mjs").write_text("#!/usr/bin/env node\nconsole.log('ok');\n", encoding="utf-8")
            (root / "src" / "index.mjs").write_text("export const x = 1;\n", encoding="utf-8")

            tracked = files(root)
            self.assertIn("bin/cfg.mjs", tracked)
            self.assertIn("src/index.mjs", tracked)
            self.assertFalse(private("bin/cfg.mjs", root=root))

            ws_store = Path(td) / "store"
            ws = Workspace(root, ws_store)
            self.assertTrue((ws.work / "bin" / "cfg.mjs").is_file())
            self.assertIn("bin/cfg.mjs", ws.text("bin/cfg.mjs") and tracked)

    def test_dotnet_and_binary_only_bin_dirs_remain_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            dotnet_root = Path(td) / "dotnet"
            (dotnet_root / "bin" / "Debug" / "net8.0").mkdir(parents=True)
            (dotnet_root / "App.csproj").write_text("<Project />\n", encoding="utf-8")
            (dotnet_root / "Program.cs").write_text("class Program {}\n", encoding="utf-8")
            (dotnet_root / "bin" / "Debug" / "net8.0" / "App.dll").write_bytes(b"MZ\x00\x00")

            tracked = files(dotnet_root)
            self.assertEqual(sorted(tracked), ["App.csproj", "Program.cs"])
            with self.assertRaises(ValueError):
                safe(dotnet_root, "bin/Debug/net8.0/App.dll")

            so_root = Path(td) / "native"
            (so_root / "bin").mkdir(parents=True)
            (so_root / "main.py").write_text("print(1)\n", encoding="utf-8")
            (so_root / "bin" / "tool.so").write_bytes(b"\x7fELF\x00\x00")
            self.assertEqual(sorted(files(so_root)), ["main.py"])

    def test_detect_finds_node_test_without_package_json_script(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "package.json").write_text('{"name":"cfg-engine","type":"module"}\n', encoding="utf-8")
            (root / "test").mkdir()
            (root / "test" / "sample.test.mjs").write_text("import test from 'node:test';\n", encoding="utf-8")

            self.assertEqual(detect(root).splitlines(), ["node --test"])


class LowCoverageAndAutoFastGateTests(unittest.TestCase):
    def test_readonly_tests_with_zero_unmatched_symbols_finish_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "queue.py").write_text(
                "class Worker:\n"
                "    def __init__(self, handler):\n"
                "        self.handler = handler\n"
                "def enqueue(payload):\n"
                "    return payload\n",
                encoding="utf-8",
            )
            prompt = (
                "Serialize with `json.dumps(..., sort_keys=True)`. "
                "Worker calls `handler(job)` and `enqueue(payload)`."
            )
            guard = LowCoverageGuard()
            msg = guard.finish_message(
                workspace_rev="rev1",
                changed_files=1,
                changed_lines=40,
                total_tests_run=14,
                added_test_functions=0,
                tests_passed=True,
                behavioral_smoke_passed=False,
                changed_file_list=["queue.py"],
                repo_prod_files=5,
                task_prompt_chars=len(prompt),
                workspace_root=root,
                task_prompt=prompt,
                requirements_count=0,
                spec_smoke_ok=True,
                editable_test_files=False,
            )
            self.assertIsNone(msg)
            self.assertEqual(guard.unmatched_prompt_symbols, [])

    def test_ledgerflow_style_hidden_spec_or_unmatched_symbol_still_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ledger.py").write_text(
                "class Ledger:\n"
                "    def post(self, entry): pass\n"
                "def price_order(order): return 0\n",
                encoding="utf-8",
            )
            prompt = "Implement `Ledger.post_journal(...)` and `validate_order(...)`."
            guard = LowCoverageGuard()
            msg = guard.finish_message(
                workspace_rev="lf1",
                changed_files=1,
                changed_lines=80,
                total_tests_run=24,
                added_test_functions=0,
                tests_passed=True,
                behavioral_smoke_passed=False,
                changed_file_list=["ledger.py"],
                repo_prod_files=12,
                task_prompt_chars=1200,
                workspace_root=root,
                task_prompt=prompt,
                requirements_count=0,
                spec_smoke_ok=True,
                editable_test_files=False,
            )
            self.assertIsNotNone(msg)
            self.assertIn("Ledger.post_journal", msg)
            self.assertEqual(guard.unmatched_prompt_symbols, ["Ledger.post_journal", "validate_order"])
            self.assertIsNone(
                guard.finish_message(
                    workspace_rev="lf1",
                    changed_files=1,
                    changed_lines=80,
                    total_tests_run=24,
                    added_test_functions=0,
                    tests_passed=True,
                    behavioral_smoke_passed=True,
                    changed_file_list=["ledger.py"],
                    repo_prod_files=12,
                    task_prompt_chars=1200,
                    workspace_root=root,
                    task_prompt=prompt,
                    requirements_count=0,
                    spec_smoke_ok=True,
                    editable_test_files=False,
                )
            )

            # Even when symbols match, unsatisfied spec smoke gate still blocks despite 24/24 public tests.
            (root / "ledger.py").write_text(
                "class Ledger:\n"
                "    def post_journal(self, entry): pass\n"
                "def validate_order(order): return True\n",
                encoding="utf-8",
            )
            guard2 = LowCoverageGuard()
            msg2 = guard2.finish_message(
                workspace_rev="lf2",
                changed_files=1,
                changed_lines=80,
                total_tests_run=24,
                added_test_functions=0,
                tests_passed=True,
                behavioral_smoke_passed=True,
                changed_file_list=["ledger.py"],
                repo_prod_files=12,
                task_prompt_chars=1200,
                workspace_root=root,
                task_prompt=prompt,
                requirements_count=3,
                spec_smoke_ok=False,
                editable_test_files=False,
            )
            self.assertIsNotNone(msg2)
            self.assertIn("spec_smoke_test.py", msg2)

    def test_false_positive_prompt_symbol_filter(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sched.py").write_text(
                "def iter_occurrences(anchor_naive):\n"
                "    return [anchor_naive]\n"
                "def get_or_compute(key, loader, *, on_background=None):\n"
                "    return loader()\n",
                encoding="utf-8",
            )
            prompt = (
                "Serialize with `json.dumps(...)`, clamp `anchor_naive.day`, "
                "call `handler(job)`? Wait: `on_background(fn)` and `iter_occurrences(anchor_naive)`."
            )
            (root / "worker.py").write_text("def run_once(handler): return handler(1)\n", encoding="utf-8")
            self.assertEqual(unmatched_prompt_symbols(root, prompt), [])

    def test_host_auto_fast_gate_credit_and_after_patch_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            state = VerificationState(collected=14)
            digest = state.record_host_pass("revA", "14 passed in 0.08s")
            self.assertEqual(digest.passed, 14)
            self.assertEqual(digest.workspace_rev, "revA")
            self.assertIsNone(state.finish_blocker("revA", root))

            session = object.__new__(Session)
            session.workspace = root
            session.behavioral_smoke_revision = "revA"
            session.verification = state
            session.progress = type("P", (), {"patch_applied": lambda self: None})()
            session.blobs = type("B", (), {"put": lambda self, *a, **k: "b1"})()
            from unittest.mock import patch
            with patch("router.repl.session.admit", return_value=type("A", (), {"text": "ok"})()), \
                 patch("router.repl.session.pyrefly_check", return_value={"status": "skipped_untyped"}):
                session.after_patch(["app.py"], "revB", batch_report={"ok": True})
            self.assertIsNone(session.behavioral_smoke_revision)
            self.assertIsNone(session.verification.digest)

    def test_tool_surface_digest_invariant(self):
        self.assertEqual(
            tool_surface_digest(),
            "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9",
        )
