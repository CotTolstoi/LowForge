"""The model form of the dashboard: which server gets a key, and the limits a new profile starts with. Needs Node.js."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from router import config

REPO = Path(__file__).resolve().parent.parent
DEEPSEEK, OPENAI, OLLAMA = "https://api.deepseek.com/v1", "https://api.openai.com/v1", "http://127.0.0.1:11434/v1"


@pytest.fixture(scope="module")
def saved():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    page = [(REPO / "web" / name).read_text(encoding="utf-8-sig") for name in ("index.html", "app.js")]
    done = subprocess.run([node, "-e", (REPO / "tests" / "web_model_form.js").read_text(encoding="utf-8")], input=json.dumps(page),
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_key_goes_to_the_server_the_user_chose(saved) -> None:
    strata = "http://127.0.0.1:47831/v1"
    for name, base, env in (("deepseek", DEEPSEEK, "DEEPSEEK_API_KEY"), ("key_first", DEEPSEEK, "DEEPSEEK_API_KEY"),
                            ("proxy", "http://127.0.0.1:4000/v1", ""), ("only_key", strata, ""),
                            ("anthropic_only", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
                            ("anthropic_key", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
                            ("changed_mind", DEEPSEEK, "DEEPSEEK_API_KEY"), ("deepseek_to_openai", OPENAI, "OPENAI_API_KEY"),
                            ("back_to_local", OLLAMA, ""), ("own_values", OPENAI, "MY_KEY"),
                            ("existing_strata_sk", strata, "")):
        assert (saved[name]["base"], saved[name]["key_env"]) == (base, env), name


def test_a_cloud_model_does_not_start_with_the_limits_of_a_small_local_one(saved) -> None:
    def limits(name):
        return tuple(saved[name][key] for key in ("max_output", "context_chars", "max_input_tokens"))

    assert limits("deepseek") == limits("changed_mind") == (32768, 384000, 128000)
    assert limits("deepseek_to_openai") == limits("anthropic_only") == (4096, 384000, 128000)
    assert limits("only_key") == limits("back_to_local") == limits("proxy") == (4096, 48000, 16000)
    assert limits("own_values") == (4096, 384000, 30000)
    assert limits("own_default_value") == (4096, 384000, 16000)
    assert limits("existing_local_128k") == (4096, 384000, 128000)


def test_free_api_profiles_use_cloud_limits() -> None:
    script = (REPO / "web" / "app.js").read_text(encoding="utf-8-sig")
    assert "max_output:4096,context_chars:384000,max_input_tokens:128000" in script


def test_a_new_project_gets_the_call_limits_of_the_command_line() -> None:
    page = (REPO / "web" / "index.html").read_text(encoding="utf-8")
    for name in ("max_steps", "max_calls"):
        assert re.search(rf'name="{name}"[^>]* value="(\d+)"', page)[1] == str(config.DEFAULT_DEFAULTS[name])
