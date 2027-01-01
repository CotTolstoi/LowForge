import json
import unittest
from router.context import fit_context, step_context, observation_excerpt, compact_json
from router.providers import validate_model
from tests.test_router import Base, completion, model
from router.engine import Engine, validate_project
from router.providers import Router
from router.store import Store


class BudgetTests(unittest.TestCase):
    def test_complete_stage_can_use_headroom_without_exceeding_hard_limits(self):
        payload={'goal':'Keep the complete contract','observations':{'app.py':'x'*5000}}
        profile=self.model(context_chars=6000,max_input_tokens=3000)
        text,metric=fit_context(payload,profile,'System',prefer_complete_observations=True)
        self.assertEqual(json.loads(text)['observations']['app.py'],payload['observations']['app.py'])
        self.assertTrue(metric['preserved_complete_observations'])
        self.assertLessEqual(len(text)+len('System')+512,profile['context_chars'])
        self.assertLessEqual(len(text.encode())+len(b'System')+512,profile['max_input_tokens']*3)

    def test_complete_stage_preference_still_enforces_utf8_hard_budget(self):
        payload={'goal':'Keep the contract','observations':{'app.py':'\U0001f600'*1800}}
        profile=self.model(context_chars=12000,max_input_tokens=2000)
        text,metric=fit_context(payload,profile,'System',prefer_complete_observations=True)
        self.assertNotEqual(json.loads(text).get('observations',{}).get('app.py'),payload['observations']['app.py'])
        self.assertLessEqual(len(text.encode())+len(b'System'),profile['max_input_tokens']*3)
        self.assertFalse(metric.get('preserved_complete_observations',False))
    def test_explicit_oversized_range_keeps_absolute_line_numbers(self):
        source='[LINES 120-319]\n'+''.join(f'line {i}\n' for i in range(120,320))
        result=observation_excerpt('app.py',source,450,450)
        self.assertTrue(result.startswith('[LINES 120-'),result)
        self.assertIn('OF REQUESTED 120-319; PARTIAL FILE',result)
        self.assertIn('line 120\n',result)
        self.assertNotIn('line 319\n',result)
        self.assertLessEqual(len(compact_json({'app.py':result}).encode('utf8')),450)
        self.assertIsNone(observation_excerpt('app.py','[LINES 3-4]\nonly one\n',450,450))
        self.assertIsNone(observation_excerpt('app.py','[LINES 1-2]\na\nb\n\n[LINES 8-9]\nc\nd\n',450,450))

    def test_large_index_is_compacted_before_last_complete_read(self):
        source={'goal':'Keep the source','repository_index':'index '*1400,
                'observations':{'app.py':'x'*5000},'recent_steps':[]}
        text,metric=fit_context(source,self.model(),'System')
        payload=json.loads(text)
        self.assertEqual(payload['observations']['app.py'],source['observations']['app.py'])
        self.assertLess(len(payload['repository_index']),len(source['repository_index']))
        self.assertIn('repository_index',metric['removed'])

    def test_oversized_unicode_excerpt_is_labelled_and_respects_both_budgets(self):
        source = ''.join(f'рядок {i}\n' for i in range(200))
        result = observation_excerpt('app.py', source, 500, 350)
        self.assertIn('[LINES 1-', result)
        self.assertIn('PARTIAL FILE', result)
        self.assertIn('start_line=', result)
        self.assertLessEqual(len(compact_json({'app.py':result})), 500)
        self.assertLessEqual(len(compact_json({'app.py':result}).encode('utf8')), 350)
        self.assertIsNone(observation_excerpt('app.py', source, 5, 5))
        self.assertIsNone(observation_excerpt('app.py', '[LINES 3-4]\npartial', 500, 500))

    def model(self, **changes):
        return {'context_chars':12000,'max_input_tokens':3000,**changes}

    def payload(self):
        return {'goal':'Preserve every acceptance requirement','plan':['Implement','Verify'],
            'acceptance_criteria':[{'id':'R1','description':'Persist state'}],
            'files':['current.py','older.py'],'observations':{'current.py':'x'*5000,'older.py':'y'*5000},
            'verification':{'fast':{'status':'failed','current':True,'signature':'new',
                                   'report':'Failure at the start. '+'x'*3000+' Failure at the end.'}},
            'recent_steps':[{'step':i,'summary':'Observed state '+str(i)} for i in range(8)],
            'feedback':'Repair the actual implementation','mcp_tools':[]}

    def test_budget_preserves_goal_criteria_current_failure_and_complete_files(self):
        source=self.payload()
        text,metric=fit_context(source,self.model(),'System prompt')
        result=json.loads(text)
        for key in ('goal','plan','acceptance_criteria','mcp_tools'):
            self.assertEqual(result[key],source[key])
        check=result['verification']['fast']
        self.assertEqual((check['status'],check['current'],check['signature']),('failed',True,'new'))
        for name,content in result['observations'].items():self.assertEqual(content,source['observations'][name])
        self.assertIn('older.py',result['omitted_observations'])
        self.assertEqual(source,self.payload())
        self.assertLess(metric['after_bytes'],metric['before_bytes'])
        self.assertLessEqual(len(('System prompt'+text).encode()),7200)

    def test_small_context_and_explicit_disable_remain_byte_identical(self):
        value={'goal':'Fix it','observations':{'a.py':'print(1)'}}
        text,metric=fit_context(value,self.model(),'System')
        self.assertIsNone(metric)
        disabled,_=fit_context(value,self.model(auto_compact=False),'System')
        self.assertEqual(text,disabled)
        _,metric=fit_context(self.payload(),self.model(auto_compact=False),'System')
        self.assertIsNone(metric)

    def test_utf8_budget_and_huge_tree_preserve_explicit_omission(self):
        value={'goal':'Retain this goal','files':['module_'+str(i)+'.py' for i in range(300)],
               'observations':{'unicode.py':'я'*3000},'recent_steps':[]}
        text,metric=fit_context(value,self.model(context_chars=4000,max_input_tokens=1000),'System')
        result=json.loads(text)
        self.assertTrue(metric['target_met'])
        self.assertTrue(result['file_tree_excerpt'])
        self.assertEqual(result['omitted_file_count'],270)
        self.assertEqual(result['goal'],value['goal'])

    def test_irreducible_goal_is_never_silently_cut(self):
        value={'goal':'g'*20000,'acceptance_criteria':['Must remain complete']}
        text,metric=fit_context(value,self.model(),'System')
        self.assertEqual(json.loads(text),value)
        self.assertFalse(metric['target_met'])

    def test_english_history_supports_legacy_saved_runs(self):
        steps=[{'step':i,'summary':str(i)} for i in range(1,7)]
        recent,digest=step_context(steps,'Step 1: first\nКрок 2: second\nStep 6: newest')
        self.assertEqual(len(recent),4)
        self.assertIn('first',digest);self.assertIn('second',digest);self.assertNotIn('newest',digest)

    def test_switch_requires_boolean(self):
        profile={'name':'test','model':'swift-iq2_xs','base':'http://localhost:1234/v1'}
        self.assertTrue(validate_model(profile)['auto_compact'])
        with self.assertRaisesRegex(ValueError,'auto_compact'):
            validate_model({**profile,'auto_compact':'false'})


class EngineBudgetTests(Base):


    def test_two_redundant_reads_offer_one_recovery_before_cycle_stop(self):
        self.write('app.py', 'value = 1\n')
        store = Store(self.base / 'read-recovery')
        self.addCleanup(store.close)
        store.put('model', model())
        store.put('project', validate_project({
            'id': 'p', 'name': 'Read recovery', 'root': str(self.root),
            'benchmark_read_recovery': True,
            'goal': 'Set value to 2.', 'commands': '{python} -c "import app; assert app.value == 2"',
            'max_steps': 5, 'max_calls': 5, 'review': False, 'model_preflight': False,
        }, store.folder))
        calls = []
        def transport(base, route, key, body, timeout):
            payload = json.loads(body['messages'][1]['content'])
            calls.append(payload)
            if len(calls) <= 2:
                return completion({'summary': 'Read', 'actions': [{'type': 'read', 'path': 'app.py'}]})
            self.assertIn('stop rereading the same range', payload['feedback'])
            return completion({'summary': 'Repair', 'actions': [
                {'type': 'edit', 'path': 'app.py', 'old': 'value = 1', 'new': 'value = 2'},
            ], 'finish': True})
        engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
        self.addCleanup(engine.close)
        run = engine.start('p')
        engine.thread.join(20)
        result = store.get('run', run['id'])
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual(result['progress_metrics'], {
            'reads_without_new_visible_lines': 2, 'read_recovery_hints': 1,
            'first_edit_call': 3, 'first_check_call': 3,
        })

    def test_failed_check_diagnostics_survive_reads_but_expire_after_edit(self):
        self.write('app.py', 'value = 1\n')
        self.write('routes.py', "def handle(path):\n    if path == '/api/backup/restore':\n        return 400\n")
        self.write('tests/test_value.py', 'import unittest\n')
        store = Store(self.base / 'retained-check-diagnostics')
        self.addCleanup(store.close)
        store.put('model', model(context_chars=48000, max_input_tokens=5000, auto_compact=True))
        store.put('project', validate_project({
            'id': 'p', 'name': 'Retained diagnostics', 'root': str(self.root),
            'goal': 'Change value to 2.', 'commands': '{python} -m unittest discover -s tests',
            'max_steps': 5, 'max_calls': 5, 'auto_verify': False,
            'review': False, 'model_preflight': False,
        }, store.folder))
        calls = []
        def transport(base, route, key, body, timeout):
            payload = json.loads(body['messages'][1]['content'])
            calls.append(payload)
            if len(calls) == 1:
                return completion({'summary': 'Check', 'actions': [], 'verify': True})
            if len(calls) in (2, 3):
                self.assertIn("KeyError: 'tags'", payload['current_failure_diagnostics'])
                self.assertIn('app.py:1\n1: value = 1', payload['current_failure_diagnostics'])
                self.assertIn('routes.py:2', payload['current_failure_diagnostics'])
                self.assertIn('3:         return 400', payload['current_failure_diagnostics'])
                if len(calls) == 2:
                    return completion({'summary': 'Inspect', 'actions': [{'type': 'read', 'path': 'app.py'}]})
                return completion({'summary': 'Repair', 'actions': [
                    {'type': 'edit', 'path': 'app.py', 'old': 'value = 1', 'new': 'value = 2'},
                ]})
            self.assertNotIn('current_failure_diagnostics', payload)
            return completion({'summary': 'Finish', 'actions': [], 'finish': True})
        def checker(root, commands, timeout, stop, log):
            if 'value = 2' in (root / 'app.py').read_text():
                return True, 'Ran 1 test\nOK'
            return False, ('ERROR: test_manifest\n----------\nTraceback\n'
                           '  File "/workspace/app.py", line 1, in restore\n'
                           "KeyError: 'tags' at /api/backup/restore\n==========")
        engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport), checker=checker)
        self.addCleanup(engine.close)
        run = engine.start('p')
        engine.thread.join(20)
        result = store.get('run', run['id'])
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual(len(calls), 4)

    def test_recent_routes_survive_compaction_of_merged_source(self):
        lines = [f'# source line {number}: ' + 'x' * 48 + '\n' for number in range(1, 351)]
        lines[195] = 'def route(): return 1\n'
        self.write('app.py', ''.join(lines))
        self.write('static/app.js', '// UI\n' * 500)
        store = Store(self.base / 'recent-routes')
        self.addCleanup(store.close)
        store.put('model', model(context_chars=48000, max_input_tokens=5000, auto_compact=True))
        store.put('project', validate_project({
            'id': 'p', 'name': 'Recent route read', 'root': str(self.root),
            'goal': 'Update the server route after inspecting the relevant source.',
            'commands': '{python} -c "import app; assert app.route() == 2"',
            'max_steps': 4, 'max_calls': 4, 'review': False, 'model_preflight': False,
        }, store.folder))
        requests = [
            [{'type': 'read', 'path': 'app.py', 'start_line': 1, 'end_line': 195}],
            [{'type': 'read', 'path': 'app.py', 'start_line': 196, 'end_line': 315},
             {'type': 'read', 'path': 'static/app.js'}],
        ]
        calls = []
        def transport(base, route, key, body, timeout):
            payload = json.loads(body['messages'][1]['content'])
            calls.append(payload)
            if len(calls) <= len(requests):
                return completion({'summary': 'Read', 'actions': requests[len(calls) - 1]})
            seen = payload['observations']['app.py']
            self.assertTrue(seen.startswith('[LINES 196-'), seen[:120])
            self.assertIn('def route(): return 1', seen)
            self.assertIn('app.py', payload['omitted_observations'])
            return completion({'summary': 'Edit', 'actions': [
                {'type': 'edit', 'path': 'app.py', 'old': 'def route(): return 1', 'new': 'def route(): return 2'},
            ], 'finish': True})
        engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
        self.addCleanup(engine.close)
        run = engine.start('p')
        engine.thread.join(20)
        result = store.get('run', run['id'])
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual(len(calls), 3)

    def test_alternating_reads_keep_both_halves_available_for_edit(self):
        original = 'def value():\n    return 1\n' + ''.join(
            f'# padding for the source file {i}\n' for i in range(1, 269)
        )
        self.write('app.py', original)
        store = Store(self.base / 'accumulated-read-data')
        self.addCleanup(store.close)
        store.put('model', model(context_chars=48000, max_input_tokens=16000, auto_compact=True))
        store.put('project', validate_project({
            'id': 'p', 'name': 'Accumulate observed lines', 'root': str(self.root),
            'goal': 'Update value after inspecting both halves of app.py.',
            'commands': '{python} -c "import app; assert app.value() == 2"',
            'max_steps': 4, 'max_calls': 4, 'review': False, 'model_preflight': False,
        }, store.folder))
        calls = []

        def transport(base, route, key, body, timeout):
            payload = json.loads(body['messages'][1]['content'])
            calls.append(payload)
            if len(calls) <= 3:
                start, end = [(150, 270), (1, 149), (149, 255)][len(calls) - 1]
                return completion({'summary': 'Read', 'actions': [
                    {'type': 'read', 'path': 'app.py', 'start_line': start, 'end_line': end},
                ]})
            self.assertEqual(payload['observations']['app.py'], '[LINES 1-270]\n' + original)
            return completion({'summary': 'Edit', 'actions': [
                {'type': 'edit', 'path': 'app.py', 'old': 'return 1', 'new': 'return 2'},
            ], 'finish': True})

        engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
        self.addCleanup(engine.close)
        run = engine.start('p')
        engine.thread.join(20)
        result = store.get('run', run['id'])
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual(len(calls), 4)
        self.assertEqual((self.root / 'app.py').read_text(), original.replace('return 1', 'return 2'))

    def test_previously_complete_large_file_survives_later_ui_reads(self):
        original='def value():\n    return 1\n'+''.join('# source line '+str(i)+'\n' for i in range(1100))
        self.write('app.py',original)
        self.write('static/index.html','<p>page</p>\n'*150)
        self.write('static/style.css','p { color: red; }\n'*150)
        self.write('static/app.js',''.join('// UI padding '+str(i)+'\n' for i in range(1800)))
        store=Store(self.base/'retain-read-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Retain source','root':str(self.root),
            'goal':'Read app and UI then update value.',
            'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':4,'max_calls':4,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:return completion({'summary':'Read app','actions':[{'type':'read','path':'app.py'}]})
            if len(calls)==2:
                self.assertEqual(payload['observations']['app.py'],original)
                return completion({'summary':'Read UI','actions':[{'type':'read','path':name} for name in ('static/index.html','static/style.css','static/app.js')]})
            if len(calls)>3:raise AssertionError(payload.get('feedback'))
            self.assertEqual(payload['observations']['app.py'],original)
            self.assertIn('<p>page</p>',payload['observations']['static/index.html'])
            return completion({'summary':'Edit','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),3)

    def test_blocked_missing_initial_lines_after_later_slice_gets_hint(self):
        original='def value():\n    return 1\n'+''.join('# line '+str(i)+'\n' for i in range(500))
        self.write('app.py',original)
        store=Store(self.base/'missing-initial-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Missing initial lines','root':str(self.root),
            'goal':'Read app.py and change value to 2.', 'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':5,'max_calls':5,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:return completion({'summary':'Read','actions':[{'type':'read','path':'app.py','start_line':120,'end_line':240}]})
            if len(calls)==2:return completion({'blocked':'The available app.py observations do not include the database schema.'})
            if len(calls)==3:
                self.assertIn('"start_line": 1',payload['feedback'])
                self.assertIn('"end_line": 119',payload['feedback'])
                return completion({'summary':'Read start','actions':[{'type':'read','path':'app.py','start_line':1,'end_line':119}]})
            return completion({'summary':'Edit','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),4)

    def test_blocked_for_already_visible_range_is_not_retried(self):
        self.write('app.py',''.join('# line '+str(i)+'\n' for i in range(500)))
        store=Store(self.base/'visible-range-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Already visible','root':str(self.root),
            'goal':'Read app.py.', 'commands':'{python} -c pass', 'max_steps':5,'max_calls':5,
            'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            calls.append(1)
            if len(calls)==1:return completion({'summary':'Read','actions':[{'type':'read','path':'app.py','start_line':1,'end_line':119}]})
            return completion({'blocked':'app.py lines 1-119 are not available in observations.'})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'failed')
        self.assertEqual(len(calls),2)

    def test_blocked_requested_range_outside_visible_slice_gets_exact_hint(self):
        original='def value():\n    return 1\n'+''.join('# line '+str(i)+'\n' for i in range(500))
        self.write('app.py',original)
        store=Store(self.base/'explicit-range-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Missing explicit range','root':str(self.root),
            'goal':'Read app.py and change value to 2.', 'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':5,'max_calls':5,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return completion({'summary':'Read later lines','actions':[{'type':'read','path':'app.py','start_line':120,'end_line':240}]})
            if len(calls)==2:
                self.assertTrue(payload['observations']['app.py'].startswith('[LINES 120-240]'))
                return completion({'blocked':'The app.py observation omits lines 1–119; request a bounded read.'})
            if len(calls)==3:
                self.assertIn('"start_line": 1',payload['feedback'])
                self.assertIn('"end_line": 119',payload['feedback'])
                return completion({'summary':'Read initial lines','actions':[{'type':'read','path':'app.py','start_line':1,'end_line':119}]})
            return completion({'summary':'Edit','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),4)

    def test_single_reread_compacts_large_index_before_truncating_source(self):
        original='def value():\n    return 1\n'+''.join('# source line '+str(i)+'\n' for i in range(1550))
        self.write('app.py',original)
        for i in range(70):self.write(f'modules/module_{i:02}.py',f'def symbol_{i}():\n    return {i}\n')
        store=Store(self.base/'large-index-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Large index','root':str(self.root),
            'goal':'Read app.py and change value to 2.',
            'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':4,'max_calls':4,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return completion({'summary':'Read batch','actions':[{'type':'read','path':name} for name in ('app.py','modules/module_00.py')]})
            if len(calls)==2:
                return completion({'summary':'Read app','actions':[{'type':'read','path':'app.py'}]})
            self.assertEqual(payload['observations']['app.py'],original)
            return completion({'summary':'Edit','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),3)

    def test_single_reread_can_receive_full_file_after_large_batch(self):
        original='def value():\n    return 1\n'+''.join('# source line '+str(i)+'\n' for i in range(1300))
        self.write('app.py',original)
        self.write('static/index.html','<p>page</p>\n'*400)
        self.write('static/style.css','p { color: red; }\n'*400)
        self.write('README.md','Docs.\n'*400)
        store=Store(self.base/'single-reread-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Single reread','root':str(self.root),
            'goal':'Read the application and change value to 2.',
            'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':4,'max_calls':4,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return completion({'summary':'Read batch','actions':[{'type':'read','path':name}
                    for name in ('app.py','static/index.html','static/style.css','README.md')]})
            if len(calls)==2:
                self.assertIn('PARTIAL FILE',payload['observations']['app.py'])
                return completion({'summary':'Read full app','actions':[{'type':'read','path':'app.py'}]})
            self.assertEqual(payload['observations']['app.py'],original)
            return completion({'summary':'Edit','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),3)

    def test_repeated_missing_range_block_stops_after_one_hint(self):
        original=''.join('# line '+str(i)+'\n' for i in range(6000))
        self.write('app.py',original)
        store=Store(self.base/'blocked-range-loop');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Blocked loop','root':str(self.root),
            'goal':'Read app.py.', 'commands':'{python} -c pass', 'max_steps':8,'max_calls':8,
            'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            calls.append(1)
            if len(calls)==1:return completion({'summary':'Read','actions':[{'type':'read','path':'app.py'}]})
            return completion({'blocked':'The remaining app.py lines are not available in observations.'})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'failed')
        self.assertEqual(len(calls),3)
        self.assertEqual((self.root/'app.py').read_text(),original)

    def test_blocked_missing_partial_file_gets_bounded_read_hint(self):
        original='def value():\n    return 1\n'+''.join('# line '+str(i)+'\n' for i in range(6000))
        self.write('app.py',original)
        store=Store(self.base/'blocked-range-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Missing range','root':str(self.root),
            'goal':'Read app.py and change value to 2.', 'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':3,'max_calls':5,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return completion({'summary':'Read','actions':[{'type':'read','path':'app.py'}]})
            if len(calls)==2:
                self.assertIn('PARTIAL FILE',payload['observations']['app.py'])
                return completion({'blocked':'The remaining app.py lines are not available in observations.'})
            if len(calls)==3:
                self.assertIn('bounded read action',payload['feedback'])
                self.assertIn('start_line',payload['feedback'])
                return completion({'summary':'Read requested range','actions':[{'type':'read','path':'app.py','start_line':10,'end_line':20}]})
            return completion({'summary':'Edit','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),4)
        self.assertEqual((self.root/'app.py').read_text(),original.replace('return 1','return 2'))

    def test_repeated_unseen_read_still_stops(self):
        self.write('z.py',''.join('# source line '+str(i)+'\n' for i in range(300)))
        store=Store(self.base/'visibility-loop-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=2500,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Visibility loop','root':str(self.root),
            'goal':'Inspect z.py.', 'commands':'{python} -c pass',
            'max_steps':8,'max_calls':8,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            calls.append(1)
            return completion({'summary':'Read','actions':[{'type':'read','path':'z.py'}]})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'loop_detected')
        self.assertLessEqual(len(calls),4)

    def test_cached_but_not_fully_visible_read_gets_bounded_recovery(self):
        for name in ('a.py','b.py','c.py'):
            self.write(name,'value = 1\n')
        source=''.join('# source line '+str(i)+'\n' for i in range(300))
        self.write('z.py',source)
        store=Store(self.base/'visibility-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=2500,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Visibility recovery','root':str(self.root),
            'goal':'Read the source and update a.py.',
            'commands':'{python} -c "import a; assert a.value == 2"',
            'max_steps':6,'max_calls':6,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)<=3:
                return completion({'summary':'Read','actions':[{'type':'read','path':('a.py','b.py','c.py')[len(calls)-1]}]})
            if len(calls)==4:
                self.assertNotEqual(payload['observations'].get('z.py'),source)
                return completion({'summary':'Read omitted source','actions':[{'type':'read','path':'z.py'}]})
            return completion({'summary':'Finish','actions':[{'type':'edit','path':'a.py','old':'value = 1','new':'value = 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),5)

    def test_batched_read_prioritizes_first_requested_file_under_pressure(self):
        original='def value():\n    return 1\n'+''.join('# line '+str(i)+'\n' for i in range(1800))
        self.write('app.py',original)
        self.write('static/index.html','<p>page</p>\n'*400)
        self.write('static/style.css','p { color: red; }\n'*400)
        self.write('README.md','Docs.\n'*400)
        store=Store(self.base/'batch-pressure-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=8000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Batch read','root':str(self.root),
            'goal':'Read the application first and update its value.',
            'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':3,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return completion({'summary':'Read files','actions':[{'type':'read','path':name}
                    for name in ('app.py','static/index.html','static/style.css','README.md')]})
            self.assertIn('def value():',payload['observations']['app.py'])
            self.assertIn('<p>page</p>',payload['observations']['static/index.html'])
            self.assertIn('color: red',payload['observations']['static/style.css'])
            self.assertIn('Docs.',payload['observations']['README.md'])
            return completion({'summary':'Edit','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(self.root.joinpath('app.py').read_text(),original.replace('return 1','return 2'))

    def test_read_survives_token_budget_compaction_as_labelled_lines(self):
        original = 'def value():\n    return 1\n' + ''.join('# padding line '+str(i)+'\n' for i in range(1800))
        self.write('app.py', original)
        store=Store(self.base/'token-pressure-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=5000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Token pressure','root':str(self.root),
            'goal':'Read app.py and change value to 2.', 'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':3,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return completion({'summary':'Read source','actions':[{'type':'read','path':'app.py'}]})
            observation=payload['observations']['app.py']
            self.assertIn('PARTIAL FILE',observation)
            self.assertIn('def value():',observation)
            self.assertIn('app.py',payload['omitted_observations'])
            return completion({'summary':'Edit inspected line','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(self.root.joinpath('app.py').read_text(),original.replace('return 1','return 2'))

    def test_oversized_read_reaches_model_as_labelled_lines(self):
        original = 'def value():\n    return 1\n' + ''.join('# padding '+str(i)+'\n' for i in range(6000))
        self.write('app.py', original)
        store=Store(self.base/'oversized-data');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000,auto_compact=True))
        store.put('project',validate_project({'id':'p','name':'Oversized read','root':str(self.root),
            'goal':'Read app.py and change value to 2.', 'commands':'{python} -c "import app; assert app.value() == 2"',
            'max_steps':3,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return completion({'summary':'Read source','actions':[{'type':'read','path':'app.py'}]})
            observation=payload['observations']['app.py']
            self.assertIn('PARTIAL FILE',observation)
            self.assertIn('def value():',observation)
            self.assertIn('app.py',payload['omitted_observations'])
            return completion({'summary':'Edit inspected line','actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(self.root.joinpath('app.py').read_text(),original.replace('return 1','return 2'))

    def test_read_then_repair_survives_pressure_without_partial_file_overwrite(self):
        original='def value():\n    return 1\n'+''.join('# unchanged padding line '+str(i)+'\n' for i in range(600))
        outcomes={}
        for enabled in (False,True):
            with self.subTest(auto_compact=enabled):
                self.write('app.py',original)
                store=Store(self.base/('data-'+str(enabled)));self.addCleanup(store.close)
                profile=model(context_chars=48000,max_input_tokens=1600,auto_compact=enabled)
                store.put('model',profile)
                project=validate_project({'id':'p','name':'Context pressure','root':str(self.root),
                    'goal':'Read app.py, then change value to return 2. Preserve all padding.',
                    'commands':'{python} -c "import app; assert app.value() == 2"',
                    'max_steps':3,'review':False,'model_preflight':False},store.folder)
                store.put('project',project)
                calls=[]
                def transport(base,route,key,body,timeout):
                    payload=json.loads(body['messages'][1]['content']);calls.append(payload)
                    if len(calls)==1:
                        return completion({'summary':'Read complete source','actions':[{'type':'read','path':'app.py'}]})
                    observation=payload['observations']['app.py']
                    self.assertIn('PARTIAL FILE',observation)
                    self.assertIn('def value():',observation)
                    self.assertIn('app.py',payload['omitted_observations'])
                    return completion({'summary':'Change the inspected return value',
                        'actions':[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}],'finish':True})
                engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport))
                self.addCleanup(engine.close)
                run=engine.start('p');engine.thread.join(20)
                result=store.get('run',run['id']);outcomes[enabled]=result['status']
                if enabled:
                    self.assertEqual(result['status'],'done',result.get('error'))
                    self.assertEqual(self.root.joinpath('app.py').read_text(),original.replace('return 1','return 2'))
                    self.assertTrue(result['context_compactions'])
                else:
                    self.assertEqual(len(calls),1)
                    self.assertEqual(self.root.joinpath('app.py').read_text(),original)
        self.assertEqual(outcomes,{False:'failed',True:'done'})
