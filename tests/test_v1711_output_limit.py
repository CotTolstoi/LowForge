"""DeepSeek replies longer than 16K tokens are normal: a lower limit pays for them and throws them away."""
from __future__ import annotations

from pathlib import Path

import pytest

from router import doctor
from router.config import default_config_toml, load_config
from router.providers import DEEPSEEK_API_MAX_OUTPUT, short_output_limit, validate_model


def _model(base: str, model: str = "deepseek-flash", **extra) -> dict:
    return validate_model({"name": "m", "model": model, "base": base, "roles": ["code"], **extra})


def test_deepseek_api_gets_the_long_limit_unless_the_user_sets_one() -> None:
    assert _model("https://api.deepseek.com/v1")["max_output"] == DEEPSEEK_API_MAX_OUTPUT == 32768
    assert _model("https://api.deepseek.com/v1", max_output=8192)["max_output"] == 8192


@pytest.mark.parametrize("base", ["http://127.0.0.1:8000/v1", "https://openrouter.ai/api/v1"])
def test_other_servers_keep_the_small_default(base: str) -> None:
    # A local server with a small context would refuse 32K, whatever the model is called.
    profile = _model(base, "deepseek-r1-distill-32b")
    assert profile["max_output"] == 4096
    assert not short_output_limit(profile)


def test_generated_config_uses_the_long_limit(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(default_config_toml(), encoding="utf-8")
    providers = load_config(path)["providers"]
    assert providers["deepseek"]["max_output"] == 32768
    assert not any(short_output_limit(p) for p in providers.values())


@pytest.mark.parametrize("limit,warned", [(16384, True), (32768, False)])
def test_doctor_points_at_an_old_config(tmp_path: Path, limit: int, warned: bool) -> None:
    path = tmp_path / "config.toml"
    path.write_text(default_config_toml().replace("max_output_tokens = 32768", f"max_output_tokens = {limit}"), encoding="utf-8")
    checks = {c["name"]: c for c in doctor.run_doctor(config_path=path)["checks"]}
    assert ("output_limit" in checks) is warned
    if warned:
        assert checks["output_limit"]["status"] == "warn"
        assert checks["output_limit"]["detail"]["providers"] == ["deepseek"]
        assert "max_output_tokens = 32768" in checks["output_limit"]["detail"]["hint"]
