# LowForge v1.4 development registration

Date: 2026-10-24. Branch: `v1.4-dev`, starting at `v1.3.3-bench`.

Development evidence is restricted to the spent old eight tasks, the spent
15-task series and its written analyses, and synthetic unit tests. Calibration
tasks, their oracle solutions, hidden tests and outcomes must not be used to
choose or revise v1.4 implementation. After the calibration package is authored,
no v1.4 source changes may use its contents as feedback. No model calls on the
calibration package are authorized by this registration.

## Changes and limits

- A text coding response ending in `length`/`max_tokens` may request at most two
  exact continuations, each counted against the existing total request limit.
  The normal context, input and per-response output limits still apply. No
  incomplete source is applied. The assembled response must parse completely.
  Native tool-call arguments retain explicit truncation failure. Continuation
  is recorded separately from an agent repair, including in fast-path runs.
- Complete `FILE: relative/path` fenced blocks are accepted in ordinary and fast
  modes. The existing workspace path/action validation applies to every block.
- Only a directive in the host goal can exempt original tests from protection:
  exact named test paths, or an explicit instruction to update existing/project
  tests. Incidental mentions, negations and repository content grant no rights.
  Permission to edit does not authorize deleting/weaking behavioral requirements.
- A no-diff result cannot be `verified` from syntax/build checks or a model's
  `verify=true` claim. Passing current-snapshot behavioral test evidence is
  required; otherwise the returned result is labeled `no_change_unverified`.
- A valid fast-path candidate that fails final checks is still published as
  `unverified`, retaining the v1.3.3 default behavior. Path/security rejections
  never authorize publication of rejected actions.

## Validation and provenance

Tests use synthetic fixtures, not the calibration package. The full regression
suite is run offline in Linux, non-root, with read-only root and source mount,
and a writable temporary source copy. Existing tagged code omitted public
`main.py`, web assets and fixture files required by its regression tests; these
public support files are restored only to this branch from the existing
workspace. Their names and SHA-256 values are recorded in
`v14-restored-public-support.json`; caches, logs and databases are excluded.

The three existing benchmark tags and their agent images are immutable. The
reference phase uses its frozen reference image, executor and schedule while
this branch is developed in a separate worktree.
