# LowForge v1.3 readiness pre-registration

Status: preregistered before the v1.3.3 readiness run. The new 15-task set is excluded from development and evaluation.

## Development scope and iteration count

Development uses only the eight old tasks (mode 1: `slugify`, `parse_duration`, `unique_ordered`, `parse_bool`; mode 2: `reading_list`, `inventory_api`, `file_catalog`, `hash_manifest`) and LowForge unit tests. The new 15-task set, its hidden tests, oracle implementations, and outcomes are prohibited as feedback. No models have run on that new set.

The primary development sequence has used two of three iterations: `v1.3` (iteration 1) and `v1.3.1` (iteration 2). The one-shot fast-path branch is a separately registered secondary treatment, not a primary implementation iteration. `v1.3.3` is the final primary iteration (iteration 3); after it is tagged, freeze it as-is and report remaining defects. The fast-path parser change ships in the same source/image as a separately invoked treatment.

## Readiness design and criteria

Run all eight old tasks three times for each of three arms: frozen `v1.2.0-bench-restored`, `v1.3.3-bench`, and the same `v1.3.3-bench` image with `--fast-path`. This is 72 scored cells (24 per arm). Shuffle all cells using a recorded cryptographic seed. Keep model, reasoning, token/call/step/time budgets, fixture, isolation, proxy, and scorer fixed across arms. Capture raw transcripts, stdout/stderr, candidate tree/diff, per-call telemetry, scorer JSON, times, and infrastructure metadata for every cell. No new-task data is mounted into agent containers.

Primary readiness criterion, registered before execution: total accepted cells for standard `v1.3.3` across the 24 task-repeat cells must be at least the baseline total. The median of paired per-cell runtime ratios (`v1.3.3` / baseline, all 24 pairs) must be no greater than 1.5. Both conditions are required. This is a pilot readiness criterion, not a claim of statistical equivalence. Report task-level pairs and exact denominators.

The fast path is a secondary hypothesis on the same 24 pairs and is analyzed separately. Do not pool it with standard `v1.3.3`. Report acceptance sum and paired runtime ratios; it does not determine the primary criterion.

Infrastructure failures may be rerun only as the entire matched triple (baseline, standard, fast path), with a maximum of one retry of that triple. Any timeout, truncation, invalid response, or harness exit is a scored failure, not an infrastructure retry. No selective single-arm reruns.

## Verification and publication semantics

After a failed final check, permit at most two model repair turns after the initial final verification (maximum three final attempts). If project tests or complete generated behavioral tests pass on the current tree, mark `verified`. If generated behavior cannot be tested because the fixture lacks project tests and does not supply a complete declarative specification, treat that result as advisory: other checks still run, publish with explicit `unverified` status, and do not spend repair turns solely because of the missing tests. If attempts are exhausted, preserve and publish the candidate in the normal workspace as `unverified`, matching the earlier baseline's finish-and-publish behavior while making the uncertainty visible. This status must never be shown as verified.

## Freeze rule

No more than three primary development iterations. Record a new tag, source tree hash, container image digest, and this registration's hash for the final iteration. After tagging `v1.3.3-bench`, no code changes before the readiness run. Tests and development remain limited to the old eight tasks and unit tests.
