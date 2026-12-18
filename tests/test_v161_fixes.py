"""Unit tests for v1.6.1 fixes: bin/ preservation, node --test, LowCoverageGuard, Auto Fast Gate."""
import json
from pathlib import Path
import tempfile
import unittest

from router.checks import detect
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
