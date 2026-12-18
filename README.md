# LowForge v1.6.1

[![Tests](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml/badge.svg)](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

LowForge is a lightweight headless coding-agent harness with a fixed 4-tool REPL surface (`read_files`, `py_repl`, `py_poll`, `submit_actions`), programmatic test-tamper protection, and OpenTelemetry GenAI JSONL telemetry for reproducible LLM benchmarks. Unlike interactive TUI coding agents such as OpenCode or Aider, LowForge runs bounded, scriptable edit-and-verify sessions inside isolated workspaces with persistent HTTP/1.1 keep-alive transport and DeepSeek thinking-mode (`reasoning_content`) round-tripping.

## Quickstart (API-Key Benchmark CLI)

Run from the repository root inside your Python environment (WSL2 `ext4` recommended when running Docker REPL verification):

```bash
export LOWFORGE_API_KEY="your-provider-key"   # e.g., DEEPSEEK_API_KEY
export LOWFORGE_REPL_IMAGE="lowforge-repl:1.6.1-wsl"

python -m benchmarks.run_lowforge \
  <task_id> <workspace_dir> \
  --base-url https://api.deepseek.com/v1 \
  --api-key-env LOWFORGE_API_KEY \
  --api-protocol chat_completions \
  --reasoning-effort low \
  --model deepseek-flash \
  --no-planner \
  --lite-host-checks \
  --task-file path/to/task_prompt.md \
  --max-calls 60 \
  --max-steps 60 \
  --max-input-tokens 128000 \
  --max-output-tokens 16384 \
  --output out/run.json \
  --raw-log out/raw/run.log \
  --otel-output out/otel_genai.jsonl
```

Optional isolated Level-C diff audit (`role="audit"`, opt-in):
- Pass `--audit-model`, `--audit-base-url`, `--audit-key-env`, `--audit-reasoning-effort`, and `--audit-api-protocol`.
- When using `deepseek-flash` for `role="audit"`, note that `high` (and DeepSeek's `medium` alias) can exhaust `16,384` reasoning tokens on large diffs (`diff_audit_failed` degrades gracefully without aborting verified runs); use `low` effort or a higher `max_output_tokens` ceiling when enabling live audit.

## Head-to-Head Comparisons (Pilot, n=1)

Measured across the 4 frozen benchmark tasks on WSL2 `ext4` (`deepseek-flash`, off-peak DeepSeek rates, `2026-12-18`, auxiliary `role="audit"` disabled):

| Task | LowForge `v1.6.1` (`37860d7`) | OpenCode | Aider |
|---|---|---|---|
| `bench_ledgerflow_v2` | **`48/48`** (`135.79 s`, `15` calls, `$0.03545`) | `48/48` (`130.80 s`, `18` calls, `$0.03417`) | `48/48` (`176.88 s`, `7` calls, `$0.05532`) |
| `task_js_config_engine` | **`28/28`** (`57.62 s`, `6` calls, `$0.01228`) | `28/28` (`26.56 s`, `7` calls, `$0.00670`) | `27/28` (`135.79 s`, `7` calls, `$0.03395`) |
| `task_sqlite_jobqueue` | **`28/28`** (`39.59 s`, `12` calls, `$0.01031`) | `28/28` (`147.33 s`, `10` calls, `$0.00709`) | `28/28` (`42.09 s`, `4` calls, `$0.01137`) |
| `task_py_schedule_cache` | **`28/28`** (`62.14 s`, `9` calls, `$0.01275`) | `28/28` (`28.56 s`, `7` calls, `$0.00631`) | `28/28` (`48.11 s`, `4` calls, `$0.01093`) |
| **Total (`n=1` pilot)** | **`4/4` (`132/132`)** · `295.14 s` · `42` calls · `$0.07080` | **`4/4` (`132/132`)** · `333.25 s` · `42` calls · `$0.05426` | `3/4` (`131/132`) · `402.87 s` · `22` calls · `$0.11157` |

## v1.6.1 Unseen Generalization Gate (`benchmarks/tasks.json`, `deepseek-flash` `low`)

Executed sequentially on `37860d7` with `lowforge-repl:1.6.1-wsl` (`4/4` external pass, zero unauthorized test tampering, `27` calls, `54.12 s`, `$0.00882` off-peak):
- `add-parameter` (`editable_test_files: ["test_names.py"]`): PASS (`score_task` + `hidden_acceptance` `1.0`), `3` calls, `4.01 s`, `70.6%` cache hit, `$0.00080`.
- `sqlite-app`: PASS (`score_task`), `4` calls, `7.52 s`, `77.7%` cache hit, `$0.00125`.
- `web-ui` (Node.js `v22.24.0`): PASS (`score_task` `node tests/filter.test.js`), `16` calls, `33.07 s`, `93.8%` cache hit, `$0.00522`.
- `holdout-csv-ledger` (`editable_test_files: ["test_authored.py"]`): PASS (`score_task` + `holdout_protocol_20261021` `1.0`), `4` calls, `9.52 s`, `92.5%` cache hit, `$0.00155`.
- Note: in initial unseen screening, `holdout-ttl-cache` scored `3/4` (`0.75`) due to an underspecified `TypeError` vs `ValueError` fixture prompt (`bool` input handling) rather than a harness failure.

## v1.6.0 Benchmark Snapshot (`bench_ledgerflow_v2`, `deepseek-flash` `low`)

Measured in paired A/B trials on WSL2 `ext4` (off-peak DeepSeek rates, `2026-12-18`, auxiliary `role="audit"` disabled):

| Metric | `v1.5-rc1` (`cc20f97` + proxy, `P1–P5`) | `v1.6.0` (`main` `5b35ce7`, `P1–P5`) |
|---|---|---|
| Gate 1 `pass^5` (`48/48`) | `0/5` (`0%`) | **`5/5` (`100%`, `24/24` pub + `24/24` hid)** |
| Calls (median, min–max) | `9` (`7–13`) | `17` (`13–26`) |
| Wall seconds (median, min–max) | `79.26 s` (`61.85–94.87 s`) | `164.51 s` (`129.89–245.95 s`) |
| Cache hit ratio (median) | `85.5%` (skewed by early aborts; `93.0%` on `P2`) | `95.5%` (`95.2%–97.3%`) |
| Edit apply fail rate | `0.0%` | `0.0%` |
| Est. off-peak USD / run (mean) | `$0.01815` (aborted runs) | `$0.03614` (median `$0.03306`) |

**Key caveats:**
- Raw unmodified `v1.5-rc1` (`P0`) failed at Turn 2 (`context_chars=48000` cap); `P1–P5` scaled `context_chars` externally and added a local `127.0.0.1` DeepSeek compatibility proxy.
- `4/5` `v1.5-rc1` runs (`P1`, `P3`, `P4`, `P5`) died fatally on `output_limit`, whereas `v1.6.0` recovered cleanly via bounded REPL `output_limit` retries (`4` recoveries across `P1–P5`, `5` incl. `P0`).
- `v1.5-rc1` in `P2` failed at call `13` due to a cross-version REPL image mismatch (`TestDigest.__init__` receiving `passed_nodeids` from `lowforge-repl:1.6-wsl`), not a standalone `v1.5-rc1` regression.
- Full offline `ext4` pytest suite passes (`0` failures); Python 3.13+ `re.PatternError` compatibility is resolved in `v1.6.1`.

## Invariants & Branch Scope
- Canonical 4-tool surface digest (`router.schemas.tool_surface_digest()`): `3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`.
- Experimental ChatGPT OAuth transport on `feat/codex-oauth` is **excluded** from `v1.6.1`.
- See [CHANGELOG.md](CHANGELOG.md) for full release notes and [BUILDING.md](BUILDING.md) for build details.

## License

Released under the MIT License — see [LICENSE](LICENSE).
