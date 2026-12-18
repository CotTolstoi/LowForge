# LowForge v1.6.0

Local, test-driven coding router with isolated workspace execution, canonical 4-tool REPL surface (`read_files`, `py_repl`, `py_poll`, `submit_actions`), persistent HTTP/1.1 keep-alive transport, DeepSeek thinking-mode (`reasoning_content`) round-tripping, and OpenTelemetry GenAI JSONL telemetry.

## Quickstart (API-Key Benchmark CLI)

Run from the repository root inside your Python environment (WSL2 `ext4` recommended when running Docker REPL verification):

```bash
export LOWFORGE_API_KEY="your-provider-key"   # e.g., DEEPSEEK_API_KEY
export LOWFORGE_REPL_IMAGE="lowforge-repl:1.6-wsl"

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
- Validation scope: Gate 1 (`bench_ledgerflow_v2`) plus 3 smoke tasks (`holdout-csv-ledger`, `holdout-intervals`, `py-bugfix`) on `deepseek-flash`; Gate 2/3 multi-task validation remains pending.
- Pre-existing offline test caveats (non-regression): `test_recent_routes_survive_compaction_of_merged_source` (pre-existing since `v1.5-rc1`) and `test_server_regex_cause_reaches_executor_after_intermediate_read` on Python 3.14 (`re.PatternError:` vs `re.error:`); see [CHANGELOG.md](CHANGELOG.md) for details.

## Invariants & Branch Scope
- Canonical 4-tool surface digest (`router.schemas.tool_surface_digest()`): `3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`.
- Experimental ChatGPT OAuth transport on `feat/codex-oauth` is **excluded** from `v1.6.0`.
- See [CHANGELOG.md](CHANGELOG.md) for full release notes and [BUILDING.md](BUILDING.md) for build details.
