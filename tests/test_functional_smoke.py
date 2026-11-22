"""Fast, local smoke checks for LowForge's main functional surfaces."""
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from router.engine import validate_project
from router.providers import Router, validate_model
from router.server import Handler, diagnostic_report, storage_report
from router.store import Store
from router.verification import Verification
from router.workspace import Workspace

TEMP=Path(__file__).resolve().parent.parent/'.test-temp'
TEMP.mkdir(exist_ok=True)


class FunctionalSmokeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=TEMP)
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
        self.root=self.base/'project';self.root.mkdir()

    def test_persistent_store_and_interrupted_run_recovery(self):
        store=Store(self.base/'data')
        self.assertEqual(store.db.execute('PRAGMA user_version').fetchone()[0],Store.SCHEMA_VERSION)
        self.assertEqual(store.integrity,'ok')
        store.put('run',{'id':'run-1','status':'running'})
        store.put('run',{'id':'run-2','status':'awaiting_approval'})
        store.close()
        store=Store(self.base/'data')
        self.addCleanup(store.close)
        store.recover()
        self.assertEqual(store.get('run','run-1')['status'],'interrupted')
        self.assertEqual(store.get('run','run-2')['status'],'interrupted')

    def test_diagnostic_export_contains_aggregates_but_no_user_content_or_paths(self):
        store=Store(self.base/'diagnostics');self.addCleanup(store.close)
        store.put('model',{'id':'private-model','name':'Private model','model':'private-provider-id','base':'http://private-host/v1'})
        store.put('project',{'id':'p','name':'Private project','root':str(self.root),'goal':'private task'})
        store.put('run',{'id':'r','status':'done','project_config':{'root':str(self.root),'goal':'private task'},
                         'report':'token=supersecret','calls':3,'step':2,
                         'usage':{'input_tokens':120,'output_tokens':40}})
        report=diagnostic_report(store);serialized=json.dumps(report)
        self.assertEqual(report['runs'],{'runs':1,'steps':2,'calls':3,'input_tokens':120,'output_tokens':40})
        self.assertEqual(report['run_statuses'],{'done':1})
        for private_value in ('private-model','Private model','private-provider-id','private-host',
                              'Private project','private task',str(self.root),'supersecret','token='):
            self.assertNotIn(private_value,serialized)
        self.assertIn('No prompts',report['privacy'])

    def test_corrupt_run_record_is_quarantined_without_blocking_other_runs(self):
        store=Store(self.base/'corrupt-data');self.addCleanup(store.close)
        store.put('run',{'id':'good','status':'running'})
        store.put('run',{'id':'bad','status':'running'})
        with store.db:store.db.execute("UPDATE records SET data='{broken' WHERE kind='run' AND id='bad'")
        store.recover()
        self.assertEqual(store.get('run','good')['status'],'interrupted')
        self.assertEqual(store.all('run'),[store.get('run','good')])
        row=store.db.execute("SELECT data FROM quarantine WHERE kind='run' AND id='bad'").fetchone()
        self.assertEqual(row[0],'{broken')

    def test_store_rejects_unbounded_record_payloads(self):
        store=Store(self.base/'oversized-records');self.addCleanup(store.close)
        with self.assertRaisesRegex(ValueError,'ліміт 16 MiB'):
            store.put('run',{'id':'huge','data':'x'*(16*1024*1024)})

    def test_store_refuses_a_database_from_a_newer_schema(self):
        import sqlite3
        folder=self.base/'future-data';folder.mkdir()
        db=sqlite3.connect(folder/'router.sqlite3')
        db.execute('PRAGMA user_version=999');db.close()
        with self.assertRaisesRegex(ValueError,'новішу схему'):
            Store(folder)

    def test_store_migrates_v1_without_losing_records(self):
        import sqlite3
        folder=self.base/'v1-data';folder.mkdir()
        db=sqlite3.connect(folder/'router.sqlite3')
        db.executescript("CREATE TABLE records(kind TEXT,id TEXT,data TEXT,PRIMARY KEY(kind,id));"
                         "CREATE TABLE events(seq INTEGER PRIMARY KEY,run TEXT,at REAL,text TEXT);"
                         "PRAGMA user_version=1;")
        db.execute('INSERT INTO records VALUES(?,?,?)',('model','m1','{"id":"m1"}'));db.commit();db.close()
        store=Store(folder);self.addCleanup(store.close)
        self.assertEqual(store.get('model','m1')['id'],'m1')
        self.assertEqual(store.db.execute('PRAGMA user_version').fetchone()[0],2)
        self.assertIsNotNone(store.db.execute("SELECT name FROM sqlite_master WHERE name='quarantine'").fetchone())

    def test_event_logs_mask_common_credential_values(self):
        store=Store(self.base/'redacted-data');self.addCleanup(store.close)
        store.log('run-1','Authorization: Bearer abcdefghijklmnopqrstuvwxyz api_key=supersecretvalue')
        text=store.events('run-1')[0]['text']
        self.assertNotIn('abcdefghijklmnopqrstuvwxyz',text)
        self.assertNotIn('supersecretvalue',text)
        self.assertIn('[REDACTED]',text)

    def test_store_backup_is_atomic_readable_and_integrity_checked(self):
        store=Store(self.base/'backup-data')
        self.addCleanup(store.close)
        store.put('model',{'id':'m1','name':'fixture'})
        result=store.backup()
        self.assertEqual(result['integrity'],'ok')
        import sqlite3
        connection=sqlite3.connect(result['path'])
        try:
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(json.loads(connection.execute("SELECT data FROM records WHERE kind='model'").fetchone()[0])['id'],'m1')
        finally:
            connection.close()

    def test_storage_report_and_cleanup_preserve_recoverable_runs(self):
        store=Store(self.base/'storage-data');self.addCleanup(store.close)
        runs_dir=store.folder/'runs'
        done_id='a'*32;failed_id='b'*32
        for run_id,status in ((done_id,'done'),(failed_id,'failed')):
            target=runs_dir/run_id/'work';target.mkdir(parents=True)
            (target/'large.log').write_bytes(b'x'*4096)
            store.put('run',{'id':run_id,'status':status,'created':1,'finished':2})
            store.log(run_id,'fixture event')
        storage=storage_report(store)
        self.assertGreaterEqual(storage['runs_bytes'],8192)
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=SimpleNamespace(lock=threading.RLock(),active=None),store=store)
        result=handler.action('/api/cleanup',{'older_than_days':30})
        self.assertEqual(result['removed'],1)
        self.assertGreaterEqual(result['freed_bytes'],4096)
        self.assertEqual([run['id'] for run in store.all('run')],[failed_id])
        self.assertTrue((runs_dir/failed_id).is_dir())
        self.assertEqual(store.events(done_id),[])

    def test_workspace_search_index_checkpoint_and_publish(self):
        (self.root/'app.py').write_text('def main():\n    return 1\n',encoding='utf-8')
        work=Workspace(self.root,self.base/'run')
        self.assertIn('main@1',work.index())
        self.assertIn('app.py',work.search('return'))
        actions=[{'type':'edit','path':'app.py','old':'return 1','new':'return 2'}]
        work.capture_step(actions,1);work.apply(actions)
        self.assertEqual(work.rollback_last(),1)
        work.apply(actions)
        self.assertEqual(work.publish(),['app.py'])
        self.assertIn('return 2',(self.root/'app.py').read_text(encoding='utf-8'))

    def test_provider_role_json_protocol_and_metrics(self):
        profile=validate_model({'id':'local','name':'Local','model':'fixture','base':'http://127.0.0.1:1234/v1','roles':['code']})
        response={'choices':[{'message':{'content':json.dumps({'finish':True})},'finish_reason':'stop'}],
                  'usage':{'prompt_tokens':4,'completion_tokens':2}}
        router=Router([profile],threading.Event(),lambda _message:None,lambda *_args:response)
        value,selected=router.complete('code','Return JSON',lambda _model:'task')
        self.assertTrue(value['finish']);self.assertEqual(selected,'local')
        self.assertEqual(router.usage,{'input_tokens':4,'output_tokens':2})
        self.assertEqual(router.metrics['roles']['code']['calls'],1)

    def test_model_probe_checks_chat_api_without_returning_model_text(self):
        profile=validate_model({'id':'local','name':'Local','model':'fixture','base':'http://127.0.0.1:1234/v1','roles':['code']})
        store=Store(self.base/'probe-data');self.addCleanup(store.close);store.put('model',profile)
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=SimpleNamespace(keys={}),store=store)
        fixture={'choices':[{'message':{'content':'READY'},'finish_reason':'stop'}],
                 'usage':{'prompt_tokens':2,'completion_tokens':1},'model':'fixture'}
        with patch('router.server.profile_request',return_value=fixture) as request:
            result=handler.action('/api/probe',{'id':'local'})
        self.assertTrue(result['ok']);self.assertEqual(result['server_model'],'fixture')
        self.assertNotIn('content',result);request.assert_called_once()

    def test_model_probe_uses_saved_responses_profile_without_exposing_text(self):
        profile=validate_model({'id':'native','name':'Native','model':'fixture','base':'http://127.0.0.1:1/v1',
                                'api_protocol':'responses'})
        store=Store(self.base/'native-probe');self.addCleanup(store.close);store.put('model',profile)
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=SimpleNamespace(keys={}),store=store)
        fixture={'object':'response','status':'completed','model':'fixture','output':[
            {'type':'message','role':'assistant','phase':'final_answer',
             'content':[{'type':'output_text','text':'READY'}]}]}
        with patch('router.providers.request',return_value=fixture) as transport:
            result=handler.action('/api/probe',{'id':'native'})
        self.assertTrue(result['ok']);self.assertEqual(result['api_protocol'],'responses')
        self.assertEqual(transport.call_args.args[1],'/responses')
        self.assertEqual(transport.call_args.args[3]['max_output_tokens'],64)
        self.assertNotIn('READY',json.dumps(result))

    def test_selective_rollback_api_restores_requested_checkpoint(self):
        (self.root/'app.py').write_text('value=0\n',encoding='utf-8')
        project=validate_project({'id':'p','name':'rollback','goal':'test rollback','root':str(self.root),
                                  'commands':'{python} -c "pass"'},self.base/'api-data')
        store=Store(self.base/'api-data');self.addCleanup(store.close)
        folder=store.folder/'runs'/'run1';work=Workspace(self.root,folder)
        first=[{'type':'edit','path':'app.py','old':'value=0','new':'value=1'}]
        work.capture_step(first,1);work.apply(first)
        second=[{'type':'edit','path':'app.py','old':'value=1','new':'value=2'}]
        work.capture_step(second,2);work.apply(second)
        store.put('run',{'id':'run1','project':'p','project_config':project,'status':'failed',
                         'work_dir':str(work.work),'rollback_available':True,'step':2,'next_step':3,
                         'changed':['app.py'],'calls':0})
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=SimpleNamespace(lock=threading.RLock(),active=None),store=store)
        result=handler.action('/api/rollback',{'id':'run1','step':2})
        self.assertEqual(result['next_step'],2);self.assertEqual(result['step'],1)
        self.assertEqual(work.text('app.py'),'value=1\n')

    def test_user_commit_includes_only_verified_run_paths_and_keeps_other_staging(self):
        import subprocess
        root=self.root
        def git(*args):
            return subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True)
        for args in (('init','-q'),('config','user.email','test@example.invalid'),('config','user.name','Test')):
            result=git(*args);self.assertEqual(result.returncode,0,result.stderr)
        (root/'app.py').write_text('value = 1\n',encoding='utf-8')
        (root/'unrelated.txt').write_text('base\n',encoding='utf-8')
        self.assertEqual(git('add','.').returncode,0)
        self.assertEqual(git('commit','-qm','initial').returncode,0)
        (root/'app.py').write_text('value = 2\n',encoding='utf-8')
        (root/'new.py').write_text('answer = 42\n',encoding='utf-8')
        (root/'unrelated.txt').write_text('user staged change\n',encoding='utf-8')
        self.assertEqual(git('add','--','unrelated.txt').returncode,0)
        store=Store(self.base/'commit-data');self.addCleanup(store.close)
        run_id='c'*32;folder=store.folder/'runs'/run_id
        work=folder/'work';backup=folder/'backup';work.mkdir(parents=True);backup.mkdir()
        (work/'app.py').write_text('value = 2\n',encoding='utf-8')
        (work/'new.py').write_text('answer = 42\n',encoding='utf-8')
        (backup/'app.py').write_text('value = 1\n',encoding='utf-8')
        (backup/'unrelated.txt').write_text('base\n',encoding='utf-8')
        (folder/'publication.json').write_text(json.dumps({'state':'committed','changed':['app.py','new.py']}),encoding='utf-8')
        project={'root':str(root)}
        store.put('run',{'id':run_id,'project':'p','project_config':project,'status':'done',
                         'changed':['app.py','new.py']})
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=SimpleNamespace(lock=threading.RLock(),active=None),store=store)
        result=handler.action('/api/commit',{'id':run_id,'message':'reviewed run'})
        self.assertEqual(result['paths'],['app.py','new.py'])
        committed=git('diff-tree','--no-commit-id','--name-only','-r','HEAD').stdout.splitlines()
        self.assertEqual(set(committed),{'app.py','new.py'})
        self.assertEqual(git('diff','--cached','--name-only').stdout.splitlines(),['unrelated.txt'])

    def test_user_commit_refuses_source_changed_after_verified_run(self):
        import subprocess
        from router.gitops import create_user_commit
        root=self.root
        def git(*args):return subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True)
        for args in (('init','-q'),('config','user.email','test@example.invalid'),('config','user.name','Test')):
            self.assertEqual(git(*args).returncode,0)
        (root/'app.py').write_text('value = 1\n',encoding='utf-8');git('add','.');self.assertEqual(git('commit','-qm','initial').returncode,0)
        folder=self.base/'r';work=folder/'work';backup=folder/'backup';work.mkdir(parents=True);backup.mkdir()
        (backup/'app.py').write_text('value = 1\n',encoding='utf-8')
        (work/'app.py').write_text('value = 2\n',encoding='utf-8')
        (root/'app.py').write_text('value = user edit\n',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'змінився після запуску'):
            create_user_commit(root,work,backup,['app.py'],'refuse conflict')

    def test_user_commit_rejects_unfinished_run(self):
        store=Store(self.base/'unfinished-commit');self.addCleanup(store.close)
        store.put('run',{'id':'d'*32,'status':'failed','changed':['app.py']})
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=SimpleNamespace(lock=threading.RLock(),active=None),store=store)
        with self.assertRaisesRegex(ValueError,'лише для завершеного запуску'):
            handler.action('/api/commit',{'id':'d'*32,'message':'should not commit'})

    def test_project_configuration_and_verification_pipeline(self):
        project=validate_project({'name':'Smoke','goal':'verify the local harness','root':str(self.root),
                                  'commands':'{python} -c "pass"','resource_profile':'low'},self.base/'data')
        self.assertEqual(project['resource_profile'],'low')
        self.assertFalse(project['adaptive_routing'])
        self.assertEqual(project['git_isolation'],'none')
        self.assertFalse(project['publish_approval'])
        approval=validate_project({'name':'Approval','goal':'confirm before publication','root':str(self.root),
            'commands':'{python} -c "pass"','publish_approval':True},self.base/'approval-data')
        self.assertTrue(approval['publish_approval'])
        with self.assertRaisesRegex(ValueError,'publish_approval'):
            validate_project({'name':'Approval','goal':'reject bad value','root':str(self.root),
                'commands':'{python} -c "pass"','publish_approval':'yes'},self.base/'approval-data')
        isolated=validate_project({'name':'Isolated','goal':'use a clean Git worktree','root':str(self.root),
            'commands':'{python} -c "pass"','git_isolation':'worktree'},self.base/'worktree-data')
        self.assertEqual(isolated['git_isolation'],'worktree')
        adaptive=validate_project({'name':'Adaptive','goal':'route from evidence','root':str(self.root),
            'commands':'{python} -c "pass"','adaptive_routing':True},self.base/'adaptive-data')
        self.assertTrue(adaptive['adaptive_routing'])
        with self.assertRaisesRegex(ValueError,'adaptive_routing'):
            validate_project({'name':'Adaptive','goal':'reject malformed routing config','root':str(self.root),
                'commands':'{python} -c "pass"','adaptive_routing':'yes'},self.base/'adaptive-data')
        preflight_project=validate_project({'name':'Preflight','goal':'model check','root':str(self.root),
            'commands':'{python} -c "pass"','model_preflight':True},self.base/'preflight-data')
        self.assertTrue(preflight_project['model_preflight'])
        with self.assertRaisesRegex(ValueError,'щонайменше два виклики'):
            validate_project({'name':'Preflight','goal':'model check','root':str(self.root),
                'commands':'{python} -c "pass"','model_preflight':True,'max_calls':1},self.base/'preflight-data')
        configured=validate_project({'name':'LSP','goal':'configure language server','root':str(self.root),
            'commands':'{python} -c "pass"','lsp_python':'{python} -m pylsp'},self.base/'data-lsp')
        self.assertEqual(configured['lsp_python'],'{python} -m pylsp')
        with self.assertRaises(ValueError):
            validate_project({'name':'LSP','goal':'reject multiple commands','root':str(self.root),
                'commands':'{python} -c "pass"','lsp_python':'python -m pylsp\nnode server.js'},self.base/'data-lsp')
        with self.assertRaises(ValueError):
            validate_project({'name':'Smoke','goal':'invalid profile','root':str(self.root),
                              'commands':'{python} -c "pass"','resource_profile':'unsafe'},self.base/'data')
        docker=validate_project({'name':'Docker smoke','goal':'network policy','root':str(self.root),
                                 'commands':'{python} -c "pass"','command_sandbox':'docker',
                                 'sandbox_image':'python:3.12-slim','sandbox_network':True},self.base/'data')
        self.assertTrue(docker['sandbox_network'])
        with self.assertRaises(ValueError):
            validate_project({'name':'Host smoke','goal':'network policy','root':str(self.root),
                              'commands':'{python} -c "pass"','sandbox_network':True},self.base/'data')
        with self.assertRaisesRegex(ValueError,'git_isolation'):
            validate_project({'name':'Bad isolation','goal':'reject invalid Git isolation','root':str(self.root),
                              'commands':'{python} -c "pass"','git_isolation':'unsafe'},self.base/'data')
        run_folder=self.base/'run';work=Workspace(self.root,run_folder)
        stop=threading.Event();events=[]
        verification=Verification(work,project,stop,events.append,
                                  checker=lambda *_args,**_kwargs:(True,'smoke command passed'))
        ok,report=verification.run_all(final=True)
        self.assertTrue(ok,report)
        self.assertIn('OK',report)
        self.assertTrue(verification.evidence())
        self.assertEqual(verification.metrics['runs'],1)
        self.assertGreaterEqual(verification.metrics['seconds'],0)

    def test_publication_endpoint_validates_id_and_forwards_user_decision(self):
        calls=[]
        engine=SimpleNamespace(lock=threading.RLock(),active='a'*32,
            decide_publication=lambda run_id,approve:(calls.append((run_id,approve)) or {'accepted':approve,'id':run_id}))
        store=Store(self.base/'publication-endpoint');self.addCleanup(store.close)
        handler=Handler.__new__(Handler);handler.server=SimpleNamespace(engine=engine,store=store)
        self.assertEqual(handler.action('/api/publication',{'id':'a'*32,'approve':True}),{'accepted':True,'id':'a'*32})
        self.assertEqual(calls,[('a'*32,True)])
        with self.assertRaisesRegex(ValueError,'Некоректний запуск'):
            handler.action('/api/publication',{'id':'bad','approve':True})

    def test_cleanup_preserves_dirty_worktree_and_keeps_committed_branch(self):
        import subprocess
        from router.gitops import create_task_worktree
        store=Store(self.base/'cleanup-worktree-data');self.addCleanup(store.close)
        def git(root,*args):return subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True)
        for args in (('init','-q'),('config','user.email','lowforge@example.invalid'),('config','user.name','LowForge Test')):
            self.assertEqual(git(self.root,*args).returncode,0)
        (self.root/'base.txt').write_text('base\n',encoding='utf-8');self.assertEqual(git(self.root,'add','.').returncode,0)
        self.assertEqual(git(self.root,'commit','-qm','baseline').returncode,0)
        run_id='a'*32;branch='lowforge/'+run_id[:12]
        worktree=store.folder/'git-worktrees'/run_id
        create_task_worktree(self.root,worktree,branch)
        run_folder=store.folder/'runs'/run_id;run_folder.mkdir(parents=True)
        (worktree/'candidate.txt').write_text('not yet committed\n',encoding='utf-8')
        store.put('run',{'id':run_id,'status':'done','finished':time.time()-60*86400,
            'git_worktree':str(worktree),'git_branch':branch,
            'project_config':{'root':str(worktree),'source_root':str(self.root)}})
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=SimpleNamespace(lock=threading.RLock(),active=None),store=store)
        first=handler.action('/api/cleanup',{'older_than_days':30})
        self.assertEqual(first['removed'],0);self.assertEqual(first['skipped'],1)
        self.assertTrue(worktree.exists());self.assertTrue(run_folder.exists())
        self.assertEqual(git(worktree,'add','candidate.txt').returncode,0)
        self.assertEqual(git(worktree,'commit','-qm','preserve branch result').returncode,0)
        second=handler.action('/api/cleanup',{'older_than_days':30})
        self.assertEqual(second['removed'],1);self.assertEqual(second['skipped'],0)
        self.assertFalse(worktree.exists());self.assertFalse(run_folder.exists())
        self.assertEqual(git(self.root,'show-ref','--verify','--quiet','refs/heads/'+branch).returncode,0)

    def test_web_assets_and_required_entrypoints_exist(self):
        web=Path(__file__).resolve().parent.parent/'web'
        for name in ('index.html','app.js','app.css'):
            self.assertTrue((web/name).is_file(),name)
        html=(web/'index.html').read_text(encoding='utf-8')
        self.assertIn('/app.js',html);self.assertIn('/app.css',html)
        self.assertIn('storage-data',html);self.assertIn('cleanup-data',html);self.assertIn('diff-filter',html)
        self.assertIn('mcp_servers_json',html);self.assertIn('mcp-check',html)
        self.assertIn('model_preflight',html)
        self.assertIn('adaptive_routing',html)
        self.assertIn('commit-run',html)


if __name__=='__main__':
    unittest.main()
