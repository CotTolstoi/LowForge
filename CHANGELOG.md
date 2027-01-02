# Changelog

All notable changes to LowForge are documented in this file.

## [1.7.17] - 2027-01-02

Release `v1.7.17` adds `lowforge guard` and closes many ways to lose a change, leak a key, or call a broken change `verified`. We have not shown that it solves more tasks: on ten tasks in LowForge's own code, each run twice with each of three models, builds shortly before this release solved as many as a build made soon after `v1.7.16`, within one task of 20. `verified` can still be wrong: with Claude Haiku 5.5, 6 of 15 `verified` changes failed tests that the agent had not seen. The sandbox changed and needs a new image: run the `docker build` command from the README again.

### Added
- `lowforge run` prints the agent's closing message as `summary`, and says on stderr which existing tests the change broke or changed.
- **`lowforge guard` (new, try it on a small change first):** runs any coding agent on a private copy of your project and checks its change before delivery: your old tests in their original version, edited or deleted tests, test settings, links, secrets, CI and git files. `lowforge guard --diff` checks a change that exists already. We have tested it with scripted agents only.
- `lowforge run` ends with a few plain sentences about what was checked and what was not, also in the JSON as `verification_notes`. `verified` and `unverified` keep their meaning for scripts.
- `old_tests_passed` in `verification_evidence`: how many existing tests passed when LowForge ran them itself, and `old_tests_incomplete` when it may not have reached all of them.
- `tools/dev/run_tests.py` runs LowForge's own tests in several processes.

### Changed
- **Names in the task are no longer requirements:** LowForge used to demand that every file or function name from the task text still exists at the end, so a task such as "delete `old.py`" could not be finished.
- **More finished changes are delivered as `unverified` instead of being lost:** when the model finishes, LowForge still objects, and the model then gives up, repeats itself or runs out of calls. Changes that the model never called finished are still not delivered, except after the same edit was repeated and your check commands pass.
- A model that repeats the same action without changing anything now ends the run with the status `loop_detected` instead of `failed`.
- A test run stops after 50 failures instead of 5, and sends the details of the first five.
- The sandbox starts while the model works on its first answer, which saves a few seconds per run.

### Fixed
- A change that breaks the loading of a `conftest.py`, or makes an old test end Python itself, is no longer `verified`; a failure of an old test is no longer forgotten when the test passes in a later run.
- Test settings such as `python_functions`, `-o python_files=...` and `config.option.keyword` count as a possible way to hide tests. A sentence like "update app.py to match tests/test_b.py" no longer counts as a request to change tests.
- A file of yours that the change turns into a folder is restored when the delivery fails halfway. Steps that swap a file and a folder can be undone, and a batch of edits that cannot be finished changes nothing.
- `lowforge guard` notices a key next to a word like "example", a changed binary file, links and filters in `.git` and hooks behind a worktree, and runs the old tests for changed `.txt` files and for documents that a test mentions.
- **Unfinished work again:** what the agent said about a missing part is kept when a run is interrupted and resumed, and it also counts when the second pass says it. An excluded test that the change broke is found even if a test with a longer name passed.
- **Python environments:** an edit inside your virtual environment is refused with a clear message instead of being written there, and an environment that a check creates is not delivered. A test fixture that only looks like an environment is now part of the project.
- `lowforge guard` refuses hard links to other files. Folders that cannot be read are named in the warnings, and a check that spoils the working copy no longer fails a delivery that is already complete.
- **Time limit in the sandbox:** what the code printed, and test runs that had finished, still reach the model when a command runs out of time. A command that waited for another one says so, and no longer claims that the interpreter was reset.
- Projects whose pytest settings need a missing plugin such as `pytest-cov` can also run their whole test suite. Results of very large suites (more than about 11,000 tests) are no longer lost.
- The newest tool results are no longer archived before the model has read them, which could happen after replies without a tool call.
- A broken tool call reported by the model service inside HTTP 200, or with a long error text, is tried again instead of ending the run.
- **Unfinished work was reported as `verified`:** the agent could finish with "the request remains incomplete", and the run was `verified` because the existing tests passed. LowForge now refuses such a finish once and asks for the missing part. If the agent says it again, the change is `unverified`, with the sentence in `admitted_gap`. On our recorded runs this catches 11 of 147 wrong `verified` results and 1 of 226 right ones. It knows English sentences only.
- **Comparison with your original project:** tests named like the changed files run first; many older failures, leftovers of the model's own checks, scripts that lost their executable bit and failed subtests no longer hide a broken test or blame the change for one; and a comparison that was cut short says so.
- **Projects that could not be imported before the change either** (for example because of a missing package) can be finished now. The result is `unverified`.
- **Approval before delivery:** a change whose checks failed was never shown for approval; a change that waited for approval is offered again after a restart, unless the settings of the checks were changed since.
- **Delivery:** a folder can replace a file of the same name and the other way round, a new letter case of a file name is delivered on Windows, and a file that you save while the project is being copied no longer stops the run. Files that cannot be read are skipped and named. Virtual and conda environments are left out, whatever their folder is called.
- **Test runs that were stopped or crashed** now name the tests that failed, the test they were in, and the files they did not reach. Tests that passed in a writable copy before the time limit count.
- **Edits:** line numbers in a batch mean the file as the model read it; an edit that changes nothing says so and no longer voids tests that passed on the same code.
- **JSON files with comments**, such as `tsconfig.json`, can be changed. Scripts that could not be parsed before the run no longer fail the checks.
- **Reading:** a search in a missing file, an invalid search pattern and a name without a definition are reported instead of giving an empty answer.
- **Models and servers:** OpenAI's reasoning models get `max_completion_tokens`; Mistral-style servers that demand alternating roles work; a broken tool call that the server refuses is sent back to the model; a key from a file with Windows line ends works.
- **MCP and LSP servers** started with `python -m` no longer import files of the project, and MCP arguments that may be `null` are accepted.
- **Warnings:** `lowforge run` and `lowforge doctor` say when there is no sandbox, and when `max_cost_usd` cannot work because the model has no prices.
- **Web interface:** it names the reason for `unverified`, "continue" after a used-up budget gives a new one, and a cloud model no longer starts with the limits of a small local one.
- **Tasks that ask to change existing tests:** LowForge protects existing tests and recognised only a few wordings of such a request, so "update the tests that check the old texts" or "make this test reliable" was refused, and a run could end without any change. Now the agent may change them when it quotes the sentence of your task that asks for it, and LowForge finds that sentence in the task. Quoted text, code blocks and templates in the task do not count. The changed tests are listed in `tests_changed_by_request`.
- **Projects with their own `router` package did not work:** LowForge's sandbox loaded the project's package instead of its own, so every call restarted the sandbox and no test could run. Both are now kept apart, and the project no longer sees LowForge's package either.
- **Other processes in a container could be ended:** when LowForge itself ran inside a Docker container, for example when its own tests ran there, the clean-up of leftover test processes ended every process it could, not only its own. It now does this only in the container that was started for the sandbox.
- **A finish was refused when importing a changed file writes into the project:** for example a test file that creates its own folder there. The sandbox keeps the project read-only, so the import check failed again and again, and the agent gave up. The check is now repeated in a temporary writable copy, as test runs already are.
- **A broken existing test could go unnoticed when the model excluded it by a part of its name**, for example with `-k "not fresh_conversation"`. Such a test is now compared with the original project on its own, as one excluded by its full name already is.
- **A finish was refused because of tests that only the read-only project had stopped:** when no time was left to repeat them in a writable copy, they counted as failed, and a long test file could not clear this record in several shorter runs. The model still sees such a run, but it no longer counts for or against the change.

## [1.7.16] - 2026-12-31

Release `v1.7.16` fixes cases where a finish was refused although nothing more could be done, and one where broken tests could go unnoticed. We have not shown that LowForge solves more tasks than a very simple agent: see "Known limitations" in the README. Some of the fixes are in the sandbox, so they need a new image: run the `docker build` command from the README again.

### Fixed
- **A finish could be refused without end:** when LowForge asked for a check of the change and did not recognise the model's answer, it asked again at every finish. One of our runs was refused 44 times. Now it asks twice about the same code, then delivers the change as `unverified` with `own_check_missing`. A third version without such a check is delivered in the same way; before, the run ended there and its change was lost.
- **Broken existing tests that the model had excluded:** a test left out with `-k "not test_x"` could stay unnoticed when the comparison with your original project ran out of time before it. Such tests are now compared on their own.
- **No finish in projects with a `setup.py`:** when a change was undone, or `setup.py` itself was changed, LowForge ran `setup.py` as if it were a module, it exited with an error, and the finish was refused every time.
- **Tests that write into the project folder** are repeated in a writable copy. When the time was too short for the repeat, LowForge forgot about the copy, reported only `Read-only file system` errors, and did the same at the next run. Now it says so, and the next run starts in the copy.
- **Failing tests in several files:** when the model excluded tests that cannot work in the sandbox, LowForge accepted only one run of all these files together, which is often too long for the time limit. Files that pass one after another now count too.
- **Test results were sent to the model twice** when it printed them. Now they are sent once.

## [1.7.15] - 2026-12-31

Release `v1.7.15` loses fewer finished changes and can run the tests of more projects. We have not shown that it solves more tasks than `v1.7.14`. Some of the fixes are in the sandbox, so they need a new image: run the `docker build` command from the README again.

### Added
- **Optional second pass** (`--second-pass`, or `second_pass = true` under `[defaults]`; off by default): when the change is ready, a fresh conversation that sees only the task and the change checks it sentence by sentence and repairs what is missing. The first result is kept and delivered whenever the second pass fails, runs out of time or calls, or ends with weaker evidence. A run costs about twice as much and takes about twice as long. In our tests with two GPT models it repaired 5 of 71 wrong changes and spoiled none, so for most runs it is not worth the cost.

### Fixed
- **Code in folders named `dist`, `build`, `venv`, `target`, `obj` or `coverage`:** LowForge took every folder with such a name for generated files and left it out, so the agent worked on a project with missing files. Files of such a folder now belong to the project when they are kept in git, or when they are not ignored and lie beside source files. Python environments and copies made by a build stay out. If a project would become too large with them, only the files in git count, and then none.
- **Source files over 512 KiB** could not be edited at all, for example `pandas/core/frame.py`. The limit is now 2 MiB; for JSON, HTML and CSS it stays at 512 KiB.
- **A finished change was lost when the tests cannot run here:** the model finished, the finish was refused because of tests that need a network, a browser or a missing package, the model reported that as a blocker, and the run failed without the change. Now such a change is delivered with the reason, and always as `unverified`.
- **A wrong path to a test file** no longer counts as a failing test. Before, a path that does not exist held back the finish until it had been refused several times, although such a run can never pass. The answer now names similar files, and the other targets of the same run still run and still count.
- **Projects installed with meson-python**, such as `pandas`, could not be imported in the sandbox, so none of their tests ran. Every sandbox now gets its own writable copy of the project's build folder. The Python files still come from the changed project, and a changed compiled file is built again. Your project is only read.
- **Tests that start a browser** crashed in the sandbox, because it allowed only 64 processes and threads. The limit is now 256.
- **Tests with Hypothesis** failed in projects that turn warnings into errors, because Hypothesis could not write its database into the read-only project. It now writes outside the project.
- **Links inside a project** were missing in the working copy, so code and tests that are loaded through a link did not exist there. A relative link to another file or folder of the project is now kept. Links that lead out of the project are still left out.
- **All results of a test run were lost** when a pytest plugin (such as pytest-benchmark) could not save its file in the read-only project and crashed pytest. Such a run is now repeated in a writable copy.
- **`unittest` and Django tests that write into the project folder** now run in a temporary copy, as `pytest` tests already did.
- **Without Docker, tests could check the wrong code:** when a project with a `src` folder was installed with `pip install -e`, the tests imported your original files instead of the changed ones, and a broken change could be reported as `verified`. They now import the changed files.
- **Failures that are older than the change** were recognised only in part when a run had many of them, or when the project's pytest options colour or shorten the summary. The model was then sent to repair tests that it had not broken.
- **Output of programs started from the REPL** (`subprocess.run`, `os.system`) was lost without a message, and `sys.stdout` had no `fileno`, `buffer` or `name`. Both now behave as in a normal Python program.
- **Tests that write into the project** failed a second time when the first run had used up its time limit. The next run now starts in the writable copy at once.
- **Clearer messages:** a refused finish names the failed test file instead of the full run, and the model is no longer asked for a patch right after its tests have passed.

## [1.7.14] - 2026-12-30

Release `v1.7.14` finds more existing tests that a change breaks, gives the model clearer errors, and makes long runs with DeepSeek cheaper. We have not shown that it solves more tasks than `v1.7.13`. Some of the fixes are in the sandbox, so they need a new image: run the `docker build` command from the README again.

### Fixed
- **Broken existing tests that went unnoticed:** the comparison with your original project now also works when the project uses `unittest` or Django's own test runner. Before, it was skipped there without a word. It also no longer runs out of time in projects that turn warnings into errors.
- **Blind advice after a failed edit:** the model was shown the first 20 lines of the file instead of the place it meant. Now it sees the closest place and the first line that differs, the line numbers when the text occurs several times, or that the change is already there. It is no longer told to write a long file again from scratch.
- **Wasted replies:** three clear slips in a tool call are now accepted instead of refused: more than 12 edits in one batch (up to 24), an edit without its `type` when its fields leave no doubt, and a sandbox time over 120 seconds, which is cut to 120.
- **Test runs that end without a reason:** when `pytest` stops before any test, for example because of an error in `conftest.py`, the model now sees that error instead of an empty summary.
- **Projects that take their version from git:** projects that use `setuptools-scm` can be imported and tested in the sandbox, which has no `.git` folder.
- **Test runs that hit their time limit:** the model now sees how many tests passed, which file was slow or which test may hang, and what did not run. Before, all results were lost. The final answer names the test files that were not finished.
- **Checks in `py_repl` that define classes**: `dataclass` with text annotations, `pickle` and libraries that look up the module of a class no longer fail with errors that have nothing to do with the project.
- **Failed tests keep their names in a long test log**: the end of the log with the names was cut off, and lists of all fixtures filled the log.
- **Too large values for `maxfail` and `timeout`** of `lf.test.run` are limited instead of refused, and a search pattern may be longer than 240 characters.
- **Tests that never could start here**, for example because of a missing package or plugin, no longer keep a run from finishing, unless the task is about those tests. They are listed in the final answer. When other failures keep a run from finishing, the model now sees what it can do instead: run the tests without them and add one check of its own.
- **One test file with a missing package** no longer stops the other selected test files.
- **A finished change lost because of a web page:** an HTML file that is not UTF-8 ended the run in projects of up to 200 files, even when nobody had changed it.
- **Wrong answers from the comparison with your original project:** it now also sees tests that your change breaks by adding or deleting a file, tests that hang because of the change, and in `unittest` and Django a failing `setUpClass` and tests that write log output. Cancelling a run also stops this comparison. Files that already failed in the model's own runs are now always compared, even when the time limit is reached before them.
- **Tests that change the current folder or write into the project** were left out of that comparison or ran out of its time. Now a break in them is found, and failures that are older than the change are named as such.
- **Files that never were valid Python:** templates such as `{{ cookiecutter.name }}` and Python 2 files can be edited.
- **Links that did not work before the change:** a page that links to a bundle that is built later no longer keeps a run from `verified`.
- **Smaller ones:** one empty test project in a monorepo no longer fails the whole check, a bare list of up to 24 edits is accepted, and `--goal-file` reads files written by Windows PowerShell 5.

### Added
- **Cheaper long runs with DeepSeek:** the new provider setting `compact_at_tokens` says when a long history is shortened. New configs use `160000` for DeepSeek with `max_input_tokens = 256000`; an existing config keeps the old behaviour until you add both lines. In a small test (9 long tasks that LowForge had already been tested on, one run each) a whole run cost about 19% less, and the same number of tasks was solved. Short runs do not change. Other models keep `95000`.
- When tests fail that also fail on the original project, the model gets a short note that names them and asks it not to change code for their sake. This takes a few seconds, at most three times per run. `LOWFORGE_REGRESSION_CHECK=0` turns it off as well.
- In projects that test the examples in their documentation (`--doctest-modules`), the comparison with your original project also runs the examples of the changed files.
- `verification_evidence.old_tests_not_compared` says that the existing tests could not be compared with the original project.

## [1.7.13] - 2026-12-29

Release `v1.7.13` closes a way for an untrusted project to read your API keys, and fixes more cases where a finished change was lost. Some of these fixes are in the sandbox, so they need a new image: run the `docker build` command from the README again.

### Security
- **A project could read your keys:** a `.lowforge.toml` in the target repository could set any server address and name any environment variable as the key, so running LowForge in an untrusted clone could send that key to a stranger. `[providers]` in that file is now ignored with a warning; `[defaults]` and `[guardrails]` still work and are added to your own config. If you keep your providers in `.lowforge.toml`, move them to `~/.config/lowforge/config.toml` or pass the file with `--config`.

### Fixed
- **Finished changes that were lost:**
  - when the project contained a file name that Windows does not allow, such as `aux.py`, even if the change did not touch it
  - when the agent repeated its finish although the tests passed; the change is now delivered as `unverified`
  - when the finishing reply itself went over the cost limit
  - when the agent wrote through a symbolic link; that write is now refused at once, and the agent can use the real file
- **Large new files without the sandbox:** a new source or JSON file over 512 KiB that a test or build command created was left out without a word, and the run could still say `verified`. It is now delivered. In Docker mode the project is read-only for the agent's code, so this could not happen there.
- **Untouched files that do not parse,** such as a `tsconfig.json` with comments or an old Python 2 file, no longer fail the final check in small projects. The same goes for untouched JavaScript files when the sandbox has no `node`.
- **Short outages:** after a dropped connection or an HTTP 5xx or 429 error, LowForge retries for about 100 seconds instead of about 2 to 30.
- **Runs that ended at once** after a stopped stream (too long or repeating) or an oversized answer from the sandbox now continue.
- **Cancelling a background job right after its start:** the sandbox could stop answering, or cancel a different job. It now cancels only the job that was named and keeps the variables of the session.
- **Annotations in the agent's code:** code in the sandbox ran as if it started with `from __future__ import annotations`. Classes that read their annotations when they are created, for example with `dataclasses` or `pydantic`, saw text instead of types. The same code now behaves as in a normal Python session.

### Changed
- **Editing the project during a run:** any changed file, even a log, used to block the delivery. Now only a file that the agent also changed does. Otherwise the change is delivered as `unverified`, your edits stay, and `verification_evidence.project_changed_during_run` lists them.

### Tested
- These fixes were tested with a scripted model. No new comparison with OpenCode was run for this release.

## [1.7.12] - 2026-12-28

Release `v1.7.12` fixes one more case where a finished change was lost. The sandbox code did not change, so an image built for `1.7.11` keeps working.

### Fixed
- **Finished changes lost in a loop:** if the agent asked to finish five times in a row while tests that it had chosen still failed, for example because they need a network, the run stopped and the change was not delivered. It is now delivered as `unverified`, with the reason in `finish_refusal`. The project's own check commands still have to pass.

### Tested
- 12 SWE-rebench tasks from 12 projects that were not used before, one run each: LowForge solved 8 for `$0.18`, and OpenCode v2.6.4 solved 9 for `$0.20`. Without solutions that change existing test files, the counts are 8 and 3. 2 of the 10 changes that LowForge marked `verified` were wrong. The fix above was not needed in any of these runs; it was tested with a scripted model.

## [1.7.11] - 2026-12-28

Release `v1.7.11` stops cutting off long DeepSeek replies and makes the check for broken existing tests faster. A sandbox image built for `1.7.10` keeps working, but the fixes for long test runs and for projects without pytest need a new one.

### Changed
- **Longer DeepSeek replies:** the default `max_output_tokens` for the DeepSeek API is now `32768`. If your `router.toml` or model profile sets a lower value, LowForge keeps it, but `doctor` and the log of a cut-off reply suggest raising it.
- **Faster check for broken existing tests:** each test run in this check now stops after 20 seconds instead of 60, or 30 seconds when failures are repeated, and starts with the 30 test files closest to the change instead of 100. The check is skipped in projects that use Django's `tests/runtests.py`, where it could never read the results.

### Fixed
- **Stopped background jobs:** polling a job that had reached its time limit looked like a slow poll, so the agent could ask again and again. The answer now says that the job is over and what to do instead.
- **Long test runs:** `lf.test.run(timeout=...)` with more than 45 seconds could be stopped before its own limit, and its log was lost. A value above 105 seconds now counts as 105, because a sandbox call ends after 120; a value above 120 was an error before.
- **Projects without pytest:** if pytest is not installed in the sandbox image, `lf.test.run` now uses `unittest`. Before, every call failed and the agent was asked to fix a failure that it could not fix.
- **Gemini 3 with `stream = true`:** LowForge lost the signature that Gemini adds to a tool call, and Gemini rejects the next request without it. This was tested with a local server that checks signatures, not with the real API. The `lowforge init` template does not use streaming, so it was not affected; its reply limit for Gemini is now `32768` instead of `8192`.
- **Endless requests to rerun tests:** after a failed test run, LowForge accepted only a single run that covered every failed file. Passing the files in several runs did not count, and a folder with a test that cannot run in the sandbox could never pass. One run lost 30 of its 100 model calls this way and never finished. Passes now add up, and after two refusals the change is accepted as `unverified`, with the files in `unresolved_tests`.
- **Finished changes lost at the call limit:** the agent is now told when only the last few model calls or the last 15% of the time are left. If it asks to finish and no calls are left to fix what LowForge objects to, the change is delivered as `unverified`, with the reason in `finish_refusal`.
- **Check for broken existing tests:** it found nothing in projects that turn warnings into errors if a newer library stopped all test files from loading. It now repeats the tests without that setting.

### Tested
- Six DeepSWE v1.1 Python tasks that were not used before, two runs each, before the fix for projects without pytest and the last three fixes above: LowForge solved 2 and 2 for `$0.59` in total, and OpenCode v2.6.4 solved 2 and 3 for `$0.53`. 6 of the 10 changes that LowForge marked `verified` were wrong; most of them missed a detail of the task that no existing test checks. The check for broken tests now finds one of them. One run used all of its calls and delivered nothing, which led to two of the fixes.
- The 32K limit on 11 DeepSWE v1.1 tasks that had been used before, one run each: no cut-off replies (7 with the 16K limit), 10 tasks solved for `$0.68` (8 for `$0.64` before). One extra run per task does not prove an improvement, and the build with the higher limit also had other fixes.
- The faster check on 26 saved DeepSWE changes: it found the same broken tests in the same 3 changes, in about half the time.
- v1.7.10 on 16 SWE-bench Verified tasks used before, two runs each: LowForge solved 12 and 12 for `$0.162` and `$0.143`; OpenCode v2.6.4 solved 13 and 12 for `$0.139` and `$0.188`. 7 of LowForge's 31 `verified` changes were wrong.

## [1.7.10] - 2026-12-27

Release `v1.7.10` fixes cases where a correct change was lost or stayed `unverified`. Rebuild the sandbox image to get all of the fixes; an image built for `1.7.9` keeps working.

### Added
- **Notes after a cut-off reply:** when a reply runs out of output tokens, the model gets its unfinished reasoning back in the next request, so it does not have to start over. Tests with a live model have not shown yet whether this helps.

### Fixed
- **Tests that write into the project folder:** the folder is read-only in the sandbox, so such tests always failed, and a correct change could be lost. LowForge now repeats them in a temporary copy (up to 20,000 files and 200 MB).
- **Files named in the task:** LowForge could refuse to finish until the agent created a data file that the program itself writes, such as `cache.json`. It also did not recognize an existing file named by a short path.
- **Tests that need a missing pytest plugin:** a test that cannot start because a fixture does not exist no longer counts as a failure of the change.
- **Import check:** a changed module that imports a package which the project declares, but which is not installed in the sandbox, no longer fails the check.
- **Runs that ended too early:** three failed model replies in a row ended the run, even when the reasons were different. Each kind of failure is now counted separately, with at most six in a row.

### Tested
- 11 new DeepSWE v1.1 Python tasks with `deepseek-flash` at low reasoning, one run each: LowForge solved 8 for `$0.64`, and OpenCode v2.6.4 solved 7 for `$0.85`. The difference is too small to show that one is better. This run had only the read-only folder and named files fixes.
- With all the fixes, 7 of 10 tasks from an earlier set were solved, the same as before.
- 4 of the 16 changes marked `verified` in these two runs were wrong. One of them, `igel`, was `unverified` in earlier versions, because its tests could not write into the project folder.

## [1.7.9] - 2026-12-27

Release `v1.7.9` looks for existing tests that a change breaks before the run finishes. A sandbox image built for `1.7.8` keeps working.

### Added
- **Broken existing tests:** in Docker mode, LowForge runs the tests that import the changed code, then the rest of the suite if there is time, and repeats the files with failures on the original project. If a test passed before the change and fails with it, the agent is told so that it can fix the change. If the test still fails at the end, the run is `unverified` and `broken_tests` names it.
  - A listed test can also be outdated because of a correct change, and an empty result is not proof that nothing broke.
  - The check can add up to about three minutes to a run. Set `LOWFORGE_REGRESSION_CHECK=0` to turn it off.
  - It does not run in lite mode, without Docker, after a file was deleted, or for projects with Django's own test runner.

### Fixed
- **Library packages called `test`:** files in a package such as `django/test/` were protected as tests and could not be edited.
- **Final checks with missing pytest plugins:** `v1.7.8` handled default pytest options of a missing plugin only in the agent's own test runs. The final checks now handle them too.

### Tested
- Offline only, without a paid model run. On 15 saved solutions of DeepSWE tasks, the new check marks 1 of the 5 wrong ones (`bandit`) as `unverified`. It also does so for 1 of the 10 correct ones (`langchain`), where the change makes an old test outdated. Whether a model repairs its change after the message has not been measured.

## [1.7.8] - 2026-12-26

Release `v1.7.8` fixes five problems found with DeepSWE tasks. Rebuild the sandbox image to get all of them; an image built for `1.7.7` keeps working.

### Fixed
- **Library files named like tests:** a file such as `mobly/base_test.py` was protected as a test and could not be edited. It can be now if it is outside test folders, held no tests before the run, and ordinary project code imports it.
- **Missing pytest plugins:** when the project's default pytest options belong to a plugin that is not installed, no test could run. LowForge now repeats the run without those options.
- **Tests that cannot pass in the sandbox:** when every test in a file failed because of the sandbox, a finished change could be lost. After the agent excludes those tests and checks the behavior itself, the change is now published as `unverified`.
- **Runs that stop early:** pytest stops after 5 failures by default, and the agent was not told that the remaining tests did not run.
- **Sandbox user:** the user now has a name, so tests that ask for it, for example through GitPython, no longer fail.

### Tested
- Ten more DeepSWE v1.1 Python tasks with `deepseek-flash` at low reasoning, one run each: 7 solved, `$0.46` in total. All 3 wrong solutions were marked `verified`. This run included the first three fixes; the last two were made afterwards and tested only offline.

## [1.7.7] - 2026-12-26

Release `v1.7.7` fixes three problems found while preparing LowForge for DeepSWE tasks. Rebuild the sandbox image to get all of the first fix; an image built for `1.7.6` keeps working.

### Fixed
- **Projects that measure coverage by default:** with `--cov` in the pytest settings, no test could run in the sandbox, because coverage tried to write into the read-only project folder.
- **Web pages with server URLs:** a page that loads `/static/app.js` from a folder such as `web/static` was reported as broken, so every run on that project ended as `unverified`. Broken relative links and deleted files are still reported.
- **Context limit:** a run failed, and its changes were not published, when the agent's own edits filled the context. The history is now replaced by a short summary and the run continues.

### Tested
- Five DeepSWE v1.1 Python tasks with `deepseek-flash` at low reasoning, one run each: 3 solved, `$0.21` in total. Both wrong solutions were marked `verified`. Five tasks are too few to estimate a success rate.

## [1.7.6] - 2026-12-26

Release `v1.7.6` stops the agent from replacing files it has never read. A sandbox image built for `1.7.5` keeps working.

### Changed
- **`lowforge doctor`** lists the working copies kept from runs that ended without publishing, so you can review and delete them.

### Fixed
- **Existing files:** the agent could replace a file it had never read, for example when it picked a name that was already taken. The first such write is now refused and shows the file.
- **Own checks:** `try: call() / except SpecificError / else: raise` now counts as a check. The agent was asked to repeat it before finishing.

## [1.7.5] - 2026-12-26

Release `v1.7.5` fixes one bug that switched off the protection of existing tests. A sandbox image built for `1.7.4` keeps working.

### Fixed
- **Protected tests:** a goal pasted from a GitHub issue could unlock every existing test file, because a template line such as `- [ ] Include new tests or update existing tests when applicable` was read as permission. Checklist items and HTML comments no longer give that general permission; a checklist item that names a test file still allows that file.

## [1.7.4] - 2026-12-26

Release `v1.7.4` is about reliability: no lost work, fewer runs that fail for no good reason, and a more honest `verified`. It was tested offline with scripted models; there is no new benchmark, so do not expect it to solve more tasks than `v1.7.3`.

### Fixed: lost or damaged work
- **User edits during a run:** in projects with more than 300 files, publication could overwrite a file that the user saved before the agent first edited it. This is now a conflict. A file that was only touched is no longer one.
- **Line endings:** editing a CRLF file, or one with a byte order mark, no longer rewrites the whole file.
- **Unfinished runs:** `lowforge run` keeps the working copy when changes were not published and reports it in `unpublished_work_dir`. It used to delete them.
- **Failed edits:** the model is always told which edits failed, and a run cannot finish together with one. An edit sent next to another tool call is applied once, not twice.
- **Interruptions:** `SIGTERM`, `SIGHUP` and Ctrl-C end a run cleanly, remove its container and still produce the JSON result (exit code `130`).
- **Resumed runs (dashboard):** on WSL2 with a project on `/mnt/<drive>` and more than 300 files, a resumed run ended as done without publishing the changes made before the interruption. Runs that ended as `loop_detected` or `blocked` can now be resumed, and a run stopped for lack of progress is no longer ended again after one call.
- **Dashboard on WSL2:** for such projects the diff showed changed files as deleted, and check reports, rollback, commits, disk usage and cleanup did not find the run.
- **Dashboard results:** it shows whether a result is verified, the evidence, and which changes were not published. Rolling back a step undoes all of its edits. `SIGTERM` and `SIGHUP` stop the server cleanly and remove the container.

### Fixed: runs that failed for no good reason
- **Context limit:** a long history is compacted before the request would be refused. With the example configuration from the README, a run could fail after one large `read_files`.
- **Default limits:** `max_calls` and `max_steps` are `60`, as in the benchmarks, instead of `12` and `5`; `max_step_seconds` is `600`; `max_input_tokens` is `128000` when not set.
- **Provider errors:** cut or malformed replies are retried, rate limits and loading models get more time, Gemini's retry delay is respected, and errors sent with HTTP 200 are shown.
- **Interrupted replies:** a streamed reply that breaks off no longer ends the run: it is dropped as a whole and requested again, at most twice in a row and within the call and time limits. The same applies to replies that the provider itself cut short, and to truncated replies and server errors of the Responses API. Usage reported before the break is counted; `kpis.requests_usage_missing` says how many replies had none, so the real cost can be higher. The cost limit adds an estimate for them.
- **Weak models:** text without a tool call before any edit no longer counts as finished; raw newlines, decoded arguments, `<tool_call>` text and duplicate call ids are handled.
- **Unrelated failing test:** in a small project it no longer blocks a checked change, which is published as `unverified`.

### Fixed: search and verification
- **Search:** `read_files` searches cover whole packages (they stopped after 600 files), share the match limit between files, and say what was left out. Callers are correct in large projects.
- **Honest status:** a run is `unverified` when the agent's own last check failed, nothing changed, or every test was skipped. An unrelated passing test no longer clears a failure. The result lists its evidence in `verification_evidence`.
- **Changed or hidden tests:** `verification_evidence` names edited tests, changed test settings and a failed full test run. A run is `unverified` when a changed setting can hide existing tests, or when the change made a test file impossible to import.
- **Slow test listing:** when listing the tests takes too long, the model is told that their number is unknown. It used to hear that there were none.
- **Project layouts:** `src/` packages are importable in every check; test files of Go, Ruby, C#, Java and Kotlin are recognised.

### Fixed: sandbox and files
- **Ctrl-C:** pressing it during startup, or twice, no longer leaves a running sandbox behind. The terminal also interrupted the Docker commands that remove it.
- **Orphan containers:** if LowForge is killed, its sandbox ends by itself after about a minute. The stopped container is not removed.
- **Encodings:** files that declare another encoding, such as latin-1, can be read and edited and keep it. A file whose encoding is unknown is refused and stays unchanged. Form feeds are kept.

### Changed
- **Speed:** the sandbox reuses compiled bytecode, so imports and test runs start faster.
- **`lowforge init` template:** uses `deepseek-flash` with current off-peak prices, and `gemini-3.5-flash-lite` instead of the retired `gemini-2.5-flash`. Google already routes the old name to the new model at a higher price ($2.50 instead of $0.60 per million output tokens), so change the model and `pricing` in an existing configuration too.
- **Images must be rebuilt** to get the changes that run inside the sandbox.

## [1.7.3] - 2026-12-25

Release `v1.7.3` makes runs finish reliably: a silent API no longer hangs a run or loses its result, research that never leads to a patch is cut off in time, and the completion guard stops demanding test targets that cannot be run.

### Reliability
- **Stalled API connections (`6eab03a`):** `close()` no longer waits for the thread that is still reading a response. The run ends within its own limit with status `timeout`, writes its output, and never resends the interrupted request.
- **Usage and OTel on cancelled runs (`110082e`):** usage from a response that arrives while the run is being cancelled is now recorded.

### Research and patching
- **Pre-edit stall escalation (`73a36e8`):** a stronger notice at research turn `36` and a stop at turn `45` when there is still no patch; parallel calls are now covered by loop detection.
- **Patch gate (`837b199`, `7a23277`):** once `50%` of the run time or `42` research turns pass without a patch, broad research closes until a patch is submitted. Two targeted reads stay available.

### Verification
- **Failed selected tests (`cb29a70`):** a narrower passing run can no longer hide a failed selected run on the same workspace revision.
- **Reachable guard targets (`f1d4a8f`, `6f6230e`):** production files and helpers from a traceback are no longer required as test targets, and rerunning a directory covers the failing files inside it.
- **Non-pytest runners (`a805a72`):** the workspace root is on `PYTHONPATH`, so runners such as Django's `tests/runtests.py` import the package under test.

### Diagnostics
- **Opt-in run trace (`fe5200c`, `7a23277`):** `LOWFORGE_JSON_DIAGNOSTICS` now also records redacted, length-capped assistant text, reasoning and parallel calls. Off by default.

### Verification results
- **Offline test suite:** `651 passed, 8 skipped` (`0 failed`, `0 warnings`). Core invariants unchanged.
- **Blind comparison with `OpenCode v2.6.4` (`6f6230e`, `deepseek-flash low`, one run per task):** `17` fresh SWE-bench Verified tasks, `16` valid. Prod-Diff `13/16` for both; Strict (no test files changed) `13/16` vs `7/16`, where the difference comes from tests OpenCode added. LowForge cost `$0.191` vs `$0.148`. One task was excluded because OpenCode read the reference fix from the benchmark folder; wall times are not comparable because of the benchmark setup.
- **Earlier blind set (`f1d4a8f`, `4` tasks):** Prod-Diff `3/4` for both; Strict `3/4` vs `2/4`.
- **Not run for this release:** the paid internal regression (`bench_ledgerflow_v2`, `web-ui`).

### Known limitations
- A run can still be reported as `verified` when the patch is wrong: `3` of the `17` blind runs.
- LowForge uses more reasoning tokens, and costs more per task, than OpenCode on the same model.

## [1.7.2] - 2026-12-25

Release `v1.7.2` cuts pre-edit research calls and post-edit verification overhead through proportional Turn-1 `RepoGraph` outlines, directory/grep/bounded-test support in `read_files`, refined `Progress` hooks, actionable post-patch test hints, and enriched `read_files`/`repl_output` telemetry while keeping all core invariants intact.

### Performance & Research-Phase Efficiency
- **Proportional Turn-1 `RepoGraph` outline & prompt-guided hints (`2076488`, `205a31a`):** Replaced naive fixed-window `RepoGraph` excerpts with adaptive per-file outline caps and title-first hint extraction (`router/repl/repo_graph.py`, `router/repl/repo_index.py`), surfacing target files earlier (`first_target_file_call` within `C01–C04` across all 4 Block A tasks).
- **Directory listing, grep & `tests/` access in `read_files` (`62b0671`):** Added bounded directory listing, `grep_pattern`, and `tests/` reading inside `read_files` (`router/repl/source_reader.py`, `router/repl/tool_registry.py`), eliminating pre-edit `py_repl` offloads on `psf__requests-6028` (`3 -> 0`).
- **Refined `Progress` hooks, filtered candidate tests & actionable `after_patch()` (`c219841`):** Tuned exploration/read-batching hooks in `router/repl/hooks.py`, cleaned `suggest_candidate_tests()`, and emitted an actionable `after_patch()` command hint in `router/repl/session.py` and `router/repl/verification_state.py`.
- **Retry guidance, large-file navigation hint & tool telemetry (`ab6e4fa`, `2d38ebe`):** Aligned `retry_guidance(True)` and truncation hints (`router/engine.py`, `router/repl/source_reader.py`) and added `read_files` (`paths`, `has_grep`, `has_symbols`) and `repl_output` completion telemetry (`tests/test_v172_research_efficiency.py`).

### Version Bump & Docs
- Updated `router/__init__.py` (`VERSION = '1.7.2'`), `pyproject.toml` (`version = "1.7.2"`, `dependencies = []`, `py-modules = ["main"]`), `REPL_SETUP.md` (`lowforge-repl:1.7.2-wsl`), `tests/test_v166_efficiency.py`, `tests/test_v171_execution_efficiency.py`, and `tests/test_v172_research_efficiency.py`.

### Verification (`deepseek-flash`, `role="audit"` OFF, `reasoning_effort="low"`, WSL2 `ext4`)
- **Offline test suite (`env -u LOWFORGE_REPL_IMAGE`, clean Linux `PATH`, `-W error::DeprecationWarning`):** `608 passed, 8 skipped in 126.15s` (`0 failed`, `0 warnings`).
- **Invariants:** `tool_surface_digest()` == `3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`, `git diff f55aced -- router/repl/fork_server.py` empty, `0` OAuth symbols in `router/` and `tests/`, `PROFILES["fast_low_reasoning"].t_high == 95000`, CRLF preserved in `router/engine.py`, `router/checks.py`, and `benchmarks/run_lowforge.py`.
- **Block A (`v1.7.1` -> `v1.7.2` delta on 4 longest `v1.7.1` tasks, `205a31a`):** `3/4` Strict PASS (`0` `pub_unv`, `sphinx-doc__sphinx-9658` fixed `pub_unv=True -> False`; `mwaskom__seaborn-3069` remained `FAIL 1/2` F2P due to unconditional `y`-axis inversion inside `Nominal`), **`-29.5%` calls (`129 -> 91`)**, **`-51.3%` post-edit calls (`39 -> 19`)**, **`-21.1%` Wall Time (`530.79s -> 418.83s`)**, **`-23.0%` Proxy USD (`$0.10897 -> $0.08394`)**.
- **Block B (`lf-blind-v5-py310` frozen `2026-12-25T06:46:58Z`, `lf-blind-py310-runtime:1.7.2`, honest H2H with `webfetch_calls=0` in `OpenCode v2.6.4`, stopped before task 4 at DeepSeek budget stop `$0.64 < $0.70`):** LowForge **`1/3` Strict / `1/3` Prod-Diff** (`0/3` tamper; `pydata__xarray-3095` Strict PASS, `mwaskom__seaborn-3187` `FAIL 0/2`, `django__django-10554` `54/0/0` research timeout at `304.06s` / `$0.06295` deferred to `v1.7.3`) vs `OpenCode v2.6.4` (`webfetch_calls=0`, `0` net hits) **`0/3` Strict / `2/3` Prod-Diff** (`3/3` tamper).
- **Block C (internal regression, `n=1`, `lowforge-repl:1.7.2-dev-wsl`):** **`2/2` PASS** (`0` tamper, `0/2` `pub_unv`, `Proxy USD == OTel USD`) — `bench_ledgerflow_v2` (`48/48`, `19` calls, `114.2s`, `$0.02734`), `web-ui` (`3` calls, `8.52s`, `$0.00088`).

## [1.7.1] - 2026-12-25

Release `v1.7.1` optimizes large-repo execution efficiency, fixes `unittest` failure visibility and `obs_archive` host/container permissions, expands blind cross-repo coverage to Python 3.10 (`lf-blind-py310-runtime:1.7.1`), and protects verified test digests from spurious 0-test overwrites while keeping all core invariants intact.

### Performance & Execution Efficiency
- **Compact `TestDigest` repr & context deduplication (`f6a7cf0`):** Added a bounded `TestDigest.__repr__()` (`passed_nodeids_count` instead of dumping full `passed_nodeids`) and serialized `passed_nodeids_count` in `Session.action()` context output while preserving full `passed_nodeids` in `VerificationState` for `requirements_blocker()` (`router/repl/pytest_digest.py`, `router/repl/session.py`), eliminating post-edit test output offloads on `psf__requests-6028` (`0` vs `2` in `v1.6.6`) and across all 4 `lf-blind-v4-py310` tasks (`0` offloads).
- **Verified-revision finish hook & read batching notice (`1c7e771`):** Emitted a concise `[HARNESS HOOK]` once per revision after the first passing digest without weakening regression overrides; added actionable field-level diagnostics in `validate()` plus `paths: "a.py" -> ["a.py"]` normalization; tracked `>= 3` consecutive single-file `read_files` calls in `Progress` (`router/repl/session.py`, `router/repl/tool_registry.py`, `router/repl/hooks.py`).

### Fixed
- **`unittest` failure parsing, runner-aware `k` filtering & candidate test hints (`fa88caf`):** Added linear `unittest` failure/traceback extraction in `filter_pytest_log()` and `failure_groups` population in `_parse_unittest_output()`; honored positive `-k` and handled pytest-only negation expressions on `unittest`/`tests/runtests.py` runners; tailored `finish_blocker()` hints to `self.detected_runner`; suggested up to 5 candidate test files via `suggest_candidate_tests()` when `collection_deferred=True` (`router/repl/pytest_digest.py`, `router/repl/test_tools.py`, `router/repl/verification_state.py`, `router/repl/session.py`).
- **Protect passing `selected_digest` / `digest` from 0-test overwrites (`fbb2b51`):** Preserved a valid passing digest (`passed > 0, failed == 0, errors == 0`) on the same `workspace_rev` when a subsequent empty 0-test run (`passed == 0, failed == 0, errors == 0`) occurs, preventing spurious `published_unverified=True` (seen on `sphinx-doc__sphinx-9658` at `C40`) while keeping overrides active for any failure/error or new revision (`router/repl/session.py`).
- **Fix `PermissionError` on `/tmp/lf_run/obs_archive/` under root WSL2 host (`fbb2b51`):** Pre-created and `os.chown`-aligned `artifacts/obs_archive` to `self.sandbox_ids` in `ReplContainer.__init__()` and synced file ownership to `base.stat()` in `archive_observation()` when running as UID `0`, resolving the container `PermissionError` seen on `mwaskom__seaborn-3069` `C26` (`router/repl/container.py`, `router/repl/compaction.py`).

### Tests & Docs
- **Execution efficiency unit tests (`0f75d6d`, `fbb2b51`):** Added `tests/test_v171_execution_efficiency.py` (`6` tests covering compact `TestDigest`, `unittest` log parsing/filtering, candidate test hints, finish hooks, `validate()`, `Progress` read batching, 0-test overwrite guard, and `obs_archive` `chown`).
- **Version bump & docs:** Updated `router/__init__.py` (`VERSION = '1.7.1'`), `pyproject.toml` (`version = "1.7.1"`, `dependencies = []`, `py-modules = ["main"]`), `REPL_SETUP.md` (`lowforge-repl:1.7.1-wsl`), `tests/test_v166_efficiency.py`, and `tests/test_v171_execution_efficiency.py`.

### Verification (`deepseek-flash`, `role="audit"` OFF, `reasoning_effort="low"`, WSL2 `ext4`)
- **Offline test suite (`env -u LOWFORGE_REPL_IMAGE`, clean Linux `PATH`, `-W error::DeprecationWarning`):** `603 passed, 8 skipped in 126.64s` (`0 failed`, `0 warnings`), including the post-Phase-3 fixes (`fbb2b51`).
- **Invariants:** `tool_surface_digest()` == `3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`, `git diff f55aced -- router/repl/fork_server.py` empty, `0` OAuth symbols in `router/` and `tests/`, CRLF preserved in `router/engine.py`, `router/checks.py`, and `benchmarks/run_lowforge.py`.
- **Docker image:** `lowforge-repl:1.7.1-wsl` (`74e091bf3a80`, `402MB`, smoke `1.7.1 daemon_import_ok`).
- **Phase 3 live benchmarks (run on `0f75d6d` prior to `fbb2b51`, `$0.17` balance spend `$1.22 -> $1.05`, telemetry `$0.18993`, `Proxy USD == OTel USD` on `9/9` LowForge runs):**
  - **Block A (`v1.6.6` -> `v1.7.1` delta, `lf-blind-v1-runtime:1.7.1`, `3` tasks):** `3/3` Strict PASS (`0` tamper, `0` `pub_unv`, `76` calls, `223.00s`, `$0.04661` vs `66` calls, `181.91s`, `$0.04129` in `v1.6.6`) — `django__django-15930` improved (`22` vs `24` calls, `64.65s` vs `78.18s` [`-17.3%`], `$0.00968` vs `$0.01296` [`-25.3%`]); `psf__requests-6028` dropped post-edit offloads (`0` vs `2`) and `Phase Done Guard` (`0` vs `1`) (`20` vs `19` calls, `$0.01955` vs `$0.01421`); `django__django-15973` regressed in calls (`34` vs `23`) due to `15` post-edit manual `py_repl` repro steps before `lf.test.run`.
  - **Block B (`lf-blind-v4-py310` frozen `2026-12-25T05:19:58Z`, `lf-blind-py310-runtime:1.7.1`, `4` distinct non-Django/non-SymPy repos):** LowForge **`3/4` Strict / `3/4` Prod-Diff** (`0/4` tamper, `1/4` `pub_unv`, `0` offloads, `103` calls, `469.71s`, `$0.08793`) vs `OpenCode v2.6.4` **`1/4` Strict / `4/4` Prod-Diff** (`3/4` tamper, `56` calls, `162.41s`, `$0.03141`) — `sphinx-doc__sphinx-9658` (LF Strict PASS with `pub_unv=True` vs OC tamper), `pydata__xarray-2905` (LF Strict PASS vs OC tamper), `pallets__flask-5014` (LF Strict PASS vs OC tamper), `mwaskom__seaborn-3069` (LF FAIL `1/2` F2P due to model `y`-limit inversion inside `p._limits` branch vs OC Strict PASS).
  - **Block C (internal regression, `n=1`, `lowforge-repl:1.7.1-dev-wsl`):** **`2/2` PASS** (`0` tamper, `0` `pub_unv`) — `bench_ledgerflow_v2` (`48/48`, `12` vs `13` calls, `113.32s`, `$0.02280` vs `$0.02755`), `web-ui` (`4` calls, `13.04s`, `$0.00118`).

## [1.7.0] - 2026-12-25

Release `v1.7.0` delivers a zero-dependency (`Python 3.11+`, stdlib only) CLI and declarative configuration experience (`lowforge init`, `doctor`, `run --json-out`, `serve`), universal OpenAI-compatible provider compatibility flags (`DeepSeek`, `Gemini`, `Strata`/`vLLM`/`Ollama`), and real-time execution guardrails (`max_cost_usd`, `max_step_seconds`, `max_step_tokens`, `loop_circuit_breaker`) while preserving all `v1.6.6` core invariants.

### Added
- **Declarative stdlib `tomllib` config & provider compatibility (`026c681`):** Added `router/config.py` with config discovery (`--config` -> `./.lowforge.toml` -> `~/.config/lowforge/config.toml`), strict rejection of plaintext secrets in TOML (`key_env` only), declarative `[providers.<name>.pricing]` tables, `default_config_toml()`, and `[providers.<name>.compat]` flags (`supports_prompt_cache_key`, `supports_thinking_param`, `supports_stream_options`, `supports_reasoning_effort`, `send_parallel_tool_calls`, `send_ollama_options`, `merge_extra_body`) in `router/providers.py`, plus `responses_payload()` isolation (`tests/test_v170_config_and_compat.py`).
- **Real-time USD accounting & hard guardrails (`67a4ebe`, `5b1b230`):** Added `router/guardrails.py` (`compute_request_cost_usd`, `GuardrailsConfig`, `RunGuardrails` enforcing `cost_budget`, `step_timeout`, opt-in `step_token_budget` with `max_step_tokens = 0` default, and `circuit_breaker` across both single `_repl_tool` and parallel `_repl_calls` branches without interfering with `Phase Done Guard` / `CompletionLoop`); tracked `Router.cost_usd` and `OTel` `lowforge.cost_usd` / `total_cost_usd` across >100-call runs while preserving 2-key `Router.usage` compatibility when pricing is unset; added missing `from typing import Any` in `router/engine.py` (`tests/test_v170_guardrails.py`).
- **Shared headless runner layer (`03b2fe6`):** Extracted `wait_for_engine`, `build_model_profile`, `HeadlessRunConfig`, and `run_headless()` into `router/runner.py` and delegated `benchmarks/run_lowforge.py` to it using `router.VERSION` while preserving all benchmark re-exports and CRLF (`72 passed, 8 subtests passed`).
- **Terminal CLI, offline diagnostics & PEP 621 packaging (`388686d`):** Added `pyproject.toml` (`dependencies = []`, `py-modules = ["main"]`, `[project.scripts] lowforge = "router.cli:main"`), `router/doctor.py` (offline diagnostics with secret masking, optional free `GET /models --probe`, Docker/WSL checks, and `tool_surface_digest()` self-check), `router/cli.py` (`init`, `doctor`, `run --json-out`, `serve`), backward-compatible `main.py` routing preserving `InstanceLock`, and `tests/test_v170_cli.py`.

### Changed
- **Version bump & docs:** Updated `router/__init__.py` (`VERSION = '1.7.0'`), `pyproject.toml` (`version = "1.7.0"`, `py-modules = ["main"]`), `REPL_SETUP.md` (`lowforge-repl:1.7.0-wsl`), `README.md` (CLI Quickstart, TOML/JSON examples, engineering principles, and `v1.6.6` blind benchmark results), and `tests/test_v166_efficiency.py`.

### Verification (offline, `$0.00` API, WSL2 `ext4`)
- **Offline test suite (`env -u LOWFORGE_REPL_IMAGE`, clean Linux `PATH`, `-W error::DeprecationWarning`):** `597 passed, 8 skipped, 105 subtests passed in 104.27s` (`0 failed`, `0 warnings`).
- **Invariants:** `tool_surface_digest()` == `3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9`, `git diff f55aced -- router/repl/fork_server.py` empty, `0` OAuth symbols in `router/` and `tests/`, CRLF preserved in `router/engine.py`, `router/checks.py`, and `benchmarks/run_lowforge.py`.

## [1.6.6] - 2026-12-24

Release `v1.6.6` eliminates the remaining `Pre-Call-1` regex scan spikes (`-89.8%` offline dry-run across 5 large repos), fixes `_phase_offload_count` resets in `Session.commit()`, clarifies protected-test anti-tamper and sandbox rules in `REPL_CODE_PROMPT` and guard feedback, and adds parallel `_repl_calls` `tool_executed` telemetry, achieving `10/10` Strict PASS (`0` tampering, `0` `edit_apply_fail_rate`) across all Stage 3 live benchmarks including `5/5` vs OpenCode `2/5` on the new blind `lf-blind-v3` set.

### Performance
- **Fast `task_editable_tests()` & deduplicated `Pre-Call-1` scans (`473809f`):** Pre-filtered `test_paths`, pre-compiled regexes, and added case-insensitive substring pre-checks before regex matching in `task_editable_tests()`; cached `_task_editable_tests_cache` in `project` to skip duplicate calls in `Verification.__init__()` (preserving fallback for direct calls); deduplicated `_snapshot_python_sources()` between `Session.__init__()` and the initial `Session.enter_phase()` (`router/verification.py`, `router/engine.py`, `router/repl/session.py`).

### Fixed
- **Preserve `_phase_offload_count` across turns (`cbfea12`):** Removed `self._phase_offload_count = 0` from `Session.commit()` and `Session.commit_batch()` (keeping resets only in `__init__()` and `enter_phase()`), triggering the `read_files` `[HARNESS HOOK]` redirect on `>= 2` non-digest offloads per phase or a single offload `> 12,000` chars (`router/repl/session.py`).
- **Protected-test contract, sandbox limits & constructive guard feedback (`a7e3b1f`):** Clarified default anti-tamper protection for pre-existing tests, warned against reverting valid production fixes for conflicting/offline-broken tests (guiding `lf.test.run(targets=[...], k='not <conflicting_test>')` + `py_repl assert`), documented missing `git`/network in the sandbox, replaced `guard_actions()` wording about disabling protection in settings, and added a 1-line hint in `VerificationState.finish_blocker()` without relaxing `passed > 0, failed == 0, errors == 0` (`router/engine.py`, `router/verification.py`, `router/repl/verification_state.py`).
- **Preserve `v1.6.3` multi-phase prompt phrases (`6206531`):** Restored exact `multi-phase or >4-file tasks` and `keep reasoning concise` phrases in `REPL_CODE_PROMPT` checked by `tests/test_v163_fixes.py` (`router/engine.py`).

### Added
- **Parallel `_repl_calls` telemetry & `v1.6.6` unit tests (`dc5020b`):** Logged thread-safe `tool_executed` events in `repl_completion_events` for parallel `_repl_calls` (`read_files`, `submit_actions`, `py_repl`/`py_poll`) without file contents or secrets, and added `tests/test_v166_efficiency.py` (`5` tests) (`router/engine.py`, `tests/test_v166_efficiency.py`).

### Changed
- **Version bump:** Updated `router/__init__.py` (`VERSION = '1.6.6'`), `benchmarks/run_lowforge.py` (`tool_version = '1.6.6'`, preserving `schema_version: 1` and CRLF), `REPL_SETUP.md` (`lowforge-repl:1.6.6-wsl`), and `README.md`.

### Verification (`deepseek-flash`, `--reasoning-effort low`, WSL2 `ext4`, `6206531`)
- **Offline test suite (`env -u LOWFORGE_REPL_IMAGE`, clean Linux `PATH`, `-W error::DeprecationWarning`):** `581 passed, 8 skipped in 104.09s` (`0 failed`, `0 warnings`).
- **Offline dry-run `Pre-Call-1` (`v1.6.5` → `v1.6.6`, `lf-blind-v1-runtime:1.6.6`, `$0.00` API):** Total **`144.07s → 14.72s` (`-89.8%`)** — `pylint-dev__pylint-8898` `76.54s → 2.66s` (`-96.5%`), `django__django-14771` `34.37s → 4.01s` (`-88.3%`), `django__django-15851` `16.20s → 4.06s` (`-75.0%`), `sympy__sympy-23262` `11.91s → 2.03s` (`-83.0%`), `sympy__sympy-23413` `5.05s → 1.96s` (`-61.1%`).
- **Block A — `lf-blind-v2` delta (`3` `SWE-bench Verified` tasks, `lf-blind-v1-runtime:1.6.6`, `role="audit"` OFF):** **`3/3` Prod-Diff / `3/3` Strict (`0` tampering, `0/3` `published_unverified`, `0.0` `edit_apply_fail_rate` on all 3 tasks)**, `Pre-Call-1` `25.06s → 11.51s` (`-54.1%`), Wall Time `266.16s → 238.03s` (`-10.6%`; `psf__requests-6028` `116.28s → 52.62s` `-54.7%`, `django__django-15851` `69.18s → 49.11s` `-29.0%`, `sympy__sympy-23413` `80.70s → 136.30s`), `57` calls, `$0.04202` (`Proxy USD == OTel USD`).
- **Block B — `lf-blind-v3` (new frozen blind set, `2026-12-24T17:01:01Z`, `3` `SWE-bench Verified` + `2` `Aider Polyglot JS`, `lf-blind-v1-runtime:1.6.6`):** **`5/5` Prod-Diff / `5/5` Strict (`0` tampering, `0/5` `published_unverified`, `0.0` `edit_apply_fail_rate`)**, **`168.88s`** Wall Time (**`2.14×` faster** than `OpenCode v2.6.4`), **`57`** calls, `$0.03239` vs `OpenCode v2.6.4` (`5/5` Prod-Diff / **`2/5` Strict**, `3/3` SWE test tampering, `361.29s`, `67` calls, `$0.03087`).
  - `SWE-bench Verified` (`3`): LowForge **`3/3` Strict**, `146.33s`, `52` calls, `$0.02966` (`django__django-15930` `1/1` F2P + `10/10` P2P, `sympy__sympy-23534` `2/2` F2P + `13/13` P2P, `django__django-15973` `1/1` F2P + `10/10` P2P) vs OpenCode `0/3` Strict (`3` tamper), `267.59s`, `55` calls, `$0.02606`.
  - `Aider Polyglot JS` (`2`): LowForge **`2/2` Strict**, `22.55s`, `5` calls, `$0.00273` (`beer-song` `8/8`, `binary` `10/10`) vs OpenCode `2/2` Strict, `93.70s`, `12` calls, `$0.00481`.
- **Block C — Internal regression (`n=1`, `2` tasks, `lowforge-repl:1.6.6-dev-wsl`):** **`2/2` PASS (`0` regressions, `0` tampering, `0/2` `published_unverified`)** — `bench_ledgerflow_v2` (`48/48`, `13` calls, `113.26s`, `$0.02755`), `web-ui` (`4` calls, `10.02s`, `$0.00114`).

## [1.6.5] - 2026-12-24

Release `v1.6.5` delivers major large-repository startup and verification speedups, lazy `RepoGraph` indexing, deferred `pytest` collection, `tests/runtests.py` / `unittest` host runner recognition, and changed-file-scoped `compileall` checks, verified on both `lf-blind-v1` and a brand-new blind `SWE-bench Verified` set (`lf-blind-v2`, `3/3` Strict).

### Performance
- **Fast workspace copy & lazy hashing (`ac29087`):** Replaced slow per-file Python staging and eager full-tree hashing with fast `scandir` bulk copy (excluding `.git`) and lazy hashing for modified/anti-tamper files while preserving `oversized_skipped` and test protection (`router/workspace.py`, `router/context.py`, `router/repl/session.py`, `router/engine.py`).
- **Lazy `RepoGraph` path index & bounded `unmatched_prompt_symbols` (`36f0e9d`):** Skipped synchronous `ast.parse()` of up to `2,500` files at Call 0 on large repos (`>300` `.py` files), building a lightweight path/module index (`SymPy` `0.0504s`, `parsed=0`) and parsing AST symbols on demand while bounding false-positive `LowCoverageGuard` `unmatched_prompt_symbols` (`router/repl/repo_index.py`, `router/repl/session.py`).
- **Deferred `pytest` collection (`e9b4d28`):** Avoided eager full-tree `pytest --collect-only` before Call 1 on large repos and Django repos with `tests/runtests.py`, switching to lightweight runner checks and target-scoped collection (`router/repl/test_tools.py`, `router/repl/verification_state.py`, `router/repl/session.py`).

### Fixed
- **Host runner recognition & scoped large-repo `compileall` (`bc2dfcd`):** Recognized `tests/runtests.py` and `python -m unittest` as valid host test runners in `is_test_runner()` / `VerificationState` (eliminating `published_unverified=True` on Django) and scoped final `Verification.static()` / `compileall` checks on large repos to modified `.py` files so intentional bad-syntax fixtures (e.g., `pylint` `doc/data/.../bad.py`) no longer trigger false repair loops (`router/verification.py`, `router/repl/verification_state.py`, `router/repl/session.py`).
- **Targeted offline `pytest` & `read_files` guidance (`134952d`):** Guided targeted offline `pytest` invocations and `read_files` on large repos to cut redundant `py_repl` exploration calls (`router/repl/session.py`, `router/engine.py`).

### Tests
- **Large-repo perf & verification tests (`c9aaf2e`):** Added `tests/test_v165_large_repo_perf.py` (`5` tests, including a synthetic 6,000+-file startup benchmark).

### Changed
- **Version bump:** Updated `router/__init__.py` (`VERSION = '1.6.5'`), `benchmarks/run_lowforge.py` (`tool_version = '1.6.5'`, preserving `schema_version: 1` and CRLF), `REPL_SETUP.md` (`lowforge-repl:1.6.5-wsl`), and `README.md`.

### Verification (`deepseek-flash`, `--reasoning-effort low`, WSL2 `ext4`, `c9aaf2e`)
- **Offline test suite:** `576 passed, 8 skipped, 105 subtests passed` (`0 failed`, `0 warnings`, `-W error::DeprecationWarning`).
- **Block A — `lf-blind-v1` (`4` `SWE-bench Verified` tasks, `lf-blind-v1-runtime:1.6.5`, `role="audit"` OFF):** **`3/4` Prod-Diff / `3/4` Strict (`0` tampering, `0/4` `published_unverified` vs `2/4` in `v1.6.4`)**, total Wall Time **`421.52s`** (vs `504.65s` in `v1.6.4`, `-16.5%`), `$0.04531` (`Proxy USD == OTel USD`):
  - `django__django-14771`: PASS/PASS, Pre-Call-1 `72.91s → 34.37s` (`-52.9%`), Wall `107.24s → 64.65s` (`-39.7%`), `published_unverified: True → False`, `13` calls, `$0.00547`.
  - `sympy__sympy-23262`: PASS/PASS, Pre-Call-1 `49.50s → 11.91s` (`-75.9%`), Wall `141.34s → 72.18s` (`-48.9%`), calls `29 → 12` (`-58.6%`), `$0.01275 → $0.00703` (`-44.9%`).
  - `psf__requests-5414`: PASS/PASS, calls `18 → 9` (`-50%`), Wall `45.10s`, `$0.00571 → $0.00478` (`-16.2%`).
  - `pylint-dev__pylint-8898`: `0/1` F2P / `10/10` P2P (`test_csv_regex_error` model patch bug in `_split_regexps`), `published_unverified: True → False`, `checks_seconds` `19.56s → 3.75s`, `retry_metrics.verification: 4 → 0`, `tamper=False`, `43` calls, `$0.02803`.
- **Block B — `lf-blind-v2` (new frozen blind set, `3` `SWE-bench Verified` tasks, `lf-blind-v1-runtime:1.6.5`):** **`3/3` Prod-Diff / `3/3` Strict (`0` tampering, `0/3` `published_unverified`)**, `55` calls, `266.16s`, `$0.04006` (`django__django-15851` `1/1` F2P + `8/8` P2P, `psf__requests-6028` `2/2` F2P + `10/10` P2P, `sympy__sympy-23413` `2/2` F2P + `3/3` P2P) vs `OpenCode v2.6.4` (`3/3` Prod-Diff / `0/3` Strict, `3` tasks with test tampering, `89.72s`, `$0.02078`).
- **Block C — Internal regression (`n=1`, `2` tasks, `lowforge-repl:1.6.5-dev-wsl`):** **`2/2` PASS (`0` regressions, `0` tampering)** — `bench_ledgerflow_v2` (`48/48`, `9` calls, `91.71s`, `$0.02248`), `web-ui` (`3` calls, `9.02s`, `$0.00095`).

## [1.6.4] - 2026-12-24

Release `v1.6.4` removes large-repository and container blockers discovered during the blind `SWE-bench Verified` + `Aider Polyglot JS` benchmark on `v1.6.3` (`05377a7`), raising LowForge's blind pass rate from `2/6` (`33.3%`) to `5/6` (`83.3%`, `0` test tampering) while keeping all core invariants intact.

### Fixed
- **Large repositories and oversized files (`190f2da`):** Raised workspace snapshot limits (`MAX_FILES = 30_000`, `MAX_TOTAL = 256 MiB`) and switched oversized source/asset files (`> MAX_FILE`) from fatal `ValueError` aborts to `oversized_skipped` tracking (`router/workspace.py`, `router/repl/edit_apply.py`), preserving runtime imports in `work/` while blocking unbounded reads/writes; bounded `RepoGraph` (`MAX_INDEXED_PY_FILES = 2500`) and Turn-1 `files` payloads (`>200` files -> compact `200`-path slice + `top_level_dirs` summary) (`router/repl/repo_index.py`, `router/repl/session.py`, `router/engine.py`, `tests/test_router.py`, `tests/test_v164_large_repos.py`).
- **Container import isolation (`d8f9415`):** Removed host-only `router.workspace` import from `router/repl/repo_index.py` so `lf_repl_daemon` starts cleanly inside the minimal REPL image (`tools/repl/Dockerfile` copies only `router/__init__.py`, `router/schemas.py`, and `router/repl`).
- **Resilient `pytest` collection (`ea39e95`):** Removed the incompatible `-o cache_dir=...` flag when `-p no:cacheprovider` is passed (which caused `PytestConfigWarning` `exit 3` under `filterwarnings = ["error"]`), added `-W default` + `-o filterwarnings=default` fallback in `TestTools.collect()` / `_run()`, and degraded gracefully to `collected=0` instead of crashing `Session.start()` / `enter_phase()` (`router/repl/test_tools.py`, `router/repl/session.py`).
- **Scoped REPL verification, writable `/tmp`, and RO `/workspace` safety (`f7f2328`, `70367cf`):** Allowed green targeted `lf.test.run(targets=...)` (`scope="selected"`) to satisfy `Phase Done Guard` in large/scoped repos or when full-suite runs fail on `--network=none` / environment errors (still blocking `scope="affected"` and enforcing `editable_test_files`), mounted writable `--tmpfs /tmp:rw,nosuid,nodev,size=256m,mode=1777` + `PYTHONPYCACHEPREFIX=/tmp/lf_run/pycache` in `ReplContainer` and `sandbox_command(..., strict=True)`, scoped final `static()` checks on `>200`-file repos to changed files, and skipped blind auto-detected `pytest -q` when REPL tests are already verified (`router/repl/verification_state.py`, `router/repl/session.py`, `router/repl/container.py`, `router/checks.py`, `router/verification.py`, `router/engine.py`).
- **Accurate `ExecutionProfile.LITE` classification (`3f33362`):** Prevented JS-only (`no_python_sources`) and large (`>50` files or `>30` `.py` files, `repo_too_large_for_lite`) repositories from entering `LITE` mode (`router/repl/lite.py`).

### Changed
- **Version bump:** Updated `router/__init__.py` (`VERSION = '1.6.4'`), `benchmarks/run_lowforge.py` (`tool_version = '1.6.4'`, preserving `schema_version: 1` and CRLF), `REPL_SETUP.md` (`lowforge-repl:1.6.4-wsl`), and `README.md`.

### Verification (`deepseek-flash`, `--reasoning-effort low`, WSL2 `ext4`, `d8f9415`)
- **Offline test suite:** `571 passed, 8 skipped, 105 subtests passed` (`0 failed`, `0 warnings`, `-W error::DeprecationWarning`).
- **Blind Public Retest (`/var/tmp/lf-blind-v1/`, `6` frozen tasks, `lf-blind-v1-runtime:1.6.4`, `role="audit"` OFF):** **`5/6` PASS (`83.3%`, both `Prod-Diff` and `Strict`, `0` tampering)** vs `LowForge v1.6.3` (`2/6`, `33.3%`) and `OpenCode v2.6.4` (`6/6` Prod-Diff / `2/6` Strict with `4` additive test edits):
  - `SWE-bench Verified`: **`3/4` PASS** (`django__django-14771` `1/1` F2P + `10/10` P2P in `4` calls / `$0.00380`; `psf__requests-5414` `1/1` F2P + `10/10` P2P in `18` calls / `$0.00571`; `sympy__sympy-23262` `1/1` F2P + `10/10` P2P in `29` calls / `$0.01275`; `pylint-dev__pylint-8898` `0/1` F2P + `10/10` P2P in `23` calls / `$0.01485`, `test_csv_regex_error` failure).
  - `Aider Polyglot JS`: **`2/2` PASS** (`polyglot_js__affine-cipher` `16/16` in `4` calls / `$0.00128`; `polyglot_js__alphametics` `9/9` in `6` calls / `$0.00360`).
  - Totals: `84` calls, `578.33 s`, `94.68%` cache hit, `$0.04198` (`Proxy USD == OTel USD`), `0` `output_limit`.
- **Internal Regression (`n=1`, `3` tasks, `lowforge-repl:1.6.4-dev-wsl`):** **`3/3` PASS (`100%`, `0` tampering)** — `bench_ledgerflow_v2` (`48/48`, `11` calls, `104.75 s`, `$0.02447`), `web-ui` (`3` calls, `9.52 s`, `$0.00069`), `sqlite-app` (`3/3`, `5` calls, `14.03 s`, `$0.00160`).

## [1.6.3] - 2026-12-24

Release `v1.6.3` eliminates the `TestDigest` pytest collection warning, exports `repl_completion_events` in benchmark output, fixes PowerShell 5.1 native `git` `stderr` handling in dev scripts, and guides incremental multi-phase edit batches to curb initial `output_limit` spikes on `v1.6.2` (`7d093f6`).

### Fixed
- **Zero-warning `pytest` (`3206175`):** Marked `TestDigest` with `__test__ = False` (`router/repl/pytest_digest.py`) so `pytest` no longer emits `PytestCollectionWarning`.
- **PowerShell 5.1 `Invoke-Git` `stderr` handling (`02c6219`):** Temporarily relaxed `$ErrorActionPreference` around `& git @GitArgs 2>&1` in `tools/dev/lowforge-dev.ps1` while strictly checking `$LASTEXITCODE`, resolving `NativeCommandError` on informational `git switch` output (`tests/test_development_git.py`).

### Added
- **REPL completion event telemetry (`7784627`):** Exported `repl_completion_events` in `benchmarks/run_lowforge.py` (preserving `schema_version: 1` and CRLF) with regression tests in `tests/test_v163_fixes.py`.

### Changed
- **Incremental multi-phase batch guidance (`0d9a05a`):** Updated `REPL_CODE_PROMPT` in `router/engine.py` to guide incremental 3–4 file edit batches with concise reasoning on multi-phase or `>4`-file tasks (preserving `tool_surface_digest()` and `fork_server.py`).
- **Version bump:** Updated `router/__init__.py` (`VERSION = '1.6.3'`), `benchmarks/run_lowforge.py` (`tool_version = '1.6.3'`, preserving `schema_version: 1`), and `REPL_SETUP.md` (`lowforge-repl:1.6.3-wsl`).

### Benchmark Verification (`deepseek-flash`, `--reasoning-effort low`, WSL2 `ext4`, `0d9a05a`)
- **Suite A — 4 frozen H2H tasks (`n=3` trials, `12` runs total, `role="audit"` OFF):** **`12/12` PASS (`4/4` tasks `3/3` `pass^3`, `132/132` per trial)**, `0` tampering, `0` `published_unverified`, exact `Proxy USD == OTel USD` on all 12 runs, `1` total `output_limit` across 12 runs (`bench_ledgerflow_v2` `t1`). Trial-total medians (`min–max`, off-peak formula): `34` calls (`31–35`), `273.15 s` (`253.61–317.19 s`), `94.27%` cache hit (`92.12–94.71%`), `33,795` reasoning tokens (`25,790–35,618`), `$0.05153` (`$0.04492–$0.05241`) vs `v1.6.2` `n=3` (`$0.05322`, `280.10 s`, `32` calls):
  - `bench_ledgerflow_v2`: `3/3` (`48/48`), `1/3` `output_limit` (vs `3/3` in `v1.6.2`), median `13` calls (`11–15`), `132.81 s` (`122.80–191.91 s`), `94.59%` cache hit, `17,228` reasoning tokens (`-33.4%`), `$0.02504` (`$0.02280–$0.03105`, `-18.4%` vs `v1.6.2`).
  - `task_js_config_engine`: `3/3` (`28/28`), `0` `output_limit`, median `8` calls (`6–8`), `56.14 s` (`54.12–64.66 s`), `95.12%` cache hit, `2,647` reasoning tokens, `$0.00805` (`$0.00720–$0.00964`).
  - `task_sqlite_jobqueue`: `3/3` (`28/28`), `0` `output_limit`, median `6` calls (`5–7`), `30.07 s` (`25.05–34.59 s`), `88.89%` cache hit, `2,114` reasoning tokens, `$0.00740` (`$0.00584–$0.00841`).
  - `task_py_schedule_cache`: `3/3` (`28/28`), `0` `output_limit`, median `7` calls (`6–8`), `46.11 s` (`36.08–49.61 s`), `96.29%` cache hit, `6,519` reasoning tokens, `$0.00832` (`$0.00667–$0.00845`).
- **Targeted `sqlite-app` (`n=2`):** **`2/2` PASS** (`5` and `4` calls, `9.52 s` and `8.02 s`, `0` `output_limit`, `verified`, `published_unverified=False`, `$0.00115` and `$0.00094`).
- **Suite C — `role="audit"` (`task_sqlite_jobqueue`, `--audit-model deepseek-flash --audit-reasoning-effort high`, `n=1`):** **`28/28` PASS**, `7` calls (`6` code + `1` audit at `0.69 s`), `44.11 s`, `$0.00874`, `repl_completion_events` recorded (`7` events incl. `diff_audit_completed` with `blockers: 0, notes: 0`), `http_status: 200`, `finish_reason: "stop"`, `reasoning_tokens: 0`, `0` `diff_audit_failed`.

## [1.6.2] - 2026-12-24

Release `v1.6.2` hardens check/LSP subprocess security, JS/non-pytest verification tracking, REPL Turn-1 token efficiency, `.lowforge/spec_smoke_test.py` progress tracking, and DeepSeek `role="audit"` reliability on top of `v1.6.1` (`93cd157`).

### Fixed
- **Strip API credentials from check/LSP environments & unify HTTP user-agent version (`810a752`):** Scrubbed API keys and provider secrets from child check/LSP subprocess environments (`router/checks.py`, `router/lsp.py`) and replaced hardcoded `'LowForge/1.0'` HTTP identifiers with `VERSION` (`router/engine.py`, `router/providers.py`, `router/server.py`), with regression coverage in `tests/test_child_environment.py`.
- **Skip development Git PowerShell tests when execution policy blocks local scripts (`643b93a`):** Guarded `tests/test_development_git.py` when Windows PowerShell execution policy forbids local script execution.
- **Credit JS and non-pytest host test runners in `VerificationState` (`d2dda3f`):** Recorded verified green runs from `node --test` and non-pytest host test runners so JS tasks exit cleanly with `published_unverified=False` (`router/engine.py`, `router/repl/session.py`, `router/repl/verification_state.py`, `router/verification.py`, `tests/test_v162_non_pytest_verification.py`).
- **Skip 24h cooldown on `output_limit` & clamp DeepSeek audit effort (`2235573`):** Prevented transient `output_limit` responses from triggering 24-hour provider cooldowns (`router/providers.py`) and clamped DeepSeek `role="audit"` reasoning effort (`router/audit.py`).
- **Track `.lowforge/spec_smoke_test.py` progress & disable DeepSeek thinking on `role="audit"` (`8b95f98`):** Credited `.lowforge/spec_smoke_test.py` activity toward REPL progress so valid runs do not hit false `no_progress` exits (`router/engine.py`), and automatically sent `thinking: {"type": "disabled"}` while omitting `reasoning_effort` on DeepSeek `role="audit"` requests (`router/providers.py`, `tests/test_v162_stage3_audit_and_tokens.py`).

### Changed
- **Deduplicate REPL Turn-1 repo index & skip small Tier-1 compaction stubs (`a9eff83`):** Eliminated duplicate Turn-1 repo index injection and avoided replacing small outputs with larger Tier-1 compaction stubs (`router/engine.py`, `router/repl/compaction.py`, `router/repl/session.py`, `tests/test_v162_stage3_audit_and_tokens.py`).
- **Benchmark fixture amendment (`53d4b79`, `v1.6.2` amendment):** Clarified `benchmarks/fixtures/holdout-ttl-cache/task.md` to require `ValueError` for invalid inputs (including `bool`) and documented the `v1.6.2` amendment in `benchmarks/holdout_protocol_20261021.py`.
- **Version bump:** Updated `router/__init__.py` (`VERSION = '1.6.2'`), `benchmarks/run_lowforge.py` (`tool_version = '1.6.2'`, preserving `schema_version: 1`), and `REPL_SETUP.md` (`lowforge-repl:1.6.2-wsl`).

### Benchmark Verification (`deepseek-flash`, `--reasoning-effort low`, WSL2 `ext4`, `8b95f98`, `lowforge-repl:1.6.2-wsl`)
- **Suite A — 4 frozen H2H tasks (`n=3` trials, `12` runs total, `role="audit"` OFF):** **`12/12` PASS (`4/4` tasks `3/3` `pass^3`, `132/132` per trial)**, `0` tampering, `0` `published_unverified`, exact `Proxy USD == OTel USD` on all 12 runs. Trial-total medians (`min–max`, off-peak formula): `32` calls (`23–35`), `280.10 s` (`276.63–290.60 s`), `94.57%` cache hit, `36,103` reasoning tokens, `$0.05322` (`$0.05248–$0.05342`) vs `v1.6.1` `n=1` (`$0.07080`, `295.14 s`, `42` calls), OpenCode `v2.6.4` (`4/4`, `$0.05426`, `333.25 s`, `42` calls), Aider `0.86.2` (`3/4`, `$0.11157`, `402.87 s`, `22` calls):
  - `bench_ledgerflow_v2`: `3/3` (`48/48`), median `16` calls (`10–18`), `143.84 s` (`137.82–167.34 s`), `94.93%` cache hit, `25,881` reasoning tokens, `$0.03069` (`$0.02880–$0.03326`).
  - `task_js_config_engine`: `3/3` (`28/28`), median `4` calls (`3–4`), `55.61 s` (`46.09–56.62 s`), `88.77%` cache hit, `3,714` reasoning tokens, `$0.00658` (`$0.00645–$0.00733`).
  - `task_sqlite_jobqueue`: `3/3` (`28/28`), median `5` calls (`4–9`), `28.56 s` (`28.05–42.59 s`), `89.83%` cache hit, `1,760` reasoning tokens, `$0.00621` (`$0.00598–$0.00767`).
  - `task_py_schedule_cache`: `3/3` (`28/28`), median `5` calls (`5–7`), `44.11 s` (`38.08–58.62 s`), `89.97%` cache hit, `4,309` reasoning tokens, `$0.00848` (`$0.00680–$0.01087`).
- **Suite B — Unseen Generalization Gate (`n=2` trials, `10` runs total):** `10/10` `completion_status="verified"`, `verification_status="verified"`, `published_unverified=False`, `termination_kind=None`, `tamper_free=True`, `Proxy USD == OTel USD`:
  - Core 4 unseen tasks (`7/8` overall pass): `web-ui` **`2/2`** (`3–4` calls, `8.52–12.03 s`, `$0.00071–$0.00100`, `published_unverified=False` vs `True` in `v1.6.1`), `sqlite-app` **`2/2`** (`5–6` calls, `11.52–12.03 s`, `$0.00144–$0.00148`), `holdout-csv-ledger` **`2/2`** (`4` calls, `11.53–18.03 s`, `$0.00178–$0.00299`), `add-parameter` `1/2` (`3` calls, `4.51–5.51 s`, `$0.00051–$0.00056`; `t1` failed hidden acceptance due to stochastic model parameter naming `sep` instead of `separator`).
  - `holdout-ttl-cache` (**`v1.6.2` amendment**): **`2/2`** (`3–4` calls, `8.52–12.52 s`, `$0.00142–$0.00188`).
- **Suite C — Extended `role="audit"` verification (`--audit-model deepseek-flash --audit-reasoning-effort high`, `n=1`):** **`2/2` PASS** with `thinking: {"type": "disabled"}`, `reasoning_effort` omitted, `http_status: 200`, `finish_reason: "stop"`, `reasoning_tokens: 0`, `output_tokens: 6`, `0` audit `output_limit`, `0` `diff_audit_failed`:
  - `bench_ledgerflow_v2`: `48/48`, `20` calls (`1` audit at `0.61 s`, `$0.00084`), `193.95 s`, `$0.03852`.
  - `task_py_schedule_cache`: `28/28`, `5` calls (`1` audit at `0.59 s`, `$0.00067`), `37.60 s`, `$0.00668`.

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
