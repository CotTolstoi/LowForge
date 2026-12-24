# LowForge v1.6.6

[![Tests](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml/badge.svg)](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

LowForge is a lightweight headless coding-agent harness with a fixed 4-tool REPL surface (`read_files`, `py_repl`, `py_poll`, `submit_actions`), programmatic test-tamper protection, and OpenTelemetry GenAI JSONL telemetry for reproducible LLM benchmarks. Unlike interactive TUI coding agents such as OpenCode or Aider, LowForge runs bounded, scriptable edit-and-verify sessions inside isolated workspaces with persistent HTTP/1.1 keep-alive transport and DeepSeek thinking-mode (`reasoning_content`) round-tripping.

## Quickstart (API-Key Benchmark CLI)

Run from the repository root inside your Python environment (WSL2 `ext4` recommended when running Docker REPL verification):

```bash
export LOWFORGE_API_KEY="your-provider-key"   # e.g., DEEPSEEK_API_KEY
export LOWFORGE_REPL_IMAGE="lowforge-repl:1.6.6-wsl"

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
- When using `deepseek-flash` for `role="audit"`, LowForge `v1.6.2` automatically sends `thinking: {"type": "disabled"}` and omits `reasoning_effort` so diff audits complete cleanly (`200 / stop / 0 reasoning tokens`) even when `--audit-reasoning-effort high` is configured.

## Head-to-Head Comparisons (`v1.6.3` `n=3` vs `v1.6.2` `n=3` / OpenCode / Aider `n=1`)

Measured across the 4 frozen benchmark tasks on WSL2 `ext4` (`deepseek-flash` `low`, off-peak DeepSeek pricing formula, auxiliary `role="audit"` disabled; `v1.6.3` `0d9a05a` and `v1.6.2` `8b95f98` show medians across `n=3` trials, others are `n=1` from `2026-12-18`):

| Task | LowForge `v1.6.3` (`0d9a05a`, `n=3` med.) | LowForge `v1.6.2` (`8b95f98`, `n=3` med.) | OpenCode `v2.6.4` | Aider `0.86.2` |
|---|---|---|---|---|
| `bench_ledgerflow_v2` | **`48/48` (`3/3`)** (`132.81 s`, `13` calls, `$0.02504`) | `48/48` (`3/3`) (`143.84 s`, `16` calls, `$0.03069`) | `48/48` (`130.80 s`, `18` calls, `$0.03417`) | `48/48` (`176.88 s`, `7` calls, `$0.05532`) |
| `task_js_config_engine` | **`28/28` (`3/3`)** (`56.14 s`, `8` calls, `$0.00805`) | `28/28` (`3/3`) (`55.61 s`, `4` calls, `$0.00658`) | `28/28` (`26.56 s`, `7` calls, `$0.00670`) | `27/28` (`135.79 s`, `7` calls, `$0.03395`) |
| `task_sqlite_jobqueue` | **`28/28` (`3/3`)** (`30.07 s`, `6` calls, `$0.00740`) | `28/28` (`3/3`) (`28.56 s`, `5` calls, `$0.00621`) | `28/28` (`147.33 s`, `10` calls, `$0.00709`) | `28/28` (`42.09 s`, `4` calls, `$0.01137`) |
| `task_py_schedule_cache` | **`28/28` (`3/3`)** (`46.11 s`, `7` calls, `$0.00832`) | `28/28` (`3/3`) (`44.11 s`, `5` calls, `$0.00848`) | `28/28` (`28.56 s`, `7` calls, `$0.00631`) | `28/28` (`48.11 s`, `4` calls, `$0.01093`) |
| **Total (trial medians / `n=1`)** | **`4/4` (`12/12`, `132/132`)** · `273.15 s` · `34` calls · `$0.05153` | **`4/4` (`12/12`, `132/132`)** · `280.10 s` · `32` calls · `$0.05322` | **`4/4` (`132/132`)** · `333.25 s` · `42` calls · `$0.05426` | `3/4` (`131/132`) · `402.87 s` · `22` calls · `$0.11157` |

Earlier `v1.6.1` (`37860d7`, `n=1`) pilot: `4/4` (`132/132`), `295.14 s`, `42` calls, `$0.07080`.

## Public Blind Benchmark (`SWE-bench Verified` + `Aider Polyglot JS`, `v1.6.6`, `v1.6.5` & `v1.6.4`)

Measured with `deepseek-flash low`, `role="audit"` OFF:
- **LowForge `v1.6.6` (`6206531`, `lf-blind-v1-runtime:1.6.6`):** **`10/10` Strict PASS across all evaluated runs** (`0` tampering, `0/10` `published_unverified`, `0.0` `edit_apply_fail_rate` on all 8 SWE/JS tasks, `Proxy USD == OTel USD`):
  - Block A — `lf-blind-v2` delta (`3` `SWE-bench Verified` tasks): **`3/3` Prod-Diff / `3/3` Strict**, `Pre-Call-1` `25.06s → 11.51s` (`-54.1%`), Wall Time `266.16s → 238.03s` (`-10.6%`; `psf__requests-6028` `-54.7%`, `django__django-15851` `-29.0%`), `$0.04202`.
  - Block B — `lf-blind-v3` (new frozen blind set, `3` `SWE-bench Verified` + `2` `Aider Polyglot JS`): **`5/5` Prod-Diff / `5/5` Strict (`0` tampering)**, **`168.88s`** Wall Time (`2.14×` faster than `OpenCode v2.6.4`), **`57`** calls, `$0.03239` vs `OpenCode v2.6.4` (`5/5` Prod-Diff / **`2/5` Strict**, `3/3` SWE test tampering, `361.29s`, `67` calls, `$0.03087`).
  - Block C — Internal regression (`n=1`, `lowforge-repl:1.6.6-dev-wsl`): **`2/2` PASS** (`bench_ledgerflow_v2` `48/48` in `13` calls / `113.26s` / `$0.02755`, `web-ui` in `4` calls / `10.02s` / `$0.00114`, `0` tampering).
- **Previous `v1.6.5` (`c9aaf2e`, `lf-blind-v1-runtime:1.6.5`):** **`6/7` (`85.7%`) across all evaluated `SWE-bench Verified` tasks** (`0` tampering, **`0/7` `published_unverified`**):
  - `lf-blind-v1` (`4` tasks): `3/4` Prod-Diff / `3/4` Strict (`0/4` unverified vs `2/4` in `v1.6.4`), `421.52s` total Wall Time (`-16.5%` vs `v1.6.4` `504.65s`; Pre-Call-1 `django` `-52.9%`, `sympy` `-75.9%`; `requests` calls `-50%`), `$0.04531` (`Proxy USD == OTel USD`).
  - `lf-blind-v2` (new frozen blind set, `3` tasks: `django__django-15851`, `psf__requests-6028`, `sympy__sympy-23413`): **`3/3` Prod-Diff / `3/3` Strict (`0` tampering, `0/3` unverified)**, `55` calls, `266.16s`, `$0.04006` vs `OpenCode v2.6.4` (`3/3` Prod-Diff / `0/3` Strict, `3` tampered tasks, `89.72s`, `$0.02078`).
  - Internal regression (`n=1`, `lowforge-repl:1.6.5-dev-wsl`): `2/2` PASS (`bench_ledgerflow_v2` `48/48` in `9` calls / `$0.02248`, `web-ui` in `3` calls / `$0.00095`, `0` tampering).
- **Previous `v1.6.4` (`d8f9415`, `lf-blind-v1`, `6` frozen tasks):** **`5/6` (`83.3%`, both `Prod-Diff` and `Strict`, `0` tampering)** — `3/4` `SWE-bench Verified` (`django__django-14771`, `psf__requests-5414`, `sympy__sympy-23262`) + `2/2` `Aider Polyglot JS` (`affine-cipher`, `alphametics`), `84` calls, `578.33 s`, `94.68%` cache hit, `$0.04198` (`Proxy USD == OTel USD`), `0` `output_limit` (vs `LowForge v1.6.3` `2/6` and `OpenCode v2.6.4` `6/6` Prod-Diff / `2/6` Strict with `4` additive test edits). Internal regression: `3/3` PASS (`$0.02676`).

## Unseen Generalization Gate (`benchmarks/tasks.json`, `deepseek-flash` `low`)

Executed on `v1.6.2` (`8b95f98`, `n=2` trials per task, `lowforge-repl:1.6.2-wsl`): `10/10` runs completed with `verified` status, `published_unverified=False`, and zero unauthorized test tampering (`7/8` pass on the 4 core unseen tasks; `2/2` on `holdout-ttl-cache` `v1.6.2` amendment):
- `web-ui` (Node.js `v22.24.0`): **`2/2`** PASS (`3–4` calls, `8.52–12.03 s`, `$0.00071–$0.00100`, `published_unverified=False`).
- `sqlite-app`: **`2/2`** PASS (`5–6` calls, `11.52–12.03 s`, `$0.00144–$0.00148`).
- `holdout-csv-ledger` (`editable_test_files: ["test_authored.py"]`): **`2/2`** PASS (`4` calls, `11.53–18.03 s`, `$0.00178–$0.00299`).
- `add-parameter` (`editable_test_files: ["test_names.py"]`): `1/2` PASS (`3` calls, `4.51–5.51 s`, `$0.00051–$0.00056`; `t1` failed hidden acceptance due to stochastic model parameter naming).
- `holdout-ttl-cache` (**`v1.6.2` amendment**, `53d4b79`): **`2/2`** PASS (`3–4` calls, `8.52–12.52 s`, `$0.00142–$0.00188`).

Earlier `v1.6.1` (`37860d7`, `n=1`) baseline: `4/4` external pass (`27` calls, `54.12 s`, `$0.00882` off-peak; `holdout-ttl-cache` scored `3/4` pre-amendment).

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
- Experimental ChatGPT OAuth transport on `feat/codex-oauth` is **excluded** from `v1.6.6`.
- See [CHANGELOG.md](CHANGELOG.md) for full release notes and [BUILDING.md](BUILDING.md) for build details.

## License

Released under the MIT License — see [LICENSE](LICENSE).
