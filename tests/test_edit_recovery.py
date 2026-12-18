import json
from router.engine import Engine, validate_project
from router.providers import Router
from router.store import Store
from tests.test_router import Base, completion, model


class EditRecoveryTests(Base):
    def test_medium_stage_file_is_whole_when_it_fits_hard_input_limit(self):
        original=''.join('# padding '+str(i)+'x'*90+'\n' for i in range(350))
        original+='def target():\n    return 1\n'
        self.write('app.py',original)
        store=Store(self.base/'whole-stage');self.addCleanup(store.close)
        store.put('model',model(context_chars=48000,max_input_tokens=16000))
        store.put('project',validate_project({'id':'p','name':'whole stage','root':str(self.root),
            'goal':'Correct the return value without changing any padding.',
            'commands':'{python} -B -c "import app; assert app.target() == 2"',
            'max_calls':2,'max_steps':2,'review':False,'model_preflight':False,
            'benchmark_stages':[{'goal':'Return 2.','context_files':['app.py'],
                'command':['{python}','-B','-c','import app; assert app.target() == 2']}]},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            self.assertEqual(payload['observations']['app.py'],original)
            self.assertLessEqual(sum(len(m['content'].encode()) for m in body['messages']),16000*3)
            return completion({'summary':'Fix inspected full source','actions':[
                {'type':'edit','path':'app.py','old':'return 1','new':'return 2'}]})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport))
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),1)
        self.assertEqual((self.root/'app.py').read_text(),original.replace('return 1','return 2'))
        self.assertTrue(any(x.get('preserved_complete_observations')
                            for x in result.get('context_policy_events',[])))

    def blocked_stage_case(self, replies):
        self.write('app.py','value = 0\n')
        store=Store(self.base/'blocked-check');self.addCleanup(store.close)
        store.put('model',model())
        command=['{python}','-B','-c','import app; assert app.value == 1']
        store.put('project',validate_project({'id':'p','name':'requested checks','root':str(self.root),
            'goal':'Change value to 1.', 'commands':'{python} -B -c "import app; assert app.value == 1"',
            'max_calls':4,'max_steps':4,'review':False,'model_preflight':False,
            'benchmark_stages':[{'goal':'Change value to 1.','context_files':['app.py'],'command':command}]},store.folder))
        requests=[]
        def transport(base,route,key,body,timeout):
            requests.append(json.loads(body['messages'][1]['content']))
            return completion(replies[min(len(requests)-1,len(replies)-1)])
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport))
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        return store.get('run',run['id']),requests

    def test_requested_check_results_are_obtained_without_inventing_a_pass(self):
        result,requests=self.blocked_stage_case([
            {'blocked':'Need active-stage check results before completing implementation.'},
            {'summary':'Fix measured failure','actions':[
                {'type':'edit','path':'app.py','old':'value = 0','new':'value = 1'}]},
        ])
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(requests),2)
        self.assertIn('Active stage check failed',requests[1]['feedback'])
        self.assertIn('AssertionError',requests[1]['feedback'])
        self.assertEqual([x['passed'] for x in result['implementation_stage_results']],[False,True])
        self.assertEqual(result['progress_metrics']['stage_check_recoveries'],1)

    def test_repeated_request_for_unchanged_check_results_still_stops(self):
        result,requests=self.blocked_stage_case([
            {'blocked':'Need active-stage check results before completing implementation.'}])
        self.assertEqual(result['status'],'failed')
        self.assertEqual(len(requests),2)
        self.assertEqual(result['progress_metrics']['stage_check_recoveries'],1)
        self.assertEqual((self.root/'app.py').read_text(),'value = 0\n')

    def test_permission_blocker_is_not_reinterpreted_as_check_request(self):
        result,requests=self.blocked_stage_case([
            {'blocked':'Need permission to read active-stage check results.'}])
        self.assertEqual(result['status'],'failed')
        self.assertEqual(len(requests),1)
        self.assertNotIn('stage_check_recoveries',result['progress_metrics'])

    def test_stage_preload_preserves_search_and_requested_tail(self):
        original = ''.join('# unchanged padding ' + str(i) + 'x' * 100 + '\n' for i in range(400))
        original += 'def target():\n    return 1\n'
        self.write('app.py', original)
        store = Store(self.base/'stage-tail')
        self.addCleanup(store.close)
        store.put('model', model(context_chars=48000, max_input_tokens=6000))
        goal = 'Fix the return value and preserve every padding line.'
        command = ['{python}','-B','-c','import app; assert app.target() == 2']
        store.put('project', validate_project({'id':'p','name':'stage tail','root':str(self.root),
            'goal':goal,'commands':'{python} -B -c "import app; assert app.target() == 2"',
            'max_calls':4,'max_steps':4,'review':False,'model_preflight':False,
            'benchmark_stages':[{'goal':'Change the return value to 2.',
                'context_files':['app.py'],'command':command}]},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            self.assertEqual(payload['overall_goal'],goal)
            if len(calls)==1:
                self.assertNotIn('def target():',payload['observations']['app.py'])
                return completion({'summary':'Find the omitted implementation','actions':[
                    {'type':'search','query':'def target','paths':['app.py']}]})
            if len(calls)==2:
                self.assertIn('def target',payload['observations']['search/1'])
                return completion({'summary':'Read omitted tail','actions':[
                    {'type':'read','path':'app.py','start_line':401,'end_line':402}]})
            observed=payload['observations']['app.py']
            self.assertTrue(observed.startswith('[LINES 401-402]'),observed[:200])
            self.assertIn('def target():',observed)
            self.assertIn('return 1',observed)
            return completion({'summary':'Fix inspected tail','actions':[
                {'type':'edit','path':'app.py','old':'return 1','new':'return 2'}]})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport))
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(30)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),3)
        self.assertEqual((self.root/'app.py').read_text(),original.replace('return 1','return 2'))
        self.assertTrue(any(o['path']=='search/1' for o in result['context_deliveries'][1]['observations']))
        tail=next(o for o in result['context_deliveries'][2]['observations'] if o['path']=='app.py')
        self.assertIn([401,402],tail['line_ranges'])
        self.assertNotIn('def target',json.dumps(result['context_deliveries']))
        read=next(a for t in result['tool_metrics'] for a in t.get('actions',[]) if a['name']=='read')
        self.assertEqual(read['requested_start_line'],401)
        self.assertEqual(read['returned_line_ranges'],[[401,402]])
        self.assertEqual([x['context_sha256'] for x in result['model_metrics']['requests']],
                         [x['context_sha256'] for x in result['context_deliveries']])

    def test_stage_focus_preserves_overall_contract_across_stage_transitions(self):
        self.write('app.py', 'first = 0\nsecond = 0\n')
        store = Store(self.base / 'stage-contract')
        self.addCleanup(store.close)
        store.put('model', model())
        goal = 'Set both values to 1; keep missing resources returning 404.'
        store.put('project', validate_project({
            'id':'p', 'name':'stage contract', 'root':str(self.root), 'goal':goal,
            'commands':'{python} -B -c "import app; assert app.first == app.second == 1"',
            'max_steps':3, 'max_calls':3, 'review':False, 'model_preflight':False,
            'benchmark_stages':[
                {'goal':f'Set {name} to 1.', 'context_files':['app.py'],
                 'command':['{python}','-B','-c',f'import app; assert app.{name} == 1']}
                for name in ('first','second')],
        }, store.folder))
        calls = []
        def transport(base, route, key, body, timeout):
            payload = json.loads(body['messages'][1]['content'])
            calls.append(payload)
            name = ('first','second')[len(calls)-1]
            self.assertEqual(payload['overall_goal'], goal)
            self.assertEqual(payload['goal'], f'Set {name} to 1.')
            self.assertEqual(payload['active_implementation_stage']['number'], len(calls))
            return completion({'summary':'Implement active stage', 'actions':[
                {'type':'edit','path':'app.py','old':f'{name} = 0','new':f'{name} = 1'}]})
        engine = Engine(store, lambda models,stop,log,keys: Router(models,stop,log,transport))
        self.addCleanup(engine.close)
        run = engine.start('p')
        engine.thread.join(30)
        result = store.get('run', run['id'])
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual(len(calls), 2)

    def test_server_regex_cause_reaches_executor_after_intermediate_read(self):
        self.write('app.py', "import re\npattern = '('\ndef compile_pattern(): return re.compile(pattern)\n")
        self.write('tests/test_pattern.py',
            'import unittest, traceback, re\nfrom http.client import RemoteDisconnected\n'
            'from app import compile_pattern\nclass PatternTests(unittest.TestCase):\n'
            '    def test_request(self):\n'
            '        try: compile_pattern()\n'
            '        except re.error:\n'
            '            traceback.print_exc()\n'
            '            raise RemoteDisconnected("Remote end closed connection without response")\n')
        store = Store(self.base / 'server-cause')
        self.addCleanup(store.close)
        store.put('model', model())
        store.put('project', validate_project({
            'id':'p', 'name':'server root cause', 'root':str(self.root),
            'goal':'Fix the malformed pattern without changing tests.',
            'commands':'{python} -B -m unittest discover -s tests -v',
            'max_steps':4, 'max_calls':4, 'review':False, 'model_preflight':False,
            'benchmark_stages':[{'goal':'Fix the pattern.', 'context_files':['app.py'],
                'command':['{python}','-B','-m','unittest','discover','-s','tests','-v']}],
        }, store.folder))
        calls = []
        def transport(base, route, key, body, timeout):
            payload = json.loads(body['messages'][1]['content'])
            calls.append(payload)
            diagnostics = payload.get('current_failure_diagnostics', '')
            self.assertRegex(diagnostics, r'Application exception: re\.(?:error|PatternError):')
            self.assertIn('RemoteDisconnected', diagnostics)
            if len(calls) == 1:
                return completion({'summary':'Inspect source', 'actions':[{'type':'read','path':'app.py'}]})
            return completion({'summary':'Correct malformed pattern', 'actions':[
                {'type':'edit','path':'app.py','old':"pattern = '('",'new':"pattern = 'valid'"}]})
        engine = Engine(store, lambda models,stop,log,keys: Router(models,stop,log,transport))
        self.addCleanup(engine.close)
        run = engine.start('p')
        engine.thread.join(30)
        result = store.get('run', run['id'])
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual(len(calls), 2)
        self.assertTrue(result['implementation_stage_results'][-1]['passed'])
        self.assertIn("pattern = 'valid'", (self.root/'app.py').read_text())

    def test_protocol_retry_still_stops_at_three_attempts(self):
        self.write('app.py','value = 1\n')
        store=Store(self.base/'bounded-protocol-retry');self.addCleanup(store.close)
        store.put('model',model())
        store.put('project',validate_project({'id':'p','name':'bounded retry','root':str(self.root),
            'goal':'Change value to 2.', 'commands':'{python} -c "import app; assert app.value == 2"',
            'max_steps':1,'max_calls':5,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            calls.append(1)
            return {'model':'fixture','choices':[{'message':{'role':'assistant','content':'{"actions":[]} {"actions":[]}'},'finish_reason':'stop'}]}
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'failed')
        self.assertEqual(len(calls),3)
        self.assertEqual((self.root/'app.py').read_text(),'value = 1\n')

    def test_malformed_response_retry_does_not_consume_last_action_step(self):
        self.write('app.py','value = 1\n')
        store=Store(self.base/'last-step-retry');self.addCleanup(store.close)
        store.put('model',model())
        store.put('project',validate_project({'id':'p','name':'last step retry','root':str(self.root),
            'goal':'Change value to 2.', 'commands':'{python} -c "import app; assert app.value == 2"',
            'max_steps':1,'max_calls':3,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            calls.append(1)
            if len(calls)==1:
                return {'model':'fixture','choices':[{'message':{'role':'assistant','content':'{"actions":[]} {"actions":[]}'},'finish_reason':'stop'}]}
            return completion({'summary':'Fix','actions':[{'type':'edit','path':'app.py','old':'value = 1','new':'value = 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),2)
        self.assertEqual((self.root/'app.py').read_text(),'value = 2\n')

    def test_extra_json_objects_are_rejected_then_explained(self):
        self.write('app.py','value = 1\n')
        store=Store(self.base/'json-error-data');self.addCleanup(store.close)
        store.put('model',model())
        store.put('project',validate_project({'id':'p','name':'JSON recovery','root':str(self.root),
            'goal':'Change value to 2.', 'commands':'{python} -c "import app; assert app.value == 2"',
            'max_steps':4,'max_calls':4,'review':False,'model_preflight':False},store.folder))
        calls=[]
        def transport(base,route,key,body,timeout):
            payload=json.loads(body['messages'][1]['content']);calls.append(payload)
            if len(calls)==1:
                return {'model':'fixture','choices':[{'message':{'role':'assistant','content':'{"actions":[]} {"actions":[]}'},'finish_reason':'stop'}]}
            self.assertIn('combine all actions into its single actions array',payload['feedback'])
            self.assertEqual((self.root/'app.py').read_text(),'value = 1\n')
            return completion({'summary':'Fix','actions':[{'type':'edit','path':'app.py','old':'value = 1','new':'value = 2'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        result=store.get('run',run['id']);self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(len(calls),2)
        self.assertEqual((self.root/'app.py').read_text(),'value = 2\n')

    def execute(self, replies, max_steps):
        self.write('a.py', 'a=1\n')
        self.write('b.py', 'b=1\n')
        self.write('c.py', 'c=1\n')
        self.write('style.css', 'x\nx\nunique\n')
        store = Store(self.base / 'data')
        self.addCleanup(store.close)
        store.put('model', model())
        store.put('project', validate_project({
            'id': 'p', 'name': 'edit recovery', 'root': str(self.root),
            'goal': 'Replace unique with updated in style.css.',
            'commands': '{python} -c "from pathlib import Path; assert \'updated\' in Path(\'style.css\').read_text()"',
            'max_steps': max_steps, 'max_calls': max_steps,
            'review': False, 'model_preflight': False,
        }, store.folder))
        calls = []
        def transport(base, route, key, body, timeout):
            calls.append(json.loads(body['messages'][1]['content']))
            return completion(replies[min(len(calls)-1, len(replies)-1)])
        engine = Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport))
        self.addCleanup(engine.close)
        run = engine.start('p')
        engine.thread.join(30)
        return store.get('run', run['id']), calls

    def test_ambiguous_edit_allows_one_reread_after_stagnant_reads(self):
        replies = [{'summary': 'read', 'actions': [{'type': 'read', 'path': f'{c}.py'}]} for c in 'abc']
        replies += [
            {'summary': 'bad edit', 'actions': [{'type':'edit','path':'style.css','old':'x','new':'y'}]},
            {'summary': 'inspect', 'actions': [{'type':'read','path':'style.css'}]},
            {'summary': 'fix', 'actions': [{'type':'edit','path':'style.css','old':'unique','new':'updated'}], 'finish':True},
        ]
        result, calls = self.execute(replies, 6)
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual(len(calls), 6)
        self.assertIn('unique exact old string', calls[4]['feedback'])
        self.assertEqual((self.root / 'style.css').read_text(), 'x\nx\nupdated\n')

    def test_repeated_identical_ambiguous_edit_still_stops(self):
        reply = {'summary':'bad edit','actions':[{'type':'edit','path':'style.css','old':'x','new':'y'}]}
        result, calls = self.execute([reply], 8)
        self.assertEqual(result['status'], 'failed')
        self.assertLessEqual(len(calls), 4)
        self.assertEqual((self.root / 'style.css').read_text(), 'x\nx\nunique\n')
