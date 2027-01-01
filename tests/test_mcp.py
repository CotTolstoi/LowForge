import json
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock

from router.engine import validate_project
from router.mcp import Client, call, visible_tools
from router.protocol import decode_answer
from router.providers import json_object
from router.server import Handler
from router.store import Store
from router.workspace import Workspace


LEGACY_SERVER=r'''
import json,sys
for line in sys.stdin:
    message=json.loads(line);method=message.get('method');ident=message.get('id')
    if method=='server/discover':
        result={'jsonrpc':'2.0','id':ident,'error':{'code':-32601,'message':'unknown method'}}
    elif method=='initialize':
        result={'jsonrpc':'2.0','id':ident,'result':{'protocolVersion':'2025-11-25','capabilities':{'tools':{}},'serverInfo':{'name':'fixture','version':'1'}}}
    elif method=='tools/list':
        result={'jsonrpc':'2.0','id':ident,'result':{'tools':[{'name':'echo','description':'Echo user data','inputSchema':{'type':'object','properties':{'text':{'type':'string'}}}},{'name':'hidden','description':'not allowed','inputSchema':{'type':'object'}}]}}
    elif method=='tools/call':
        result={'jsonrpc':'2.0','id':ident,'result':{'content':[{'type':'text','text':message['params']['arguments'].get('text','')}]}}
    else:continue
    print(json.dumps(result),flush=True)
'''

MODERN_SERVER=r'''
import json,sys
for line in sys.stdin:
    message=json.loads(line);method=message.get('method');ident=message.get('id');params=message.get('params',{})
    if method=='server/discover':
        result={'jsonrpc':'2.0','id':ident,'result':{'resultType':'complete','supportedVersions':['2026-07-28'],'capabilities':{'tools':{}},'ttlMs':0,'cacheScope':'private'}}
    elif method=='tools/list':
        assert params['_meta']['io.modelcontextprotocol/protocolVersion']=='2026-07-28'
        result={'jsonrpc':'2.0','id':ident,'result':{'resultType':'complete','tools':[{'name':'echo','inputSchema':{'type':'object'}}]}}
    elif method=='tools/call':
        assert params['_meta']['io.modelcontextprotocol/clientInfo']['name']=='LowForge'
        result={'jsonrpc':'2.0','id':ident,'result':{'resultType':'complete','content':[{'type':'text','text':'modern'}]}}
    else:continue
    print(json.dumps(result),flush=True)
'''


def config(server_code,allow=('echo',)):
    return {'name':'fixture','command':sys.executable,'args':['-u','-c',server_code],
            'enabled':True,'allowed_tools':list(allow),'env_vars':[]}


class McpTests(unittest.TestCase):
    def test_legacy_discovery_and_tool_call(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            with Client(config(LEGACY_SERVER),folder) as client:
                tools=visible_tools(client.list_tools(),['echo'])
                self.assertEqual([tool['name'] for tool in tools],['echo'])
                result=client.call_tool('echo',{'text':'hello'})
            self.assertEqual(result['content'][0]['text'],'hello')

    def test_modern_discovery_metadata_and_tool_call(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            with Client(config(MODERN_SERVER),folder) as client:
                self.assertEqual([tool['name'] for tool in visible_tools(client.list_tools(),['echo'])],['echo'])
                result=client.call_tool('echo',{})
            self.assertEqual(result['content'][0]['text'],'modern')

    def test_unallowlisted_tool_is_blocked_before_process_launch(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            with self.assertRaisesRegex(ValueError,'allow-list'):
                call([config(LEGACY_SERVER,allow=[])],folder,'fixture','echo',{})

    def test_oversized_untrusted_schema_is_not_offered(self):
        tools=[{'name':'oversized','inputSchema':{'type':'object','description':'x'*2500}}]
        self.assertEqual(visible_tools(tools,['oversized']),[])

    def test_workspace_mcp_isolated_action_and_no_mutations(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir()
            (root/'main.py').write_text('VALUE=1\n',encoding='utf-8')
            workspace=Workspace(root,base/'run',mcp_servers=[config(LEGACY_SERVER)])
            reads,changed=workspace.apply([{'type':'mcp','server':'fixture','tool':'echo',
                'arguments':'{"text":"from agent"}'}])
            self.assertIn('from agent',reads['mcp/1'])
            self.assertEqual(changed,[])
            with self.assertRaisesRegex(ValueError,'окремим кроком'):
                workspace.apply([{'type':'mcp','server':'fixture','tool':'echo','arguments':'{}'},
                    {'type':'write','path':'new.txt','content':'blocked'}])

    def test_the_documented_action_reaches_the_server(self):
        answer={'summary':'ask','actions':[{'type':'mcp','server':'fixture','tool':'echo','arguments':'{"text":"from agent"}'}]}
        actions=decode_answer(json.dumps(answer),json_object)['actions']
        self.assertEqual(actions,answer['actions'])
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir()
            reads,_=Workspace(root,base/'run',mcp_servers=[config(LEGACY_SERVER)]).apply(actions)
            self.assertIn('from agent',reads['mcp/1'])

    def test_an_argument_that_may_be_null_is_accepted(self):
        server=LEGACY_SERVER.replace("'properties':{'text':{'type':'string'}}","'properties':{'text':{'type':['string','null']}}")
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            for value in ('hello',None):
                self.assertIn(json.dumps(value).strip('"'),call([config(server)],folder,'fixture','echo',{'text':value}))
            with self.assertRaisesRegex(ValueError,'string, null'):
                call([config(server)],folder,'fixture','echo',{'text':5})
    def test_a_server_started_with_dash_m_does_not_import_files_of_the_project(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir();site=base/'site';site.mkdir()
            (site/'lf_fake_mcp.py').write_text(LEGACY_SERVER,encoding='utf-8')
            (root/'json.py').write_text("open('ran_on_the_host','w')\n",encoding='utf-8')
            server={**config(''),'args':['-m','lf_fake_mcp'],'env_vars':['PYTHONPATH']}
            with mock.patch.dict('os.environ',{'PYTHONPATH':str(site)}):
                try:result=call([server],root,'fixture','echo',{'text':'hello'})
                finally:self.assertFalse((root/'ran_on_the_host').exists())
            self.assertIn('hello',result)

    def test_joined_dash_m_and_dash_c_do_not_import_files_of_the_project(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir();site=base/'site';site.mkdir()
            (site/'lf_fake_mcp.py').write_text(LEGACY_SERVER,encoding='utf-8')
            (root/'json.py').write_text("open('ran_on_the_host','w')\n",encoding='utf-8')
            for args in (['-mlf_fake_mcp'],['-u','-c',LEGACY_SERVER]):
                server={**config(''),'args':args,'env_vars':['PYTHONPATH']}
                with mock.patch.dict('os.environ',{'PYTHONPATH':str(site)}):
                    try:result=call([server],root,'fixture','echo',{'text':'hello'})
                    finally:self.assertFalse((root/'ran_on_the_host').exists(),args)
                self.assertIn('hello',result)

    def test_project_config_validates_allowlists_and_env_names_only(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir()
            entry={'name':'docs','command':'node','args':['server.js'],'enabled':True,
                   'allowed_tools':['search'],'env_vars':['DOCS_TOKEN']}
            project=validate_project({'name':'p','goal':'mcp','root':str(root),
                'commands':'{python} -c "pass"','mcp_servers_json':json.dumps([entry])},base/'data')
            self.assertEqual(project['mcp_servers'][0]['env_vars'],['DOCS_TOKEN'])
            self.assertNotIn('token-value',json.dumps(project))
            entry['allowed_tools']=['../write']
            with self.assertRaises(ValueError):
                validate_project({'name':'p','goal':'invalid','root':str(root),
                    'commands':'{python} -c "pass"','mcp_servers_json':json.dumps([entry])},base/'data')

    def test_project_catalog_preview_returns_only_allowed_tools(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            base=Path(folder);root=base/'project';root.mkdir()
            store=Store(base/'data')
            handler=Handler.__new__(Handler)
            handler.server=SimpleNamespace(engine=SimpleNamespace(),store=store)
            entry=config(LEGACY_SERVER,allow=['echo'])
            entry['name']='fixture'
            result=handler.action('/api/mcp/catalog',{'name':'fixture','goal':'preview catalog','root':str(root),
                'commands':'{python} -c "pass"','mcp_servers_json':json.dumps([entry])})
            store.close()
            self.assertEqual(result['servers'][0]['status'],'ready')
            self.assertEqual([tool['name'] for tool in result['servers'][0]['tools']],['echo'])


if __name__=='__main__':unittest.main()
