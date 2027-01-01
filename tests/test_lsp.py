import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from router.checks import uses_cwd_on_sys_path
from router.lsp import query
from router.workspace import Workspace


FAKE_SERVER = r'''
import json,sys
while True:
    headers={}
    while True:
        line=sys.stdin.buffer.readline()
        if not line:sys.exit(0)
        if line in (b'\r\n',b'\n'):break
        key,_,value=line.partition(b':');headers[key.lower()]=value.strip()
    n=int(headers[b'content-length']);message=json.loads(sys.stdin.buffer.read(n))
    method=message.get('method')
    if 'id' in message:
        result={} if method=='initialize' else ([{'name':'demo','kind':12,'range':{'start':{'line':0,'character':0},'end':{'line':0,'character':4}}}] if method=='textDocument/documentSymbol' else None)
        payload=json.dumps({'jsonrpc':'2.0','id':message['id'],'result':result}).encode()
        sys.stdout.buffer.write(('Content-Length: %d\r\n\r\n'%len(payload)).encode()+payload);sys.stdout.buffer.flush()
    if method=='exit':sys.exit(0)
'''

RICH_SERVER = r'''
import json,sys
uri=None
pending=None
def send(value):
    raw=json.dumps(value).encode()
    sys.stdout.buffer.write(('Content-Length: %d\r\n\r\n'%len(raw)).encode()+raw)
    sys.stdout.buffer.flush()
while True:
    headers={}
    while True:
        line=sys.stdin.buffer.readline()
        if not line:sys.exit(0)
        if line in (b'\r\n',b'\n'):break
        key,_,value=line.partition(b':');headers[key.lower()]=value.strip()
    message=json.loads(sys.stdin.buffer.read(int(headers[b'content-length'])))
    method=message.get('method');params=message.get('params',{})
    if method=='initialize':
        pending=message['id']
        send({'jsonrpc':'2.0','id':'server-config','method':'workspace/configuration','params':{'items':[{'section':'python'},{'section':'typescript'}]}})
        continue
    if message.get('id')=='server-config':
        assert message['result']==[None,None]
        send({'jsonrpc':'2.0','id':pending,'result':{'capabilities':{}}})
        continue
    if method=='textDocument/didOpen':
        document=params['textDocument'];uri=document['uri']
        expected='javascriptreact' if uri.endswith('.jsx') else 'typescriptreact' if uri.endswith('.tsx') else 'javascript' if uri.endswith('.js') else 'typescript' if uri.endswith('.ts') else 'python'
        assert document['languageId']==expected
        send({'jsonrpc':'2.0','method':'textDocument/publishDiagnostics','params':{'uri':uri,'diagnostics':[{'message':'fixture diagnostic','severity':2}]}})
    if method in ('textDocument/definition','textDocument/references'):
        assert params['position']=={'line':1,'character':3}
        if method.endswith('/references'):assert params['context']=={'includeDeclaration':True}
        result=[{'uri':uri,'range':{'start':{'line':0,'character':0},'end':{'line':0,'character':4}}}]
    elif method=='workspace/symbol':
        assert params['query']=='demo'
        result=[{'name':'demo','kind':12,'location':{'uri':uri,'range':{'start':{'line':0,'character':0},'end':{'line':0,'character':4}}}}]
    elif method=='textDocument/documentSymbol':
        send({'jsonrpc':'2.0','id':'server-edit','method':'workspace/applyEdit','params':{'edit':{'changes':{uri:[{'newText':'unwanted edit'}]}}}})
        pending=message['id'];continue
    elif message.get('id')=='server-edit':
        assert message['result']['applied'] is False
        send({'jsonrpc':'2.0','id':pending,'result':[{'name':'demo','kind':12}]})
        continue
    else:result=None
    if 'id' in message:send({'jsonrpc':'2.0','id':message['id'],'result':result})
    if method=='exit':sys.exit(0)
'''


class LspTests(unittest.TestCase):
    def test_server_configuration_and_edit_requests_do_not_deadlock_or_write(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            root=Path(folder);source=root/'demo.py';source.write_text('def demo(): pass\n',encoding='utf-8')
            result=json.loads(query([sys.executable,'-u','-c',RICH_SERVER],root,'demo.py','document_symbols','python'))
            self.assertEqual(result['symbols'][0]['name'],'demo')
            self.assertEqual(result['diagnostics'][0]['message'],'fixture diagnostic')
            self.assertEqual(source.read_text(encoding='utf-8'),'def demo(): pass\n')

    def test_definitions_references_workspace_symbols_and_language_ids(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            root=Path(folder)
            for suffix in ('.py','.ts','.tsx','.js','.jsx'):
                source=root/('demo'+suffix);source.write_text('demo\nuse demo\n',encoding='utf-8')
                language='python' if suffix=='.py' else 'typescript'
                for operation in ('definition','references','workspace_symbols'):
                    with self.subTest(suffix=suffix,operation=operation):
                        result=json.loads(query([sys.executable,'-u','-c',RICH_SERVER],root,source.name,operation,language,line=2,character=3,query='demo'))
                        self.assertEqual(result['diagnostics'][0]['message'],'fixture diagnostic')
                        if operation=='workspace_symbols':self.assertEqual(result['symbols'][0]['name'],'demo')
                        else:self.assertEqual(result['locations'][0]['uri'],source.as_uri())

    def command(self):
        return [sys.executable, '-u', '-c', FAKE_SERVER]

    def test_document_symbols_over_real_framed_stdio(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            root = Path(folder)
            (root / 'demo.py').write_text('def demo():\n    pass\n', encoding='utf-8')
            result = json.loads(query(self.command(), root, 'demo.py', 'document_symbols', 'python'))
            self.assertEqual(result['symbols'][0]['name'], 'demo')

    def test_workspace_routes_lsp_as_read_only_observation(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base = Path(folder)
            root = base / 'project'; root.mkdir()
            (root / 'demo.py').write_text('def demo():\n    pass\n', encoding='utf-8')
            workspace = Workspace(root, base / 'run', {'python': self.command()})
            reads, changed = workspace.apply([{'type':'lsp','path':'demo.py','operation':'document_symbols',
                'line':None,'character':None,'query':''}])
            self.assertIn('demo', reads['lsp/1'])
            self.assertEqual(changed, [])

    def test_a_server_started_with_dash_m_does_not_import_files_of_the_project(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir();site=base/'site';site.mkdir()
            (site/'lf_fake_server.py').write_text(FAKE_SERVER,encoding='utf-8')
            (root/'demo.py').write_text('def demo(): pass\n',encoding='utf-8')
            (root/'json.py').write_text("open('ran_on_the_host','w')\n",encoding='utf-8')
            with mock.patch.dict('os.environ',{'PYTHONPATH':str(site)}):
                try:result=query([sys.executable,'-m','lf_fake_server'],root,'demo.py','document_symbols','python')
                finally:self.assertFalse((root/'ran_on_the_host').exists())
            self.assertIn('demo',result)

    def test_joined_dash_m_and_dash_c_do_not_import_files_of_the_project(self):
        self.assertTrue(uses_cwd_on_sys_path(['-mpylsp']))
        self.assertTrue(uses_cwd_on_sys_path(['-uc', 'pass']))
        self.assertTrue(uses_cwd_on_sys_path(['-Wignore', '-c', 'pass']))
        self.assertFalse(uses_cwd_on_sys_path(['-Wm', 'server.py']))
        self.assertFalse(uses_cwd_on_sys_path(['-W', 'm', 'server.py']))
        self.assertFalse(uses_cwd_on_sys_path(['server.py', '-m', 'foo']))
        self.assertFalse(uses_cwd_on_sys_path(['--', '-m']))
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir();site=base/'site';site.mkdir()
            (site/'lf_fake_server.py').write_text(FAKE_SERVER,encoding='utf-8')
            (root/'demo.py').write_text('def demo(): pass\n',encoding='utf-8')
            (root/'json.py').write_text("open('ran_on_the_host','w')\n",encoding='utf-8')
            for cmd in ([sys.executable,'-mlf_fake_server'],[sys.executable,'-u','-c',FAKE_SERVER]):
                with mock.patch.dict('os.environ',{'PYTHONPATH':str(site)}):
                    try:result=query(cmd,root,'demo.py','document_symbols','python')
                    finally:self.assertFalse((root/'ran_on_the_host').exists(),cmd)
                self.assertIn('demo',result)

    def test_lsp_cannot_escape_workspace(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            root = Path(folder)
            outside = root.parent / (root.name + '-outside.py')
            outside.write_text('x=1', encoding='utf-8')
            try:
                with self.assertRaises(ValueError):
                    query(self.command(), root, outside.name, 'document_symbols', 'python')
            finally:
                outside.unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
