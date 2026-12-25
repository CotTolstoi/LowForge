# LowForge v1.7.0

[![Tests](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml/badge.svg)](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

LowForge is a deterministic, test-driven coding-agent harness built on **Python 3.11+ with zero external runtime dependencies (`stdlib` only)**. It enforces a fixed 4-tool REPL surface (`read_files`, `py_repl`, `py_poll`, `submit_actions`), programmatic test-tamper protection, real-time cost/step/loop guardrails, and OpenTelemetry GenAI JSONL telemetry across cloud and local OpenAI-compatible models.

## Engineering Principles

- **Zero dependencies (`dependencies = []`):** Pure Python 3.11+ standard library (`tomllib`, `sqlite3`, `http.client`, `urllib`, `argparse`).
- **Canonical 4-tool surface:** Fixed tool contract verified by `router.schemas.tool_surface_digest()` (`3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`).
- **Docker isolation & anti-tamper:** Containerized REPL verification (`--network=none`, read-only source mount) blocks unauthorized edits to pre-existing tests (`0` test tampering).
- **Real-time guardrails:** Live USD cost accounting (`max_cost_usd`), per-step time/token ceilings (`max_step_seconds`, `max_step_tokens`), and tool-loop `circuit_breaker`.

## Quickstart

```bash
# 1. Install (editable or standard wheel) and generate a secret-free config template
pip install -e .
lowforge init

# 2. Verify Python, TOML config, key env vars (never printed), Docker, and invariants
lowforge doctor --json

# 3. Run a headless coding task (or launch the local Web UI with `lowforge serve`)
export DEEPSEEK_API_KEY="your-key"
lowforge run /path/to/repo --goal "Fix failing edge case in parser.py" --json-out result.json
```

### Declarative Provider Config (`~/.config/lowforge/config.toml`)

Secrets are referenced **only** via environment variable names (`key_env`); plaintext `api_key` values in TOML are rejected.

```toml
schema_version = 1

[defaults]
provider = "deepseek"
max_calls = 12
max_steps = 5

[guardrails]
max_cost_usd = 0.50
max_step_seconds = 180
max_step_tokens = 0
circuit_breaker_repeats = 3

[providers.deepseek]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
key_env = "DEEPSEEK_API_KEY"
roles = ["plan", "code"]

[providers.deepseek.pricing]
input_per_1m_usd = 0.27
cached_input_per_1m_usd = 0.07
output_per_1m_usd = 1.10

[providers.gemini]
base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
model = "gemini-2.5-flash"
key_env = "GEMINI_API_KEY"
roles = ["plan", "code", "audit"]
reasoning_effort = "low"

[providers.strata]
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3-coder-30b"
key_env = ""
allow_insecure_http = true

[providers.strata.compat]
supports_stream_options = false
supports_prompt_cache_key = false
supports_thinking_param = false
supports_reasoning_effort = false
```

### Example `lowforge doctor --json` & `result.json`

```json
{
  "schema_version": 1,
  "tool": "LowForge",
  "tool_version": "1.7.0",
  "status": "ok",
  "checks": [
    {"name": "python_runtime", "status": "ok", "detail": {"python_version": "3.14.4", "stdlib_tomllib": true}},
    {"name": "invariants", "status": "ok", "detail": {"tool_surface_digest_ok": true}}
  ]
}
```

```json
{
  "schema_version": 1,
  "tool": "LowForge",
  "tool_version": "1.7.0",
  "provider": "deepseek",
  "status": "complete",
  "exit_code": 0,
  "verification_status": "verified",
  "calls": 4,
  "steps": 2,
  "duration_seconds": 18.42,
  "cost_usd": 0.00214,
  "changed": ["parser.py"]
}
```

## Benchmarks (`v1.6.6` Blind & Head-to-Head)

Measured with `deepseek-flash low`, `role="audit"` OFF, WSL2 `ext4`:
- **Blind `lf-blind-v3` (`3` `SWE-bench Verified` + `2` `Aider Polyglot JS`, `lf-blind-v1-runtime:1.6.6`):** **`5/5` Prod-Diff / `5/5` Strict (`0` tampering, `0/5` `published_unverified`, `0.0` `edit_apply_fail_rate`)**, **`168.88s`** Wall Time (**`2.14×` faster** than `OpenCode v2.6.4`), **`57`** calls, **`$0.03239`** vs `OpenCode v2.6.4` (`5/5` Prod-Diff / **`2/5` Strict**, `3/3` SWE test tampering, `361.29s`, `67` calls, `$0.03087`).
- **Blind `lf-blind-v2` (`3` `SWE-bench Verified` tasks):** **`3/3` Prod-Diff / `3/3` Strict** (`0` tampering, `Pre-Call-1` `-54.1%`, Wall Time `238.03s`, `57` calls, `$0.04202`).
- **Internal regression (`n=1`):** **`2/2` PASS** (`bench_ledgerflow_v2` `48/48`, `web-ui`).
- **Benchmark harness CLI (`benchmarks/run_lowforge.py`):** Shares `router/runner.py` with `lowforge run` and exports `otel_genai.jsonl`.

## Invariants & Branch Scope
- Canonical 4-tool surface digest (`router.schemas.tool_surface_digest()`): `3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`.
- `router/repl/fork_server.py` unchanged from `f55aced`.
- Experimental ChatGPT OAuth transport on `feat/codex-oauth` is **excluded** from `v1.7.0`.
- See [CHANGELOG.md](CHANGELOG.md), [REPL_SETUP.md](REPL_SETUP.md), and [BUILDING.md](BUILDING.md) for details.

## License

Released under the MIT License — see [LICENSE](LICENSE).
