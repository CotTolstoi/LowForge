"""`compact_at_tokens` moves the point at which a long history is shortened, for one model only."""
from __future__ import annotations

import json

import pytest

from router.config import default_config_toml, load_config, provider_to_model
from router.providers import validate_model
from router.repl import session as session_mod
from router.schemas import PROFILES
from test_v174_run_lifecycle import FINISH, GOOD, PATCH, SUITE, drive  # noqa: F401
from tests.test_router import model


@pytest.mark.parametrize("options, expected", [({}, None), ({"compact_at_tokens": 160_000, "max_input_tokens": 256_000}, 160_000)])
def test_the_setting_of_the_model_reaches_the_history(drive, monkeypatch, options, expected) -> None:  # noqa: F811
    seen, original = [], session_mod.Session.maybe_compact

    def maybe_compact(self, prompt_tokens, **kwargs):
        seen.append(kwargs.get("t_high"))
        return original(self, prompt_tokens, **kwargs)

    monkeypatch.setattr(session_mod.Session, "maybe_compact", maybe_compact)
    result = drive([PATCH, SUITE, GOOD, FINISH], model_options=options)
    assert result.run["verification_status"] == "verified"
    assert seen and set(seen) == {expected}  # None means the capability profile decides


def test_only_the_deepseek_template_shortens_later(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(default_config_toml(), encoding="utf-8")
    config = load_config(path)
    models = {name: provider_to_model(name, config) for name in config["providers"]}
    assert {name: item.get("compact_at_tokens") for name, item in models.items() if item.get("compact_at_tokens")} == {"deepseek": 160_000}
    # The request limits must lie above that point, or they would shorten the history first.
    assert models["deepseek"]["max_input_tokens"] * .95 > 160_000 and models["deepseek"]["context_chars"] * .95 > 3 * 160_000
    assert PROFILES["fast_low_reasoning"].t_high == 95_000


@pytest.mark.parametrize("value", [999, 200_000, "160000", True, 1.5])
def test_a_wrong_value_is_refused(value) -> None:
    with pytest.raises(ValueError, match="compact_at_tokens"):
        validate_model(json.loads(json.dumps(model(compact_at_tokens=value, max_input_tokens=128_000))))
