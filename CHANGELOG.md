# Changelog

All notable changes to LowForge are documented in this file.

## [1.6.1] - 2026-12-19

Release `v1.6.1` hardens repository staging, JS/Node.js syntax & test handling, `LowCoverageGuard`, Python 3.13+ regex compatibility, and REPL container Node.js support on top of `v1.6.0` (`f55aced`).

### Fixed
- **Preserve source-bearing `bin/` entrypoints & detect `node --test` (`5ae4072`):** Stopped ignoring non-binary/source-bearing `bin/` entrypoints during workspace staging (`router/workspace.py`) and recognized `node --test` runs as test executions (`router/checks.py`).
- **Tighten `LowCoverageGuard`, credit Auto Fast Gate, align `py_repl` checks (`3b24526`):** Tightened `LowCoverageGuard` enforcement, credited Auto Fast Gate checks properly, and aligned `py_repl` verification tracking across `router/engine.py`, `router/repl/repo_index.py`, `router/repl/session.py`, and `router/repl/verification_state.py`.
- **Skip `node --check` on untouched JS without Node & accept `re.PatternError` on Python 3.13+ (`37860d7`):** Avoided running `node --check` on unmodified JS files when Node.js is absent (`router/verification.py`) and accepted `re.PatternError` alongside `re.error` in `tests/test_edit_recovery.py`.

### Changed
- **Node.js 22 LTS in REPL container (`tools/repl/Dockerfile`, `REPL_SETUP.md`):** Added a multi-stage `node:22-slim` copy (`ARG NODE_IMAGE=node:22-slim`) alongside Python 3.12 + `pytest==8.4.2` so JS/Node.js verification runs inside the REPL image without external host tooling.
- **Version bump:** Updated `router/__init__.py` (`VERSION = '1.6.1'`) and `benchmarks/run_lowforge.py` (`tool_version = '1.6.1'`), preserving `schema_version: 1`.

### Benchmark Verification (`deepseek-flash`, `--reasoning-effort low`, WSL2 `ext4`, off-peak)
- **4-task frozen control suite (`37860d7`, `lowforge-repl:1.6.1-wsl`):** **`4/4` (`100%`, `132/132` tests)** in `295.14 s` total (`42` calls, `$0.07080` off-peak):
  - `bench_ledgerflow_v2`: `48/48` (`15` calls, `135.79 s`, `93.0%` cache hit, `$0.03545`)
  - `task_js_config_engine`: `28/28` (`6` calls, `57.62 s`, `92.4%` cache hit, `$0.01228`)
  - `task_sqlite_jobqueue`: `28/28` (`12` calls, `39.59 s`, `92.8%` cache hit, `$0.01031`)
  - `task_py_schedule_cache`: `28/28` (`9` calls, `62.14 s`, `92.8%` cache hit, `$0.01275`)
- **Head-to-Head Pilot (`n=1`, 4 frozen tasks, off-peak):** LowForge `v1.6.1` `4/4` (`132/132`, `295.14 s`, `42` calls, `$0.07080`) vs OpenCode `4/4` (`132/132`, `333.25 s`, `42` calls, `$0.05426`) vs Aider `3/4` (`131/132`, `402.87 s`, `22` calls, `$0.11157`).
- **4-task unseen generalization gate (`37860d7`, `lowforge-repl:1.6.1-wsl`):** **`4/4` (`100%` external pass, `0` unauthorized test tampering)** in `54.12 s` total (`27` calls, `$0.00882` off-peak; `$0.01067` combined Phase 2 spend including `$0.00185` initial screening):
  - `add-parameter`: PASS (`score_task` + `hidden_acceptance` `1.0`), `3` calls, `4.01 s`, `70.6%` cache hit, `$0.00080`.
  - `sqlite-app`: PASS (`score_task`), `4` calls, `7.52 s`, `77.7%` cache hit, `$0.00125`.
  - `web-ui`: PASS (`score_task` via Node.js `v22.24.0`), `16` calls, `33.07 s`, `93.8%` cache hit, `$0.00522`.
  - `holdout-csv-ledger`: PASS (`score_task` + `holdout_protocol_20261021` `1.0`), `4` calls, `9.52 s`, `92.5%` cache hit, `$0.00155`.
- *Screening note:* `holdout-ttl-cache` scored `3/4` (`0.75`) in initial unseen screening due to an underspecified `TypeError` vs `ValueError` fixture prompt (`bool` input handling) rather than a harness failure.

## [1.6.0] - 2026-12-18

Release `v1.6.0` advances `main` (`5b35ce7`) beyond `v1.5-rc1` (annotated tag `a996246` -> commit `cc20f97`) and `v1.6.0-rc1` (`2f432e6` -> commit `bb6a680`).

### Added
- **API-key benchmark CLI & isolated audit flags (`135a7f9`, `6319155`):** Added `--api-key-env`, `--api-protocol` (`chat_completions` / `responses`), `--reasoning-effort`, `--lite-host-checks`, `--task-file`, and `--otel-output`, plus opt-in isolated `role="audit"` flags (`--audit-model`, `--audit-base-url`, `--audit-key-env`, `--audit-reasoning-effort`, `--audit-api-protocol`).
- **Persistent HTTP/1.1 keep-alive pooling (`135a7f9`):** Added stdlib `_PersistentHTTPPool` connection reuse across `Router` requests with clean teardown on `Router.close()`.
- **DeepSeek thinking-mode compatibility (`9417ac2`):**
  - Preserves and replays `reasoning_content` on `assistant` turns carrying `tool_calls` (including parallel tool batches) without mutating earlier KV-prefix turns or injecting empty/null fields for non-DeepSeek providers.
  - Uses `tool_choice="auto"` when `reasoning_effort` is in `low`/`medium`/`high`/`xhigh`/`max`.
  - Suppresses unsupported `prompt_cache_key` on DeepSeek endpoints.
  - Adds `usage.prompt_cache_hit_tokens` fallback when `prompt_tokens_details.cached_tokens` is absent, and exports `gen_ai.usage.reasoning_tokens` / `total_reasoning_tokens` in OpenTelemetry JSONL telemetry.
- **v1.6 core architecture (P0–P2 since `v1.5-rc1`):** Pinned canonical 4-tool surface (`tool_surface_digest` `3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`), `ExecutionProfile.LITE` with seamless `LITE -> STANDARD` escalation, 3-level semantic verification (requirement matrix, Spec Smoke Gate, 1-shot diff audit), epochal observation masking + Tier-2 handoff compaction, PageRank AST RepoGraph + `read_files`, bottom-up `edit_lines`, parallel read-only tool execution, single-threaded `fork_server.py` pytest zygote, and OTel GenAI JSONL export.

### Fixed
- **Requirement matrix recovery (`c57b45b`):** Made rejected requirement matrices recoverable instead of aborting runs.
- **OTel summary accounting (`c253b6f`):** Synced final model token and call counts before exporting `otel_genai.jsonl`.
- **Spec Smoke Gate recovery (`2288f65`):** Improved Spec Smoke finish-rejection guidance and isolated `invalid_action_attempts` from finish-guard rejections.
- **Authored test-file deadlock (`6319155`):** Added `editable_test_files` for `holdout-csv-ledger`, `holdout-intervals`, `holdout-ttl-cache` (`["test_authored.py"]`), and `add-parameter` (`["test_names.py"]`); extended `task_editable_tests()` for `write|author|populate` verbs; added policy + allowed-file English guidance in `guard_actions()`; preserved `termination_kind="no_progress"` across `stagnant >= 4` exits.
- **Context budget scaling (`9417ac2`):** Replaced hardcoded `context_chars=48000` in `benchmarks/run_lowforge.py` with `min(500000, max(48000, max_input_tokens * 3))`.
- **Graceful auxiliary audit degradation (`c59d049`):** Caught `(ProviderError, ValueError, KeyError, TypeError)` around `run_diff_audit()` and recorded `diff_audit_failed` telemetry so an auxiliary audit `output_limit` or provider error never aborts a verified candidate.
- **Bounded REPL `output_limit` recovery (`5b35ce7`):** Marked `output_limit` retryable when `tool_history is not None` (`repl_session`) and added smaller-batch edit guidance (`2-4` file edits), keeping `role="audit"` and non-REPL `output_limit` non-retryable.

### Benchmark Verification (`deepseek-flash`, `--reasoning-effort low`, WSL2 `ext4`, off-peak 2026-12-18)
Pricing used for estimates (off-peak DeepSeek rates): `$0.003/1M` cache hit, `$0.15/1M` cache miss, `$0.60/1M` output (including reasoning).

- **Smoke suite (`6319155`):**
  - `holdout-csv-ledger`: `3/3` passed, `5` calls, `15.4 s`, `84.1%` cache hit, `~$0.00230`.
  - `holdout-intervals`: passed, `4` calls, `9.8 s`, `88.5%` cache hit, `~$0.00144`.
  - `py-bugfix`: passed, `6` calls, `12.6 s`, `85.4%` cache hit, `~$0.00197`.
- **Gate 1 (`bench_ledgerflow_v2`, `main` `5b35ce7`) without auxiliary audit (`P1–P5`, plus `P0`):**
  - **`5/5` (`100%`)** in `P1–P5` (`6/6` including `P0`), all **`48/48`** (`24/24` public + `24/24` hidden).
  - `P1–P5` medians (min–max): `17` calls (`13–26`), wall `164.51 s` (`129.89–245.95 s`), cache `95.5%` (`95.2%–97.3%`), edit apply fail `0.0%`, `termination_lag_steps` `2` (`2–8`), est. cost `$0.03306` (`$0.03015–$0.05032`, mean `$0.03614`, exact `P1–P5` sum `$0.18068` / unrounded `$0.180679`).
- **Gate 1 (`bench_ledgerflow_v2`, `5b35ce7`) with auxiliary `role="audit"` (`high`, `16,384` max output, `gate1_3..7`):**
  - **`5/5` (`100%`)** `48/48`; medians: `22` calls (`20–27`), wall `232.1 s` (`216.5–293.2 s`), cache `96.0%` (`94.2%–97.2%`), est. cost `$0.05544` (`$0.04500–$0.06186`).
- **Paired A/B vs `v1.5-rc1` (`cc20f97` via loopback proxy `ds_proxy.py` on `127.0.0.1`):**
  - `P0` (raw unmodified `v1.5-rc1`): failed on Turn 2 (`calls=1`, `5.22 s`, `term=provider`, `$0.00133`) due to hardcoded `context_chars=48000`.
  - `P1–P5` (`v1.5-rc1` with external `context_chars` scaling + proxy supplying `reasoning_effort="low"`, `reasoning_content` replay [`91` total replays across `P1–P5`, including `1` on `P5`], `prompt_cache_key` stripping, and persistent HTTPS keep-alive; `0` proxy `HTTP 400` errors): **`0/5`** completed. `4/5` (`P1`, `P3`, `P4`, `P5`) terminated fatally on DeepSeek `output_limit` (`16.4k–27.4k` reasoning tokens; `retryable=False` in `v1.5-rc1`), whereas `main` (`5b35ce7`) caught and recovered from `output_limit` `4` times in `P1–P5` (`5` incl. `P0`).
  - **`P2` environment caveat:** `v1.5-rc1` in `P2` failed at call `13` with `internal_error` (`TestDigest.__init__() got an unexpected keyword argument 'passed_nodeids'`) because it executed against the `lowforge-repl:1.6-wsl` container image — classified as a **cross-version REPL image mismatch**, not a standalone `v1.5-rc1` product regression.
  - **Cache-ratio caveat:** The reported median cache hit gap (`95.5%` on `main` vs `85.5%` on `v1.5-rc1`) is skewed by early termination of `v1.5-rc1` runs (`7–9` calls); on its longest run (`P2`, `13` calls), `v1.5-rc1` reached `93.0%`.

### Known Limitations & Deferred
- **Auxiliary `role="audit"` token budget:** On `deepseek-flash` with `high` reasoning effort and `max_output_tokens=16384`, all `6/6` Gate 1 audit calls (`gate1_1`, `gate1_3..7`) exhausted `16,384` reasoning tokens (`finish_reason=length`) and degraded cleanly via `c59d049` (`diff_audit_failed`). Thus `48/48` scores were achieved by the `code` role alone. Because DeepSeek maps `medium` reasoning effort to `high`, completing `audit` on `deepseek-flash` requires `low` effort or a higher `max_output_tokens` ceiling.
- **`output_limit` retries at `16,384`:** Even with `reasoning_effort="low"`, `deepseek-flash` still triggers occasional REPL `output_limit` retries at `max_output_tokens=16384` (e.g., `P3`: `2` retries, `245.95 s`, `termination_lag_steps=8`, `$0.05032`).
- **Latency/call targets & scope:** Gate 1 median wall time (`164.51 s` without audit) and calls (`17`) remain above earlier aspirational fast-model targets (`<=125 s`, `10–13` calls) due to DeepSeek reasoning token volume. Live release validation covers `bench_ledgerflow_v2` plus 3 smoke tasks on `deepseek-flash`; broader multi-task Gate 2/3 evaluation remains pending.
- **Pre-existing non-regression test caveats:** `tests/test_context_budget.py::EngineBudgetTests::test_recent_routes_survive_compaction_of_merged_source` (pre-existing since `v1.5-rc1` / `cc20f97`) and `tests/test_edit_recovery.py::EditRecoveryTests::test_server_regex_cause_reaches_executor_after_intermediate_read` (Python 3.14 formats `re.PatternError:` instead of `re.error:`).
- **Experimental OAuth transport excluded:** ChatGPT OAuth transport lives separately on `feat/codex-oauth` (`48b17f2`) and is not included in `v1.6.0`.
