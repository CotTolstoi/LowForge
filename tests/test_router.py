import functools
import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error
import urllib.request

from router.checks import failure_feedback, detect, parse_commands, run_checks, sandbox_command
from router.engine import Engine, validate_project
from router.providers import Cancelled, ProviderError, Router, json_object, normalize_base, request, validate_model
from router.server import Handler, Server
from router.store import Store
from router.workspace import MAX_FILE, Workspace, atomic, files, safe

TEMP = Path(__file__).resolve().parent.parent / '.test-temp'
TEMP.mkdir(exist_ok=True)


def model(ident='m1', **kwargs):
    return validate_model(dict(id=ident, name=ident, model='test-model', base='http://127.0.0.1:1234/v1', **kwargs))


def completion(value, **kwargs):
    return dict(choices=[{'message': {'content': json.dumps(value)}, 'finish_reason': 'stop'}], **kwargs)


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEMP)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'project'
        self.root.mkdir()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')


class WorkspaceTests(Base):
    def test_forbidden_paths(self):
        for name in ('../outside', '/absolute', 'C:/absolute', 'a\\b', '.git/config', '.env', 'foo/.env.local',
                     'credentials.json', 'key.pem', 'x/../y', 'x//y', 'CON.txt', 'NUL.log', 'LPT9.txt',
                     'x./a', 'trailing./name', 'a:stream', 'bad?name', 'control\x01name'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                safe(self.root, name)

    def test_symlink_is_not_copied_or_read_through_workspace(self):
        outside=self.base/'outside.txt';outside.write_text('private',encoding='utf-8')
        link=self.root/'linked.txt'
        try:link.symlink_to(outside)
        except (OSError,NotImplementedError):self.skipTest('Windows symlink creation is not available')
        with self.assertRaisesRegex(ValueError,'Посилання'):
            safe(self.root,'linked.txt')
        self.assertNotIn('linked.txt',files(self.root))

    @unittest.skipUnless(os.name=='nt','Windows junction behavior')
    def test_junction_is_not_followed_or_read_through_workspace(self):
        import subprocess
        outside=self.base/'outside-dir';outside.mkdir();(outside/'secret.txt').write_text('private',encoding='utf-8')
        link=self.root/'junction'
        result=subprocess.run(['cmd','/c','mklink','/J',str(link),str(outside)],capture_output=True,text=True)
        if result.returncode: self.skipTest('Windows junction creation is unavailable: '+result.stderr.strip())
        self.addCleanup(lambda: os.rmdir(link) if link.exists() else None)
        with self.assertRaisesRegex(ValueError,'Посилання'):
            safe(self.root,'junction/secret.txt')
        self.assertNotIn('junction/secret.txt',files(self.root))

    def test_oversized_source_file_fails_preflight_instead_of_disappearing(self):
        (self.root/'large.py').write_bytes(b'x'*(MAX_FILE+1))
        with self.assertRaisesRegex(ValueError,'Завеликий вихідний файл'):
            files(self.root, strict_limits=True)
        skipped = []
        self.assertNotIn('large.py', files(self.root, skipped=skipped))
        self.assertEqual(skipped, ['large.py'])
        ws = Workspace(self.root, self.base / 'oversized-ws')
        self.assertEqual(ws.oversized_skipped, ['large.py'])
        with self.assertRaisesRegex(ValueError, 'Файл завеликий'):
            ws.text('large.py')
        with self.assertRaisesRegex(ValueError, 'oversized_skipped'):
            ws.apply([{'type': 'write', 'path': 'large.py', 'content': 'x = 1\n'}])

    def test_changes_conflict_and_backup(self):
        self.write('app.py', 'VALUE=1\n')
        work = Workspace(self.root, self.base / 'run')
        work.apply([{'type': 'edit', 'path': 'app.py', 'old': 'VALUE=1', 'new': 'VALUE=2'}])
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE=1\n')
        self.assertEqual(work.publish(), ['app.py'])
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE=2\n')
        self.assertEqual((work.backup / 'app.py').read_text(), 'VALUE=1\n')
        self.assertEqual(json.loads((work.folder / 'publication.json').read_text())['state'], 'committed')

    def test_write_chunk_appends_exact_utf8_offsets_and_rejects_gaps(self):
        work=Workspace(self.root,self.base/'chunk-run')
        work.apply([{'type':'write_chunk','path':'large.txt','content':'Ки','offset_bytes':0}])
        offset=len('Ки'.encode('utf-8'))
        work.apply([{'type':'write_chunk','path':'large.txt','content':'віт\n','offset_bytes':offset}])
        self.assertEqual((work.work/'large.txt').read_text(encoding='utf-8'),'Ки\u0432іт\n')
        with self.assertRaisesRegex(ValueError,'не збігається'):
            work.apply([{'type':'write_chunk','path':'large.txt','content':'gap','offset_bytes':1}])

    def test_external_edit_cannot_be_overwritten(self):
        self.write('app.py', 'VALUE=1\n')
        work = Workspace(self.root, self.base / 'run')
        work.apply([{'type': 'write', 'path': 'app.py', 'content': 'VALUE=2\n'}])
        self.write('app.py', 'VALUE=9\n')
        with self.assertRaisesRegex(ValueError, 'Конфлікт.*app.py'):
            work.publish()
        self.assertEqual((self.root / 'app.py').read_text(), 'VALUE=9\n')

    def test_external_edit_elsewhere_is_kept_and_reported(self):
        self.write('app.py', 'VALUE=1\n')
        self.write('gone.txt', 'old')
        work = Workspace(self.root, self.base / 'run')
        work.apply([{'type': 'write', 'path': 'app.py', 'content': 'VALUE=2\n'}])
        self.write('other.txt', 'user work')
        (self.root / 'gone.txt').unlink()
        self.assertEqual(work.publish(), ['app.py'])
        self.assertEqual(work.source_drift, ['gone.txt', 'other.txt'])
        self.assertEqual((self.root / 'other.txt').read_text(), 'user work')
        self.assertFalse((self.root / 'gone.txt').exists())

    def test_failed_publication_rolls_back_all_files(self):
        self.write('a.py', 'a=1\n')
        self.write('b.py', 'b=1\n')
        work = Workspace(self.root, self.base / 'run')
        work.apply([{'type': 'write', 'path': n, 'content': 'changed=2\n'} for n in ('a.py','b.py')])
        original = atomic
        def fail(path, data):
            if Path(path) == self.root / 'b.py' and data == b'changed=2\n':
                raise OSError('simulated write failure')
            original(path, data)
        with patch('router.workspace.atomic', fail), self.assertRaises(OSError):
            work.publish()
        self.assertEqual((self.root / 'a.py').read_text(), 'a=1\n')
        self.assertEqual((self.root / 'b.py').read_text(), 'b=1\n')

    def test_invalid_batch_does_not_partially_apply(self):
        self.write('app.py', 'x=1\n')
        work = Workspace(self.root, self.base / 'run')
        with self.assertRaises(ValueError):
            work.apply([{'type':'write','path':'app.py','content':'x=2'}, {'type':'write','path':'../oops','content':'bad'}])
        self.assertEqual(work.text('app.py'), 'x=1\n')

    def test_actions_reject_unknown_fields_and_types_before_writes(self):
        self.write('app.py','VALUE=1\n')
        work=Workspace(self.root,self.base/'strict-actions')
        with self.assertRaisesRegex(ValueError,'невідомі або відсутні поля'):
            work.apply([{'type':'write','path':'new.py','content':'VALUE=2\n','run_shell':'true'}])
        with self.assertRaisesRegex(ValueError,'Невідомий тип дії'):
            work.apply([{'type':'shell','command':'whoami'}])
        with self.assertRaisesRegex(ValueError,'Невідомий тип дії'):
            work.apply([{'type':[],'command':'whoami'}])
        self.assertFalse((work.work/'new.py').exists())

    def test_multiple_edits_to_one_file_are_ordered_and_written_once(self):
        self.write('app.py', 'a=1\nb=2\n')
        work=Workspace(self.root,self.base/'run')
        reads,changed=work.apply([
            {'type':'edit','path':'app.py','old':'a=1','new':'a=3'},
            {'type':'edit','path':'app.py','old':'a=3\nb=2','new':'a=4\nb=5'},
            {'type':'read','path':'app.py'}])
        self.assertEqual(work.text('app.py'),'a=4\nb=5\n')
        self.assertEqual(reads['app.py'],'a=4\nb=5\n')
        self.assertEqual(changed,['app.py'])
        self.assertEqual((self.root/'app.py').read_text(),'a=1\nb=2\n')

    def test_failed_later_edit_does_not_apply_earlier_edit(self):
        self.write('app.py','a=1\n')
        work=Workspace(self.root,self.base/'run')
        with self.assertRaises(ValueError):
            work.apply([{'type':'edit','path':'app.py','old':'a=1','new':'a=2'},
                        {'type':'edit','path':'app.py','old':'not present','new':'a=3'}])
        self.assertEqual(work.text('app.py'),'a=1\n')

    def test_create_then_delete_in_one_batch_has_no_final_file(self):
        work=Workspace(self.root,self.base/'run')
        work.apply([{'type':'write','path':'temp.txt','content':'temporary'},
                    {'type':'delete','path':'temp.txt'}])
        self.assertFalse((work.work/'temp.txt').exists())
        self.assertEqual(work.changes(),[])

    def test_binary_assets_copied_secrets_excluded(self):
        (self.root / 'icon.png').write_bytes(b'\x89PNG\0asset')
        self.write('.env', 'KEY=private')
        self.write('.env.example', 'KEY=example')
        work = Workspace(self.root, self.base / 'run')
        self.assertEqual((work.work / 'icon.png').read_bytes(), b'\x89PNG\0asset')
        self.assertFalse((work.work / '.env').exists())
        self.assertTrue((work.work / '.env.example').exists())

    def test_slice_and_syntax(self):
        self.write('app.py', 'x=1\ny=2\nz=3\n')
        work = Workspace(self.root, self.base / 'run')
        reads, _ = work.apply([{'type':'read','path':'app.py','start_line':2,'end_line':2}])
        self.assertEqual(reads['app.py'], '[LINES 2-2]\ny=2\n')
        work.apply([{'type':'write','path':'app.py','content':'x=)'}])
        self.assertTrue(work.syntax())

    def test_multiple_slices_of_same_file_are_all_returned(self):
        self.write('app.py', 'first\nsecond\nthird\nfourth\n')
        work = Workspace(self.root, self.base / 'run')
        reads, changed = work.apply([
            {'type':'read','path':'app.py','start_line':1,'end_line':2},
            {'type':'read','path':'app.py','start_line':3,'end_line':4}])
        self.assertIn('[LINES 1-2]\nfirst\nsecond\n', reads['app.py'])
        self.assertIn('[LINES 3-4]\nthird\nfourth\n', reads['app.py'])
        self.assertEqual(changed, [])

    def test_search_ranks_matching_source_and_returns_bounded_context(self):
        self.write('src/calc.py', 'def add(a, b):\n    return a + b\n')
        self.write('docs/guide.md', 'The calculator has addition.\n')
        work = Workspace(self.root, self.base / 'run')
        result = work.search('return', ['src/*.py'])
        self.assertIn('[src/calc.py]', result)
        self.assertIn('2:     return a + b', result)
        self.assertNotIn('guide.md', result)

    def test_search_prioritizes_exact_phrase_and_matching_file_name(self):
        self.write('src/user state.py','def load_user_state():\n    return "user state"\n')
        self.write('docs/notes.md','user state appears here; user state appears again; user state appears a third time.\n')
        work=Workspace(self.root,self.base/'ranked-search')
        result=work.search('user state')
        self.assertLess(result.index('[src/user state.py]'),result.index('[docs/notes.md]'))
        with self.assertRaisesRegex(ValueError,'search.limit'):
            work.search('user state',limit=0)

    def test_repository_index_maps_python_symbols_and_javascript_exports(self):
        self.write('src/core.py', 'import json\n\nclass Engine:\n    pass\n\ndef run_task():\n    return 1\n')
        self.write('web/app.js', 'export function renderApp() {}\nconst state = {};\n')
        self.write('web/index.html', '<button id="save" data-tab="settings">Save</button>')
        self.write('openapi.json', json.dumps({'paths':{'/api/jobs':{'post':{'summary':'Start a job'}}},
                                               'components':{'schemas':{'Job':{}}}}))
        self.write('schemas/user.schema.json',json.dumps({'title':'User payload','$defs':{'Profile':{}}}))
        self.write('pyproject.toml','[project]\nname = "fixture"\n[tool.pytest.ini_options]\n')
        self.write('docs/guide.md','# Setup\n\n## Database\nDo not index body text as instructions.\n')
        self.write('tests/test_core.py','def test_database_reopens():\n    pass\n')
        self.write('db/schema.sql','CREATE TABLE IF NOT EXISTS accounts (id INTEGER);\nCREATE UNIQUE INDEX ix_accounts ON accounts(id);\n')
        self.write('web/Panel.tsx','export function Panel() { return null; }\n')
        work=Workspace(self.root,self.base/'run')
        index=work.index()
        self.assertIn('src/core.py: import json, Engine@3, run_task@6',index)
        self.assertIn('web/app.js: renderApp@1, state@2',index)
        self.assertIn('web/index.html: id #save, tab settings',index)
        self.assertIn('API POST /api/jobs',index);self.assertIn('schema Job',index)
        self.assertIn('schema Profile',index);self.assertIn('schema title User payload',index)
        self.assertIn('config section project',index);self.assertIn('config section tool.pytest.ini_options',index)
        self.assertIn('docs/guide.md: heading Setup, heading Database',index)
        self.assertIn('test test_database_reopens@1',index)
        self.assertIn('db table accounts',index);self.assertIn('db index ix_accounts',index)
        self.assertIn('component Panel@1',index)
        with patch('router.workspace.ast.parse',wraps=ast.parse) as parse:
            cached=work.index(snapshot=files(work.work))
            self.assertEqual(work.index(snapshot=files(work.work)),cached)
            self.assertEqual(parse.call_count,0)

    def test_repository_index_is_bounded(self):
        self.write('a.py','def first():\n    pass\n')
        work=Workspace(self.root,self.base/'run')
        result=work.index(max_chars=10)
        self.assertGreater(len(result),10)

    def test_repository_index_cache_skips_content_reads_until_file_metadata_changes(self):
        self.write('app.py','def calculate():\n    return 1\n')
        work=Workspace(self.root,self.base/'run')
        first=work.index()
        with patch.object(Path,'read_bytes',wraps=Path.read_bytes) as read_bytes:
            self.assertEqual(work.index(),first)
            read_bytes.assert_not_called()
        search=work.search('return 1')
        with patch.object(Path,'read_text',wraps=Path.read_text) as read_text:
            self.assertEqual(work.search('return 1'),search)
            read_text.assert_not_called()
        (work.work/'app.py').write_text('def calculate():\n    return 2\n',encoding='utf-8')
        with patch('router.workspace.ast.parse',wraps=ast.parse) as parse:
            self.assertEqual(work.index(),first)
            parse.assert_called_once()
        self.assertIn('return 2',work.search('return 2'))

    def test_exact_symbol_lookup_finds_python_definitions_and_references(self):
        self.write('src/worker.py','def process(value):\n    return value\n\nworker.process()\n')
        self.write('web/app.ts','export function process() {}\nprocess();\n')
        work=Workspace(self.root,self.base/'run')
        result=work.symbols('process')
        self.assertIn('src/worker.py:1:1 definition',result)
        self.assertIn('src/worker.py:4:',result)
        self.assertIn('web/app.ts:1 reference',result)
        self.assertIn('web/app.ts:2 reference',result)
        self.assertEqual(work.apply([{'type':'symbols','query':'process','paths':['src/*.py']}])[0]['symbols/1'].count('process'),2)

    def test_git_context_is_bounded_and_uses_read_only_summary_commands(self):
        self.write('app.py','VALUE=1\n')
        work=Workspace(self.root,self.base/'run')
        responses=[subprocess.CompletedProcess([],0,'## main\nM  staged.py\nUU conflict.py\n M app.py\n',''),
                   subprocess.CompletedProcess([],0,' app.py | 2 +-\n',''),
                   subprocess.CompletedProcess([],0,'немає\n','')]
        with patch('router.workspace.shutil.which',return_value='git'),patch('router.workspace.subprocess.run',side_effect=responses) as run:
            result=work.git_context()
        self.assertIn('## main',result)
        self.assertIn('M  staged.py',result)
        self.assertIn('UU conflict.py',result)
        self.assertIn('M app.py',result)
        self.assertIn('підготовлені зміни',result)
        self.assertEqual(run.call_count,3)
        self.assertTrue(all(call.kwargs['shell'] is False for call in run.call_args_list))

    def test_publication_warnings_mask_secret_values_and_detect_artifacts(self):
        work=Workspace(self.root,self.base/'run')
        work.apply([{'type':'write','path':'src/config.py','content':'API_KEY = "sk_live_0123456789abcdef"\n'},
                    {'type':'write','path':'release/agent.exe','content':'placeholder binary text'}])
        warnings=work.publication_warnings()
        rendered='\n'.join(warnings)
        self.assertIn('src/config.py:1',rendered)
        self.assertIn('build-артефакт',rendered)
        self.assertNotIn('sk_live_0123456789abcdef',rendered)

    def test_search_must_be_separate_from_mutations(self):
        self.write('app.py', 'x=1\n')
        work = Workspace(self.root, self.base / 'run')
        with self.assertRaisesRegex(ValueError, 'окремим кроком'):
            work.apply([{'type':'search','query':'x','paths':[]},
                        {'type':'write','path':'app.py','content':'x=2\n'}])
        self.assertEqual(work.text('app.py'), 'x=1\n')

    def test_resume_requires_unchanged_original_and_preserves_working_copy(self):
        self.write('app.py', 'x=1\n')
        work = Workspace(self.root, self.base / 'run')
        work.apply([{'type':'write','path':'app.py','content':'x=2\n'}])
        work.checkpoint(3, 'continue implementation')
        resumed = Workspace.resume(self.root, self.base / 'run')
        self.assertEqual(resumed.text('app.py'), 'x=2\n')
        self.assertEqual(json.loads((self.base/'run'/'checkpoint.json').read_text())['changed'], ['app.py'])
        self.write('other.py', 'external change')
        with self.assertRaisesRegex(ValueError, 'змінився'):
            Workspace.resume(self.root, self.base / 'run')

    def test_last_step_checkpoint_rolls_back_edits_and_new_files(self):
        self.write('app.py', 'x=1\n')
        work=Workspace(self.root,self.base/'run')
        actions=[{'type':'edit','path':'app.py','old':'x=1','new':'x=2'},
                 {'type':'write','path':'new.py','content':'y=3\n'}]
        work.capture_step(actions,4)
        work.apply(actions)
        self.assertEqual(work.rollback_last(),4)
        self.assertEqual(work.text('app.py'),'x=1\n')
        self.assertFalse((work.work/'new.py').exists())
        with self.assertRaisesRegex(ValueError,'Немає збереженого'):
            work.rollback_last()

    def test_selective_rollback_restores_before_chosen_step(self):
        self.write('app.py','value=0\n')
        work=Workspace(self.root,self.base/'run')
        first=[{'type':'edit','path':'app.py','old':'value=0','new':'value=1'}]
        work.capture_step(first,1);work.apply(first)
        second=[{'type':'edit','path':'app.py','old':'value=1','new':'value=2'}]
        work.capture_step(second,2);work.apply(second)
        third=[{'type':'write','path':'new.txt','content':'new'}]
        work.capture_step(third,3);work.apply(third)
        self.assertEqual(work.rollback_to_step(2),[2,3])
        self.assertEqual(work.text('app.py'),'value=1\n')
        self.assertFalse((work.work/'new.txt').exists())
        self.assertEqual([p.name for p in (work.folder/'checkpoints').glob('step-*')],['step-0001'])
        with self.assertRaisesRegex(ValueError,'контрольної точки'):
            work.rollback_to_step(3)


class ProviderTests(unittest.TestCase):
    def test_primary_structured_json_failure_is_retained_when_fallback_also_fails(self):
        calls = []
        logs = []
        def transport(base, route, key, body, timeout):
            calls.append(body)
            return {'choices': [{'message': {'content': '{"actions":[]} {"summary":"private fixture"}'},
                                 'finish_reason': 'stop'}]}
        router = Router([model(response_protocol='json_object')], threading.Event(), logs.append, transport)
        with self.assertRaises(ProviderError):
            router.complete('code', 'Return a LowForge response', lambda _: 'task')
        self.assertEqual(len(calls), 2)
        first, retry = router.metrics['requests']
        self.assertEqual(first['structured_failure_kind'], 'trailing_json_data')
        self.assertEqual(first['structured_failure_position'], 15)
        self.assertEqual(first['structured_failure_shape']['trailing_kind'], 'different_object')
        self.assertEqual(retry['fallback_failure_shape']['trailing_values'], 1)
        self.assertEqual(retry['error_kind'], 'json_format')
        self.assertNotIn('private fixture', str(router.metrics))

    def test_json_failure_shape_distinguishes_duplicates_and_text(self):
        from router.providers import json_failure_shape
        for tail, kind in [(' {"actions":[]}', 'duplicate_object'), (' trailing prose', 'non_json')]:
            with self.subTest(tail=tail):
                with self.assertRaises(json.JSONDecodeError) as error:
                    json.loads('{"actions":[]}' + tail)
                self.assertEqual(json_failure_shape(error.exception)['trailing_kind'], kind)

    def test_structured_output_failure_falls_back_once_to_text_and_local_json_parser(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append(body)
            if len(seen)==1:raise ProviderError('API HTTP 502: structured_output_failed',False,kind='structured_output_limit',status_code=502)
            return completion({'summary':'ok','actions':[],'finish':True})
        profile=model(response_protocol='json_schema',max_output=8192)
        router=Router([profile],threading.Event(),lambda _:None,transport)
        answer,_=router.complete('code','Return a LowForge response',lambda _:'task')
        self.assertTrue(answer['finish'])
        self.assertIn('response_format',seen[0]);self.assertNotIn('response_format',seen[1])
        self.assertEqual(router.metrics['requests'][1]['protocol_fallback'],'structured-to-local-json')

    def test_structured_output_length_retries_once_as_tolerant_text(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append(body)
            if len(seen)==1:return {'choices':[{'message':{'content':'{"actions":'},'finish_reason':'length'}]}
            return completion({'summary':'ok','actions':[],'finish':True})
        profile=model(response_protocol='json_schema',max_output=8192)
        router=Router([profile],threading.Event(),lambda _:None,transport)
        answer,_=router.complete('code','Return a LowForge response',lambda _:'task')
        self.assertTrue(answer['finish'])
        self.assertEqual(seen[1]['max_tokens'],8192)
        self.assertNotIn('response_format',seen[1])

    def test_adaptive_router_uses_complexity_quality_and_call_budget(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append(body['model']);return completion({'ok':True})
        small=model('small',priority=0,context_chars=4000,max_output=256)
        large=model('large',priority=100,context_chars=200000,max_output=8192)
        small['model']='small-model';large['model']='large-model'
        router=Router([small,large],threading.Event(),lambda _s:None,transport)
        router.limit=3;router.configure_adaptive(True,'high')
        _,selected=router.complete('code','s',lambda _m:'u')
        self.assertEqual(selected,'large')
        router.record_quality('small',True);router.record_quality('small',True)
        router.record_quality('large',False);router.limit=router.calls+1
        _,selected=router.complete('code','s',lambda _m:'u')
        self.assertEqual(selected,'small')
        self.assertEqual(router.metrics['routing']['decisions'][-1]['selected'],'small')
        self.assertEqual(seen,['large-model','small-model'])

    def test_optional_structured_schema_is_sent_only_when_enabled(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append(body);return completion({'actions':[],'finish':True})
        for enabled in (False,True):
            profile=model(structured_output=enabled)
            router=Router([profile],threading.Event(),lambda s:None,transport)
            router.complete('code','Return JSON',lambda m:'task')
        self.assertNotIn('response_format',seen[0])
        schema=seen[1]['response_format']
        self.assertEqual(schema['type'],'json_schema')
        code_schema=schema['json_schema']['schema']
        self.assertEqual(code_schema['required'],['summary','actions','finish','verify','check_stage','blocked'])
        search_schema=next(x for x in code_schema['properties']['actions']['items']['anyOf']
                           if x['properties']['type']['enum']==['search'])
        self.assertEqual(search_schema['required'],['type','query','paths'])
        symbol_schema=next(x for x in code_schema['properties']['actions']['items']['anyOf']
                           if x['properties']['type']['enum']==['symbols'])
        self.assertEqual(symbol_schema['required'],['type','query','paths'])
        for action_schema in code_schema['properties']['actions']['items']['anyOf']:
            self.assertEqual(action_schema['required'],list(action_schema['properties']))
        with self.assertRaises(ValueError):model(structured_output='yes')

    def test_supervisor_role_has_a_bounded_diagnosis_schema(self):
        profile=model(roles=['supervisor'],structured_output=True)
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append(body);return completion({'diagnosis':'test','instruction':'repair',
                'evidence':[{'type':'check','name':'fast','detail':'expected value mismatch'}]})
        router=Router([profile],threading.Event(),lambda s:None,transport)
        result,_=router.complete('supervisor','Analyze only',lambda m:'evidence')
        self.assertEqual(result['diagnosis'],'test')
        schema=seen[0]['response_format']['json_schema']['schema']
        self.assertEqual(schema['required'],['diagnosis','instruction','evidence'])
        self.assertEqual(schema['properties']['evidence']['items']['properties']['type']['enum'],['check'])
        self.assertFalse(schema['additionalProperties'])
    def test_json_wrappers_and_literal_think(self):
        self.assertEqual(json_object('<think>hidden</think>\n```json\n{"x":1}\n```'), {'x':1})
        self.assertEqual(json_object('{"x":"<think>literal</think>"}')['x'], '<think>literal</think>')
        for bad in ('[]', 'text', '', '<think>unfinished'):
            with self.assertRaises(ValueError):
                json_object(bad)

    def test_url_normalization(self):
        self.assertEqual(normalize_base('http://127.0.0.1:1234/'), 'http://127.0.0.1:1234/v1')
        self.assertEqual(normalize_base('http://example.com/v1',True),'http://example.com/v1')
        self.assertTrue(validate_model({'id':'remote','name':'Remote','model':'fixture','base':'http://example.com/v1',
                                        'roles':['code'],'allow_insecure_http':True})['allow_insecure_http'])
        with self.assertRaises(ValueError):validate_model({'id':'remote','name':'Remote','model':'fixture',
                                                           'base':'http://example.com/v1','roles':['code']})
        for bad in ('http://example.com', 'http://u:pass@localhost', 'http://localhost/v1?x=1', 'http://localhost/v1/chat/completions'):
            with self.assertRaises(ValueError): normalize_base(bad)

    def test_real_http_openai_compatible_discovery_and_chat_roundtrip(self):
        seen=[]
        class CompatHandler(BaseHTTPRequestHandler):
            def log_message(self,*_args):pass
            def respond(self,payload):
                body=json.dumps(payload).encode('utf-8')
                self.send_response(200);self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def do_GET(self):
                seen.append((self.path,self.headers.get('Authorization')))
                self.respond({'data':[{'id':'fixture-model'}]})
            def do_POST(self):
                size=int(self.headers.get('Content-Length','0'))
                body=json.loads(self.rfile.read(size))
                seen.append((self.path,self.headers.get('Authorization'),body))
                self.respond({'model':'fixture-model','choices':[{'message':{'content':'READY'}}],
                              'usage':{'prompt_tokens':3,'completion_tokens':1}})
        server=ThreadingHTTPServer(('127.0.0.1',0),CompatHandler)
        server.daemon_threads=True
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(thread.join,2);self.addCleanup(server.shutdown)
        host=f'http://127.0.0.1:{server.server_port}'
        for base in (host,host+'/v1'):
            self.assertEqual(request(base,'/models','local-secret')['data'][0]['id'],'fixture-model')
            result=request(base,'/chat/completions','local-secret',
                           {'model':'fixture-model','messages':[{'role':'user','content':'Reply READY'}],
                            'max_tokens':8,'stream':False})
            self.assertEqual(result['choices'][0]['message']['content'],'READY')
            self.assertEqual(result['usage']['prompt_tokens'],3)
        self.assertEqual([row[0] for row in seen],['/v1/models','/v1/chat/completions']*2)
        self.assertTrue(all(row[1]=='Bearer local-secret' for row in seen))
        self.assertEqual(seen[1][2]['model'],'fixture-model')

    def test_single_json_after_model_explanation_and_ambiguous_output(self):
        self.assertEqual(json_object('I need a file.\n{"read_files":["repository.py"]}'),{'read_files':['repository.py']})
        self.assertEqual(json_object('All tests pass.\n```JSON\n{"approved":true,"issues":[]}\n```'),{'approved':True,'issues':[]})
        for bad in ('{"approved":false,"approved":true}', 'Explanation {"approved":true} {"approved":false}',
                    '```json\n{"approved":true}\n```\n{"approved":false}', '```json\n{"x":1}\n```\n```json\n{"x":2}\n```',
                    'Partial response {"approved":true', '{"x":1} trailing prose'):
            with self.subTest(bad=bad),self.assertRaises(ValueError):json_object(bad)

    def test_failover_and_usage(self):
        seen=[]
        def transport(base, route, key, body, timeout):
            seen.append(body['model'])
            if body['model']=='broken': raise ProviderError('HTTP 401', False)
            return completion({'finish':True}, usage={'prompt_tokens':10,'completion_tokens':3})
        models=[model('a'), model('b')];models[0]['model']='broken'
        router=Router(models, threading.Event(), lambda s:None, transport=transport)
        result, selected=router.complete('code','prompt',lambda m:'{}')
        self.assertEqual(selected,'b');self.assertEqual(router.calls,2)
        self.assertEqual(router.usage,{'input_tokens':10,'output_tokens':3})
        self.assertEqual(router.metrics['roles']['code']['calls'],2)
        self.assertEqual(router.metrics['roles']['code']['failures'],1)
        self.assertEqual(router.metrics['retries'],1)
        self.assertEqual(router.metrics['models']['b']['calls'],1)
        self.assertGreaterEqual(router.metrics['roles']['code']['seconds'],0)
        self.assertTrue(result['finish'])

    def test_invalid_json_uses_fallback(self):
        seen=[]
        def transport(*args):
            seen.append(1)
            return {'choices':[{'message':{'content':'bad'}}]} if len(seen)==1 else completion({'ok':True})
        router=Router([model('a'),model('b')],threading.Event(),lambda s:None,transport)
        self.assertTrue(router.complete('code','s',lambda m:'u')[0]['ok'])

    def test_cancel_does_not_wait_for_model(self):
        stop=threading.Event(); release=threading.Event()
        def transport(*args): release.wait(3);return completion({'ok':True})
        router=Router([model()],stop,lambda s:None,transport)
        timer=threading.Timer(.15,stop.set);timer.start()
        start=time.monotonic()
        try:
            with self.assertRaises(Cancelled): router.complete('code','s',lambda m:'u')
            self.assertLess(time.monotonic()-start,1)
        finally: release.set();timer.join()

    def test_context_and_call_budget(self):
        router=Router([model()],threading.Event(),lambda s:None,lambda *args:completion({}))
        with self.assertRaises(ProviderError):router.complete('code','s',lambda m:'x'*50000)
        self.assertEqual(router.calls,0)
        router.limit=0
        with self.assertRaises(ProviderError):router.complete('code','s',lambda m:'u')

    def test_token_budget_estimate_blocks_oversized_prompt_before_api_call(self):
        profile=model(max_input_tokens=256,context_chars=5000)
        router=Router([profile],threading.Event(),lambda s:None,lambda *args:completion({}))
        with self.assertRaisesRegex(ProviderError,'max_input_tokens'):
            router.complete('code','system',lambda _m:'x'*1000)
        self.assertEqual(router.calls,0)


class GitIsolationTests(Base):
    def git(self,root,*args):
        return subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True)

    def init_repository(self):
        self.assertEqual(self.git(self.root,'init','-q').returncode,0)
        self.assertEqual(self.git(self.root,'config','user.email','lowforge@example.invalid').returncode,0)
        self.assertEqual(self.git(self.root,'config','user.name','LowForge Test').returncode,0)
        (self.root/'base.txt').write_text('base\n',encoding='utf-8')
        self.assertEqual(self.git(self.root,'add','.').returncode,0)
        self.assertEqual(self.git(self.root,'commit','-qm','initial').returncode,0)

    def test_task_worktree_uses_clean_branch_and_preserves_it_after_removal(self):
        from router.gitops import create_task_worktree,remove_task_worktree
        self.init_repository()
        destination=self.base/'router-data'/'git-worktrees'/('a'*12)
        branch='lowforge/'+'a'*12
        result=create_task_worktree(self.root,destination,branch)
        self.assertEqual(result['branch'],branch)
        self.assertIn(branch,self.git(destination,'branch','--show-current').stdout)
        (destination/'result.txt').write_text('implemented\n',encoding='utf-8')
        with self.assertRaises(ValueError):remove_task_worktree(self.root,destination,branch)
        self.assertEqual(self.git(destination,'add','result.txt').returncode,0)
        self.assertEqual(self.git(destination,'commit','-qm','verified run').returncode,0)
        remove_task_worktree(self.root,destination,branch)
        self.assertFalse(destination.exists())
        self.assertEqual(self.git(self.root,'show-ref','--verify','--quiet','refs/heads/'+branch).returncode,0)
        self.assertFalse((self.root/'result.txt').exists())

    def test_task_worktree_refuses_dirty_source_and_bad_branch(self):
        from router.gitops import create_task_worktree
        self.init_repository()
        (self.root/'user-edit.txt').write_text('uncommitted\n',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'незакомічені зміни'):
            create_task_worktree(self.root,self.base/'worktree','lowforge/'+'b'*12)
        (self.root/'user-edit.txt').unlink()
        with self.assertRaisesRegex(ValueError,'назва ізольованої'):
            create_task_worktree(self.root,self.base/'worktree','main')

class CheckTests(Base):

    def test_server_regex_exception_survives_client_disconnect_report(self):
        raw = ('Traceback (most recent call last):\n'
               '  File "/workspace/app.py", line 169, in do_GET\n'
               're.error: unbalanced parenthesis at position 20\n'
               + '=' * 70 + '\nERROR: test_links\n' + '-' * 70 + '\n'
               'Traceback (most recent call last):\n'
               'http.client.RemoteDisconnected: Remote end closed connection without response\n'
               + '-' * 70 + '\nFAILED\n')
        feedback = failure_feedback(raw, 1400)
        self.assertIn('Application exception: re.error: unbalanced parenthesis', feedback)
        self.assertIn('File "/workspace/app.py", line 169', feedback)
        self.assertIn('RemoteDisconnected', feedback)

    def test_large_assertion_preserves_expected_value_and_traceback(self):
        raw = ('FAIL: test_local_navigation\n' + '-' * 70 + '\n'
               'Traceback (most recent call last):\n'
               '  File "/workspace/tests/test_links.py", line 104, in test_local_navigation\n'
               '    self.assertIn(b"data-note-id", script)\n'
               "AssertionError: b'data-note-id' not found in b'" + 'source;' * 8000
               + "'\n" + '-' * 70 + '\nFAILED\n')
        feedback = failure_feedback(raw, 1400)
        self.assertLessEqual(len(feedback), 1400)
        self.assertIn("AssertionError: b'data-note-id' not found", feedback)
        self.assertIn('line 104', feedback)
        self.assertIn('[...line shortened...]', feedback)

    def test_verbose_unittest_report_preserves_each_failure_after_compaction(self):
        blocks = []
        for index, kind in enumerate(('ERROR', 'ERROR', 'ERROR', 'FAIL')):
            blocks.append(
                f"{'=' * 70}\n{kind}: test_case_{index}\n{'-' * 70}\n"
                'Traceback (most recent call last):\n' + 'verbose output ' * 2200
                + f'\nAssertionError: diagnostic_{index}\n'
            )
        raw = ('Traceback (most recent call last):\n'
               '  File "/workspace/app.py", line 173, in do_GET\n'
               'IndexError: No item with that key\n'
               + ''.join(blocks) + '-' * 70 + '\nRan 18 tests\nFAILED\n')
        captured = failure_feedback(raw, 10000)
        feedback = failure_feedback('Fix failed checks:\n' + captured, 1400)
        self.assertLessEqual(len(feedback), 1400)
        self.assertIn('Application exception: IndexError: No item with that key', feedback)
        self.assertIn('File "/workspace/app.py", line 173, in do_GET', feedback)
        for index in range(4):
            self.assertIn(f'test_case_{index}', feedback)
            self.assertIn(f'AssertionError: diagnostic_{index}', feedback)

    def test_detect_finds_unittest_in_src_layout_without_packaging_metadata(self):
        (self.root/'src').mkdir();(self.root/'tests').mkdir()
        (self.root/'src/cart.py').write_text('def total(): return 0\n',encoding='utf-8')
        source=self.root/'tests/test_cart.py'
        source.write_text('import unittest\nraise RuntimeError("must not execute during detection")\n',encoding='utf-8')
        before=source.read_bytes()
        with patch('subprocess.Popen',side_effect=AssertionError('Detection must not execute checks')):
            suggestion=detect(self.root)
        self.assertEqual(suggestion,'{python} -m unittest discover -s tests -v')
        self.assertEqual(source.read_bytes(),before)

    def test_detect_finds_pytest_and_keeps_host_commands_as_suggestions(self):
        (self.root/'tests').mkdir()
        (self.root/'tests/test_contract.py').write_text('from pytest import raises\n',encoding='utf-8')
        (self.root/'package.json').write_text(json.dumps({'scripts':{'build':'node build.js','test':'echo no test specified'}}),encoding='utf-8')
        with patch('subprocess.Popen',side_effect=AssertionError('Detection must not execute scripts')):
            self.assertEqual(detect(self.root).splitlines(),['{python} -m pytest -q','npm run build'])

    def test_docker_sandbox_command_has_no_network_and_read_only_system(self):
        args=sandbox_command(self.root,['{python}','-m','pytest','tests/test_app.py'],'python:3.12-slim')
        self.assertEqual(args[0:3],['docker','run','--rm'])
        self.assertIn('--network=none',args)
        self.assertIn('--read-only',args)
        self.assertIn('--cap-drop=ALL',args)
        self.assertIn('python:3.12-slim',args)
        self.assertEqual(args[-4:],['python','-m','pytest','tests/test_app.py'])
        network_args=sandbox_command(self.root,['{python}','-m','pytest','tests/test_app.py'],'python:3.12-slim',allow_network=True)
        self.assertNotIn('--network=none',network_args)
        self.assertIn('--read-only',network_args)

    def test_network_enabled_docker_check_still_builds_command_when_docker_missing(self):
        with patch('router.checks.shutil.which',return_value=None):
            ok,report=run_checks(self.root,[['{python}','-c','pass']],5,threading.Event(),lambda _s:None,
                                 sandbox={'backend':'docker','image':'python:3.12-slim','network':True})
        self.assertFalse(ok);self.assertIn('Інструмент не знайдено: docker',report)

    @unittest.skipUnless(shutil.which('npm'), 'npm is optional')
    def test_windows_npm_launcher_is_resolved(self):
        ok, report=run_checks(self.root,[['npm','--version']],15,threading.Event(),lambda s:None)
        self.assertTrue(ok,report)

    def test_windows_paths_survive_parsing(self):
        self.assertEqual(parse_commands('"C:\\Program Files\\Python\\python.exe" "C:\\Project\\test.py"'),
                         [['C:\\Program Files\\Python\\python.exe','C:\\Project\\test.py']])

    def test_zero_tests_are_failure(self):
        (self.root/'tests').mkdir()
        ok, report=run_checks(self.root,[['{python}','-m','unittest','discover','-s','tests']],10,threading.Event(),lambda s:None)
        self.assertFalse(ok);self.assertIn('жодного тесту',report)

    def test_timeout_stops_process(self):
        ok, report=run_checks(self.root,[['{python}','-c','import time;time.sleep(30)']],1,threading.Event(),lambda s:None)
        self.assertFalse(ok);self.assertIn('таймаут',report)

    def test_cancel_stops_process(self):
        stop=threading.Event();timer=threading.Timer(.2,stop.set);timer.start()
        try:
            with self.assertRaises(Cancelled):
                run_checks(self.root,[['{python}','-c','import time;time.sleep(30)']],10,stop,lambda s:None)
        finally:timer.join()

    def test_cancel_stops_child_process_tree(self):
        pid_file=self.root/'child.pid';stop=threading.Event();outcome=[]
        child="import time;time.sleep(30)"
        parent=("import pathlib,subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c',"+
                repr(child)+"]); pathlib.Path('child.pid').write_text(str(p.pid)); time.sleep(30)")
        def check():
            try:run_checks(self.root,[['{python}','-c',parent]],15,stop,lambda _s:None)
            except BaseException as error:outcome.append(error)
        worker=threading.Thread(target=check);worker.start()
        try:
            deadline=time.monotonic()+8
            while time.monotonic()<deadline and not pid_file.exists():time.sleep(.05)
            self.assertTrue(pid_file.exists(),'child process did not start')
            child_pid=int(pid_file.read_text(encoding='ascii'));stop.set();worker.join(8)
            self.assertFalse(worker.is_alive(),'check did not cancel promptly')
            self.assertEqual(len(outcome),1);self.assertIsInstance(outcome[0],Cancelled)
            deadline=time.monotonic()+4
            while time.monotonic()<deadline:
                try:os.kill(child_pid,0)
                except ProcessLookupError:break
                except OSError as error:
                    if getattr(error,'winerror',None)==87:break
                    time.sleep(.05)
                else:time.sleep(.05)
            else:self.fail('child process survived cancellation')
        finally:
            stop.set();worker.join(8)

    def test_cancelled_docker_check_force_removes_container_and_cidfile(self):
        stop=threading.Event();created=[]
        class FakeProcess:
            pid=43125
            returncode=None
            def __init__(self,args,**kwargs):
                cidfile=Path(args[args.index('--cidfile')+1])
                if cidfile.exists():raise AssertionError('Docker requires a nonexistent cidfile path')
                cidfile.write_text('container-id',encoding='ascii')
                created.append(cidfile);stop.set()
            def poll(self):return self.returncode
        with (patch('router.checks.shutil.which',return_value='docker.exe'),
              patch('router.checks.subprocess.Popen',FakeProcess),
              patch('router.checks.kill',side_effect=lambda process:setattr(process,'returncode',1)),
              patch('router.checks.subprocess.run') as run):
            with self.assertRaises(Cancelled):
                run_checks(self.root,[['{python}','-c','pass']],10,stop,lambda _s:None,
                    sandbox={'backend':'docker','image':'python:3.12-slim'})
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0],['docker.exe','rm','-f','container-id'])
        self.assertEqual(len(created),1);self.assertFalse(created[0].exists());self.assertFalse(created[0].parent.exists())


class EndToEndTests(Base):
    def setUp(self):
        super().setUp()
        self.store=Store(self.base/'data');self.addCleanup(self.store.close)
        self.write('calc.py','def add(a,b):\n    return a-b\n')
        self.write('tests/test_calc.py','import unittest\nfrom calc import add\nclass TestAdd(unittest.TestCase):\n    def test_sum(self):\n        self.assertEqual(add(2,3),5)\n')
        self.project=validate_project(dict(id='p',name='Calculator',root=str(self.root),goal='Fix addition',commands='{python} -m unittest discover -s tests -v',max_steps=5),self.store.folder)
        self.store.put('project',self.project)

    def wait(self, engine, run):
        engine.thread.join(15)
        self.assertFalse(engine.thread.is_alive(),'Engine hung')
        return self.store.get('run',run['id'])

    def test_real_http_failure_repair_and_verified_publication(self):
        seen=[]
        original=self
        class FakeModel(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                data=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                context=json.loads(data['messages'][1]['content']);seen.append(context)
                if len(seen)==1: answer={'summary':'Check current behavior','finish':True,'actions':[]}
                else:
                    original.assertIn('AssertionError',context['feedback'])
                    answer={'summary':'Corrected addition','finish':True,'actions':[{'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}]}
                body=json.dumps(completion(answer)).encode();self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        try:
            server=ThreadingHTTPServer(('127.0.0.1',0),FakeModel)
        except OSError as error:
            if getattr(error,'winerror',None)==10013: self.skipTest('Environment denies loopback sockets (WinError 10013)')
            raise
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        m=model();m['base']=f'http://127.0.0.1:{server.server_port}/v1';self.store.put('model',m)
        engine=Engine(self.store);self.addCleanup(engine.close)
        run=self.wait(engine,engine.start('p'))
        if run['status']=='failed' and 'WinError 10013' in run.get('error',''):
            self.skipTest('Environment denies loopback connections (WinError 10013)')
        self.assertEqual(run['status'],'done',run['error']);self.assertEqual(run['calls'],2)
        self.assertIn('Ran 1 test',run['report']);self.assertIn('return a+b',(self.root/'calc.py').read_text())
        self.assertIn('return a-b',(self.store.folder/'runs'/run['id']/'backup'/'calc.py').read_text())

    def test_failed_checks_never_publish(self):
        def factory(models,stop,log,keys):return Router(models,stop,log,lambda *args:completion({'finish':True,'actions':[{'type':'write','path':'new.txt','content':'candidate'}]}))
        self.store.put('model',model());engine=Engine(self.store,factory);self.addCleanup(engine.close)
        run=self.wait(engine,engine.start('p'))
        self.assertEqual(run['status'],'failed');self.assertFalse((self.root/'new.txt').exists())
        self.assertTrue((Path(run['work_dir'])/'new.txt').exists())

    def _approval_run(self):
        self.project['publish_approval']=True;self.store.put('project',self.project);self.store.put('model',model())
        def factory(models,stop,log,keys):
            return Router(models,stop,log,lambda *args:completion({'summary':'verified edit','finish':True,'actions':[
                {'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}]}))
        engine=Engine(self.store,factory);self.addCleanup(engine.close)
        queued=engine.start('p');deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            run=self.store.get('run',queued['id'])
            if run['status']=='awaiting_approval':return engine,run
            if run['status'] in ('failed','done','stopped'):
                self.fail(f"run ended before approval: {run['status']} {run.get('error')}")
            time.sleep(.05)
        self.fail('run did not pause for publication approval')

    def test_publication_approval_pauses_after_checks_and_publishes_on_consent(self):
        engine,run=self._approval_run()
        self.assertTrue(run['verification']['fast']['current'])
        self.assertIn('calc.py',run['changed'])
        self.assertEqual(self.store.get('run',run['id'])['status'],'awaiting_approval')
        self.assertIn('return a-b',(self.root/'calc.py').read_text(encoding='utf-8'))
        engine.decide_publication(run['id'],True)
        result=self.wait(engine,run)
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertIn('return a+b',(self.root/'calc.py').read_text(encoding='utf-8'))

    def test_rejected_publication_keeps_candidate_without_changing_project(self):
        engine,run=self._approval_run()
        engine.decide_publication(run['id'],False)
        result=self.wait(engine,run)
        self.assertEqual(result['status'],'stopped')
        self.assertTrue(Path(result['work_dir'],'calc.py').is_file())
        self.assertIn('return a-b',(self.root/'calc.py').read_text(encoding='utf-8'))

    def test_candidate_changed_while_waiting_for_approval_is_not_published(self):
        engine,run=self._approval_run()
        candidate=Path(run['work_dir'])/'calc.py'
        candidate.write_text(candidate.read_text(encoding='utf-8').replace('return a+b','return a-b'),encoding='utf-8')
        engine.decide_publication(run['id'],True)
        result=self.wait(engine,run)
        self.assertEqual(result['status'],'failed')
        self.assertIn('змінено після показу звіту',result['error'])
        self.assertIn('return a-b',(self.root/'calc.py').read_text(encoding='utf-8'))

    def test_worktree_resume_keeps_same_branch_and_source_root(self):
        from router.gitops import remove_task_worktree
        def git(root,*args):return subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True)
        for args in (('init','-q'),('config','user.email','lowforge@example.invalid'),('config','user.name','LowForge Test')):
            self.assertEqual(git(self.root,*args).returncode,0)
        self.assertEqual(git(self.root,'add','.').returncode,0)
        self.assertEqual(git(self.root,'commit','-qm','baseline').returncode,0)
        self.project['git_isolation']='worktree';self.store.put('project',self.project);self.store.put('model',model())
        mode={'edit':False}
        def factory(models,stop,log,keys):
            def transport(*args):
                actions=([{'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}]
                         if mode['edit'] else [])
                return completion({'finish':True,'actions':actions})
            return Router(models,stop,log,transport)
        engine=Engine(self.store,factory);self.addCleanup(engine.close)
        first=self.wait(engine,engine.start('p'))
        self.assertEqual(first['status'],'done')
        self.assertEqual(first['verification_status'],'unverified')
        self.assertTrue(first['published_unverified'])
        original_branch=first['git_branch'];worktree=Path(first['project_config']['root'])
        self.assertEqual(first['project_config']['source_root'],str(self.root))
        mode['edit']=True
        resumed=self.wait(engine,engine.start('p',resume_id=first['id']))
        self.assertEqual(resumed['status'],'done',resumed.get('error'))
        self.assertEqual(resumed['git_branch'],original_branch)
        self.assertEqual(Path(resumed['project_config']['root']),worktree)
        self.assertEqual(resumed['project_config']['source_root'],str(self.root))
        self.assertIn('return a-b',(self.root/'calc.py').read_text(encoding='utf-8'))
        self.assertIn('return a+b',(worktree/'calc.py').read_text(encoding='utf-8'))
        self.assertEqual(git(worktree,'add','calc.py').returncode,0)
        self.assertEqual(git(worktree,'commit','-qm','verified resumed change').returncode,0)
        remove_task_worktree(self.root,worktree,original_branch)

    def test_worktree_run_publishes_and_user_commit_stays_on_isolated_branch(self):
        from router.gitops import remove_task_worktree
        def git(root,*args):return subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True)
        for args in (('init','-q'),('config','user.email','lowforge@example.invalid'),('config','user.name','LowForge Test')):
            self.assertEqual(git(self.root,*args).returncode,0)
        self.assertEqual(git(self.root,'add','.').returncode,0)
        self.assertEqual(git(self.root,'commit','-qm','baseline').returncode,0)
        self.project['git_isolation']='worktree';self.store.put('project',self.project);self.store.put('model',model())
        def factory(models,stop,log,keys):
            return Router(models,stop,log,lambda *args:completion({'finish':True,'actions':[
                {'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}]}))
        engine=Engine(self.store,factory);self.addCleanup(engine.close)
        run=self.wait(engine,engine.start('p'))
        self.assertEqual(run['status'],'done',run.get('error'))
        self.assertIn('git_branch',run);self.assertEqual(run['project_config']['source_root'],str(self.root))
        worktree=Path(run['project_config']['root'])
        self.assertEqual(worktree,self.store.folder/'git-worktrees'/run['id'])
        self.assertIn('return a-b',(self.root/'calc.py').read_text(encoding='utf-8'))
        self.assertIn('return a+b',(worktree/'calc.py').read_text(encoding='utf-8'))
        handler=Handler.__new__(Handler)
        handler.server=SimpleNamespace(engine=engine,store=self.store)
        result=handler.action('/api/commit',{'id':run['id'],'message':'verified isolated change'})
        self.assertEqual(result['paths'],['calc.py'])
        self.assertIn(run['git_branch'],git(self.root,'branch','--list').stdout)
        self.assertEqual(git(worktree,'status','--porcelain').stdout,'')
        remove_task_worktree(self.root,worktree,run['git_branch'])

    def test_restart_marks_interrupted(self):
        self.store.put('run',{'id':'old','status':'running'})
        engine=Engine(self.store);self.addCleanup(engine.close)
        self.assertEqual(self.store.get('run','old')['status'],'interrupted')

    def test_engine_resumes_a_saved_candidate_and_publishes_after_checks(self):
        folder=self.store.folder/'runs'/'saved'
        work=Workspace(self.root,folder)
        work.apply([{'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}])
        run={'id':'saved','project':'p','project_config':self.project,'status':'interrupted',
             'step':2,'next_step':3,'calls':1,'changed':['calc.py'],'report':'','error':'interrupted',
             'plan':[],'work_dir':str(work.work)}
        self.store.put('run',run);self.store.put('model',model())
        engine=Engine(self.store,lambda models,stop,log,keys:Router(models,stop,log,
            lambda *args:completion({'summary':'Verify saved fix','actions':[],'finish':True})))
        self.addCleanup(engine.close)
        result=self.wait(engine,engine.start('p',resume_id='saved'))
        self.assertEqual(result['status'],'done',result['error'])
        self.assertGreaterEqual(result['timings']['queue_seconds'],0)
        self.assertEqual((self.root/'calc.py').read_text(), 'def add(a,b):\n    return a+b\n')
        self.assertIn('Verify saved fix',result['history_digest'])
        self.assertIn('static:passed/current',result['history_digest'])

    def test_planner_and_reviewer_share_actual_test_evidence(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            prompt=body['messages'][0]['content'];context=json.loads(body['messages'][1]['content']);seen.append(context)
            if prompt.startswith('Plan '):return completion({'plan':['Fix addition','Run tests']})
            if prompt.startswith('Review '):
                self.assertIn('Ran 1 test',context['verification_report'])
                self.assertIn('return a+b',context['observations']['calc.py'])
                return completion({'approved':True,'issues':[]})
            return completion({'finish':True,'actions':[{'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}]})
        self.store.put('model',model(roles=['plan','code','review']))
        self.project['review']=True;self.store.put('project',self.project)
        engine=Engine(self.store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=self.wait(engine,engine.start('p'))
        self.assertEqual(run['status'],'done',run['error']);self.assertEqual(run['calls'],3)

    def test_router_startup_failure_releases_active_slot(self):
        self.store.put('model',model())
        def broken(*args,**kwargs):raise ValueError('Invalid model setup')
        engine=Engine(self.store,broken);self.addCleanup(engine.close)
        run=self.wait(engine,engine.start('p'))
        self.assertEqual(run['status'],'failed');self.assertIsNone(engine.active)

    def test_resume_rejects_invalid_docker_image_and_unknown_backend(self):
        for options in ({'command_sandbox':'remote'},
                        {'command_sandbox':'docker','sandbox_image':'--privileged'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                validate_project(dict(id='p',name='Calculator',root=str(self.root),goal='check',
                    commands='{python} -m unittest discover -s tests -v',**options),self.store.folder)

    def test_docker_sandbox_fails_preflight_when_daemon_is_unavailable(self):
        self.project.update(command_sandbox='docker',sandbox_image='python:3.12-slim')
        self.store.put('project',self.project);self.store.put('model',model())
        engine=Engine(self.store);self.addCleanup(engine.close)
        with patch('router.engine.shutil.which',return_value='docker.exe'), \
             patch('router.engine.subprocess.run',return_value=subprocess.CompletedProcess(['docker'],1,'','daemon unavailable')):
            with self.assertRaisesRegex(ValueError,'Docker daemon'):
                engine.start('p')

    def test_duplicate_instance_is_a_clear_error(self):
        from main import InstanceLock
        lock=InstanceLock(self.base/'locked');self.addCleanup(lock.close)
        code='from main import InstanceLock; import sys; InstanceLock(sys.argv[1])'
        result=subprocess.run([sys.executable,'-c',code,str(self.base/'locked')],capture_output=True,timeout=10)
        self.assertNotEqual(result.returncode,0);self.assertIn(b'RuntimeError',result.stderr)

    def test_repeated_failed_checks_switch_to_backup_model(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append(body['model'])
            if body['model']=='test-model':return completion({'finish':True,'actions':[]})
            return completion({'finish':True,'actions':[{'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}]})
        first=model('first');second=model('second',priority=20);second['model']='backup'
        self.store.put('model',first);self.store.put('model',second)
        engine=Engine(self.store,lambda models,stop,log,keys:Router(models,stop,log,transport));self.addCleanup(engine.close)
        run=self.wait(engine,engine.start('p'))
        self.assertEqual(run['status'],'done',run['error']);self.assertEqual(seen,['test-model','test-model','backup'])
        self.assertEqual(run['model_metrics']['quality']['first']['failed'],2)
        self.assertEqual(run['model_metrics']['quality']['second']['passed'],1)


class ServerTests(Base):
    def setUp(self):
        super().setUp();self.store=Store(self.base/'data');self.addCleanup(self.store.close)
        self.engine=Engine(self.store);self.addCleanup(self.engine.close)
        self.server=Server(('127.0.0.1',0),self.engine)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)

    def request(self,path,data=None,token=None,extra=None):
        headers={'Authorization':'Bearer '+(self.server.token if token is None else token),'Content-Type':'application/json'}
        headers.update(extra or {})
        request=urllib.request.Request(self.server.url+path,headers=headers,data=None if data is None else json.dumps(data).encode())
        try:return urllib.request.urlopen(request,timeout=3)
        except urllib.error.URLError as error:
            if getattr(error.reason,'winerror',None)==10013:
                self.skipTest('Environment denies loopback connections (WinError 10013)')
            raise

    def test_authenticated_backup_endpoint(self):
        with self.request('/api/backup',{}) as response:
            result=json.load(response)
        self.assertEqual(result['integrity'],'ok')
        self.assertTrue(Path(result['path']).is_file())

    def test_auth_origin_and_host(self):
        with self.request('/api/state') as response:self.assertIn('version',json.load(response))
        for headers,token in (({},'wrong'),({'Origin':'http://evil.example'},None),({'Host':'evil.example'},None)):
            with self.assertRaises(urllib.error.HTTPError) as caught:self.request('/api/state',token=token,extra=headers)
            self.assertIn(caught.exception.code,(401,403))

    def test_key_never_persisted_or_returned(self):
        data=model();data['key']='session-only-credential'
        with self.request('/api/model',data) as response:
            saved=json.load(response);self.assertNotIn('key',saved)
        self.assertEqual(self.engine.keys['m1'],'session-only-credential')
        self.assertNotIn('session-only-credential',json.dumps(self.store.all('model')))

    def test_authenticated_rollback_endpoint_restores_last_step(self):
        self.write('app.py','value=1\n')
        project=validate_project(dict(id='p',name='Test',root=str(self.root),goal='test',
            commands='{python} -m unittest discover -s tests -v'),self.store.folder)
        folder=self.store.folder/'runs'/'run-rollback'
        workspace=Workspace(self.root,folder)
        actions=[{'type':'edit','path':'app.py','old':'value=1','new':'value=2'}]
        workspace.capture_step(actions,1);workspace.apply(actions)
        self.store.put('run',{'id':'run-rollback','project':'p','project_config':project,'status':'failed',
            'work_dir':str(workspace.work),'rollback_available':True,'step':1,'next_step':2,
            'calls':1,'changed':['app.py'],'report':'','error':'check failed','plan':[]})
        with self.request('/api/rollback',{'id':'run-rollback'}) as response:
            result=json.load(response)
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['changed'],[])
        self.assertEqual(workspace.text('app.py'),'value=1\n')

    def test_assets_and_bad_json(self):
        with self.request('/') as response:
            self.assertIn(b'LowForge',response.read());self.assertIn("script-src 'self'",response.headers['Content-Security-Policy'])
        with self.assertRaises(urllib.error.HTTPError):self.request('/api/project',[])

    def test_check_reports_are_authenticated_and_whitelisted(self):
        folder=self.store.folder/'runs'/'run1'/'checks'
        folder.mkdir(parents=True)
        (folder/'check-0001.json').write_text('{"report":"contract failed"}',encoding='utf-8')
        self.store.put('run',{'id':'run1','checks':[{'report_file':'check-0001.json'}]})
        with self.request('/api/check?id=run1&check=check-0001.json') as response:
            self.assertEqual(json.load(response)['report'],'contract failed')
        for path,token in (('/api/check?id=run1&check=../router.sqlite3',None),('/api/check?id=run1&check=check-0001.json','wrong')):
            with self.assertRaises(urllib.error.HTTPError):self.request(path,token=token)


if __name__=='__main__':unittest.main()
