from pathlib import Path
from threading import Event
import json
import os
import socket
import subprocess
import sys
import time

import pytest

from router.repl.ast_tools import AstTools
from router.repl.blob_store import BlobStore
from router.repl.hooks import Progress
from router.repl.ingress import admit
from router.repl.skills import Skills
from router.repl.test_tools import TestTools as PytestTools
from router.repl.verification_state import VerificationState, LowCoverageGuard


def test_low_coverage_hook_fires_once_for_substantial_low_coverage_edits():
    guard = LowCoverageGuard()
    values = dict(workspace_rev="large", changed_files=1, changed_lines=306,
                  total_tests_run=24, added_test_functions=0, tests_passed=True,
                  behavioral_smoke_passed=False,
                  changed_file_list=["ledgerflow/pricing.py"], repo_prod_files=20,
                  task_prompt_chars=200)
    message = guard.finish_message(**values)
    assert message is not None
    assert "Pre-existing tests passed (24)" in message
    assert "1 production file(s) changed (ledgerflow/pricing.py)" in message
    assert "audit EVERY requirement, phase, signature, return type, and error case" in message
    assert "Python assert statements" in message
    second = guard.finish_message(**values)
    assert second is not None and second != message and "remains pending" in second


def test_low_coverage_hook_skips_small_edits_and_well_tested_changes():
    guard = LowCoverageGuard()
    base = dict(workspace_rev="r", changed_files=1, changed_lines=8,
                total_tests_run=1, added_test_functions=0, tests_passed=True,
                behavioral_smoke_passed=False, changed_file_list=["ranges.py"],
                repo_prod_files=1, task_prompt_chars=200)
    assert guard.finish_message(**base) is None
    assert guard.finish_message(**{**base, "changed_files": 3, "total_tests_run": 3,
                                   "added_test_functions": 2}) is None


def test_low_coverage_hook_clears_after_clean_behavioral_smoke():
    guard = LowCoverageGuard()
    values = dict(workspace_rev="r", changed_files=3, changed_lines=40,
                  total_tests_run=1, added_test_functions=0, tests_passed=True,
                  behavioral_smoke_passed=False)
    assert guard.finish_message(**values)
    assert guard.finish_message(**{**values, "behavioral_smoke_passed": True}) is None


def test_contract_smoke_gate_uses_no_new_tests_clause_and_is_one_shot():
    guard = LowCoverageGuard()
    values = dict(workspace_rev="large-24", changed_files=4, changed_lines=39,
                  total_tests_run=24, added_test_functions=0, tests_passed=True,
                  behavioral_smoke_passed=False,
                  changed_file_list=["a.py", "b.py", "c.py", "d.py"], repo_prod_files=4)
    message = guard.finish_message(**values)
    assert message is not None and "tests passed (24)" in message and "4 production file(s)" in message
    second = guard.finish_message(**values)
    assert second is not None and "remains pending" in second


def test_contract_smoke_gate_reports_missing_prompt_symbols(tmp_path):
    (tmp_path / "service.py").write_text("class ExistingClass:\n    pass\n")
    guard = LowCoverageGuard()
    values = dict(workspace_rev="changed", changed_files=1, changed_lines=24,
                  total_tests_run=4, added_test_functions=0, tests_passed=True,
                  behavioral_smoke_passed=False, workspace_root=tmp_path,
                  task_prompt="Implement `ExistingClass.missing_method` and `missing_func(...)`. "
                              "Call `ExistingClass.missing_method()` or `service.missing_func`.")
    message = guard.finish_message(**values)
    assert message.startswith("[HARNESS HOOK]")
    assert ("Potentially missing symbols referenced in the prompt (not found in workspace AST "
            "— verify if required): ExistingClass.missing_method, missing_func.") in message
    assert "Assert exact symbol names, signatures, and return types or dict keys" in message
    assert guard.unmatched_prompt_symbols == ["ExistingClass.missing_method", "missing_func"]
    assert "remains pending" in guard.finish_message(**values)
    assert guard.unmatched_prompt_symbols == []


def test_contract_smoke_gate_reports_plain_prompt_symbols(tmp_path):
    (tmp_path / "service.py").write_text("class CheckoutService:\n    pass\n")
    guard = LowCoverageGuard()
    message = guard.finish_message(
        workspace_rev="rev", changed_files=1, changed_lines=24, total_tests_run=4,
        added_test_functions=0, tests_passed=True, behavioral_smoke_passed=False,
        workspace_root=tmp_path,
        task_prompt="Add CheckoutService.refund(...) and validate_order(...). "
                    "Repeat `validate_order(...)` and CheckoutService.refund. "
                    "Ignore len(...), pytest(...), test_example(...), __init__(...), and for(...).",
    )
    assert guard.unmatched_prompt_symbols == ["CheckoutService.refund", "validate_order"]
    assert "verify if required): CheckoutService.refund, validate_order." in message


def test_prompt_symbol_check_recognizes_class_and_instance_fields(tmp_path):
    from router.repl.repo_index import unmatched_prompt_symbols

    (tmp_path / "models.py").write_text(
        "from dataclasses import dataclass, field\n"
        "@dataclass\nclass Ledger:\n    entries: list = field(default_factory=list)\n"
        "    kind = alias = 'ledger'\n"
        "    def __post_init__(self):\n        self.totals: dict = {}\n"
        "    @property\n    def size(self): return len(self.entries)\n"
        "class AuditLog:\n    events: list\n"
        "    def __init__(self):\n        if True:\n            self.latest = None\n"
        "        def deferred():\n            self.never_initialized = 1\n"
        "class ChildLedger(Ledger): pass\n",
        encoding="utf-8",
    )
    prompt = ("Read Ledger.entries, AuditLog.events, AuditLog.latest, `ChildLedger.alias`, "
              "ChildLedger.kind, ChildLedger.totals, and ChildLedger.size. "
              "Add AuditLog.never_initialized, ChildLedger.missing_method(), and missing_function().")
    assert unmatched_prompt_symbols(tmp_path, prompt) == [
        "AuditLog.never_initialized", "ChildLedger.missing_method", "missing_function",
    ]


@pytest.mark.parametrize("invalid_matrix", [None, [{"id": "DOMAIN"}], {"id": "R1"}, [{"id": "R13"}]])
def test_first_repl_blocker_bounces_and_repeat_is_classified(tmp_path, monkeypatch, invalid_matrix):
    from router.engine import Engine, MODEL_BLOCKER_HOOK, validate_project
    from router.providers import Router
    from router.repl import session
    from router.repl.verification_state import VerificationState
    from router.store import Store
    from tests.test_router import model

    class LocalSession(session.Session):
        def __init__(self, workspace, run_dir, *args):
            self.workspace = workspace
            self.blobs = BlobStore(run_dir / "blobs.db")
            self.history = ToolHistory()
            self.repository_ast_index = "app.py:"
            self.verification = VerificationState(collected=1)
            self.progress = Progress(max_turns=4)
            self.active_skills = []
            self.pending = None
            self.phase = 0
            self.patch_notice = self.batch_reads = self.collection_notice = ""

        def start(self):
            pass

        def close(self):
            pass

        def enter_phase(self, *args):
            pass

    monkeypatch.setattr(session, "Session", LocalSession)
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("value = 0\n")
    store = Store(tmp_path / "store")
    store.put("model", model(code_protocol="native"))
    store.put("project", validate_project({"id": "p", "name": "Blocker test", "root": str(root),
        "goal": "Update the value.", "max_calls": 4, "max_steps": 4, "review": False,
        "commands": "{python} -B -c \"import app\"", "model_preflight": False}, store.folder))
    requests = []
    blocker = "Зовнішня система недоступна — accès refusé."

    def transport(base, route, key, body, timeout):
        requests.append(body)
        payload = {"summary": "Blocked", "actions": [], "finish": True, "verify": False, "blocked": blocker}
        if invalid_matrix is not None and len(requests) == 1:
            payload = {"summary": "Invalid matrix", "finish": True, "requirements_matrix": invalid_matrix,
                       "actions": [{"type": "write", "path": "unexpected.py", "content": "value = 1\n"}]}
        return {"choices": [{"message": {"role": "assistant", "tool_calls": [{
            "id": f"call-{len(requests)}", "type": "function", "function": {
                "name": "submit_actions", "arguments": json.dumps(payload),
            },
        }]}}]}

    engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        run = engine.start("p")
        engine.thread.join(10)
        assert not engine.thread.is_alive()
        saved = store.get("run", run["id"])
        expected_events = ["model_blocker_bounced"]
        if invalid_matrix is not None:
            # The edit is applied although the optional matrix next to it is malformed; only the finish is refused.
            content = requests[1]["messages"][-1]["content"]
            feedback = json.JSONDecoder().raw_decode(content[content.index('{"ok": false'):])[0]
            assert feedback["error"] == "invalid_requirements_matrix" and feedback["recoverable"]
            if isinstance(invalid_matrix, list):
                assert f"Invalid requirement id {invalid_matrix[0]['id']!r}; expected R1..R12" in feedback["message"]
            assert (Path(saved["work_dir"]) / "unexpected.py").read_text() == "value = 1\n"
            assert not (root / "unexpected.py").exists()
            expected_events[:0] = ["requirements_matrix_rejected", "patch_applied"]
        assert len(requests) == (2 if invalid_matrix is None else 3), (saved.get("error"), saved.get("traceback"))
        assert MODEL_BLOCKER_HOOK in requests[-1]["messages"][-1]["content"]
        assert [event["event"] for event in saved["repl_completion_events"]] == expected_events
        assert saved["status"] == "failed" and saved["termination_kind"] == "model_blocker"
        assert saved["error"] == "Model reported a blocker: " + blocker
        assert saved["error_type"] == "ModelBlocker" and saved["traceback"] is None
    finally:
        engine.close()
        store.close()


def test_two_spec_smoke_rejections_then_empty_batch_still_allow_recovery(tmp_path, monkeypatch):
    from router import engine as engine_mod
    from router.providers import Router
    from router.repl import session
    from router.repl.hooks import CompletionLoop
    from router.repl.pytest_digest import TestDigest
    from router.store import Store
    from tests.test_router import model

    class LocalSession(session.Session):
        maybe_compact = None

        def __init__(self, workspace, run_dir, *args):
            self.workspace = workspace
            self.blobs = BlobStore(run_dir / "blobs.db")
            self.history = ToolHistory()
            self.repository_ast_index = "app.py:"
            digest = TestDigest(session.repl_revision(workspace), "all", 24, 0, 0, 0, 0.1)
            self.verification = VerificationState(collected=24, digest=digest)
            self.completion_loop = CompletionLoop()
            self.progress = Progress(max_turns=8)
            self.active_skills = []
            self.pending = None
            self.phase = 0
            self.patch_notice = self.batch_reads = self.collection_notice = ""

        def start(self):
            pass

        def close(self):
            pass

        def enter_phase(self, *args):
            pass

    monkeypatch.setattr(session, "Session", LocalSession)
    monkeypatch.setattr(engine_mod, "run_checks", lambda *args, **kwargs: (True, "24 passed"))
    monkeypatch.setenv("LOWFORGE_REPL_IMAGE", "test-repl")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("value = 0\n")
    store = Store(tmp_path / "store")
    store.put("model", model(code_protocol="native"))
    store.put("project", engine_mod.validate_project({
        "id": "p", "name": "Spec smoke recovery", "root": str(repo), "goal": "Check the value.",
        "max_calls": 8, "max_steps": 8, "review": False, "model_preflight": False,
        "commands": "{python} -m pytest -q",
    }, store.folder))
    requirements = [
        {"id": "R1", "clause": "check a typical case", "symbol": "app.value", "expected_outcome": "zero"},
        {"id": "R2", "clause": "check an edge case", "symbol": "app.value", "expected_outcome": "int"},
    ]
    replies = [{"verify": True, "requirements_matrix": requirements}, {"verify": True},
               {"finish": True}, {"finish": True}, {}, {"blocked": "test stop"}, {"blocked": "test stop"}]
    requests = []

    def transport(base, route, key, body, timeout):
        payload = {"summary": "Check", "actions": [], **replies[len(requests)]}
        requests.append(body)
        return {"choices": [{"message": {"role": "assistant", "tool_calls": [{
            "id": f"call-{len(requests)}", "type": "function",
            "function": {"name": "submit_actions", "arguments": json.dumps(payload)},
        }]}}]}

    engine = engine_mod.Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
    try:
        run = engine.start("p")
        engine.thread.join(10)
        assert not engine.thread.is_alive()
        saved = store.get("run", run["id"])
        assert len(requests) == 7, (saved.get("error"), saved.get("traceback"))
        for index in (3, 4, 5):
            feedback = requests[index]["messages"][-1]["content"]
            assert "submit_actions" in feedback and "write action" in feedback
            assert ".lowforge/spec_smoke_test.py" in feedback and "verify=true" in feedback
        assert "Action failed:" in requests[5]["messages"][-1]["content"]
        assert saved["termination_kind"] == "model_blocker"
    finally:
        engine.close()
        store.close()


def test_prompt_symbol_check_uses_uncapped_production_ast(tmp_path):
    from router.repl.repo_index import unmatched_prompt_symbols

    (tmp_path / "a.py").write_text("\n".join(f"def filler_{i}(): pass" for i in range(400)))
    (tmp_path / "z.py").write_text(
        "class Base:\n    async def inherited_method(self): pass\n"
        "class Middle(Base): pass\nclass ExistingClass(Middle): pass\n"
        "def present_function(): pass\n")
    (tmp_path / "test_service.py").write_text("def only_in_tests(): pass\n")
    prompt = ("`ExistingClass.inherited_method(...)`, `inherited_method()`, `z.present_function`, "
              "`UnknownClass.missing_method`, `len(...)`, `test_helper(...)`, `pytest(...)`, "
              "`__private__()`, `for()`, and `only_in_tests()`.")
    assert unmatched_prompt_symbols(tmp_path, prompt) == ["only_in_tests"]
    more = " ".join(f"`missing_{i}()`" for i in range(10))
    assert unmatched_prompt_symbols(tmp_path, more) == [f"missing_{i}" for i in range(8)]


def test_advisory_false_positive_clears_after_clean_py_repl_check(tmp_path):
    from types import SimpleNamespace
    from router.repl.session import Session

    (tmp_path / "app.py").write_text("def current_value(): return 1\n")
    session = object.__new__(Session)
    session.behavioral_smoke_revision = None
    session.blobs = BlobStore(tmp_path / "blobs.db")
    session.phase = 0
    session.progress = Progress(max_turns=20)
    session.container = SimpleNamespace(request=lambda *args, **kwargs: {
        "status": "ok", "stdout": "", "blobs_created": [],
    })
    guard = LowCoverageGuard()
    values = dict(workspace_rev="current", changed_files=1, changed_lines=24,
                  total_tests_run=4, added_test_functions=0, tests_passed=True,
                  workspace_root=tmp_path, task_prompt="The old `retired_helper()` is no longer relevant.")
    assert "retired_helper" in guard.finish_message(**values, behavioral_smoke_passed=False)
    session.action({"_repl_tool": "py_repl", "_repl_args": {
        "code": "from app import current_value\nassert current_value() == 1",
    }}, "current")
    assert session.behavioral_smoke_revision == "current"
    assert guard.finish_message(**values, behavioral_smoke_passed=True) is None
    assert guard.intervention_count == 1 and not guard.pending_revisions


def test_contract_smoke_gate_skips_when_new_tests_or_behavioral_check_exist():
    guard = LowCoverageGuard()
    values = dict(workspace_rev="large", changed_files=3, changed_lines=40,
                  total_tests_run=24, added_test_functions=1, tests_passed=True,
                  behavioral_smoke_passed=False, changed_file_list=["a.py", "b.py", "c.py"],
                  repo_prod_files=4)
    assert guard.finish_message(**values) is None
    assert guard.finish_message(**{**values, "added_test_functions": 0,
                                   "behavioral_smoke_passed": True}) is None
    assert guard.finish_message(**{**values, "total_tests_run": 2, "added_test_functions": 1}) is None


def test_behavioral_check_before_patch_does_not_cover_new_revision():
    from router.repl.session import Session

    session = object.__new__(Session)
    session.behavioral_smoke_revision = "before-patch"
    session._reset_behavioral_smoke()
    assert session.behavioral_smoke_revision is None
    guard = LowCoverageGuard()
    assert guard.finish_message(workspace_rev="after-patch", changed_files=1, changed_lines=306,
                                total_tests_run=24, added_test_functions=0, tests_passed=True,
                                behavioral_smoke_passed=False,
                                changed_file_list=["ledgerflow/pricing.py"], repo_prod_files=20)


def test_clean_behavioral_check_on_latest_revision_allows_finish():
    guard = LowCoverageGuard()
    assert guard.finish_message(workspace_rev="latest", changed_files=1, changed_lines=306,
                                total_tests_run=24, added_test_functions=0, tests_passed=True,
                                behavioral_smoke_passed=True,
                                changed_file_list=["ledgerflow/pricing.py"], repo_prod_files=20) is None


def test_eight_line_edit_triggers_gate_in_multimodule_repo():
    guard = LowCoverageGuard()
    message = guard.finish_message(workspace_rev="ledgerflow", changed_files=1, changed_lines=8,
                                   total_tests_run=24, added_test_functions=0, tests_passed=True,
                                   behavioral_smoke_passed=False,
                                   changed_file_list=["ledgerflow/pricing.py"], repo_prod_files=20,
                                   task_prompt_chars=240)
    assert message is not None and "ledgerflow/pricing.py" in message


@pytest.mark.parametrize("files,lines,already_fired", [(1, 8, True), (5, 43, False)])
def test_native_finish_without_verify_reaches_contract_gate(files, lines, already_fired):
    from router.providers import json_object
    from router.repl.session import _behavioral_contract_check
    from router.repl.tool_registry import decode_tool_turn

    reply = {"tool_calls": [{"id": "finish", "function": {
        "name": "submit_actions",
        "arguments": '{"actions":[],"finish":true,"verify":false}',
    }}]}
    answer = decode_tool_turn(reply, json_object, native=True)
    assert answer["finish"] is True and answer["verify"] is False and answer["actions"] == []
    guard = LowCoverageGuard()
    inputs = dict(workspace_rev="verified", changed_files=files, changed_lines=lines,
                  total_tests_run=24, added_test_functions=0, tests_passed=True,
                  behavioral_smoke_passed=_behavioral_contract_check("print(price_order(items))"),
                  repo_prod_files=21, task_prompt_chars=7261)
    if already_fired:
        assert guard.finish_message(**inputs).startswith("[HARNESS HOOK]")
        assert "remains pending" in guard.finish_message(**inputs)
    else:
        assert guard.finish_message(**inputs).startswith("[HARNESS HOOK]")


def test_eight_line_edit_stays_fast_for_short_single_file_task():
    guard = LowCoverageGuard()
    assert guard.finish_message(workspace_rev="toy", changed_files=1, changed_lines=8,
                                total_tests_run=3, added_test_functions=0, tests_passed=True,
                                behavioral_smoke_passed=False, changed_file_list=["app.py"],
                                repo_prod_files=1, task_prompt_chars=599) is None


def test_contract_smoke_gate_limits_session_to_two_interventions():
    guard = LowCoverageGuard()
    common = dict(changed_files=1, changed_lines=8, total_tests_run=24,
                  added_test_functions=0, tests_passed=True, behavioral_smoke_passed=False,
                  repo_prod_files=20, task_prompt_chars=200)
    assert guard.finish_message(workspace_rev="rev1", **common)
    assert guard.finish_message(workspace_rev="rev2", **common)
    assert "two-intervention" in guard.finish_message(workspace_rev="rev3", **common)
    assert guard.intervention_count == 2 and guard.intervention_cap_reached


def test_phase_diff_metrics_are_cumulative_and_ignore_crlf_noise():
    from router.repl.session import _python_diff_metrics

    before = {"ledgerflow/pricing.py": "def price():\r\n    return 1\r\n",
              "tests/test_price.py": "def test_old():\r\n    assert True\r\n"}
    after = {"ledgerflow/pricing.py": "def price():\r\n    return 2\r\n",
             "ledgerflow/tax.py": "def tax():\r\n    return 0\r\n",
             "tests/test_price.py": "def test_old():\r\n    assert True\r\n\ndef test_new():\r\n    assert True\r\n"}
    files, lines, added_tests = _python_diff_metrics(before, after)
    assert files == ["ledgerflow/pricing.py", "ledgerflow/tax.py"]
    assert lines == 4
    assert added_tests == 1


def test_turn_one_outline_precedes_task_prompt_in_context():
    from router.engine import _with_first_turn_repo_outline

    class FirstTurn:
        repository_ast_index = "ledgerflow.service: class Service"
        history = type("History", (), {"has_entries": False})()

    payload = _with_first_turn_repo_outline({"goal": "TASK PROMPT", "files": []}, FirstTurn())
    encoded = json.dumps(payload)
    assert encoded.index("repository_ast_index") < encoded.index("TASK PROMPT")


def test_host_repo_ast_index_is_deterministic_bounded_and_excludes_tests(tmp_path: Path):
    from router.repl.repo_index import build_repo_ast_index

    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "service.py").write_text(
        "class Service:\n    def checkout(self, amount: int) -> str:\n        return str(amount)\n",
        encoding="utf-8")
    (tmp_path / "tests" / "test_service.py").write_text("def test_hidden(): pass\n", encoding="utf-8")
    first = build_repo_ast_index(tmp_path)
    second = build_repo_ast_index(tmp_path)
    assert first == second
    assert len(first) <= 4000
    assert "pkg/service.py" in first and "checkout(self, amount: int) -> str" in first
    assert "test_service.py" not in first and "test_hidden" not in first

    (tmp_path / "large.py").write_text(
        "\n".join(f"def function_{i}(value: int) -> int: return value" for i in range(500)),
        encoding="utf-8")
    capped = build_repo_ast_index(tmp_path)
    assert len(capped) <= 4000
    assert capped.endswith("[repository AST index truncated]")


def test_repl_prompt_prunes_unused_optional_sdk_docs():
    from router.engine import code_prompt

    prompt = code_prompt({}, repl=True, repl_capabilities={})
    assert "lf.lsp:" not in prompt and "lf.mcp:" not in prompt and "lf.skills:" not in prompt
    assert "Batch related source reads" in prompt
    assert "3–4 files per submit_actions call" in prompt
    assert "Never call pytest.main(...) or run pytest through subprocess" in prompt
    assert "Auto Fast Gate already passed" not in prompt  # it checks syntax only and never runs a test
    assert "lf.lsp:" in code_prompt({}, repl=True, repl_capabilities={"lsp": True})
    assert "lf.mcp:" in code_prompt({}, repl=True, repl_capabilities={"mcp": True})
    assert "lf.skills:" in code_prompt({}, repl=True, repl_capabilities={"skills": True})


def test_behavioral_smoke_classifier_rejects_pytest_and_file_reads():
    from router.repl.session import _behavioral_contract_check

    assert not _behavioral_contract_check("print(lf.test.run())")
    assert not _behavioral_contract_check("assert len(open('service.py').read()) > 0")
    assert not _behavioral_contract_check("assert os.listdir('.')")
    assert not _behavioral_contract_check("assert ast.parse(source)")
    assert not _behavioral_contract_check("assert lf.ast.outline('service.py')")
    assert not _behavioral_contract_check("assert hasattr(service, 'checkout'); service.checkout({})")
    assert _behavioral_contract_check("assert service.checkout({'sku': 'A'})['status'] == 'ok'")
    assert _behavioral_contract_check("result = service.checkout({'sku': 'A'}); assert result['status'] == 'ok'")
from router.repl.wire import encode, read_frame
from router.repl.tool_registry import ToolHistory, definitions
from router.providers import Router, validate_model


def test_blob_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "blobs.db"
    output = ("first\nmiddle\n" * 450) + "last"
    result = admit(output, BlobStore(path), kind="stdout", turn_id="turn-1")
    assert result.blob_id == "b01"
    assert len(result.text) < 4000
    reopened = BlobStore(path)
    assert reopened.list()[0]["char_len"] == len(output)
    assert reopened.slice("b01", 901, 901) == "last"
    assert reopened.grep("b01", "^last$", ctx=0)[0]["line"] == 901


def test_pytest_digest_and_revision_gate(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_example.py").write_text(
        "def bad():\n    assert False\n\ndef test_one():\n    bad()\n\n"
        "def test_two():\n    bad()\n\ndef test_three():\n    assert True\n",
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    blobs = BlobStore(run_dir / "blobs.db")
    tools = PytestTools(work, run_dir, blobs)
    tools.revision = "a"
    state = VerificationState(collected=tools.collect())
    assert state.collected == 3
    state.digest = tools.run()
    assert (state.digest.passed, state.digest.failed, state.digest.errors) == (1, 2, 0)
    assert len(state.digest.failure_groups) == 1
    assert state.digest.failure_groups[0].count == 2
    assert state.finish_blocker("a")
    assert blobs.list()[0]["kind"] == "pytest"
    (work / "test_example.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    tools.revision = "b"
    state.digest = tools.run()
    assert state.finish_blocker("a")
    assert state.finish_blocker("b") is None


def test_progress_after_ingress(tmp_path: Path) -> None:
    progress = Progress(max_turns=8)
    for _ in range(5):
        progress.turn(repl=True)
    text = admit("x" * 5000, BlobStore(tmp_path / "blobs.db"), kind="stdout", turn_id="t").text
    notice = progress.append_to(text)
    assert notice.startswith(text)
    assert notice.count("[HARNESS HOOK]") == 2
    progress.patch_applied()
    progress.turn(repl=True)
    assert any("unverified edits" in item for item in progress.notices())
    for index in range(3):
        if index:
            progress.patch_applied()
        progress.test_completed(2, frozenset({"same"}))
    assert any("three patch cycles" in item for item in progress.notices())


def test_ast_and_skill_paths(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_text("import abc\ndef run():\n    return target()\n", encoding="utf-8")
    (tmp_path / "review.md").write_text("---\nname: Review\ndescription: Inspect edits\n---\n# Review", encoding="utf-8")
    ast = AstTools(tmp_path)
    assert ast.symbol("run")[0]["path"] == "example.py"
    assert ast.imports("example.py")[0]["statement"] == "import abc"
    assert ast.callers("target")[0]["caller"] == "run"
    assert Skills(tmp_path).list() == [{"name": "review", "summary": "Inspect edits"}]
    with pytest.raises(ValueError):
        Skills(tmp_path).load("../review")
    with pytest.raises(ValueError):
        ast.outline("../example.py")


def test_wire_frames() -> None:
    from io import BytesIO

    assert read_frame(BytesIO(encode({"req_id": "one"}))) == {"req_id": "one"}
    with pytest.raises(ValueError):
        read_frame(BytesIO(b'{"req_id":"one"}'))
    suite = {"passed_nodeids": [f"tests.test_version.TestVersion::test_comparison[1.0.dev{i}-1.0a{i}-lt]" for i in range(100_000)]}
    assert read_frame(BytesIO(encode(suite))) == suite


@pytest.mark.parametrize("protocol", ["text", "native", "auto"])
def test_router_repl_history_preserves_wire_prefix(protocol: str) -> None:
    requests = []
    args = {"code": "x = 23"}

    def transport(base, route, key, body, timeout):
        requests.append(body)
        if protocol != "text":
            message = {"content": None, "tool_calls": [
                {"id": "call-1", "type": "function",
                 "function": {"name": "py_repl", "arguments": json.dumps(args)}},
            ]}
        else:
            message = {"content": json.dumps({"tool": "py_repl", "arguments": args})}
        return {"choices": [{"message": message, "finish_reason": "stop"}]}

    model = validate_model({"name": "test provider", "model": "test",
                            "base": "http://127.0.0.1:9876/v1", "role": "code",
                            "response_protocol": protocol,
                            "reasoning_effort": "low" if protocol != "text" else "none"})
    model["id"] = "fake-1"
    router = Router([model], Event(), lambda message: None, transport=transport)
    history = ToolHistory()
    result, _ = router.complete("code", "system", lambda profile: "goal", tool_history=history)
    assert result["_repl_tool"] == "py_repl"
    assert result["_repl_args"]["code"] == "x = 23"
    messages, assistant, native, responses = result["_tool_exchange"]
    history.commit(messages, assistant, "bounded result\n[HARNESS HOOK] notice", native=native, responses=responses)
    router.complete("code", "system", lambda profile: "unused", tool_history=history)
    assert requests[1]["messages"][:2] == requests[0]["messages"]
    assert requests[1]["reasoning_effort"] == ("low" if protocol != "text" else "none")
    assert requests[1]["messages"][-1]["content"].endswith("[HARNESS HOOK] notice")
    if protocol != "text":
        schema = [tool["function"] for tool in requests[1]["tools"]]
        assert [tool["name"] for tool in schema] == ["read_files", "submit_actions", "py_repl", "py_poll"]
        assert "Primary tool" in schema[0]["description"] and "32,000" in schema[0]["description"]
        assert "behavioral assert" in schema[2]["description"] and "NEVER print" in schema[2]["description"]
        assert requests[1]["messages"][-1]["tool_call_id"] == "call-1"
        system = requests[0]["messages"][0]["content"]
        assert "submit_actions" in system
        assert '{"tool":' not in system and "JSON object per turn" not in system
        assert "response_format" not in requests[0]
    else:
        assert requests[0]["response_format"] == {"type": "json_object"}
    assert len(definitions()) == 3


def test_read_files_bypasses_repl_and_preserves_complete_sources(tmp_path):
    from router.repl.session import Session
    from router.repl.tool_registry import transport_instructions

    session = object.__new__(Session)
    session.workspace = tmp_path
    for name in ("a.py", "b.py", "c.py"):
        (tmp_path / name).write_text("# " + "x" * 9990 + "\nlast = 1\n")
    answer = {"_repl_tool": "read_files", "_repl_args": {"paths": ["a.py", "b.py", "c.py"]}}
    output = session.action(answer, "revision")
    assert 30_000 < len(output) <= 32_000
    assert output.count("2|last = 1") == 3
    (tmp_path / "d.py").write_text("# " + "y" * 2200)
    answer["_repl_args"]["paths"].append("d.py")
    output = session.action(answer, "revision")
    assert "omitted_due_to_budget: ['d.py']" in output and "yyyy" not in output
    answer["_repl_args"]["paths"] = ["../outside.py"]
    assert session.action(answer, "revision").startswith("read_files rejected:")
    assert "read_files" in transport_instructions(True)
    assert "read_files" not in transport_instructions(False)


def test_read_files_reports_exact_continuation(tmp_path):
    from router.repl.source_reader import read_files

    (tmp_path / "large.py").write_text(("a" * 999 + "\n") * 40)
    output = read_files(tmp_path, ["large.py"])
    assert len(output) <= 32_000
    assert "31|" in output and "32|" not in output
    assert "start_line=32, end_line=40" in output
    assert "40|" in read_files(tmp_path, ["large.py"], 32, 40)


@pytest.mark.parametrize("code,reading", [
    ("print(open('pricing.py').read())", True),
    ("print(Path('pricing.py').read_text())", True),
    ("print('debug' * 1200)", False),
])
def test_py_repl_stdout_offload_redirects_only_file_reads(tmp_path, code, reading):
    from types import SimpleNamespace
    from router.repl.session import Session

    session = object.__new__(Session)
    session.blobs = BlobStore(tmp_path / "blobs.db")
    session.phase = 0
    session.progress = Progress(max_turns=20)
    admitted = admit("x" * 6000, session.blobs, kind="stdout", turn_id="test")
    session.container = SimpleNamespace(request=lambda *args, **kwargs: {
        "status": "ok", "stdout": admitted.text, "blobs_created": [admitted.blob_id],
    })
    output = session.action({"_repl_tool": "py_repl", "_repl_args": {"code": code}}, "rev")
    assert ("[HARNESS HOOK] py_repl stdout was truncated (6000 chars" in output) is reading
    assert ("Call read_files(paths=[...])" in output) is reading
    assert ("Inspect with lf.blobs.grep" in output) is not reading
    assert session.last_output_metrics["stdout_offloaded"] is True


def test_py_repl_bootstraps_imports_and_returns_exception_with_stderr(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from router.repl import lf_repl_daemon
    from router.repl.session import Session

    for parent, name in ((tmp_path, "workspace_pkg"), (tmp_path / "src", "source_layout_pkg")):
        package = parent / name
        package.mkdir(parents=True)
        (package / "mod.py").write_text("def fn(): return 42\n")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.delitem(sys.modules, "lf", raising=False)
    # Disable the POSIX timer for this synchronous, cross-platform unit test.
    monkeypatch.setattr(lf_repl_daemon, "signal", SimpleNamespace(
        SIGALRM=0, ITIMER_REAL=0, signal=lambda *args: None, setitimer=lambda *args: None))
    daemon = lf_repl_daemon.Daemon(tmp_path, tmp_path, tmp_path / "run", tmp_path / "host.sock")
    session = object.__new__(Session)
    session.blobs = daemon.blobs
    session.phase = 0
    session.progress = Progress(max_turns=4)
    session.container = SimpleNamespace(request=lambda op, **args: daemon.run_job(
        lf_repl_daemon.Job({"op": op, **args})))

    def execute(code):
        return json.loads(session.action({"_repl_tool": "py_repl", "_repl_args": {"code": code}}, "rev"))

    try:
        result = execute("from workspace_pkg.mod import fn\nfrom source_layout_pkg.mod import fn as src_fn\n"
                         "sdk = lf\nimport lf\nprint(fn(), src_fn(), lf is sdk, callable(lf.test.run))")
        assert result["stdout"] == "42 42 True True\n"
        assert sys.path[:2] == [str(tmp_path.resolve()), str(tmp_path.resolve() / "src")]
        result = execute("import sys\nprint('diagnostic', file=sys.stderr)\nimport absent_workspace_module")
        assert result["status"] == "error" and result["stderr"] == "diagnostic\n"
        assert result["error"]["type"] == "ModuleNotFoundError"
        assert "No module named 'absent_workspace_module'" in result["error"]["tb"]
        assert session.last_output_metrics["stdout_chars"] == 0
        assert session.last_output_metrics["repl_error"] == result["error"]
        assert session.last_output_metrics["repl_stderr"] == result["stderr"]
    finally:
        for name in ("lf", "workspace_pkg", "workspace_pkg.mod", "source_layout_pkg", "source_layout_pkg.mod"):
            sys.modules.pop(name, None)


@pytest.mark.parametrize("src_layout", [False, True], ids=["regular-package", "src-namespace-package"])
def test_py_repl_refreshes_workspace_imports_and_globals_only_after_revision_change(tmp_path, monkeypatch, src_layout):
    from types import SimpleNamespace
    from router.repl import lf_repl_daemon

    workspace = tmp_path / "workspace"
    package = (workspace / "src" if src_layout else workspace) / "revision_fixture_pkg"
    package.mkdir(parents=True)
    if not src_layout:
        (package / "__init__.py").write_text("")
    module = package / "mod.py"
    module.write_text("def a(): return 1\n")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.delitem(sys.modules, "lf", raising=False)
    monkeypatch.setattr(lf_repl_daemon, "signal", SimpleNamespace(
        SIGALRM=0, ITIMER_REAL=0, signal=lambda *args: None, setitimer=lambda *args: None))
    daemon = lf_repl_daemon.Daemon(workspace, tmp_path, tmp_path / "run", tmp_path / "host.sock")

    def execute(revision, code):
        result = daemon.run_job(lf_repl_daemon.Job({"op": "exec", "workspace_rev": revision, "code": code}))
        assert result["status"] == "ok", result["error"]

    try:
        execute("first", "from revision_fixture_pkg.mod import a\nsaved = a()")
        old_package = sys.modules["revision_fixture_pkg"]
        old_module = sys.modules["revision_fixture_pkg.mod"]
        execute("first", "assert saved == 1 and a() == 1")
        assert sys.modules["revision_fixture_pkg.mod"] is old_module

        module.write_text("def a(): return 10\ndef b(): return 42\n")
        execute("patched", "from revision_fixture_pkg.mod import b\nassert b() == 42\n"
                           "assert 'saved' not in globals() and 'a' not in globals()\n"
                           "import lf\nassert callable(lf.test.run)\nsaved_after_patch = b()")
        assert sys.modules["lf"] is daemon.sdk
        assert sys.modules["revision_fixture_pkg"] is not old_package
        assert sys.modules["revision_fixture_pkg.mod"] is not old_module
        execute("patched", "assert saved_after_patch == 42")
    finally:
        for name in ("lf", "revision_fixture_pkg", "revision_fixture_pkg.mod"):
            sys.modules.pop(name, None)


def test_repl_retry_guidance_matches_transport() -> None:
    from router.engine import code_prompt
    from router.repl.tool_registry import retry_guidance

    for native in (False, True):
        prompt = code_prompt({}, repl=True) + retry_guidance(native)
        assert '"type":"read"' not in prompt and "bounded read action" not in prompt
        assert ('{"tool":"py_repl"' in prompt) is not native
        assert ("submit_actions" in retry_guidance(native)) is native
    history = ToolHistory()
    first = history.request("system", "task")
    history.commit(first, {"content": "reply"}, "tool result", native=False, responses=False)
    before = history.request("", "")
    history.retry(retry_guidance(False))
    assert history.request("", "")[:-1] == before


def test_adjacent_read_only_repl_executes_only_first_and_marks_hook() -> None:
    from router.providers import json_object
    from router.repl.tool_registry import decode_tool_turn, RECOVERY_HOOK

    first = json.dumps({"tool":"py_repl", "arguments":{"code":"print(open('ranges.py').read())"}})
    second = json.dumps({"tool":"py_repl", "arguments":{"code":"print(lf.skills.list())"}})
    answer = decode_tool_turn({"content":first+"\n"+second}, json_object, native=False)
    assert answer["_repl_args"]["code"] == "print(open('ranges.py').read())"
    assert answer["_repl_content"] == first
    assert answer["_repl_recovery"] == RECOVERY_HOOK
    poll = json.dumps({"tool":"py_poll", "arguments":{"job_id":"a"*32}})
    assert decode_tool_turn({"content":poll+second},json_object,native=False)["_repl_tool"] == "py_poll"


@pytest.mark.parametrize("reply", [
    {"tool":"py_repl","arguments":{"code":"open('ranges.py','w').write('bad')"}},
    {"tool":"py_repl","arguments":{"code":"lf.mcp.call('write')"}},
    {"tool":"py_repl","arguments":{"code":"print(open('../secret').read())"}},
    {"tool":"py_poll","arguments":{"job_id":"a"*32,"cancel":True}},
    {"actions":[{"type":"edit","path":"ranges.py","old":"a","new":"b"}],"finish":False},
])
def test_adjacent_mutating_or_ambiguous_repl_rejected(reply: dict) -> None:
    from router.providers import json_object
    from router.repl.tool_registry import decode_tool_turn

    read = json.dumps({"tool":"py_repl","arguments":{"code":"print(lf.skills.list())"}})
    mutation = json.dumps(reply)
    for content in (read+mutation, mutation+read):
        with pytest.raises(ValueError, match="Ambiguous or mutating"):
            decode_tool_turn({"content":content},json_object,native=False)


def test_native_plain_and_explicit_empty_batch_can_request_completion() -> None:
    from router.providers import json_object
    from router.repl.tool_registry import decode_tool_turn

    plain = {"role":"assistant", "content":"Done. Tests passed."}
    answer = decode_tool_turn(plain, json_object, native=True)
    assert answer["_repl_plain"] and answer["finish"] and answer["actions"] == []
    history = ToolHistory()
    before = history.request("system", "task")
    history.commit(before, plain, "Phase Done Guard: verification required.", native=True, responses=False)
    assert history.request("", "")[-2:] == [plain, {"role":"user", "content":"Phase Done Guard: verification required."}]
    explicit = decode_tool_turn({"tool_calls":[{"id":"finish", "function":{
        "name":"submit_actions", "arguments":'{"summary":"Done","actions":[],"finish":true}'}}]},json_object,native=True)
    assert explicit["finish"] and explicit["actions"] == []
    assert decode_tool_turn({"content":" "}, json_object, native=True) == {"_repl_empty":True}


def test_completion_loop_autoverifies_once_and_stops_repetition() -> None:
    from router.repl.hooks import CompletionLoop

    loop = CompletionLoop()
    loop.sync("patch-a", None)
    assert [loop.observe("guard","missing",missing_verification=True) for _ in range(3)] == [
        "continue","continue","verify"]
    loop.host_attempted = True
    assert loop.observe("guard","missing",missing_verification=True) == "continue"
    assert loop.observe("guard","missing",missing_verification=True) == "loop_detected"
    loop.sync("patch-a", ("patch-a","all",2,0,0))
    assert loop.host_attempted and loop.stalled == 0
    assert [loop.observe("empty") for _ in range(5)][-1] == "loop_detected"
    loop.sync("patch-b", None)
    assert not loop.host_attempted
    assert [loop.observe("tool","same args") for _ in range(6)][-1] == "loop_detected"


def test_workspace_revision_ignores_pytest_cache_and_pyc(tmp_path: Path) -> None:
    from router.verification import fingerprint
    from router.workspace import files

    (tmp_path/"app.py").write_text("x = 1\n")
    revision = fingerprint(files(tmp_path))
    for name in (".pytest_cache", "__pycache__", "pytest-cache-files-a"):
        (tmp_path/name).mkdir()
        (tmp_path/name/"artifact").write_text("noise")
    (tmp_path/"app.pyc").write_bytes(b"compiled")
    assert fingerprint(files(tmp_path)) == revision
    (tmp_path/"app.py").write_text("x = 2\n")
    assert fingerprint(files(tmp_path)) != revision


@pytest.mark.skipif(os.name != "posix" or not hasattr(socket, "AF_UNIX"), reason="requires POSIX signals and Unix sockets")
def test_live_daemon_namespace_timeout_and_cancel(tmp_path: Path) -> None:
    from router.repl.client import ReplClient

    sock = tmp_path / "repl.sock"
    command = [sys.executable, "-m", "router.repl.lf_repl_daemon",
               "--workspace", str(tmp_path), "--skills", str(tmp_path),
               "--run-dir", str(tmp_path / "run"), "--socket", str(sock)]
    child = subprocess.Popen(command)
    try:
        client = ReplClient(sock)
        for _ in range(100):
            try:
                assert client.request("ping")["status"] == "ok"
                break
            except OSError:
                if child.poll() is not None:
                    raise RuntimeError("REPL process exited")
                time.sleep(0.05)
        else:
            raise AssertionError("REPL socket did not become ready")
        assert client.request("exec", code="value = 42")["status"] == "ok"
        assert client.request("exec", code="value")["stdout"] == "42\n"
        assert client.request("exec", code="while True: pass", timeout_sec=1)["status"] == "timeout"
        job = client.request("exec", code="while True: pass", background=True)
        assert client.request("exec", code="1", timeout_sec=1)["error"]["type"] == "ReplBusy"
        client.request("cancel", job_id=job["job_id"])
        assert client.request("poll", job_id=job["job_id"])["error"]["type"] == "ExecutionCancelled"
        big = client.request("exec", code="print('a' * 5000)")
        blob = big["blobs_created"][0]
        assert blob in client.request("exec", code="lf.blobs.list()")["stdout"]
        (tmp_path / "test_background.py").write_text("def test_value():\n    assert 42 == 42\n", encoding="utf-8")
        start = client.request("exec", code="print(lf.test.start())", workspace_rev="r2")
        assert start["stdout"].strip() in client.request("poll", job_id=start["job_id"] or "f" * 32)["error"]["message"]
        digest = client.request("poll", job_id=start["stdout"].strip())
        assert digest["test_digests"][0]["workspace_rev"] == "r2"
        assert digest["test_digests"][0]["passed"] == 1
    finally:
        child.terminate()
        child.wait(timeout=5)
