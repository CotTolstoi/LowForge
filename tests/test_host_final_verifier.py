import json
import threading

from tests.test_router import Base, model, completion
from router.engine import Engine, validate_project
from router.providers import Router, Cancelled
from router.store import Store
from router.verification import Verification
from router.workspace import Workspace, files


class HostFinalVerifierTests(Base):
    def test_fast_path_required_host_failure_is_not_published(self):
        self.write('app.py','value = 0\n')
        self.write('tests/test_value.py','import unittest,app\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self): self.assertEqual(app.value,1)\n')
        store=Store(self.base/'fast-hard-gate');self.addCleanup(store.close)
        store.put('model',model())
        store.put('project',validate_project({'id':'p','name':'fast hard gate','root':str(self.root),
            'goal':'Set value to 1.', 'commands':'{python} -B -m unittest discover -s tests',
            'fast_path':True,'max_calls':1,'max_steps':1,'review':False,'model_preflight':False},store.folder))
        def transport(*args):
            return completion({'summary':'Implement','actions':[{'type':'write','path':'app.py','content':'value = 1\n'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport),
                      final_verifier=lambda *args:(False,'Required browser check failed.'))
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'failed',result.get('error'))
        self.assertEqual((self.root/'app.py').read_text(),'value = 0\n')
        self.assertFalse(result.get('published_unverified',False))

    def test_benchmark_exports_required_gate_failure_without_false_completion(self):
        import hashlib
        from pathlib import Path
        from unittest.mock import patch
        from benchmarks.run_lowforge import run
        self.write('task.md','Set value to 1 and pass the host check.\n')
        self.write('app.py','value = 0\n')
        self.write('tests/test_value.py','import unittest,app\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self): self.assertEqual(app.value,1)\n')
        calls=[]
        def transport(*args):
            calls.append(1)
            return completion({'summary':'Implement','actions':[
                {'type':'edit','path':'app.py','old':'value = 0','new':'value = 1'}] if len(calls)==1 else [],
                'verify':True,'finish':True})
        def engine(store,**kwargs):
            return Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport),**kwargs)
        with patch('benchmarks.run_lowforge.Engine',side_effect=engine):
            result=run('py-bugfix',self.root,'http://127.0.0.1:1/v1','fixture',planner=False,
                max_calls=5,max_steps=5,model_options={'stream':False},runtime_root=self.base/'runtime',
                host_final_verifier=lambda *args:(False,'Required navigation failed.'),
                host_final_verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['verification_status'],'failed',result.get('output_tail'))
        self.assertIs(result['verification_passed'],False)
        self.assertIs(result['published_unverified'],False)
        self.assertEqual(result['verification_evidence']['host_final']['status'],'failed')
        self.assertEqual((self.root/'app.py').read_text(),'value = 0\n')

    def test_host_repairs_have_separate_bounded_allowance_from_unit_repairs(self):
        self.write('app.py','value = 0\nnavigation = False\nkeyboard = False\n')
        self.write('tests/test_value.py','import unittest,app\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self): self.assertEqual(app.value,2)\n')
        store=Store(self.base/'separate-repair-bounds');self.addCleanup(store.close)
        store.put('model',model())
        store.put('project',validate_project({'id':'p','name':'separate bounded repairs','root':str(self.root),
            'goal':'Fix value, navigation and keyboard handling.',
            'commands':'{python} -B -m unittest discover -s tests',
            'max_calls':5,'max_steps':5,'review':False,'model_preflight':False},store.folder))
        edits=[('value = 0','value = 1'),('value = 1','value = 2'),
               ('navigation = False','navigation = True'),('keyboard = False','keyboard = True')]
        calls=[]
        def transport(base,route,key,body,timeout):
            old,new=edits[len(calls)];calls.append(body)
            return completion({'summary':'Repair observed failure','actions':[
                {'type':'edit','path':'app.py','old':old,'new':new}],'finish':True})
        def callback(root,*args):
            content=(root/'app.py').read_text()
            if 'navigation = False' in content:return False,'Navigation failed.'
            if 'keyboard = False' in content:return False,'Keyboard navigation failed.'
            return True,'Browser behavior passed.'
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport),final_verifier=callback)
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),4)
        self.assertEqual(result['verification_repair_attempts'],1)
        self.assertEqual(result['host_verification_repair_attempts'],2)
        self.assertEqual(result['completion_status'],'verified')

    def test_required_host_failure_exhausts_repairs_without_publication(self):
        self.write('app.py','value = 0\n')
        self.write('tests/test_value.py','import unittest,app\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self): self.assertEqual(app.value,1)\n')
        store=Store(self.base/'hard-host-gate');self.addCleanup(store.close)
        store.put('model',model())
        store.put('project',validate_project({'id':'p','name':'hard gate','root':str(self.root),
            'goal':'Set value to 1 and pass the required host check.',
            'commands':'{python} -B -m unittest discover -s tests',
            'max_calls':5,'max_steps':5,'review':False,'model_preflight':False},store.folder))
        requests=[]
        def transport(base,route,key,body,timeout):
            requests.append(body)
            return completion({'summary':'Implement' if len(requests)==1 else 'Verify again',
                'actions':[{'type':'edit','path':'app.py','old':'value = 0','new':'value = 1'}] if len(requests)==1 else [],
                'verify':True,'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport),
                      final_verifier=lambda *args:(False,'Preview navigation failed.'))
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'failed',result.get('error'))
        self.assertIn('unverified publication is disabled',result['error'])
        self.assertEqual(len(requests),3)
        self.assertEqual((self.root/'app.py').read_text(),'value = 0\n')
        self.assertFalse(result.get('published_unverified',False))

    def verification(self, callback):
        project = validate_project({'id':'p','name':'host check','root':str(self.root),
            'goal':'Preserve current behavior.', 'commands':'{python} -c "pass"'}, self.base/'data')
        work = Workspace(self.root, self.base/'work')
        return Verification(work, project, threading.Event(), lambda _:None, final_verifier=callback)

    def test_failed_browser_style_check_reaches_model_and_requires_repair(self):
        self.write('app.py', 'value = 0\nnavigation = False\n')
        self.write('tests/test_value.py', 'import unittest,app\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self): self.assertEqual(app.value,1)\n')
        store = Store(self.base/'host-repair')
        self.addCleanup(store.close)
        store.put('model', model())
        store.put('project', validate_project({'id':'p','name':'host repair','root':str(self.root),
            'goal':'Fix value and navigation.', 'commands':'{python} -B -m unittest discover -s tests',
            'max_calls':3,'max_steps':3,'review':False,'model_preflight':False},store.folder))
        requests=[]; checks=[]
        def callback(root, timeout, stop):
            self.assertIn('value = 0', (self.root/'app.py').read_text())
            ok = 'navigation = True' in (root/'app.py').read_text()
            checks.append(ok)
            return ok, 'Preview link click did not open the target note.' if not ok else 'Navigation passed.'
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);requests.append(payload)
            if len(requests)==1:
                old,new='value = 0','value = 1'
            else:
                self.assertIn('Preview link click did not open the target note.',payload['feedback'])
                old,new='navigation = False','navigation = True'
            return completion({'summary':'Repair','actions':[{'type':'edit','path':'app.py','old':old,'new':new}], 'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport),final_verifier=callback)
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(checks,[False,True])
        self.assertEqual(len(requests),2)
        evidence=[x for x in result['checks'] if x['name']=='host_final']
        self.assertEqual([x['status'] for x in evidence],['failed','passed'])
        self.assertNotEqual(evidence[0]['signature'],evidence[1]['signature'])
        self.assertIn('navigation = True',(self.root/'app.py').read_text())

    def test_callback_error_and_malformed_result_fail_closed(self):
        self.write('app.py','value = 1\n')
        def error(*args): raise RuntimeError('browser crashed')
        verification=self.verification(error)
        self.assertFalse(verification.run_host_final()['ok'])
        self.assertIn('browser crashed',verification.latest['host_final']['report'])
        verification.final_verifier=lambda *args: ('yes','invalid boolean')
        self.assertFalse(verification.run_host_final()['ok'])

    def test_callback_mutating_candidate_is_not_passing_evidence(self):
        self.write('app.py','value = 1\n')
        def callback(root,*args):
            (root/'app.py').write_text('value = 2\n')
            return True,'passed'
        verification=self.verification(callback)
        before=files(verification.workspace.work)
        item=verification.run_host_final()
        self.assertFalse(item['ok'])
        self.assertIn('changed candidate files',item['report'])
        self.assertNotEqual(before,files(verification.workspace.work))

    def test_failed_project_tests_are_not_replaced_by_host_check(self):
        self.write('app.py','value = 1\n')
        self.write('tests/test_failure.py','import unittest\nclass Failure(unittest.TestCase):\n'
                   '    def test_failure(self): self.fail("real project failure")\n')
        calls=[]
        verification=self.verification(lambda *args: (calls.append(1) is None,'passed'))
        verification.commands={'fast':[['{python}','-B','-m','unittest','discover','-s','tests']]}
        self.assertFalse(verification.run_all(final=True)[0])
        self.assertEqual(calls,[])

    def test_cancellation_is_propagated(self):
        self.write('app.py','value = 1\n')
        verification=self.verification(lambda *args:(True,'passed'))
        verification.stop.set()
        with self.assertRaises(Cancelled): verification.run_host_final()

    def test_interruption_verification_keeps_host_check_required(self):
        from benchmarks.run_lowforge import verify_interrupted_candidate
        self.write('app.py','value = 1\n')
        self.write('tests/test_value.py','import unittest\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self): self.assertTrue(True)\n')
        verification=self.verification(None)
        (verification.workspace.work/'app.py').write_text('value = 2\n')
        calls=[]
        def callback(*args):
            calls.append(1)
            return False,'Preview navigation failed.'
        result=verify_interrupted_candidate(verification.workspace,verification.project,'invalid_prompt',
                                             final_verifier=callback)
        self.assertEqual(calls,[1])
        self.assertEqual(result['status'],'verification_failed')
        self.assertEqual(result['checks']['host_final']['status'],'failed')

    def test_benchmark_requires_registered_callback_digest(self):
        from benchmarks.run_lowforge import run
        for digest in ('',None,'invalid','A'*64):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                run('py-bugfix',self.root,'http://127.0.0.1:1/v1','fixture',
                    host_final_verifier=lambda *args:(True,'pass'),host_final_verifier_sha256=digest)
