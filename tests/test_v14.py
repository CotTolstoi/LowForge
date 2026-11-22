"""v1.4 regressions use synthetic unit fixtures only; no calibration tasks."""
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest

from router.engine import has_current_test_evidence
from router.protocol import decode_answer
from router.providers import ProviderError, Router, json_object, validate_model
from router.verification import Verification, fingerprint, task_editable_tests
from router.workspace import files


class OutputRecoveryTests(unittest.TestCase):
    def router(self, chunks, limit=10):
        self.requests=[]
        def transport(base,route,key,body,timeout):
            self.requests.append(body)
            text,reason=chunks[min(len(self.requests)-1,len(chunks)-1)]
            return {'choices':[{'message':{'content':text},'finish_reason':reason}],
                    'usage':{'prompt_tokens':3,'completion_tokens':5}}
        profile=validate_model({'id':'unit','name':'unit','model':'unit',
            'base':'http://127.0.0.1:1/v1','roles':['code'],'response_protocol':'text'})
        router=Router([profile],threading.Event(),lambda _:None,transport)
        router.limit=limit
        return router

    def test_length_continues_json_without_applying_partial_code(self):
        router=self.router([('{"actions":[{"type":"write","path":"a.py","content":"x = ', 'length'),
                            ('2\\n"}],"finish":true}', 'stop')])
        answer,_=router.complete('code','Contract',lambda _:'Synthetic task',one_shot=True)
        self.assertEqual(answer['actions'][0]['content'],'x = 2\n')
        self.assertEqual(router.calls,2)
        self.assertEqual(router.usage['output_tokens'],10)
        self.assertEqual(self.requests[1]['messages'][-2],{'role':'assistant',
            'content':'{"actions":[{"type":"write","path":"a.py","content":"x = '})
        self.assertEqual(router.metrics['requests'][1]['continuation_of'],1)

    def test_plain_file_blocks_are_accepted_in_regular_mode(self):
        answer=decode_answer('FILE: a.py\n```python\ntext = "a\\b"\n```\nFINISH: true\n',json_object)
        self.assertEqual(answer['actions'][0]['content'],'text = "a\\b"\n')

    def test_file_fence_can_span_length_boundary(self):
        router=self.router([('FILE: a.py\n```python\nx = ', 'length'),('3\n```\nFINISH: true\n','stop')])
        answer,_=router.complete('code','Contract',lambda _:'Synthetic task')
        self.assertEqual(answer['actions'][0]['content'],'x = 3\n')

    def test_incomplete_blocks_never_become_partial_file_actions(self):
        with self.assertRaises(ValueError):decode_answer('FILE: a.py\n```python\nx = ',json_object)

    def test_continuation_cannot_exceed_total_call_budget(self):
        router=self.router([('{"actions":[','length')],limit=1)
        with self.assertRaises(ProviderError):router.complete('code','Contract',lambda _:'Synthetic task')
        self.assertEqual(router.calls,1)

    def test_at_most_two_continuations_are_requested(self):
        router=self.router([('x','length')])
        with self.assertRaises(ProviderError):router.complete('code','Contract',lambda _:'Synthetic task',one_shot=True)
        self.assertEqual(router.calls,3)
        self.assertEqual(len(self.requests),3)


class TestEditPermissionTests(unittest.TestCase):
    def test_task_directive_allows_only_named_existing_test(self):
        paths={'tests/test_math.py':'a','tests/test_other.py':'b','math.py':'c'}
        goal='Update test `tests/test_math.py` to exercise the new behavior.'
        verifier=Verification(SimpleNamespace(before=paths),{'commands':'','goal':goal},
                              threading.Event(),lambda _:None)
        verifier.guard_actions([{'type':'write','path':'tests/test_math.py'}])
        with self.assertRaises(ValueError):
            verifier.guard_actions([{'type':'write','path':'tests/test_other.py'}])

    def test_explicit_existing_tests_directive_is_supported(self):
        self.assertEqual(task_editable_tests('Update existing tests without changing production interfaces.',
            {'test_math.py':'a','math.py':'b'}),['test_math.py'])

    def test_no_permission_from_negation_or_incidental_mention(self):
        for goal in ("Don't update existing tests.",'Do not modify existing tests.','Read existing tests and fix the code.',
                     'Never change tests.','Не змінюй наявні тести.'):
            self.assertEqual(task_editable_tests(goal,{'test_math.py':'a'}),[])


class CompletionEvidenceTests(unittest.TestCase):
    def test_no_diff_compile_check_cannot_grant_verified(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'a.py').write_text('x=1\n')
            signature=fingerprint(files(root))
            verifier=SimpleNamespace(latest={'fast':{'test_runner':False,'status':'passed','signature':signature}})
            self.assertFalse(has_current_test_evidence(verifier,SimpleNamespace(work=root)))
            verifier.latest['behavior']={'test_runner':True,'status':'passed','signature':signature}
            self.assertTrue(has_current_test_evidence(verifier,SimpleNamespace(work=root)))
            (root/'a.py').write_text('x=2\n')
            self.assertFalse(has_current_test_evidence(verifier,SimpleNamespace(work=root)))


if __name__=='__main__':unittest.main()
