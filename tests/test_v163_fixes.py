import json
from unittest.mock import patch

from benchmarks.run_lowforge import run
from router.engine import Engine, REPL_CODE_PROMPT
from router.providers import Router
from router.repl.pytest_digest import TestDigest
from router.schemas import tool_surface_digest
from tests.test_router import Base, completion


def test_test_digest_not_collected_by_pytest():
    assert TestDigest.__test__ is False


def test_repl_code_prompt_guides_incremental_multiphase_batches():
    assert "multi-phase or >4-file tasks" in REPL_CODE_PROMPT
    assert "keep reasoning concise" in REPL_CODE_PROMPT
    assert tool_surface_digest() == "3f12979f8b021699b695662076283d2a5087690dcaeea188a28edf4111fe0bb9"


class RunLowforgeCompletionEventsTests(Base):
    def test_run_lowforge_exports_repl_completion_events_and_preserves_schema(self):
        self.write('task.md', 'Set value to 1 without changing tests.\n')
        self.write('tests/test_value.py', 'import unittest,app\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self):self.assertEqual(app.value,1)\n')

        cases = [
            (
                'with_events',
                [
                    {'event': 'patch_applied', 'call': 1, 'current_workspace_rev': 'rev1', 'last_verified_rev': None},
                    {'event': 'diff_audit_completed', 'call': 2, 'blockers': 0, 'notes': 0},
                ],
            ),
            ('without_events', None),
        ]
        for label, injected_events in cases:
            with self.subTest(case=label):
                self.write('app.py', 'value = 0\n')
                answer = {
                    'summary': 'Set value',
                    'actions': [{'type': 'edit', 'path': 'app.py', 'old': 'value = 0', 'new': 'value = 1'}],
                    'verify': True,
                    'finish': True,
                }

                def transport(base, route, key, body, timeout):
                    return completion(answer)

                def checker(root, commands, timeout, stop, log, **kwargs):
                    return True, 'Ran 1 test\nOK\n'

                class EventInjectingEngine(Engine):
                    def start(self, project_id):
                        rec = super().start(project_id)
                        if self.thread:
                            self.thread.join(10)
                        if injected_events is not None:
                            stored = self.store.get('run', rec['id'])
                            stored['repl_completion_events'] = list(injected_events)
                            self.store.put('run', stored)
                        return rec

                def factory(store, **kwargs):
                    return EventInjectingEngine(
                        store,
                        lambda models, stop, log, keys: Router(models, stop, log, transport),
                        checker=checker,
                        **kwargs,
                    )

                with patch('benchmarks.run_lowforge.Engine', factory), \
                        patch('router.verification.run_checks', checker):
                    result = run(
                        'py-bugfix', self.root, 'http://127.0.0.1:1', 'fixture',
                        max_calls=1, max_steps=1, planner=False, fast_path=True,
                        model_options={'api_protocol': 'chat_completions', 'stream': False},
                    )
                self.assertEqual(result['schema_version'], 1)
                self.assertEqual(result['status'], 'complete', result.get('output_tail'))
                expected = injected_events if injected_events is not None else []
                self.assertEqual(result['repl_completion_events'], expected)
