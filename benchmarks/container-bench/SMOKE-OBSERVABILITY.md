# Swift smoke: forensic artifacts and configuration

The smoke runner keeps one isolated artifact directory per cell under the run output. It preserves the final `/work` snapshot (including control files), a fixture-relative unified diff and machine-readable changed-file inventory, runner and harness stdout/stderr, process statuses and exit codes, LowForge's returned per-call telemetry, public check output, and JSON results for every hidden unittest. Scorer messages and streams are capped at 3,000 characters per test; each log is capped at 256 KB; LowForge telemetry at 512 KB; captured work at 20 MB per cell and 1 MB per file. Truncation/omission is labeled.

The parent runner scans all collected files for the per-run BENCH key, Luna bench key, CLIProxy dummy key and active Strata keys. Any occurrence is replaced with `[REDACTED]`, and the artifact directory is scanned again before the cell is recorded. Scores are calculated from the unmodified candidate before the sanitized snapshot is archived. The saved `file-changes.json` hashes therefore identify the scored bytes even if a saved source file required redaction.

The runner retains a cell directory even when agent launch fails; that directory contains the fixture/work snapshot, both runner streams, status, and any scorer result available. It does not retain secrets or hidden scorer files in `/work`.

## LowForge smoke profile

| Setting | Value |
|---|---|
| LowForge source | `v1.2.0-bench.20261022` (frozen source tag) |
| Model / effort | `swift-iq2_xs` / `low` |
| Provider structured output | `structured_output=false` |
| Provider response protocol | `text` |
| Action contract | LowForge's internal JSON action envelope and parser; not API `json_object`, `json_schema`, or native tool mode |
| Input / output ceiling | 16,000 / 4,096 tokens per request |
| Request / tool-call / step ceilings | 12 / 12 / 6 |
| Whole run / request timeout | 600 / 240 seconds |
| Planner / resource profile | planner off / `low` |
| Authored-test gate | `require_authored_tests=false` (default) |
| Identifier protection | enabled: exact file/name identifiers are extracted from each task and checked against the final file/AST |
| Review / approval | review off; publication approval off |
| Public command | `{python} -m compileall -q .` |
| LowForge event log retained | Up to 300,000 characters (bounded by 950 KB artifact cap) |
| Candidate acceptance | separate offline hidden scorer; no hidden tests in agent container |

The profile hash is generated from this exact configuration object in each run summary. The public compile command establishes syntax only; it does not establish task behavior.

## Comparison cohorts

The earlier `lowforge-followup-20261022` protocol cohort reported 9/15 full passes for each of JSON object, JSON schema, and native action mode. That was a different three-task cohort (CSV ledger, intervals, TTL cache), not the eight-task smoke. Its runner used streaming, low resource profile, planner off, 4,096 output tokens for Swift, 16,000 input tokens, 120 tool calls, and larger task-specific caps: mode 1 had 24 requests/12 steps/120,000 total tokens; mode 2 had 40 requests/30 steps/240,000 total tokens. Its response protocol varied by experimental arm. Those 9/15 results are not pooled with the smoke.

The successful container `py-bugfix` bridge run used LowForge 1.2.0 with the text response protocol and `structured_output=false`, planner off, 16,000 input tokens, 8,192 output tokens, 12 requests, 12 tool calls, and 6 steps. It completed in 83.453 seconds (four model calls, three steps) and passed `python.exe -m unittest discover -s tests -v`; the user-recalled ~92 seconds is not the duration in the saved run record. It used an existing bug-fix fixture with authored tests, unlike the smoke's isolated task fixtures and syntax-only public command.

The observability and scorer changes apply to all five harnesses. No LowForge source or action-protocol behavior is changed by this instrumentation. Results from any future non-text LowForge profile must be given a separate configuration hash and reported as a separate cohort.
