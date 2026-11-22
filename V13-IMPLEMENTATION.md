# LowForge v1.3 implementation record

Branch: `v1.3`, based on the recovered source baseline tag `v1.2.0-bench-restored`.

## File creation and replacement

New atomic-write temporaries are created with `os.open(..., 0o666)`, then POSIX explicitly reapplies `stat.S_IMODE(os.fstat(fd).st_mode)` with `os.fchmod`. The descriptor mode is the kernel-computed `0666 & ~umask` result (for example, `0644` under `022`); this avoids reading or changing the process-global umask. Existing POSIX mode bits are restored on replacement. On Windows, new files inherit the parent directory ACL; replacement copies the existing target DACL to the temporary file before `os.replace`. Symlink/reparse targets and non-regular files are rejected. Failed chmod or replacement cleans the temporary file.

## AST guard

Only backtick-delimited identifier and path tokens in the task text become inferred requirements. Fenced examples and unmarked `def`/`class` mentions do not. Structured `required_identifiers` remain available to the task envelope. The host records rule, explicit token, candidate/search paths, tree fingerprint, attempt and disposition. At most three final-verification attempts are blocked by a missing declared identifier; later findings are warnings and do not change the independent behavioral-test result.

## Behavioral verification gate

At final completion the host runs existing project tests and requires a pass on the current file-tree fingerprint. If no test files exist, configured test-runner commands are skipped as non-evidence and the host builds a temporary unittest file outside the candidate workspace from declarative JSON call cases mapped to every criterion ID. The generated test mount is read-only in Docker mode. If the specification is absent, incomplete, fails, times out, or changes the candidate tree, the host does not mark the run verified. A project with existing tests but no configured test runner uses detected test commands; if none can be found it remains unverified.

## Test evidence

`tests/test_v13_guards.py` contains independently authored tests for atomic-write modes/ACL behavior, explicit `fchmod`, failure cleanup, symlink rejection, explicit-token parsing, the AST blocking cap, generated-test coverage, existing-suite execution, external test placement, and stale-tree rejection. It does not use the frozen 15-task hidden tests, oracles, or model results as implementation feedback.

Local Windows run: `python -m unittest discover -s tests -v` — 14 tests passed, 2 POSIX-only permission-mode tests skipped because Windows ACLs do not expose POSIX umask semantics. The Windows ACL preservation check passed. Linux execution could not be verified in this session because WSL returned `Wsl/E_ACCESSDENIED` and Docker API access was denied.

No model calls were made. The frozen 15-task suite remains outside this implementation repository and is reserved for the separately authorized paired evaluation.

## Separate mode-1 fast-path branch

Branch `v1.3-fast-path` starts from the completed v1.3 implementation commit and adds the separately controlled `fast_path` profile. It skips planning, rejects preflight/review configurations that would add model calls, makes exactly one completion call with internal protocol/model fallback disabled, applies the first response, then runs the same host verification. A failed first patch is recorded and not repaired. The fake-router integration tests verify one completion call for both accepted and rejected patches; they do not call a model or use the frozen task suite.
