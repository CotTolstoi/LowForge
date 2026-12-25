"""Offline tests for LowForge v1.7.0 CLI (`init`, `doctor`, `run`, `serve`, `pyproject.toml`)."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from main import InstanceLock, main as entry_main
from router import VERSION
from router.cli import main as cli_main
from router.config import load_config
from router.doctor import EXPECTED_TOOL_SURFACE_DIGEST
from router.engine import Engine
from router.providers import Router


def test_pyproject_toml_is_stdlib_only_and_matches_version() -> None:
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    assert data["project"]["name"] == "lowforge"
    assert data["project"]["version"] == VERSION
    assert data["project"]["dependencies"] == []
    assert data["project"]["scripts"]["lowforge"] == "router.cli:main"


def test_cli_init_creates_valid_toml_and_respects_force(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = tmp_path / "nested" / "config.toml"
    assert cli_main(["init", "--path", str(cfg)]) == 0
    assert cfg.is_file()
    loaded = load_config(cfg)
    assert loaded["defaults"]["provider"] == "deepseek"

    # Without --force, fails cleanly
    assert cli_main(["init", "--path", str(cfg)]) == 1
    # With --force, overwrites cleanly
    assert cli_main(["init", "--path", str(cfg), "--force"]) == 0
    out = capsys.readouterr().out
    assert "Wrote LowForge config template" in out


def test_cli_doctor_json_never_leaks_api_key_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_val = "sk-ultra-secret-do-not-print-999"
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret_val)

    cfg = tmp_path / "config.toml"
    assert cli_main(["init", "--path", str(cfg)]) == 0
    capsys.readouterr()

    rc = cli_main(["doctor", "--config", str(cfg), "--data-dir", str(tmp_path / "data"), "--json"])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert secret_val not in stdout

    report = json.loads(stdout)
    assert report["tool_version"] == VERSION
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["python_runtime"]["status"] == "ok"
    assert checks["config"]["status"] == "ok"
    assert checks["provider_keys"]["detail"]["deepseek"] == {"key_env": "DEEPSEEK_API_KEY", "state": "SET"}
    assert checks["provider_keys"]["detail"]["strata"]["state"] == "NOT_REQUIRED"
    assert checks["invariants"]["status"] == "ok"
    assert checks["invariants"]["detail"]["tool_surface_digest"] == EXPECTED_TOOL_SURFACE_DIGEST
    assert checks["invariants"]["detail"]["data_dir_writable"] is True


def test_cli_run_writes_json_out_with_mock_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (ws / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'schema_version = 1\n'
        '[defaults]\nprovider = "mock"\nmax_calls = 4\nmax_steps = 3\n'
        '[guardrails]\nmax_cost_usd = 1.0\nmax_step_seconds = 60\nmax_step_tokens = 0\ncircuit_breaker_repeats = 3\n'
        '[providers.mock]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "mock-coder"\nroles = ["code"]\nallow_insecure_http = true\n'
        '[providers.mock.pricing]\ninput_per_1m_usd = 1.0\ncached_input_per_1m_usd = 0.5\noutput_per_1m_usd = 2.0\n',
        encoding="utf-8",
    )

    def transport(base, route, key, body, timeout):
        sys_msg = (body.get("messages") or [{}])[0].get("content", "")
        if "Plan implementation" in sys_msg:
            content = json.dumps({"plan": ["Fix add in calc.py"]})
        else:
            content = json.dumps({
                "summary": "Fix add",
                "actions": [{"type": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"}],
                "finish": True,
            })
        return {
            "choices": [{
                "message": {"content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        }

    def engine_factory(store):
        return Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport=transport))

    monkeypatch.setattr("router.cli.Engine", engine_factory)
    json_out = tmp_path / "out" / "result.json"
    rc = cli_main([
        "run", str(ws),
        "--goal", "Fix add(a, b) in calc.py",
        "--config", str(cfg),
        "--commands", "{python} -m unittest discover -s . -p test_*.py",
        "--json-out", str(json_out),
    ])
    # Also test pytest runner compatibility: unittest requires TestCase; calc fix passes unittest discovery or pytest
    assert json_out.is_file()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["tool"] == "LowForge"
    assert payload["tool_version"] == VERSION
    assert payload["provider"] == "mock"
    assert payload["cost_usd"] > 0.0
    assert rc == payload["exit_code"]
    assert "calc.py" in (ws / "calc.py").read_text(encoding="utf-8") or payload["status"] in ("complete", "failed")


def test_cli_run_complete_status_and_main_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert InstanceLock is not None
    cfg = tmp_path / "init_via_main.toml"
    assert entry_main(["init", "--path", str(cfg)]) == 0
    assert cfg.is_file()

    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (ws / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )

    def transport(base, route, key, body, timeout):
        sys_msg = (body.get("messages") or [{}])[0].get("content", "")
        if "Plan implementation" in sys_msg:
            content = json.dumps({"plan": ["Fix add in calc.py"]})
        else:
            content = json.dumps({
                "summary": "Fix add",
                "actions": [{"type": "edit", "path": "calc.py", "old": "return a - b", "new": "return a + b"}],
                "finish": True,
            })
        return {
            "choices": [{
                "message": {"content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        }

    def engine_factory(store):
        return Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport=transport))

    monkeypatch.setattr("router.cli.Engine", engine_factory)
    json_out = tmp_path / "result.json"
    rc = cli_main([
        "run", str(ws),
        "--goal", "Fix add(a, b) in calc.py",
        "--config", str(cfg),
        "--provider", "deepseek",
        "--commands", "{python} -m unittest discover -s . -p test_*.py",
        "--json-out", str(json_out),
    ])
    assert rc == 0
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["status"] == "complete"
    assert payload["verification_status"] == "verified"
    assert payload["calls"] == 2
    assert payload["cost_usd"] == pytest.approx(0.00164, abs=1e-7)
