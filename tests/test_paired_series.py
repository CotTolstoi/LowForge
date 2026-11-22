import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import os
import sys
from unittest.mock import patch

from benchmarks.run_v13_paired_series import build_schedule, load_frozen_suite, run_schedule


class PairedScheduleTests(unittest.TestCase):
    def test_schedule_keeps_arms_adjacent_and_separate_by_hypothesis(self):
        manifest = {
            "tasks": {"mode1": ["alpha", "beta"], "mode2": ["gamma"]},
            "repetitions_per_task_harness_model": 3,
        }
        schedule = build_schedule(manifest, "0" * 64, seed=42)
        self.assertEqual(schedule["primary"], {
            "arms": ["v1.2.0-bench-restored", "v1.3"], "pairs": 9, "cells": 18,
        })
        self.assertEqual(schedule["fast_path_secondary"]["pairs"], 6)
        self.assertEqual(schedule["model_cells_total"], 30)
        self.assertTrue(schedule["fast_path_secondary"]["analyzed_separately"])
        rows = schedule["schedule"]
        for index in range(0, len(rows), 2):
            pair = rows[index:index + 2]
            self.assertEqual(pair[0]["pair_id"], pair[1]["pair_id"])
            self.assertEqual({row["within_pair_order"] for row in pair}, {1, 2})
            self.assertEqual(pair[1]["execution_order"], pair[0]["execution_order"] + 1)

    def test_same_seed_reproduces_schedule(self):
        manifest = {"tasks": {"mode1": ["alpha"], "mode2": ["beta"]},
                    "repetitions_per_task_harness_model": 2}
        one = build_schedule(manifest, "1" * 64, seed=7)
        two = build_schedule(manifest, "1" * 64, seed=7)
        self.assertEqual(one["schedule"], two["schedule"])

    def test_frozen_manifest_and_payload_hashes_are_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            payload = root / "payload.txt"
            payload.write_text("fixture", encoding="utf-8")
            digest = hashlib.sha256(payload.read_bytes()).hexdigest()
            data = {"files": {"payload.txt": digest}}
            raw = json.dumps(data).encode("utf-8")
            (root / "manifest.json").write_bytes(raw)
            (root / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest(), encoding="ascii")
            self.assertEqual(load_frozen_suite(root)[0], data)
            payload.write_text("changed", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "payload mismatch"):
                load_frozen_suite(root)

    def test_explicit_adapter_execution_records_results_and_redacts_keys(self):
        manifest = {"tasks": {"mode1": ["alpha"], "mode2": ["beta"]},
                    "repetitions_per_task_harness_model": 1}
        schedule = build_schedule(manifest, "0" * 64, seed=4)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "fixtures").mkdir()
            for task in ("alpha", "beta"):
                (root / "fixtures" / task).mkdir()
            code = ("import json,os; print(os.environ['LOWFORGE_TEST_KEY']); "
                    "print(json.dumps(dict(acceptance=True,status='accepted')))")
            with patch.dict(os.environ, {"LOWFORGE_TEST_KEY": "do-not-leak-this"}):
                result = run_schedule(
                    schedule, root, [sys.executable, "-c", code], root / "artifacts", 10,
                    ["LOWFORGE_TEST_KEY"])
            cells = [cell for pair in result["pair_results"] for attempt in pair["attempts"]
                     for cell in attempt["cells"]]
            self.assertEqual(len(cells), schedule["model_cells_total"])
            self.assertTrue(all(cell["acceptance"] for cell in cells))
            self.assertTrue(all("do-not-leak-this" not in cell["stdout"] for cell in cells))
            self.assertTrue(all("[REDACTED]" in cell["stdout"] for cell in cells))


if __name__ == "__main__":
    unittest.main()
