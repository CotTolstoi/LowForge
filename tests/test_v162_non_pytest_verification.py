import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from router.repl.session import Session
from router.repl.verification_state import VerificationState
from router.schemas import tool_surface_digest
from router.verification import is_test_runner


class NonPytestVerificationTests(unittest.TestCase):
    def test_is_test_runner_recognizes_js_and_rejects_syntax_checks(self):
        self.assertTrue(is_test_runner(["node", "tests/filter.test.js"]))
        self.assertTrue(is_test_runner(["node", "--test"]))
        self.assertTrue(is_test_runner(["node", "--test", "test/config.test.js"]))
        self.assertTrue(is_test_runner(["npm", "test"]))
        self.assertTrue(is_test_runner(["bun", "test"]))
        self.assertTrue(is_test_runner(["deno", "test"]))
        self.assertTrue(is_test_runner(["npx", "vitest", "run"]))
        self.assertTrue(is_test_runner(["jest"]))

        self.assertFalse(is_test_runner(["node", "--check", "tests/filter.test.js"]))
        self.assertFalse(is_test_runner(["node", "-c", "tests/filter.test.js"]))
        self.assertFalse(is_test_runner(["node", "-e", "console.log('ok')"]))
        self.assertFalse(is_test_runner(["node", "app.js"]))
        self.assertFalse(is_test_runner(["npm", "run", "build"]))
        self.assertFalse(is_test_runner(["python", "check.py"]))

    def test_record_host_pass_parses_node_spec_tap_and_plain_outputs(self):
        state = VerificationState(collected=0)

        spec_report = "ℹ tests 28\nℹ suites 4\nℹ pass 26\nℹ fail 0\nℹ skipped 2\n"
        digest = state.record_host_pass("rev1", spec_report)
        self.assertEqual(digest.passed, 26)
        self.assertEqual(digest.skipped, 2)
        self.assertTrue(state.has_passing_digest("rev1"))
        self.assertFalse(state.has_passing_digest("rev2"))

        tap_digest = state.record_host_pass("rev2", "# tests 14\n# pass 14\n# fail 0\n")
        self.assertEqual(tap_digest.passed, 14)

        plain_digest = state.record_host_pass("rev3", "filter tests ok\n")
        self.assertEqual(plain_digest.passed, 1)

    def test_zero_collected_accepts_passing_host_digest_without_python_smoke(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.js").write_text("export const x = 1;\n", encoding="utf-8")

            state = VerificationState(collected=0)
            self.assertIsNotNone(state.finish_blocker("rev1", root))

            state.record_host_pass("rev1", "ℹ pass 28\nℹ fail 0\n")
            self.assertIsNone(state.finish_blocker("rev1", root))
            self.assertIsNotNone(state.finish_blocker("rev2", root))

            session = object.__new__(Session)
            session.workspace = root
            session.verification = state
            session.container = MagicMock()
            self.assertIsNone(session.finish_blocker("rev1", ["app.js"]))
            session.container.request.assert_not_called()

    def test_tool_surface_digest_unchanged(self):
        self.assertEqual(
            tool_surface_digest(),
            "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9",
        )


if __name__ == "__main__":
    unittest.main()
