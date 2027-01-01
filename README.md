# LowForge

[![Tests](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml/badge.svg)](https://github.com/CotTolstoi/LowForge/actions/workflows/tests.yml)
[![Latest release](https://img.shields.io/github/v/release/CotTolstoi/LowForge)](https://github.com/CotTolstoi/LowForge/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

LowForge is a coding agent for low-cost and local models. You give it a repository and a goal; it works on a private copy, checks its changes, copies them back, and tells you which checks passed and which did not. It works with any OpenAI-compatible API and needs only **Python 3.11+**, with no third-party runtime packages.

- **Isolated execution:** in Docker mode, the model's code and tests run in a container with no network and a read-only view of the source.
- **Small tool set:** the model gets exactly four tools: `read_files`, `py_repl`, `py_poll`, and `submit_actions`.
- **Protected tests:** existing test files cannot be edited unless the task explicitly allows it, so the agent cannot pass by weakening them.
- **Limits that hold:** cost, step time, call count, and repeated-call limits stop a run that is going nowhere. A model that keeps researching without a patch is told to submit one.
- **Readable results:** each run returns JSON with its status, cost, changed files, and what was checked.

## Quickstart

You need Python 3.11+ and Docker. **On Windows, use WSL2:** Docker mode needs Unix sockets, which native Windows Python does not provide here.

```bash
git clone https://github.com/CotTolstoi/LowForge.git
cd LowForge
pip install -e .

# Build the sandbox image and turn on Docker mode
docker build -f tools/repl/Dockerfile -t lowforge-repl:local .
export LOWFORGE_REPL_IMAGE=lowforge-repl:local

# Create ~/.config/lowforge/config.toml, set your key, and check the setup
lowforge init
export DEEPSEEK_API_KEY="your-key"
lowforge doctor

# Run a task
lowforge run /path/to/repo --goal "Fix failing edge case in parser.py" --json-out result.json
```

> **Without `LOWFORGE_REPL_IMAGE`, LowForge uses a simpler mode without the sandbox, and test commands run directly on your machine.** Use Docker mode for code you do not trust. The benchmarks below also use it.

`lowforge serve` starts the local web interface at `http://127.0.0.1:8876`.

### Check another agent

`lowforge guard` runs any coding agent on a private copy of your git project and checks its change before copying it back:

```bash
lowforge guard -- claude
```

It runs old Python tests in their original version inside the sandbox and flags broken tests, edited or deleted old tests, new or changed test config (`pytest.ini`, `pyproject.toml`, `setup.cfg`, `tox.ini`, `conftest.py`), CI/git/agent files, symlinks, possible secrets, large/binary files, files outside `--allow`, and changes the agent made directly to the project (including `.git/config` and `.git/hooks`). Files ignored by git are listed and kept aside, not silently dropped. Exit `0`: clean or delivered after your yes (also clean with `--deliver never`); `1`: problems; `2`: incomplete check. The agent runs on your machine with your rights, so this catches mistakes, not attacks.

### Useful `run` options

| Option | Purpose |
| :--- | :--- |
| `--commands` | Test command. Default: `{python} -m pytest -q -p no:cacheprovider` |
| `--max-calls`, `--max-steps` | Work limits. The defaults are `60` and `60`, as in the benchmarks |
| `--run-timeout` | Time limit for the whole run, in seconds. Not set by default |
| `--second-pass` | Let a fresh conversation check the finished change against the task and repair it. Off by default, because a run then costs about twice as much and takes about twice as long. It gets its own `--max-calls`; `--max-cost-usd` and `--run-timeout` cover both |
| `--max-cost-usd` | Spending limit for the run |
| `--provider`, `--config` | Choose a provider or a config file |
| `--goal-file` | Read the goal from a file |

### Result

`lowforge run` prints this JSON and exits with `0` when the run completes. Shortened example:

```json
{
  "status": "complete",
  "exit_code": 0,
  "termination_kind": null,
  "verification_status": "verified",
  "verification_evidence": {"tests_passed": 45, "test_scope": "selected", "own_check": "passed", "old_tests_passed": 812},
  "verification_notes": ["The change passed LowForge's checks (`verified`). This does not show that it does what you asked for: ...", "..."],
  "calls": 4,
  "steps": 2,
  "duration_seconds": 7.205,
  "cost_usd": 0.00118067,
  "changed": ["parser.py"],
  "error": null
}
```

After the JSON, `lowforge run` says in plain sentences on stderr what was checked and what was not. The same sentences are in `verification_notes`; their wording can change, so scripts should read the other fields.

**`verified` does not mean correct.** It means that tests passed on the final code and that LowForge found nothing against the change. Most of these tests existed before, so they cannot show that the change does what you asked. `unverified` is a warning: no test confirmed the change, or something speaks against it, for example a broken test.

For scripts:

- The exit code is `0` for `unverified` changes too, and they are copied into your project. Check `verification_status`.
- A run can complete without a change. Then `changed` is empty and the status is `unverified`.
- Do not merge automatically because of `verified`. Use it to decide what to review first.

In Docker mode, `verification_evidence` shows how many tests passed in the agent's own runs (`tests_passed`) and whether its own check of the change `passed`, `failed`, or was not run (`none`). It gets more fields when there is something to report:

| Field | Meaning |
|---|---|
| `old_tests_passed` | How many existing tests passed with the change when LowForge ran them itself. Without this field they were not compared with your original project |
| `old_tests_incomplete` | That run may not have reached all existing tests, usually because of its time limit |
| `tests_skipped` | How many tests were skipped in the run that counted |
| `test_files_not_finished` | Test files that a time limit kept from running to the end |
| `tests_failing_before_change` | Tests that also fail on your original project |
| `existing_tests_changed` | Tests you allowed the agent to edit, and that it did edit |
| `tests_changed_by_request` | Existing tests that the agent changed because your task asks for it, each with the sentence of your task. If that sentence does not directly say to update tests (for example "make this test reliable"), the run is `unverified` |
| `test_setup_changed` | Changed test settings, such as `conftest.py` or the pytest section of `pyproject.toml` |
| `tests_may_be_hidden` | Those of them that add a way to skip or filter existing tests. The run is `unverified` |
| `broken_tests` | Existing tests that pass on your original project and fail with the change (at most 20 names). The run is `unverified` |
| `old_tests_not_compared` | LowForge could not compare the existing tests with your original project, for example because none of them ran in the sandbox. `verified` then rests only on the tests that the agent ran |
| `smoke_imports_failed_before` | The changed files could not be imported in the sandbox, and that failed in the same way before the change. The run is `unverified` |
| `own_check_missing` | LowForge asked the agent twice for a check of its own, and the agent finished without one that counts. The run is `unverified` |
| `admitted_gap` | The sentence in which the agent itself said that the work is not complete. LowForge refuses such a finish once and asks for the missing part. If the agent says it again, or finishes without another change, the run is `unverified` |
| `unresolved_tests` | Test files that failed on the final version and never passed, although other tests did. LowForge refuses to finish twice because of them, then accepts the change. The run is `unverified` |
| `reported_blocker` | What the agent said kept it from finishing. The run is `unverified` |
| `second_pass_found` | What the second pass found wrong with the first result, when that one was delivered. The run is `unverified` |
| `finish_refusal` | What LowForge still objected to when the model calls ran out or the agent got no further. The run is `unverified` |
| `full_run_failed` | The whole test suite failed, although selected tests passed. `cause` is `environment` (looks like a sandbox limit), `unknown` (often an older failure), or `change` (a test file that could be imported before the change no longer can be; the run is `unverified`) |
| `project_changed_during_run` | Other project files that changed while the agent worked (at most 20). They are left alone, but the checks did not see them. The run is `unverified` |

In Docker mode, LowForge finds `broken_tests` by itself before it finishes. It runs the tests that import the changed code, then the rest of the suite if there is time, and repeats the files with failures on the original project. In a monorepo it tests only the changed project. This works with `pytest`, `unittest`, and Django's own test runner. This uses no model tokens unless something broke: then the agent is told, at most twice, so that it can fix the change.

A listed test is not always a bug: a correct change can make an old test outdated, for example one that checks an exact list of exported names. An empty result is not proof either, because each test run stops after 20 to 30 seconds. Tests that the agent excluded by name are run on their own when the check did not reach them. The check can add up to about three minutes. Set `LOWFORGE_REGRESSION_CHECK=0` to turn it off.

**An unfinished run does not touch your project.** If it stops early (a limit, an error, or Ctrl-C), or if you changed one of the files that the agent changed, the agent's working copy is kept. Its path is in `unpublished_work_dir`, and `unpublished_changes` lists the changed files. Delete the folder when you no longer need it.

## Configuration

LowForge reads the file given with `--config`, or else `~/.config/lowforge/config.toml`. A `.lowforge.toml` in the target repository can add `[defaults]` and `[guardrails]`, but its `[providers]` are ignored, because a repository could otherwise send your keys to any server. Use `--config` for such a file only if you trust it. `lowforge init` writes a template with DeepSeek, Gemini, and two local servers (Strata and Ollama).

```toml
schema_version = 1

[defaults]
provider = "deepseek"
max_calls = 60
max_steps = 60

[guardrails]
max_cost_usd = 0.50
max_step_seconds = 600
circuit_breaker_repeats = 3

[providers.deepseek]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-flash"
key_env = "DEEPSEEK_API_KEY"
roles = ["plan", "code"]
reasoning_effort = "low"
max_input_tokens = 256000
compact_at_tokens = 160000       # DeepSeek only, see below
max_output_tokens = 32768        # reasoning counts too; a lower limit cuts long replies off

[providers.deepseek.pricing]
input_per_1m_usd = 0.15          # off-peak; about 2x at peak hours
cached_input_per_1m_usd = 0.003
output_per_1m_usd = 0.60
```

- **Keys stay in environment variables.** `key_env` holds the variable name; a plaintext `api_key` in the file is rejected.
- **Set the prices to your provider's current rates.** Cost reports and `max_cost_usd` rely on them.
- **Match `max_input_tokens` to your model's context.** Without it LowForge assumes `128000`. For a local server, use the context size it was started with, minus `max_output_tokens`.
- **`compact_at_tokens`** is the length at which LowForge shortens a long history; without it, `95000`. A later point pays off with DeepSeek, where cached input is almost free. Do not raise it for models that charge more for long requests, such as Claude Haiku 5.5 above 100,000 tokens.
- **For servers that reject some request fields,** turn those fields off under `[providers.<name>.compat]`.

To debug a run, set `LOWFORGE_JSON_DIAGNOSTICS=/path/to/trace.jsonl`. The trace contains model text and reasoning. Common credential formats are masked, but check the file before you share it.

## Benchmarks

### SWE-bench Verified

Two comparisons with OpenCode v2.6.4, on December 25 and 26, 2026. Both agents used the same model (`deepseek-flash`, low reasoning) on SWE-bench Verified tasks chosen before either agent ran, with one run per task and a 300-second limit. The two sets have no task in common.

| | LowForge | OpenCode |
| :--- | :---: | :---: |
| **v1.7.4:** solved | 12/16 | 14/16 |
| Solved without changing existing test files | 12/16 | 3/16 |
| Total cost | $0.156 | $0.177 |
| **v1.7.3:** solved | 13/16 | 13/16 |
| Solved without changing existing test files | 13/16 | 7/16 |
| Total cost | $0.191 | $0.148 |

**OpenCode solved slightly more tasks: 27 of 32 against 25 of 32.** When reading these numbers, keep in mind:

- The sets are too small to show whether such a difference is real, and neither agent was cheaper in both.
- **`verified` does not mean correct.** In the v1.7.4 set, 11 of LowForge's 15 `verified` changes passed the hidden tests.
- The rows about test files do not mean that OpenCode cheated: it almost only added new tests to existing files.
- The v1.7.3 set had 17 tasks. One was excluded because OpenCode found the reference fix in the benchmark folder; LowForge solved that task.
- The tasks come from five projects (Django, SymPy, xarray, pytest, and Sphinx), mostly the first three.
- Run times are not compared because the benchmark setup slowed OpenCode down.

### DeepSWE

On December 27, 2026, both agents also ran on 11 DeepSWE v1.1 Python tasks from 11 projects, again with the same model and one run per task. These tasks are larger, so the limits were 20 minutes, 100 model calls, and $0.15 per task. LowForge was a pre-release build of v1.7.10.

| | LowForge | OpenCode |
| :--- | :---: | :---: |
| Solved | 8/11 | 7/11 |
| Solved without changing existing test files | 8/11 | 6/11 |
| Total cost | $0.64 | $0.85 |

A difference of one task can easily be chance. Two OpenCode runs were repeated because the benchmark setup had given them less than $0.15; their results did not change.

The reply limits were not equal in this run: LowForge's replies stopped at 16,384 tokens, while the DeepSeek API ignored the limit that OpenCode sent. With a limit of 32,768 tokens, the default for DeepSeek since v1.7.11, LowForge solved 10 of the same 11 tasks for $0.68. It had already been tested on these tasks, so this is not a fair comparison with OpenCode.

Later that day, both agents ran on six more DeepSWE Python tasks that neither had seen, two runs each, with the same time, call, and cost limits. LowForge was a pre-release build of v1.7.11 with a reply limit of 32,768 tokens; OpenCode again had only the 65,536-token limit of the API.

| | LowForge | OpenCode |
| :--- | :---: | :---: |
| Solved, first and second run | 2/6, 2/6 | 2/6, 3/6 |
| Solved without changing existing test files | 2/6, 2/6 | 2/6, 3/6 |
| Total cost | $0.59 | $0.53 |

LowForge solved one run fewer and cost 12% more. Together with the 11 tasks above, this does not show that either agent is better.

### SWE-rebench

On December 28, 2026, both agents ran on 12 tasks from the March 2026 part of the SWE-rebench leaderboard, one run per task. The tasks come from 12 projects and were chosen before either agent ran. The model, time limit, and call limit were the same as in the DeepSWE runs; the cost limit was $0.08 per task. LowForge ran the code of v1.7.12 with a reply limit of 32,768 tokens; OpenCode again had only the 65,536-token limit of the API.

| | LowForge | OpenCode |
| :--- | :---: | :---: |
| Solved | 8/12 | 9/12 |
| Solved without changing existing test files | 8/12 | 3/12 |
| Total cost | $0.18 | $0.20 |

- A difference of one task can easily be chance.
- As above, the row about test files does not mean that OpenCode cheated. The original test files were restored before grading, so its changes to them could not affect the result.
- Two of the three tasks that neither agent solved have hidden tests that need internal names found neither in the task text nor in the project.

Results for earlier versions are in the [changelog](CHANGELOG.md).

## Known limitations

- **Wrong changes can be marked `verified`.** This happened in 3 of the 17 runs with v1.7.3, in 4 of the 16 runs with v1.7.4, in 5 of 15 later runs on DeepSWE tasks, in 4 of 21 DeepSWE runs with pre-release builds of v1.7.10, in 6 of 12 DeepSWE runs with a pre-release build of v1.7.11, and in 2 of 12 SWE-rebench runs with the code of v1.7.12.
- **LowForge has not been shown to solve more tasks than a very simple agent.** On December 31, 2026, we gave Claude Haiku 5.5 the tools and instructions of a pre-release build of v1.7.16, and compared it with the same model that had only one shell command. On 20 SWE-rebench tasks, two runs each, LowForge solved 20 of 40 and the simple agent 23 of 40, at the same price. With Claude Sonnet 5.6 it was 33 of 40 against 31 of 40 (Prod-Diff; 33 against 32 in Strict), and LowForge cost about 12% more. Both differences are within chance. LowForge had been developed with these tasks in view. It took about half the time, but the machine was busy, so that is only a hint.
- **LowForge can use more reasoning tokens than OpenCode** on the same model. It did on the SWE-bench Verified tasks, but not on the DeepSWE tasks.
- **Some interface and error messages are in Ukrainian.**

## More information

- [CHANGELOG.md](CHANGELOG.md): changes and test results for each version
- [REPL_SETUP.md](REPL_SETUP.md): Docker mode in detail (in Ukrainian)

## License

MIT. See [LICENSE](LICENSE).
