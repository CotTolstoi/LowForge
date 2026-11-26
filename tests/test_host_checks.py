import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from router.repl.host_checks import ruff_available, ruff_check, syntax_check
from router.repl.session import Session


def test_syntax_error_returns_line_and_context() -> None:
    source = "\n".join([
        "def ok():",
        "    return 1",
        "",
        "def broken(",
        "    return 2",
        "",
        "def tail():",
        "    return 3",
    ])
    err = syntax_check("pkg/mod.py", source)
    assert err is not None
    assert err["path"] == "pkg/mod.py"
    assert err["line"] in (4, 5)
    assert "4|def broken(" in err["context"]


def test_valid_python_and_non_python_return_none() -> None:
    assert syntax_check("pkg/mod.py", "def f(x):\n    return x + 1\n") is None
    assert syntax_check("README.md", "# not python {{{") is None


def test_ruff_flags_b006_not_e501(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = tmp_path / "mod.py"
    mod.write_text(
        "def bad(items=[]):\n    x = '" + ("a" * 140) + "'\n    return items\n",
        encoding="utf-8",
    )
    seen_cmds = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(cmd)
        payload = [{
            "filename": str(mod),
            "location": {"row": 1, "column": 15},
            "code": "B006",
            "message": "Do not use mutable data structures for argument defaults",
        }]
        return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("router.repl.host_checks.shutil.which", lambda name: "/usr/bin/ruff")
    monkeypatch.setattr("router.repl.host_checks.subprocess.run", fake_run)
    res = ruff_check(tmp_path, ["mod.py"])
    assert res["available"] is True
    assert res["ok"] is False
    assert res["diagnostics"][0]["code"] == "B006"
    assert "--isolated" in seen_cmds[0]
    assert "--select" in seen_cmds[0]
    assert "E501" not in seen_cmds[0][seen_cmds[0].index("--select") + 1]


@pytest.mark.skipif(not ruff_available(), reason="ruff binary not installed")
def test_ruff_live_flags_b006_not_e501(tmp_path: Path) -> None:
    mod = tmp_path / "mod.py"
    mod.write_text(
        "def bad(items=[]):\n    x = '" + ("a" * 140) + "'\n    return items, x\n",
        encoding="utf-8",
    )
    res = ruff_check(tmp_path, ["mod.py"])
    codes = {d["code"] for d in res["diagnostics"]}
    assert "B006" in codes
    assert "E501" not in codes


def test_ruff_missing_is_non_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr("router.repl.host_checks.shutil.which", lambda name: None)
    res = ruff_check(tmp_path, ["mod.py"])
    assert res["ok"] is True
    assert res["available"] is False
    assert res["status"] == "unavailable"


def test_ruff_timeout_is_non_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr("router.repl.host_checks.shutil.which", lambda name: "/usr/bin/ruff")

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 5.0)

    monkeypatch.setattr("router.repl.host_checks.subprocess.run", fake_run)
    res = ruff_check(tmp_path, ["mod.py"])
    assert res["ok"] is True
    assert res["status"] == "timeout"


def test_after_patch_skips_lsp_by_default_and_honors_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    lsp_calls = []

    class FakeBlobs:
        def put(self, *args, **kwargs):
            return "b01"

    session = object.__new__(Session)
    session.workspace = tmp_path
    session.blobs = FakeBlobs()
    session.behavioral_smoke_revision = "rev0"
    session.progress = SimpleNamespace(patch_applied=lambda: None)
    session.verification = SimpleNamespace(fast_revision=None, smoke_revision="rev0")
    session.rpc = SimpleNamespace(dispatch=lambda method, params, rev: lsp_calls.append(method) or [])
    session.patch_notice = ""

    monkeypatch.delenv("LOWFORGE_PATCH_LSP", raising=False)
    monkeypatch.setattr("router.repl.session.ruff_check", lambda root, changed: {"ok": True, "diagnostics": []})
    session.after_patch(["mod.py"], "rev1")
    assert lsp_calls == []
    assert session.verification.fast_revision == "rev1"

    monkeypatch.setenv("LOWFORGE_PATCH_LSP", "1")
    session.after_patch(["mod.py"], "rev2")
    assert lsp_calls == ["lsp.diagnostics"]
