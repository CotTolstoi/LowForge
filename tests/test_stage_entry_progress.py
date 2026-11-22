import json
from tests.test_router import Base,model,completion
from router.engine import Engine,validate_project
from router.store import Store
from router.providers import Router


class StageEntryProgressTests(Base):
    def run_case(self,initial=False,all_passed=False,host_ok=True):
        self.write('app.py',f'first = {int(initial)}\nsecond = {int(initial)}\nui = {int(all_passed)}\n')
        store=Store(self.base/'stage-entry');self.addCleanup(store.close)
        store.put('model',model())
        stages=[{'goal':f'Set {name} to 1.','context_files':['app.py'],
                 'command':['{python}','-B','-c',f'import app; assert app.{name} == 1']}
                for name in ('first','second','ui')]
        goal='Implement first, second, and UI, preserving the full verification gate.'
        store.put('project',validate_project({'id':'p','name':'Stage entry progress','root':str(self.root),
            'goal':goal,'commands':'{python} -B -c "import app; assert app.first == app.second == app.ui == 1"',
            'max_calls':4,'max_steps':4,'model_preflight':False,'review':False,'benchmark_stages':stages},store.folder))
        requested=[];host_calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content'])
            self.assertEqual(payload['overall_goal'],goal)
            stage=(payload.get('active_implementation_stage') or {}).get('number')
            requested.append(stage)
            self.assertNotEqual(stage,2,'Already verified stage was unnecessarily sent to model')
            actions=[]
            if stage==1:
                actions=[{'type':'edit','path':'app.py','old':f'{n} = 0','new':f'{n} = 1'} for n in ('first','second')]
            elif stage==3:
                actions=[{'type':'edit','path':'app.py','old':'ui = 0','new':'ui = 1'}]
            return completion({'summary':'Continue registered work','actions':actions,'verify':True,'finish':True})
        def host(*args):host_calls.append(1);return host_ok,'Trusted host verification result'
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport),final_verifier=host)
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        self.assertFalse(engine.thread.is_alive())
        return store.get('run',run['id']),requested,host_calls

    def test_initial_passing_entries_advance_to_first_failed_stage(self):
        result,requested,host=self.run_case(initial=True)
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(requested,[3]);self.assertTrue(host)
        entries=[x for x in result['implementation_stage_results'] if x.get('source')=='entry_check']
        self.assertEqual([x['stage'] for x in entries],[1,2])

    def test_model_change_that_satisfies_next_stage_advances_without_noop_call(self):
        result,requested,host=self.run_case()
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(requested,[1,3]);self.assertTrue(host)
        self.assertTrue(any(x['stage']==2 and x.get('source')=='entry_check'
                            for x in result['implementation_stage_results']))

    def test_all_entries_passed_does_not_bypass_required_final_host_gate(self):
        result,requested,host=self.run_case(initial=True,all_passed=True,host_ok=False)
        self.assertEqual(result['status'],'failed',result.get('error'))
        self.assertTrue(host);self.assertTrue(all(x is None for x in requested))
        self.assertFalse(result.get('verification_passed',False))
        self.assertFalse(result.get('published_unverified',False))
