from pathlib import Path
import tempfile
import threading
import unittest

from router.engine import Engine, code_prompt, validate_project
from router.protocol import decode_fast_path
from router.providers import json_object


class FakeStore:
    def __init__(self, folder):
        self.folder=Path(folder)
        self.saved=None
        self.logs=[]
    def recover(self): pass
    def put(self, kind, value):
        self.saved=value
    def log(self, run_id, message):
        self.logs.append(message)


class FakeRouter:
    def __init__(self, answer):
        self.answer=answer
        self.calls=0
        self.limit=30
        self.usage={}
        self.metrics={'requests':[],'retries':0,'roles':{},'models':{},'quality':{},'routing':{'decisions':[]}}
        self.models=[]
    def configure_adaptive(self, *_): pass
    def has_role(self, _): return False
    def complete(self, role, prompt, context, attempt=1, one_shot=False):
        if role!='code':raise AssertionError('Fast path made an unexpected role call')
        if not one_shot:raise AssertionError('Fast path did not disable internal retries')
        self.calls+=1
        return self.answer,'fake-model'
    def record_quality(self, *_): pass


class FastPathTests(unittest.TestCase):
    def make_project(self, base, fast=True, with_behavior_spec=True):
        root=Path(base)/'project';root.mkdir()
        (root/'calc.py').write_text('def double(value): return value\n',encoding='utf-8')
        data={
            'name':'fast-path-unit', 'goal':'Implement the requested behavior.',
            'root':str(root), 'commands':'{python} -m compileall -q .',
            'fast_path':fast, 'check_timeout':15,
            'criteria':'double returns twice the input',
        }
        if with_behavior_spec:
            data['behavioral_test_specs']=[{'id':'double-basic','requirement_ids':['R1'],
                'module':'calc','symbol':'double','cases':[{'args':[3],'expected':6}]}]
        folder=Path(base)/'router-data'
        return root,folder,validate_project(data,folder)

    def execute(self, answer, with_behavior_spec=True):
        temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        root,folder,project=self.make_project(temp.name,with_behavior_spec=with_behavior_spec)
        store=FakeStore(folder)
        fake_router=FakeRouter(answer)
        engine=Engine(store,router_factory=lambda *args,**kwargs:fake_router)
        run={'id':'a'*32,'project_config':project,'status':'queued','created':1,
             'queued_at':1,'step':0,'next_step':1,'calls':0,'changed':[],
             'report':'','error':'','plan':[]}
        engine._execute(run,[],threading.Event())
        return run,fake_router,root

    def test_fast_path_profile_is_explicit_and_disallows_extra_model_calls(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as base:
            _,_,project=self.make_project(base)
            self.assertTrue(project['fast_path'])
            self.assertIn('One-shot fast-path experiment',code_prompt(project))
            data={'name':'invalid','goal':'x','root':str(Path(base)/'other'),
                  'commands':'{python} -m unittest discover -s tests -v',
                  'fast_path':True,'model_preflight':True}
            with self.assertRaises(ValueError):
                validate_project(data,Path(base)/'data')

    def test_plain_file_blocks_decode_without_json_escaping(self):
        answer=decode_fast_path('SUMMARY: double numbers\nFILE: calc.py\n```python\ndef double(x): return x * 2\n```\nFINISH: true\n',json_object)
        self.assertTrue(answer['finish'])
        self.assertEqual(answer['summary'],'double numbers')
        self.assertEqual(answer['actions'][0]['path'],'calc.py')
        self.assertEqual(answer['actions'][0]['content'],'def double(x): return x * 2\n')

    def test_fast_path_parser_falls_back_to_ordinary_json_contract(self):
        answer=decode_fast_path('{"summary":"JSON fallback","actions":[{"type":"write","path":"calc.py","content":"def double(x): return x * 2\\n"}],"finish":true}',json_object)
        self.assertEqual(answer['summary'],'JSON fallback')
        self.assertEqual(answer['actions'][0]['type'],'write')

    def test_first_response_is_verified_without_a_repair_request(self):
        answer={'summary':'patch','actions':[{'type':'write','path':'calc.py',
                 'content':'def double(value): return value * 2\n'}],
                'finish':False,'verify':False}
        run,router,root=self.execute(answer)
        self.assertEqual(router.calls,1)
        self.assertEqual(run['fast_path_response_count'],1)
        self.assertEqual(run['fast_path_outcome'],'first_patch_accepted')
        self.assertEqual(run['status'],'done')
        self.assertEqual((root/'calc.py').read_text(encoding='utf-8'),'def double(value): return value * 2\n')

    def test_missing_behavior_spec_publishes_once_as_unverified(self):
        answer={'summary':'patch','actions':[{'type':'write','path':'calc.py',
                 'content':'def double(value): return value * 2\n'}],
                'finish':False,'verify':False}
        run,router,root=self.execute(answer,with_behavior_spec=False)
        self.assertEqual(router.calls,1)
        self.assertEqual(run['status'],'done')
        self.assertEqual(run['verification_status'],'unverified')
        self.assertTrue(run['published_unverified'])
        self.assertEqual((root/'calc.py').read_text(encoding='utf-8'),'def double(value): return value * 2\n')

    def test_failed_first_patch_is_not_retried(self):
        answer={'summary':'bad patch','actions':[{'type':'write','path':'calc.py',
                 'content':'def double(value): return 0\n'}],
                'finish':False,'verify':False}
        run,router,root=self.execute(answer)
        self.assertEqual(router.calls,1)
        self.assertEqual(run['fast_path_outcome'],'first_patch_rejected_unverified')
        self.assertEqual(run['status'],'done')
        self.assertEqual(run['verification_status'],'unverified')
        self.assertEqual(run['completion_status'],'unverified')
        self.assertTrue(run['published_unverified'])
        self.assertEqual((root/'calc.py').read_text(encoding='utf-8'),'def double(value): return 0\n')

    def test_no_diff_without_behavior_proof_is_unverified(self):
        run,router,root=self.execute({'summary':'No edits','actions':[],
            'finish':True,'verify':True},with_behavior_spec=False)
        self.assertEqual(run['status'],'done')
        self.assertEqual(run['verification_status'],'unverified')
        self.assertEqual(run['completion_basis'],'no_change_unverified')
        self.assertTrue(run['published_unverified'])
        self.assertEqual((root/'calc.py').read_text(),'def double(value): return value\n')


if __name__=='__main__':
    unittest.main()
