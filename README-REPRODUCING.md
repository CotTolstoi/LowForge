# LowForge v1.3: reproduction and paired evaluation

> This is a historical record of the v1.3 evaluation. For the current version, see
> [README.md](README.md) and [CHANGELOG.md](CHANGELOG.md).

## Repository and provenance

The clean source repository is this directory. The baseline tag is
`v1.2.0-bench-restored`; its Git commit is newly generated, while its source-tree
digest matches the recovered matrix source. Branch `v1.3` contains the guard and
verification changes. `v1.3-fast-path` is a separate secondary treatment branch.
The older benchmark infrastructure, legacy regression tests, frozen pilot
datasets, and published pilot reports are kept in the sibling repository
`LowForge-Benchmarks-History`, rather than mixed into the implementation checkout.
The standalone LowForge application and its 582-test suite are tracked separately
in the sibling `LowForge/` repository. Its tests are not source tests for the
router package in this repository.

The initial clean checkout deliberately contained only the recovered
`build-context/src` tree, which is why the earlier Git index omitted the separate
regression tests and top-level container harness. The broad
`benchmarks/results/` ignore rule also excluded run outputs. Those assets are now
tracked in their appropriate repositories; raw per-cell outputs and local state
remain excluded.

The frozen 15-task package is outside this working copy at
`%LOCALAPPDATA%\LowForge-Holdout-Private-20261023` with read-only
ACLs. Its manifest SHA-256 is
`0bb36ef63fb44e3727b23ee1c3ed3910a351dce89016839946dc5ada48eeb5e3`; it is kept
in `manifest.sha256`. The implementation author
had technical access before this relocation; no models were run on the new tasks.
Treat the former access as a leakage limitation. Do not use the package's hidden
tests, reference implementations, or outcomes to change LowForge.

## Local regression tests

Run the v1.3-specific tests on Windows:

```powershell
python -m unittest tests.test_v13_guards tests.test_paired_series -v
```

Run the same POSIX permission tests and v1.3 tests in the prebuilt Linux image.
The repository mount and root filesystem are read-only; only `/tmp` is writable.

```powershell
docker run --rm --network none --read-only --user 1000:1000 `
  --tmpfs /tmp:rw,nosuid,nodev,size=512m `
  --mount "type=bind,source=$((Resolve-Path .).Path),target=/src,readonly" `
  --workdir /src -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/src `
  --entrypoint sh lowforge-bench-agent:2026-10-22 `
  -c "python -m unittest discover -s tests -p 'test_v13_guards.py' -v"
```

The broader LowForge application has its own source and regression tests in the
separate `LowForge/` repository. The verified offline command uses the
tool-complete image, read-only source and root filesystems, non-root UID 1000,
and writable `/tmp`:

```powershell
docker run --rm --network none --read-only --user 1000:1000 `
  --tmpfs /tmp:rw,nosuid,nodev,exec,size=1g `
  --mount "type=bind,source=C:\path\to\LowForge,target=/legacy,readonly" `
  --workdir /legacy --entrypoint sh -e PYTHONDONTWRITEBYTECODE=1 `
  -e PYTHONPATH=/legacy lowforge-bench-agent:2026-10-22 `
  -c "python -m unittest discover -s tests -p 'test_*.py' -v"
```

## Paired-series schedule

The schedule builder validates the frozen file hashes. By default it writes a
randomized schedule and makes no model calls:

```powershell
python benchmarks/run_v13_paired_series.py `
  --suite-root "$env:LOCALAPPDATA\LowForge-Holdout-Private-20261023" `
  --output benchmarks\results\v1.3-paired\schedule.json `
  --seed 20261023
```

The primary comparison is `v1.2.0-bench-restored` versus `v1.3`, across all 15
tasks and five repeats: 75 pairs / 150 cells. The separate mode-1 secondary
comparison is `v1.3` versus `v1.3-fast-path`: 40 pairs / 80 cells. Never pool
the secondary results with the primary result. The registered infrastructure
rule retries the whole pair once, with both arms; model timeout or truncation is
a scored failure.

The same script has an execution path gated by the explicit `--execute` flag.
It invokes only the caller-supplied adapter as an argument array (never through
a shell). The adapter must emit a JSON object with Boolean `acceptance` on its
last JSON line; it may also set `status`, `failure_class`, and
`before_model_response`. Only `failure_class="infrastructure"` together with
`before_model_response=true` retries the whole pair, once. Timeouts are
recorded as failures. Stdout and stderr are retained with length limits and
environment values whose variable names contain KEY, TOKEN, SECRET, PASSWORD,
or CREDENTIAL are redacted; pass additional names with `--redact-env`. Example
interface (the adapter command is deliberately site-specific):

```powershell
python benchmarks/run_v13_paired_series.py `
  --suite-root "$env:LOCALAPPDATA\LowForge-Holdout-Private-20261023" `
  --output benchmarks\results\v1.3-paired\schedule.json `
  --seed 20261023 `
  --execute `
  --runner-template '["C:\\bench\\adapter.exe","--arm","{arm}","--task","{task_id}","--fixture","{fixture_path}","--artifacts","{artifact_dir}"]' `
  --artifacts-root benchmarks\results\v1.3-paired\artifacts `
  --timeout 600 `
  --redact-env LOWFORGE_STRATA_KEY
```

This is an interface example only. It is not permission to execute a series;
no adapter was configured and no model was run while preparing this script.

At the registered ceiling of 245,760 tokens per cell, the 230-cell run has a
56,524,800-token upper bound. At the pilot mean of 47.2 seconds per cell, model
time is about 3.0 hours; allow 4–6 hours for setup and bounded pair retries. The
600-second per-cell hard ceiling is 38.3 serial hours. These are ceilings and
planning estimates, not observed costs for the new suite.

Starting a paired series still requires a separate user command and a final
check of the manifest, adapter/image, budgets, randomization seed, and
credentials.
