import json
import threading
from pathlib import Path

from test_router import Base, model, completion
from router.engine import Engine, validate_project, compress_history, validate_review_evidence, validate_supervisor_evidence
from router.providers import Router
from router.store import Store
from router.verification import Verification, preflight, settings, fingerprint
from router.workspace import Workspace, files
from router.checks import run_checks, excerpt


class VerificationTests(Base):
    def test_supervisor_evidence_must_cite_a_current_failed_check(self):
        self.write('app.py','VALUE=1\n')
        failed={'fast':{'status':'failed','signature':fingerprint(files(self.root)),
            'commands':[['python','check.py']]},'static':{'status':'failed','signature':fingerprint(files(self.root))}}
        response={'diagnosis':'The value remains incorrect.','instruction':'Set the value to 2.',
            'evidence':[{'type':'check','name':'fast','detail':'the assertion reports the observed value 1'}]}
        self.assertEqual(validate_supervisor_evidence(response,failed,self.root),(True,''))
        static={**response,'evidence':[{'type':'check','name':'static','detail':'parser reported a syntax error'}]}
        self.assertEqual(validate_supervisor_evidence(static,failed,self.root),(True,''))
        for checks,evidence in (
            (failed,[{'type':'check','name':'unknown','detail':'missing check'}]),
            ({'fast':{'status':'passed','signature':fingerprint(files(self.root)),'commands':[['python','check.py']]}},
                response['evidence']),
            ({'fast':{'status':'failed','signature':'old','commands':[['python','check.py']]}},response['evidence']),
            (failed,[]),
        ):
            candidate={**response,'evidence':evidence}
            self.assertFalse(validate_supervisor_evidence(candidate,checks,self.root)[0])

    def test_review_evidence_must_reference_current_passing_checks(self):
        self.write('app.py','VALUE=2\n')
        assessment=[{'id':'R1','met':True,'evidence':[{'type':'check','name':'acceptance','detail':'asserted VALUE is 2'}]}]
        current={'acceptance':{'status':'passed','signature':fingerprint(files(self.root)),
            'commands':[['python','check.py']]}}
        self.assertEqual(validate_review_evidence(assessment,{'R1':'Value is 2'},current,self.root),(True,''))
        bad_cases=[
            ([{'type':'check','name':'fast','detail':'not present'}],current),
            ([{'type':'check','name':'acceptance','detail':'stale result'}],
                {'acceptance':{'status':'passed','signature':'stale','commands':[['python','check.py']]}}),
            ([{'type':'file','path':'missing.py','detail':'does not exist'}],current),
            ('acceptance passed',current),
        ]
        for evidence,available in bad_cases:
            bad=[{'id':'R1','met':True,'evidence':evidence}]
            self.assertFalse(validate_review_evidence(bad,{'R1':'Value is 2'},available,self.root)[0])

    def test_check_reports_mask_credential_values_before_persistence(self):
        verifier=self.make(checker=lambda *_args,**_kwargs:(False,'Traceback: api_key=supersecretvalue'))
        ok,report=verifier.check(self.root,[['python','-c','pass']])
        self.assertFalse(ok)
        self.assertNotIn('supersecretvalue',report)
        self.assertIn('[REDACTED]',report)

    def test_history_digest_keeps_decisions_errors_and_current_check_evidence_bounded(self):
        digest=compress_history('',{'step':2,'summary':'Updated pagination behavior',
            'actions':[('edit','src/list.py')],'source_changed':True,
            'feedback':'Integration check failed: expected next cursor',
            'verification':{'integration':{'status':'failed','current':True,'report':'expected next cursor'}}})
        self.assertIn('Updated pagination behavior',digest)
        self.assertIn('integration:failed/current',digest)
        self.assertIn('expected next cursor',digest)
        digest=compress_history(digest,{'step':3,'summary':'Fixed cursor handling'},max_chars=500)
        self.assertLessEqual(len(digest),500)
        self.assertIn('Fixed cursor handling',digest)

    def test_long_compiler_output_keeps_first_cause_and_final_status(self):
        self.write('verbose.py','print("FIRST_ROOT_CAUSE")\nprint("x"*50000)\nprint("FINAL_STATUS")\nraise SystemExit(1)')
        ok,report=run_checks(self.root,[['{python}','verbose.py']],10,threading.Event(),lambda s:None)
        self.assertFalse(ok)
        short=excerpt(report,1800)
        self.assertIn('FIRST_ROOT_CAUSE',short);self.assertIn('FINAL_STATUS',short)
        self.assertLessEqual(len(short),1800)
    def make(self, checker=None, **extra):
        self.project=validate_project(dict(name='Client',root=str(self.root),goal='Implement client',
            commands='{python} check.py',**extra),self.base/'data')
        self.work=Workspace(self.root,self.base/'run')
        self.records=[]
        self.verifier=Verification(self.work,self.project,threading.Event(),lambda s:None,
            **({'checker':checker} if checker else {}),record=self.records.append)
        return self.verifier

    def test_checks_run_on_exact_source_and_final_forces_rerun(self):
        self.write('check.py','print("ok")')
        calls=[]
        v=self.make(lambda *a:(calls.append(1) or True,'passed'))
        v.run('fast');v.run('fast');self.assertEqual(len(calls),1)
        self.work.apply([{'type':'write','path':'app.py','content':'x=2'}])
        self.assertFalse(v.evidence()['fast']['current'])
        v.run('fast');v.run('fast',final=True)
        self.assertEqual(len(calls),3)
        self.assertTrue(v.evidence()['fast']['current'])
        path=self.work.folder/'checks'/self.records[-1]['report_file']
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['report'],'passed')

    def test_bootstrap_missing_is_pending_but_cannot_finish(self):
        calls=[];v=self.make(lambda *a:(calls.append(1) or True,'passed'))
        self.assertEqual(v.run('fast')['status'],'pending')
        self.assertEqual(v.run('fast',final=True)['status'],'failed')
        self.assertEqual(calls,[])

    def test_failures_are_not_cached_and_explicit_verify_forces_passed_checks(self):
        self.write('check.py','pass');calls=[]
        def checker(*a):
            calls.append(1);return len(calls)>1,'provider state changed'
        v=self.make(checker)
        self.assertFalse(v.run('fast')['ok'])
        self.assertTrue(v.run('fast')['ok'])
        v.run('fast');self.assertEqual(len(calls),2)
        v.run_all(selection=['fast'],force=True);self.assertEqual(len(calls),3)

    def test_baseline_tests_protected_and_new_tests_allowed(self):
        self.write('tests/test_contract.py','assert True')
        v=self.make()
        for kind in ('write','edit','delete'):
            with self.subTest(kind=kind),self.assertRaisesRegex(ValueError,'заборонена'):
                v.guard_actions([{'type':kind,'path':'tests/test_contract.py'}])
        v.guard_actions([{'type':'write','path':'tests/test_new.py'}])
        v.guard_actions([{'type':'read','path':'tests/test_contract.py'}])

    def test_required_identifiers_are_checked_from_python_ast_and_filesystem(self):
        self.write('src/service.py','class Service:\n    def start(self, port):\n        return port\n')
        v=self.make(required_identifiers=[
            {'kind':'file','path':'src/service.py'},
            {'kind':'class','path':'src/service.py','name':'Service'},
            {'kind':'function','path':'src/service.py','name':'start'},
            {'kind':'parameter','path':'src/service.py','name':'port'}])
        self.assertTrue(v.static(final=True)[0])
        v.project['required_identifiers'].append({'kind':'function','path':'src/service.py','name':'serve'})
        ok,report=v.static(final=True)
        self.assertFalse(ok);self.assertIn("required function identifier 'serve'",report)

    def test_identifiers_and_filenames_explicitly_named_in_goal_are_locally_enforced(self):
        self.write('names.py','class NameTools:\n    def join_names(self, names, *, separator=", "):\n        return separator.join(names)\n')
        project=validate_project(dict(name='Names',root=str(self.root),
            goal='Implement function `join_names` with parameter `separator` in class `NameTools` in `names.py`.',commands=''),self.base/'data')
        self.assertIn({'kind':'function','name':'join_names'},project['required_identifiers'])
        self.assertIn({'kind':'parameter','name':'separator'},project['required_identifiers'])
        self.assertIn({'kind':'class','name':'NameTools'},project['required_identifiers'])
        self.assertIn({'kind':'file','path':'names.py'},project['required_identifiers'])
        v=Verification(Workspace(self.root,self.base/'auto-id-run'),project,threading.Event(),lambda _:None,
            checker=lambda *a:(True,'passed'))
        self.assertTrue(v.static(final=True)[0])
        self.write('names.py','def join_names(values):\n    return values\n')
        v=Verification(Workspace(self.root,self.base/'auto-id-run2'),project,threading.Event(),lambda _:None,
            checker=lambda *a:(True,'passed'))
        self.assertFalse(v.static(final=True)[0])

    def test_authored_tests_gate_requires_changed_test_file_and_current_test_runner(self):
        (self.root/'tests').mkdir()
        self.write('check.py','pass\n')
        v=self.make(lambda *a:(True,'passed'),
            fast_commands='{python} -m unittest discover -s tests',
            editable_test_files=['tests/test_authored.py'],authored_test_files=['tests/test_authored.py'],
            require_authored_tests=True)
        ok,report=v.run_all(final=True)
        self.assertFalse(ok);self.assertIn('authored test файл',report)
        v.workspace.apply([{'type':'write','path':'tests/test_authored.py','content':'import unittest\nclass T(unittest.TestCase):\n def test_contract(self): self.assertTrue(True)\n'}])
        ok,report=v.run_all(final=True,force=True)
        self.assertTrue(ok,report)

    def test_authored_tests_configuration_is_explicit_and_exact(self):
        with self.assertRaises(ValueError):settings({'require_authored_tests':True})
        with self.assertRaises(ValueError):settings({'require_authored_tests':True,
            'authored_test_files':['test_new.py'],'editable_test_files':[]})

    def test_checker_cannot_change_protected_tests(self):
        self.write('check.py','pass');self.write('tests/test_contract.py','assert True')
        def checker(root,*a):
            (root/'tests/test_contract.py').write_text('assert False')
            return True,'passed'
        v=self.make(checker)
        with self.assertRaisesRegex(ValueError,'Початкові тести змінені'):v.run('fast')

    def test_checker_modifying_source_invalidates_success(self):
        self.write('check.py','pass')
        def checker(root,*a):
            (root/'app.py').write_text('x=3')
            return True,'passed'
        v=self.make(checker)
        self.assertFalse(v.run('fast')['ok'])
        self.assertFalse(v.evidence()['fast']['current'])

    def test_standard_browser_test_artifacts_do_not_change_source_evidence(self):
        self.write('check.py','pass')
        def checker(root,*a):
            (root/'test-results').mkdir(exist_ok=True)
            (root/'test-results'/'.last-run.json').write_text('{"status":"passed"}')
            (root/'playwright-report').mkdir(exist_ok=True)
            (root/'playwright-report'/'index.html').write_text('<p>Report</p>')
            return True,'browser tests passed'
        v=self.make(checker)
        self.assertTrue(v.run('fast')['ok'])
        self.assertTrue(v.evidence()['fast']['current'])
        self.assertEqual(self.work.changes(),[])

    def test_required_files_not_replaced_by_zero_exit(self):
        self.write('check.py','pass')
        v=self.make(lambda *a:(True,'passed'),required_files='src/*.py\ntests/integration/*')
        ok,report=v.run_all(final=True)
        self.assertFalse(ok);self.assertIn('src/*.py',report)
        self.assertFalse(v.evidence()['static']['ok'])

    def test_static_reports_survive_reads_and_remote_assets_allowed(self):
        self.write('index.html','<p>page</p>')
        v=self.make(lambda *a:(True,'passed'))
        self.work.apply([{'type':'write','path':'index.html','content':'<script src="missing.js"></script>'}])
        ok,report=v.run_all(final=True)
        self.assertFalse(ok);self.assertIn('missing.js',v.evidence()['static']['report'])
        self.work.apply([{'type':'write','path':'index.html','content':'<iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe><script src="https://example.org/a.js"></script>'}])
        self.assertTrue(v.static(final=True)[0])

    def test_syntax_failure_blocks_final_only_in_a_changed_module(self):
        self.write('broken.py','def broken(')
        v=self.make(lambda *a:(True,'passed'))
        self.assertTrue(v.static(final=True)[0])
        self.work.apply([{'type':'write','path':'broken.py','content':'def still_broken('}])
        self.assertFalse(v.run_all(final=True)[0])
        self.assertIn('broken.py',v.evidence()['static']['report'])

    def test_client_requires_all_layers_and_review(self):
        v=self.make(verification_profile='client')
        with self.assertRaisesRegex(ValueError,'integration_commands'):preflight(self.project)
        self.project.update(integration_commands='{python} integration.py',e2e_commands='{python} browser.py',criteria='Search works',required_files='app.py')
        with self.assertRaisesRegex(ValueError,'рев’ю'):preflight(self.project)
        self.project['review']=True;preflight(self.project)

    def test_legacy_regression_remains_mandatory(self):
        v=self.make(fast_commands='{python} fast.py')
        self.assertIn('regression',v.commands)
        self.assertEqual(v.commands['regression'],[['{python}','check.py']])

    def test_settings_reject_paths_and_bad_types(self):
        for data in ({'required_files':'../outside'}, {'auto_verify':'true'}, {'verification_profile':'unknown'}):
            with self.subTest(data=data),self.assertRaises(ValueError):settings(data)


class LoopVerificationTests(Base):
    def setUp(self):
        super().setUp()
        self.store=Store(self.base/'data');self.addCleanup(self.store.close)
        self.write('app.py','VALUE=0\n')
        self.write('check.py','from app import VALUE\nassert VALUE==2, "expected repaired value 2"\nprint("contract passed")')
        self.project=validate_project(dict(id='p',name='client',root=str(self.root),goal='Fix contract',
            commands='{python} check.py',max_steps=12),self.store.folder)

    def execute(self, transport, checker=None, **extra):
        self.project.update(extra);self.store.put('project',self.project)
        self.store.put('model',model(roles=['code','review']))
        engine=Engine(self.store,lambda models,stop,log,keys:Router(models,stop,log,transport),
            **({'checker':checker} if checker else {}))
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(20)
        self.assertFalse(engine.thread.is_alive(),'engine hung')
        return self.store.get('run',run['id'])

    def test_model_preflight_precedes_code_and_records_model_and_context(self):
        calls=[]
        def transport(base,route,key,body,timeout):
            calls.append(body)
            if len(calls)==1:
                self.assertIn('connectivity preflight',body['messages'][0]['content'])
                payload=json.loads(body['messages'][1]['content'])
                self.assertEqual(payload['purpose'],'LowForge preflight')
                return completion({'summary':'model preflight ready','actions':[],'finish':True,
                    'verify':False,'check_stage':None,'blocked':None},model='fixture-serving-id')
            self.assertIn('Fix contract',body['messages'][1]['content'])
            return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=0','new':'VALUE=2'}],
                'finish':True})
        run=self.execute(transport,model_preflight=True)
        self.assertEqual(run['status'],'done',run['error'])
        self.assertEqual(len(calls),2)
        self.assertTrue(run['preflight']['ok'])
        self.assertEqual(run['preflight']['model'],'test-model')
        self.assertEqual(run['preflight']['server_model'],'fixture-serving-id')
        self.assertGreater(run['preflight']['context_chars_tested'],2048)

    def test_failed_model_preflight_stops_before_workspace_changes(self):
        calls=[]
        def transport(*_args):
            calls.append(1)
            return completion({'summary':'wrong response','actions':[],'finish':True,'verify':False,
                'check_stage':None,'blocked':None})
        run=self.execute(transport,model_preflight=True)
        self.assertEqual(run['status'],'failed')
        self.assertIn('preflight',run['error'].lower())
        self.assertEqual(calls,[1])
        self.assertEqual((self.root/'app.py').read_text(encoding='utf-8'),'VALUE=0\n')
        self.assertNotIn('work_dir',run)

    def test_failure_is_visible_before_finish_and_model_repairs_it(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            c=json.loads(body['messages'][1]['content']);seen.append(c)
            if len(seen)==1:return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=0','new':'VALUE=1'}]})
            self.assertIn('expected repaired value 2',c['verification']['fast']['report'])
            self.assertTrue(c['verification']['fast']['current'])
            self.assertEqual(c['recent_steps'][-1]['step'],1)
            return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=1','new':'VALUE=2'}],'finish':True})
        run=self.execute(transport)
        self.assertEqual(run['status'],'done',run['error'])
        self.assertEqual(run['checks'][1]['step'],1)
        self.assertFalse(run['checks'][1]['final'])
        self.assertEqual(run['retry_metrics']['verification'],1)
        self.assertIn('VALUE=2',(self.root/'app.py').read_text())

    def test_missing_generated_behavior_specs_publish_once_as_unverified(self):
        def transport(*_args):
            return completion({'actions':[{'type':'edit','path':'app.py',
                'old':'VALUE=0','new':'VALUE=2'}],'finish':True})
        run=self.execute(transport)
        self.assertEqual(run['calls'],1)
        self.assertEqual(run['status'],'done',run.get('error'))
        self.assertEqual(run['verification_status'],'unverified')
        self.assertEqual(run['completion_status'],'unverified')
        self.assertTrue(run['published_unverified'])
        self.assertEqual((self.root/'app.py').read_text(encoding='utf-8'),'VALUE=2\n')

    def test_explicit_check_without_edit_is_supported(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append(json.loads(body['messages'][1]['content']))
            if len(seen)==1:return completion({'verify':True,'check_stage':'fast'})
            self.assertIn('fast',seen[-1]['verification'])
            return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=0','new':'VALUE=2'}],'finish':True})
        self.assertEqual(self.execute(transport,auto_verify=False)['status'],'done')

    def test_passing_unit_tests_cannot_bypass_failed_e2e(self):
        self.write('browser.py','raise SystemExit("UI search broken")')
        def transport(*a):return completion({'actions':[{'type':'write','path':'app.py','content':'VALUE=2\n'},
            {'type':'write','path':'candidate.txt','content':'new'}],'finish':True})
        run=self.execute(transport,e2e_commands='{python} browser.py')
        self.assertEqual(run['status'],'failed');self.assertFalse((self.root/'candidate.txt').exists())
        self.assertIn('UI search broken',run['report']);self.assertLessEqual(run['calls'],5)

    def test_repeated_final_failures_stop_early(self):
        run=self.execute(lambda *a:completion({'finish':True}))
        self.assertEqual(run['status'],'done');self.assertEqual(run['calls'],3)
        self.assertEqual(run['verification_status'],'unverified')
        self.assertEqual(run['completion_status'],'unverified')
        self.assertTrue(run['published_unverified'])
        self.assertEqual(run['verification_repair_attempts'],2)
        self.assertEqual((self.root/'app.py').read_text(encoding='utf-8'),'VALUE=0\n')
        self.assertTrue((self.base/'data'/'runs'/run['id']/'publication.json').exists())

    def test_repeated_reads_stop_early(self):
        def transport(base,route,key,body,timeout):
            self.assertIn('app.py',json.loads(body['messages'][1]['content'])['observations'])
            return completion({'actions':[{'type':'read','path':'app.py'}]})
        run=self.execute(transport)
        # Prefetched content is already known: neither repeated read adds new information.
        self.assertEqual(run['status'],'failed');self.assertEqual(run['calls'],2)
        self.assertIn('цикл без прогресу',run['error'])

    def test_nonprefetched_source_allows_one_fresh_read_before_loop_guard(self):
        for i in range(13):self.write(f'data{i}.txt','fixture')
        run=self.execute(lambda *a:completion({'actions':[{'type':'read','path':'app.py'}]}))
        self.assertEqual(run['status'],'failed');self.assertEqual(run['calls'],3)
        self.assertIn('цикл без прогресу',run['error'])

    def test_review_sees_unchanged_source_and_requires_criterion_evidence(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            if body['messages'][0]['content'].startswith('Review '):
                c=json.loads(body['messages'][1]['content']);seen.append(c)
                self.assertIn('app.py',c['observations'])
                return completion({'approved':True,'issues':[], 'criteria':[]})
            return completion({'finish':True})
        run=self.execute(transport,checker=lambda *a:(True,'passed'),review=True,criteria='History survives restart')
        self.assertEqual(run['status'],'failed');self.assertTrue(seen)
        self.assertIn('без виправлення',run['error'])

    def test_review_with_concrete_criteria_allows_publish(self):
        def transport(base,route,key,body,timeout):
            if body['messages'][0]['content'].startswith('Review '):
                return completion({'approved':True,'issues':[], 'criteria':[{'id':'R1','met':True,'evidence':[
                    {'type':'check','name':'fast','detail':'contract asserts app.VALUE equals 2'},
                    {'type':'file','path':'check.py','detail':'asserts the required value'}]}]})
            return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=0','new':'VALUE=2'}],'finish':True})
        run=self.execute(transport,review=True,criteria='Value is 2')
        self.assertEqual(run['status'],'done',run['error'])
        self.assertEqual(run['review']['criteria'][0]['id'],'R1')

    def test_review_cannot_publish_with_unknown_check_as_criterion_evidence(self):
        edited={'value':False}
        def transport(base,route,key,body,timeout):
            if body['messages'][0]['content'].startswith('Review '):
                return completion({'approved':True,'issues':[], 'criteria':[{'id':'R1','met':True,'evidence':[
                    {'type':'check','name':'imaginary','detail':'claimed to pass'}]}]})
            if not edited['value']:
                edited['value']=True
                return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=0','new':'VALUE=2'}],'finish':True})
            return completion({'finish':True,'actions':[]})
        run=self.execute(transport,review=True,criteria='Value is 2')
        self.assertEqual(run['status'],'failed')
        self.assertEqual((self.root/'app.py').read_text(encoding='utf-8'),'VALUE=0\n')
        logs='\n'.join(event['text'] for event in self.store.events(run['id']))
        self.assertIn('Cited checks must have passed on the current source snapshot',logs)

    def test_malformed_review_is_retried_and_never_accepted_as_approval(self):
        reviews=[]
        def transport(base,route,key,body,timeout):
            if body['messages'][0]['content'].startswith('Review '):
                reviews.append(body)
                if len(reviews)==1:return {'choices':[{'message':{'content':'Not JSON'}}]}
                self.assertIn('protocol error',json.loads(body['messages'][1]['content'])['feedback'])
                return completion({'approved':True,'issues':[]})
            return completion({'finish':True})
        run=self.execute(transport,review=True,checker=lambda *a:(True,'passed'))
        self.assertEqual(run['status'],'done',run['error']);self.assertEqual(len(reviews),2)

    def test_three_invalid_api_responses_stop_without_publication(self):
        run=self.execute(lambda *a:{'choices':[{'message':{'content':'Not JSON'}}]})
        self.assertEqual(run['status'],'failed');self.assertEqual(run['calls'],3)
        self.assertEqual((self.root/'app.py').read_text(),'VALUE=0\n')

    def test_reviewer_can_request_a_file_in_bounded_loop(self):
        reviews=[]
        def transport(base,route,key,body,timeout):
            if body['messages'][0]['content'].startswith('Review '):
                c=json.loads(body['messages'][1]['content']);reviews.append(c)
                if len(reviews)==1:return completion({'read_files':['app.py']})
                self.assertIn('app.py',c['observations'])
                return completion({'approved':True,'issues':[]})
            return completion({'finish':True})
        run=self.execute(transport,review=True,checker=lambda *a:(True,'passed'))
        self.assertEqual(run['status'],'done',run['error']);self.assertEqual(len(reviews),2)

    def test_planner_protocol_failure_is_retried_before_code(self):
        plans=[]
        def transport(base,route,key,body,timeout):
            if body['messages'][0]['content'].startswith('Plan '):
                plans.append(body)
                if len(plans)==1:return {'choices':[{'message':{'content':'I will plan the work.'}}]}
                return completion({'plan':['Repair value','Run contract']})
            return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=0','new':'VALUE=2'}],'finish':True})
        self.store.put('project',self.project);self.store.put('model',model(roles=['plan','code']))
        engine=Engine(self.store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(15)
        result=self.store.get('run',run['id'])
        self.assertEqual(result['status'],'done',result['error']);self.assertEqual(len(plans),2)

    def test_independent_supervisor_escalates_repeated_executor_failure(self):
        calls={'primary':0,'backup':0,'supervisor':0};packages=[]
        primary=model('primary',roles=['code','supervisor']);primary['model']='primary-model'
        backup=model('backup',roles=['code']);backup['model']='backup-model';backup['priority']=20
        supervisor=model('supervisor',roles=['supervisor','plan']);supervisor['model']='supervisor-model';supervisor['priority']=5
        self.store.put('project',self.project)
        for profile in (primary,backup,supervisor):self.store.put('model',profile)
        plan_calls=[]
        def transport(base,route,key,body,timeout):
            model_id=body['model'];payload=json.loads(body['messages'][1]['content'])
            if model_id=='primary-model':
                calls['primary']+=1
                if calls['primary']==1:return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=0','new':'VALUE=1'}]})
                return completion({'finish':True})
            if model_id=='supervisor-model':
                if body['messages'][0]['content'].startswith('Plan '):
                    plan_calls.append('initial')
                    return completion({'plan':['Inspect failing contract','Implement required value']})
                if body['messages'][0]['content'].startswith('Revise '):
                    plan_calls.append('replan')
                    self.assertIn('Set the value to 2',payload['feedback'])
                    return completion({'plan':['Replace the failed constant approach','Run the acceptance contract']})
                calls['supervisor']+=1;packages.append(payload)
                self.assertIn('expected repaired value 2',payload['failure_report'])
                self.assertEqual(payload['failed_executor'],'primary')
                self.assertIn('VALUE=1',payload['diff'])
                return completion({'diagnosis':'The implementation remains at 1 after two failed checks.',
                    'instruction':'Set the value to 2 and rerun the contract.',
                    'evidence':[{'type':'check','name':'fast','detail':'assertion reports actual value 1'}]})
            calls['backup']+=1
            self.assertIn('Set the value to 2',payload['feedback'])
            return completion({'actions':[{'type':'edit','path':'app.py','old':'VALUE=1','new':'VALUE=2'}],'finish':True})
        engine=Engine(self.store,lambda models,stop,log,keys:Router(models,stop,log,transport))
        self.addCleanup(engine.close)
        queued=engine.start('p');engine.thread.join(20)
        run=self.store.get('run',queued['id'])
        self.assertEqual(run['status'],'done',run['error'])
        self.assertEqual(calls,{'primary':3,'backup':1,'supervisor':1})
        self.assertEqual(plan_calls,['initial','replan'])
        self.assertEqual(run['plan'],['Replace the failed constant approach','Run the acceptance contract'])
        self.assertEqual(len(run['replans']),1)
        self.assertEqual(run['replans'][0]['previous_plan'],['Inspect failing contract','Implement required value'])
        self.assertEqual(len(run['escalations']),1)
        self.assertIn('diagnosis',run['escalations'][0])
