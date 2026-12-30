"""Declarative TOML configuration loader and validator (stdlib tomllib only)."""
from __future__ import annotations

import copy
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from .providers import validate_model

DEFAULT_SCHEMA_VERSION = 1

DEFAULT_DEFAULTS: dict[str, Any] = {
    "provider": "",
    "audit_provider": "",
    "resource_profile": "balanced",
    "max_calls": 60,
    "max_steps": 60,
    "second_pass": False,
    "timeout": 240,
    "allow_insecure_http": False,
}

DEFAULT_GUARDRAILS: dict[str, Any] = {
    "max_cost_usd": 0.50,
    "max_step_seconds": 600.0,
    "max_step_tokens": 0,
    "circuit_breaker_repeats": 3,
}

_FORBIDDEN_SECRET_KEYS = ("api_key", "secret", "token", "password")

_COMPAT_KEYS = (
    "supports_native_tools",
    "supports_json_object",
    "supports_prompt_cache_options",
    "supports_cache_breakpoints",
    "supports_parallel_tool_calls",
    "supports_prompt_cache_key",
    "supports_thinking_param",
    "supports_stream_options",
    "supports_reasoning_effort",
    "send_parallel_tool_calls",
    "send_ollama_options",
    "merge_extra_body",
)

_PROVIDER_ALLOWED_KEYS = {
    "name",
    "base",
    "base_url",
    "model",
    "key_env",
    "roles",
    "enabled",
    "priority",
    "timeout",
    "idle_timeout",
    "api_protocol",
    "response_protocol",
    "structured_output",
    "stream",
    "reasoning_effort",
    "allow_insecure_http",
    "auto_compact",
    "compact_at_tokens",
    "max_input_tokens",
    "max_output",
    "max_output_tokens",
    "context_chars",
    "capability_profile",
    "options",
    "extra_body",
    "compat",
    "pricing",
    *_COMPAT_KEYS,
}


def default_config_path(home: Path | None = None) -> Path:
    base = Path(home) if home is not None else Path.home()
    return base / ".config" / "lowforge" / "config.toml"


def discover_config_path(
    explicit: Path | str | None = None,
    *,
    cwd: Path | None = None,
    home: Path | None = None,
) -> Path | None:
    """Resolve config path: explicit -> ./.lowforge.toml -> ~/.config/lowforge/config.toml."""
    if explicit is not None and str(explicit).strip():
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"Config file not found: {candidate}")
        return candidate.resolve()
    work = Path(cwd) if cwd is not None else Path.cwd()
    local_cfg = work / ".lowforge.toml"
    if local_cfg.is_file():
        return local_cfg.resolve()
    user_cfg = default_config_path(home)
    if user_cfg.is_file():
        return user_cfg.resolve()
    return None


def _reject_plaintext_secrets(table: dict[str, Any], section: str) -> None:
    for key in table:
        lowered = str(key).strip().lower()
        if lowered in _FORBIDDEN_SECRET_KEYS:
            raise ValueError(
                f"Plaintext '{key}' is forbidden in [{section}]; use 'key_env' with an environment variable name."
            )


def _validate_nonneg_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")
    return float(value)


def validate_pricing(data: dict[str, Any] | None) -> dict[str, float]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("pricing must be a table/object")
    allowed = {"input_per_1m_usd", "cached_input_per_1m_usd", "output_per_1m_usd"}
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"Unsupported pricing field(s): {', '.join(sorted(unknown))}")
    inp = _validate_nonneg_number(data.get("input_per_1m_usd", 0.0), "input_per_1m_usd")
    out = _validate_nonneg_number(data.get("output_per_1m_usd", 0.0), "output_per_1m_usd")
    cached = _validate_nonneg_number(
        data.get("cached_input_per_1m_usd", inp),
        "cached_input_per_1m_usd",
    )
    return {
        "input_per_1m_usd": inp,
        "cached_input_per_1m_usd": cached,
        "output_per_1m_usd": out,
    }


def _validate_guardrails_section(data: dict[str, Any] | None) -> dict[str, Any]:
    if data is None:
        return dict(DEFAULT_GUARDRAILS)
    if not isinstance(data, dict):
        raise ValueError("[guardrails] must be a TOML table")
    unknown = set(data) - set(DEFAULT_GUARDRAILS)
    if unknown:
        raise ValueError(f"Unsupported [guardrails] field(s): {', '.join(sorted(unknown))}")
    merged = dict(DEFAULT_GUARDRAILS)
    if "max_cost_usd" in data:
        merged["max_cost_usd"] = _validate_nonneg_number(data["max_cost_usd"], "max_cost_usd")
    if "max_step_seconds" in data:
        merged["max_step_seconds"] = _validate_nonneg_number(data["max_step_seconds"], "max_step_seconds")
    if "max_step_tokens" in data:
        val = data["max_step_tokens"]
        if type(val) is not int or val < 0:
            raise ValueError("max_step_tokens must be a non-negative integer")
        merged["max_step_tokens"] = val
    if "circuit_breaker_repeats" in data:
        val = data["circuit_breaker_repeats"]
        if type(val) is not int or val < 0:
            raise ValueError("circuit_breaker_repeats must be a non-negative integer")
        merged["circuit_breaker_repeats"] = val
    return merged


def _validate_defaults_section(data: dict[str, Any] | None) -> dict[str, Any]:
    if data is None:
        return dict(DEFAULT_DEFAULTS)
    if not isinstance(data, dict):
        raise ValueError("[defaults] must be a TOML table")
    _reject_plaintext_secrets(data, "defaults")
    unknown = set(data) - set(DEFAULT_DEFAULTS)
    if unknown:
        raise ValueError(f"Unsupported [defaults] field(s): {', '.join(sorted(unknown))}")
    merged = dict(DEFAULT_DEFAULTS)
    for key in ("provider", "audit_provider"):
        if key in data:
            val = data[key]
            if not isinstance(val, str):
                raise ValueError(f"defaults.{key} must be a string")
            merged[key] = val.strip()
    if "resource_profile" in data:
        rp = str(data["resource_profile"]).strip()
        if rp not in ("low", "balanced", "deep"):
            raise ValueError("defaults.resource_profile must be low, balanced, or deep")
        merged["resource_profile"] = rp
    for key in ("max_calls", "max_steps", "timeout"):
        if key in data:
            val = data[key]
            if type(val) is not int or val < 1:
                raise ValueError(f"defaults.{key} must be a positive integer")
            merged[key] = val
    for key in ("allow_insecure_http", "second_pass"):
        if key in data:
            if type(data[key]) is not bool:
                raise ValueError(f"defaults.{key} must be a boolean")
            merged[key] = data[key]
    return merged


def _normalize_provider(
    name: str,
    raw: dict[str, Any],
    defaults: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"[providers.{name}] must be a TOML table")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise ValueError(f"Invalid provider identifier: {name!r}")
    _reject_plaintext_secrets(raw, f"providers.{name}")
    unknown = set(raw) - _PROVIDER_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"Unsupported [providers.{name}] field(s): {', '.join(sorted(unknown))}")

    record: dict[str, Any] = {
        "id": name,
        "name": str(raw.get("name") or name).strip(),
        "model": str(raw.get("model") or "").strip(),
        "base": str(raw.get("base_url") or raw.get("base") or "").strip(),
        "roles": list(raw.get("roles", ["plan", "code"])),
        "enabled": raw.get("enabled", True),
        "key_env": str(raw.get("key_env") or "").strip(),
        "timeout": raw.get("timeout", defaults.get("timeout", 240)),
        "allow_insecure_http": raw.get("allow_insecure_http", defaults.get("allow_insecure_http", False)),
    }
    if "max_output_tokens" in raw or "max_output" in raw:
        record["max_output"] = raw.get("max_output_tokens", raw.get("max_output"))
    for key in (
        "priority",
        "idle_timeout",
        "api_protocol",
        "response_protocol",
        "structured_output",
        "stream",
        "reasoning_effort",
        "auto_compact",
        "compact_at_tokens",
        "max_input_tokens",
        "context_chars",
        "capability_profile",
        "options",
        "extra_body",
    ):
        if key in raw:
            record[key] = raw[key]

    # For declarative TOML profiles, default prompt_cache_key and thinking_param safely off
    # unless explicitly enabled via [providers.<name>.compat] or top-level compat flags.
    compat = raw.get("compat")
    if compat is not None:
        if not isinstance(compat, dict):
            raise ValueError(f"[providers.{name}.compat] must be a TOML table")
        _reject_plaintext_secrets(compat, f"providers.{name}.compat")
        unknown_compat = set(compat) - set(_COMPAT_KEYS)
        if unknown_compat:
            raise ValueError(
                f"Unsupported [providers.{name}.compat] field(s): {', '.join(sorted(unknown_compat))}"
            )
    else:
        compat = {}

    for key in _COMPAT_KEYS:
        if key in compat:
            record[key] = compat[key]
        elif key in raw:
            record[key] = raw[key]

    record.setdefault("supports_prompt_cache_key", False)
    record.setdefault("supports_thinking_param", "deepseek.com" in record["base"].lower())
    record.setdefault("supports_stream_options", True)
    record.setdefault("supports_reasoning_effort", True)
    record.setdefault("send_parallel_tool_calls", True)
    if "send_ollama_options" not in record:
        record["send_ollama_options"] = ":11434" in record["base"].lower()

    max_in = record.setdefault("max_input_tokens", 128000)
    if "context_chars" not in record and type(max_in) is int and max_in >= 256:
        record["context_chars"] = min(1000000, max(48000, max_in * 3))

    if "pricing" in raw:
        record["pricing"] = validate_pricing(raw["pricing"])

    validated = validate_model(record)
    validated["provider_key"] = name
    return validated


def _user_config(home: Path | None) -> Path | None:
    candidate = default_config_path(home)
    return candidate.resolve() if candidate.is_file() else None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"Invalid TOML in {path}: {error}") from error
    _reject_plaintext_secrets(data, "root")
    return data


def load_config(
    path: Path | str | None = None,
    *,
    cwd: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Load and validate TOML config using stdlib tomllib.

    A `.lowforge.toml` found in the project adds only its [defaults] and [guardrails] to the user's own config. Its
    [providers] are ignored: a cloned project could otherwise send any environment variable to any server as the key.
    """
    resolved = discover_config_path(path, cwd=cwd, home=home)
    from_project = path is None or not str(path).strip()
    from_project = from_project and resolved is not None and resolved != _user_config(home)
    warnings: list[str] = []
    if resolved is None:
        return {
            "path": None,
            "schema_version": DEFAULT_SCHEMA_VERSION,
            "defaults": dict(DEFAULT_DEFAULTS),
            "guardrails": dict(DEFAULT_GUARDRAILS),
            "providers": {},
            "warnings": warnings,
        }
    data = _read_toml(resolved)
    if from_project:
        user_path = _user_config(home)
        user = _read_toml(user_path) if user_path is not None else {}
        if data.get("providers"):
            warnings.append(f"[providers] in {resolved} is ignored, because a project could send your keys to any server. "
                            "Put providers in your user config, or pass this file with --config if you trust it.")
        for section in ("defaults", "guardrails"):
            own, project = user.get(section), data.get(section)
            if isinstance(own, dict) and (project is None or isinstance(project, dict)):
                data[section] = {**own, **(project or {})}
        data["providers"] = user.get("providers")

    schema_version = data.get("schema_version", DEFAULT_SCHEMA_VERSION)
    if type(schema_version) is not int or schema_version != DEFAULT_SCHEMA_VERSION:
        raise ValueError(f"Unsupported schema_version: {schema_version!r}; expected {DEFAULT_SCHEMA_VERSION}")

    allowed_root = {"schema_version", "defaults", "guardrails", "providers"}
    unknown_root = set(data) - allowed_root
    if unknown_root:
        raise ValueError(f"Unsupported top-level config section(s): {', '.join(sorted(unknown_root))}")

    defaults = _validate_defaults_section(data.get("defaults"))
    guardrails = _validate_guardrails_section(data.get("guardrails"))

    raw_providers = data.get("providers") or {}
    if not isinstance(raw_providers, dict):
        raise ValueError("[providers] must be a TOML table")
    providers: dict[str, dict[str, Any]] = {}
    for pname, praw in raw_providers.items():
        providers[pname] = _normalize_provider(pname, praw, defaults)

    if defaults["provider"] and defaults["provider"] not in providers:
        raise ValueError(" ".join([f"defaults.provider {defaults['provider']!r} is not defined in [providers].", *warnings]))
    if defaults["audit_provider"] and defaults["audit_provider"] not in providers:
        raise ValueError(" ".join([f"defaults.audit_provider {defaults['audit_provider']!r} is not defined in [providers].", *warnings]))

    return {
        "path": str(resolved),
        "schema_version": schema_version,
        "defaults": defaults,
        "guardrails": guardrails,
        "providers": providers,
        "warnings": warnings,
    }


def provider_to_model(
    name: str,
    cfg: dict[str, Any],
    *,
    roles: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Return a deep-copied validated model profile from a loaded config."""
    providers = cfg.get("providers") or {}
    if name not in providers:
        raise ValueError(f"Unknown provider {name!r}; available: {', '.join(sorted(providers)) or 'none'}")
    profile = copy.deepcopy(providers[name])
    if roles is not None:
        profile["roles"] = list(roles)
    return validate_model(profile)


def default_config_toml() -> str:
    """Return a secret-free TOML configuration template for `lowforge init`."""
    return '''schema_version = 1

[defaults]
provider = "deepseek"
audit_provider = ""
resource_profile = "balanced"
max_calls = 60
max_steps = 60
second_pass = false       # true: a fresh conversation checks each finished change; about twice the price and time
timeout = 240
allow_insecure_http = false

[guardrails]
max_cost_usd = 0.50
max_step_seconds = 600
max_step_tokens = 0
circuit_breaker_repeats = 3

[providers.deepseek]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-flash"
key_env = "DEEPSEEK_API_KEY"
roles = ["plan", "code"]
api_protocol = "chat_completions"
stream = false
reasoning_effort = "low"
max_input_tokens = 256000
compact_at_tokens = 160000     # shorten a longer history; earlier is dearer here, because cached input is very cheap
max_output_tokens = 32768      # reasoning counts too; a lower limit cuts long replies off

[providers.deepseek.compat]
supports_stream_options = true
supports_prompt_cache_key = false
supports_thinking_param = true
supports_reasoning_effort = true
supports_parallel_tool_calls = true
send_ollama_options = false

[providers.deepseek.pricing]
# Off-peak rates; DeepSeek charges about twice as much at peak hours.
input_per_1m_usd = 0.15
cached_input_per_1m_usd = 0.003
output_per_1m_usd = 0.60

[providers.gemini]
base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
model = "gemini-3.5-flash-lite"
key_env = "GEMINI_API_KEY"
roles = ["plan", "code", "audit"]
api_protocol = "chat_completions"
stream = false
reasoning_effort = "low"
max_input_tokens = 128000
max_output_tokens = 32768      # reasoning counts here too

[providers.gemini.compat]
supports_stream_options = true
supports_prompt_cache_key = false
supports_thinking_param = false
supports_reasoning_effort = true
supports_parallel_tool_calls = true
send_ollama_options = false

[providers.gemini.pricing]
input_per_1m_usd = 0.30
cached_input_per_1m_usd = 0.03
output_per_1m_usd = 2.50

[providers.strata]
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3-coder-30b"
key_env = ""
roles = ["plan", "code"]
api_protocol = "chat_completions"
allow_insecure_http = true
stream = false
max_input_tokens = 32768
max_output_tokens = 4096

[providers.strata.compat]
supports_stream_options = false
supports_prompt_cache_key = false
supports_thinking_param = false
supports_reasoning_effort = false
supports_parallel_tool_calls = true
send_ollama_options = false

[providers.ollama]
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5-coder:32b"
key_env = ""
roles = ["code"]
api_protocol = "chat_completions"
allow_insecure_http = true
stream = false
max_input_tokens = 32768
max_output_tokens = 4096

[providers.ollama.compat]
supports_stream_options = false
supports_prompt_cache_key = false
supports_thinking_param = false
supports_reasoning_effort = false
supports_parallel_tool_calls = false
send_ollama_options = true
'''
