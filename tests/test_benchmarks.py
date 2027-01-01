import unittest
import hashlib
import os
from pathlib import Path
import tempfile

from benchmarks.compare import comparability_issues, configuration_notes, load, main, render_report, summarize
from benchmarks.prepare import MANIFEST, fixture_digest, prepare
from benchmarks.profile_workspace import profile
from benchmarks.record_run import record
from benchmarks.score_task import score
from benchmarks.run_codex import execution_command, execution_overrides, provider_overrides, sanitize_output
from benchmarks.run_opencode import permission_config, provider_config, reported_model, _usage, _usage_details, _sum_step_usage
from benchmarks.run_lowforge import model_profile, select_route, wait_for_engine, verification_sandbox
from benchmarks.strata_responses_bridge import Bridge,build_chat_payload,chat_to_sse,response_to_sse
from benchmarks.verify_prepared import verify


def sample(tool):
    return {
        'schema_version':1,'suite':'suite-a','benchmark_revision':'v1','tool':tool,'tool_version':'1.0',
        'model':'fixture-model','model_version':'fixture-model-1',
        'configuration_sha256':'config-hash',
        'environment':{'os':'Windows','cpu':'test-cpu','ram_gb':16,'network':'disabled'},
        'budget':{'timeout_seconds':600,'timeout_scope':'whole-agent-run','max_input_tokens':10000,'max_output_tokens':2000,'max_model_requests':20,'max_tool_calls':20,'max_steps':3},
        'tasks':[{'task_id':'py-bugfix','fixture_sha256':'abc123','status':'complete','passed':True,
                  'duration_seconds':12,'attempts':2,'input_tokens':100,'output_tokens':20,'human_repairs':0,'regressions':0}],
    }


class BenchmarkTests(unittest.TestCase):
    def test_correct_patch_is_verified_locally_after_provider_rejection(self):
        from unittest.mock import patch
        from benchmarks.run_lowforge import run
        from router.engine import Engine
        from router.providers import Router
        from router.streaming import ChatStream
        from tests.test_router import completion

        runtime = Path(__file__).resolve().parents[1] / '.test-temp'
        runtime.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=runtime) as temporary:
            root = Path(temporary) / 'fixture'
            (root / 'tests').mkdir(parents=True)
            (root / 'task.md').write_text('Change the value to 2.', encoding='utf-8')
            (root / 'app.py').write_text('value = 1\n', encoding='utf-8')
            (root / 'tests/test_value.py').write_text(
                'import unittest\nimport app\n'
                'class Acceptance(unittest.TestCase):\n'
                '    def test_value(self): self.assertEqual(app.value, 2)\n',
                encoding='utf-8',
            )
            calls = []
            def transport(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    return completion({'summary': 'Edit', 'actions': [
                        {'type': 'edit', 'path': 'app.py', 'old': 'value = 1', 'new': 'value = 2'},
                    ], 'verify': True})
                ChatStream({}, 0, 1000).event(b'{"error":{"code":"invalid_prompt"}}')

            def engine(store):
                return Engine(store, lambda models, stop, log, keys: Router(models, stop, log, transport),
                              checker=lambda *args: (False, 'Simulated intermediate check error'))

            snapshot = Path(temporary) / 'candidate'
            with patch('benchmarks.run_lowforge.Engine', side_effect=engine):
                result = run('py-bugfix', root, 'http://127.0.0.1:1/v1', 'fixture',
                             planner=False, max_calls=3, candidate_snapshot=snapshot,
                             verify_on_interruption=True, runtime_root=runtime)
            self.assertEqual(len(calls), 2, result["output_tail"])
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['termination_kind'], 'invalid_prompt')
            evidence = result['interrupted_verification']
            self.assertEqual(evidence['status'], 'verified_after_interruption', evidence)
            self.assertEqual(evidence['tree_sha256'], result['candidate_snapshot_sha256'])
            self.assertEqual((root / 'app.py').read_text(), 'value = 1\n')
            self.assertEqual((snapshot / 'app.py').read_text(), 'value = 2\n')

    def test_verification_sandbox_is_opt_in_and_never_enables_network(self):
        self.assertEqual(verification_sandbox(), {'command_sandbox':'none','sandbox_image':'','sandbox_network':False})
        self.assertEqual(verification_sandbox('lowforge-bench-agent:2026-10-22'),
                         {'command_sandbox':'docker','sandbox_image':'lowforge-bench-agent:2026-10-22','sandbox_network':False})

    def test_lowforge_direct_route_requires_explicit_direct_endpoint_and_flag(self):
        self.assertEqual(select_route('http://gateway/v1','http://provider/v1',True),'http://provider/v1')
        self.assertEqual(select_route('http://gateway/v1','',False),'http://gateway/v1')
        with self.assertRaisesRegex(ValueError,'requires --direct-base-url'):
            select_route('http://gateway/v1','',True)
        with self.assertRaisesRegex(ValueError,'requires --bypass-gateway'):
            select_route('http://gateway/v1','http://provider/v1',False)

    def test_codex_inline_namespace_custom_tools_roundtrip(self):
        from benchmarks.strata_responses_bridge import chat_to_response
        payload={'model':'fixture','input':[{'type':'additional_tools','tools':[
            {'type':'namespace','name':'functions','tools':[{'type':'custom','name':'exec','description':'Run JavaScript'}]}]},
            {'type':'custom_tool_call','namespace':'functions','name':'exec','call_id':'c1','input':'text(1)'},
            {'type':'custom_tool_call_output','call_id':'c1','output':'1'}]}
        chat=build_chat_payload(payload)
        self.assertEqual(chat['tools'][0]['function']['name'],'functions__exec')
        self.assertEqual(chat['messages'][0]['tool_calls'][0]['function']['arguments'],'{"input": "text(1)"}')
        self.assertEqual(chat['messages'][1]['role'],'tool')
        bridge=Bridge('http://fixture.invalid/v1','key',transport=lambda *args,**kwargs:{'choices':[{'message':{
            'tool_calls':[{'id':'c2','function':{'name':'functions__exec','arguments':'{"input":"text(2)"}'}}]}}]})
        self.addCleanup(bridge.close)
        response=bridge.complete(payload)
        self.assertEqual(response['output'][0]['namespace'],'functions')
        self.assertEqual(response['output'][0]['type'],'custom_tool_call')
        self.assertEqual(response['output'][0]['input'],'text(2)')
        self.assertIn('response.custom_tool_call_input.done',response_to_sse(response).decode())

    def test_native_bridge_preserves_inline_tools_and_enforces_budget(self):
        from benchmarks.native_responses_bridge import NativeResponsesBridge
        seen=[]
        def transport(base,route,key,payload,*args,**kwargs):
            seen.append((route,payload))
            return {'id':'r1','status':'completed','model':'gpt-6-luna','output':[
                {'id':'c1','type':'custom_tool_call','namespace':'functions','name':'exec','call_id':'call1','input':'text(1)'}],
                'usage':{'input_tokens':20,'output_tokens':5}}
        bridge=NativeResponsesBridge('http://fixture.invalid/v1','key',transport=transport,model='gpt-6-luna',reasoning_effort='low',max_requests=1)
        self.addCleanup(bridge.close)
        tools={'type':'additional_tools','tools':[{'type':'namespace','name':'functions','tools':[{'type':'custom','name':'exec'}]}]}
        response=bridge.complete({'model':'wrong','input':[tools],'stream':True})
        self.assertEqual(seen[0][0],'/responses')
        self.assertEqual(seen[0][1]['input'][0],tools)
        self.assertEqual(seen[0][1]['reasoning']['effort'],'low')
        self.assertEqual(response['output'][0]['namespace'],'functions')
        self.assertEqual(bridge.usage['tool_calls'],1)
        with self.assertRaisesRegex(ValueError,'request budget'):bridge.complete({'model':'fixture'})

    def test_native_chat_roundtrip_retains_reasoning_for_tool_history(self):
        from benchmarks.native_responses_bridge import chat_to_native,native_to_chat
        output=[{'type':'reasoning','id':'rs1','summary':[],'encrypted_content':'opaque-fixture'},
                {'type':'function_call','id':'fc1','call_id':'call1','name':'Read','arguments':'{}'}]
        chat=native_to_chat({'output':output,'status':'completed'})
        payload={'model':'fixture','messages':[chat['choices'][0]['message'],{'role':'tool','tool_call_id':'call1','content':'source'}]}
        body=chat_to_native(payload,{'call1':output})
        self.assertEqual(body['input'][:2],output)
        self.assertEqual(body['input'][2]['type'],'function_call_output')

    def test_comparison_rejects_mixed_reasoning_settings(self):
        left=sample('LowForge');right=sample('Claude Code')
        left['model_settings']={'reasoning_effort':'low'}
        right['model_settings']={'reasoning_effort':'high'}
        self.assertTrue(any('model_settings' in issue for issue in comparability_issues([left,right])))

    def test_anthropic_tools_roundtrip_and_stream_termination(self):
        import json
        from benchmarks.anthropic_protocol import messages_to_chat,chat_to_messages,messages_to_sse
        payload={'system':[{'type':'text','text':'Implement'}],'messages':[
            {'role':'assistant','content':[{'type':'tool_use','id':'call1','name':'Read','input':{'path':'a'}}]},
            {'role':'user','content':[{'type':'tool_result','tool_use_id':'call1','content':'source'}]}],
            'tools':[{'name':'Read','input_schema':{'type':'object'}}],'max_tokens':9999}
        chat=messages_to_chat(payload,'fixture',8192)
        self.assertEqual(chat['max_tokens'],8192)
        self.assertEqual(chat['messages'][-1],{'role':'tool','tool_call_id':'call1','content':'source'})
        message=chat_to_messages({'choices':[{'message':chat['messages'][1]}],
            'usage':{'prompt_tokens':10,'completion_tokens':3}},'fixture')
        self.assertEqual(message['stop_reason'],'tool_use')
        self.assertEqual(message['content'][0]['input'],{'path':'a'})
        stream=messages_to_sse(message).decode()
        events=[json.loads(line[6:]) for line in stream.splitlines() if line.startswith('data: ')]
        self.assertEqual(events[-1]['type'],'message_stop')
        self.assertEqual(events[-2]['usage']['output_tokens'],3)

    def test_anthropic_rejects_unsupported_images(self):
        from benchmarks.anthropic_protocol import messages_to_chat
        with self.assertRaisesRegex(ValueError,'Unsupported Messages content'):
            messages_to_chat({'messages':[{'role':'user','content':[{'type':'image'}]}]},'fixture',8192)

    def test_bridge_forces_reasoning_without_sampling_parameters(self):
        seen=[]
        def transport(base,route,key,payload,*args,**kwargs):
            seen.append(payload)
            return {'choices':[{'message':{'content':'OK'}}]}
        bridge=Bridge('http://fixture.invalid/v1','test-key',transport=transport,model='gpt-6-luna',reasoning_effort='low')
        self.addCleanup(bridge.close)
        bridge.complete_chat({'model':'wrong','messages':[],'temperature':1,'top_p':.9,'reasoning_effort':'high'})
        self.assertEqual(seen[0]['model'],'gpt-6-luna')
        self.assertEqual(seen[0]['reasoning_effort'],'low')
        self.assertNotIn('temperature',seen[0]);self.assertNotIn('top_p',seen[0])

    def test_bridge_lowforge_actions_share_tool_operation_cap(self):
        def transport(*args, **kwargs):
            return {'choices':[{'message':{'content':'{"actions":[{"type":"read","path":"a.py"},{"type":"write","path":"b.py"}]}'}}]}
        bridge=Bridge('http://fixture.invalid/v1','test-key',transport=transport,max_tool_calls=3,lowforge_actions=True)
        self.addCleanup(bridge.close)
        bridge.complete_chat({'messages':[]})
        self.assertEqual(bridge.usage['tool_calls'],2)
        self.assertEqual(bridge.usage['tool_steps'],1)
        with self.assertRaisesRegex(ValueError,'tool-call budget'):
            bridge.complete_chat({'messages':[]})
        self.assertEqual(bridge.usage['requests'],2)
        self.assertEqual(bridge.usage['tool_calls'],2)

    def test_bridge_failed_upstream_consumes_request_slot(self):
        def transport(*args, **kwargs):
            raise RuntimeError('upstream failed')
        bridge=Bridge('http://fixture.invalid/v1','test-key',transport=transport,max_requests=1)
        self.addCleanup(bridge.close)
        with self.assertRaisesRegex(RuntimeError,'upstream failed'):
            bridge.complete_chat({'messages':[]})
        self.assertEqual(bridge.usage['requests'],1)
        self.assertEqual(len(bridge.usage['request_timings']),1)
        self.assertEqual(bridge.usage['request_timings'][0]['route'],'/chat/completions')
        self.assertEqual(bridge.usage['request_timings'][0]['status'],'error:RuntimeError')
        self.assertGreaterEqual(bridge.usage['request_timings'][0]['seconds'],0)
        with self.assertRaisesRegex(ValueError,'request budget'):
            bridge.complete_chat({'messages':[]})

    def test_bridge_rejected_response_still_records_upstream_usage(self):
        def transport(*args, **kwargs):
            return {'choices':[{'message':{'content':'','tool_calls':[{},{}]}}],
                    'usage':{'prompt_tokens':10,'completion_tokens':20}}
        bridge=Bridge('http://fixture.invalid/v1','test-key',transport=transport,max_tool_calls=1)
        self.addCleanup(bridge.close)
        with self.assertRaisesRegex(ValueError,'tool-call budget'):
            bridge.complete_chat({'messages':[]})
        self.assertEqual(bridge.usage['requests'],1)
        self.assertEqual(bridge.usage['input_tokens'],10)
        self.assertEqual(bridge.usage['output_tokens'],20)
        self.assertEqual(bridge.usage['tool_calls'],0)

    def test_bridge_concurrent_requests_cannot_share_final_budget_slot(self):
        import threading
        entered=threading.Event();release=threading.Event();calls=[];outcomes=[]
        def transport(*args, **kwargs):
            calls.append(1);entered.set()
            if not release.wait(3):raise RuntimeError('test transport timed out')
            return {'choices':[{'message':{'content':'ok'}}]}
        bridge=Bridge('http://fixture.invalid/v1','test-key',transport=transport,max_requests=1)
        self.addCleanup(bridge.close)
        def invoke():
            try:bridge.complete_chat({'messages':[]});outcomes.append('ok')
            except ValueError:outcomes.append('blocked')
        first=threading.Thread(target=invoke);second=threading.Thread(target=invoke)
        first.start()
        try:
            self.assertTrue(entered.wait(3));second.start()
        finally:
            release.set();first.join(3)
            if second.ident:second.join(3)
        self.assertFalse(first.is_alive());self.assertFalse(second.is_alive())
        self.assertEqual(calls,[1])
        self.assertCountEqual(outcomes,['ok','blocked'])

    def test_lowforge_whole_run_timeout_stops_engine_at_deadline(self):
        from types import SimpleNamespace
        elapsed = [0.0]
        stopped = []
        joined = []
        engine = SimpleNamespace(active=True, thread=SimpleNamespace(join=lambda **kw: joined.append(kw)))
        def stop():
            stopped.append(elapsed[0])
            engine.active = False
        engine.close = lambda: (stop(), engine.thread.join(timeout=15))
        self.assertTrue(wait_for_engine(engine, 2.0, clock=lambda: elapsed[0],
                                       sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)))
        self.assertAlmostEqual(stopped[0], 2.0)
        self.assertEqual(joined, [{'timeout': 15}])
        self.assertFalse(wait_for_engine(engine, 3.0, clock=lambda: elapsed[0]))

    def test_timeout_scope_mismatch_or_missing_is_not_comparable(self):
        other = sample('Codex')
        other['budget']['timeout_scope'] = 'per-request'
        self.assertTrue(any('timeout_scope' in issue for issue in comparability_issues([sample('LowForge'), other])))
        del other['budget']['timeout_scope']
        self.assertTrue(any('timeout_scope' in issue for issue in comparability_issues([sample('LowForge'), other])))

    def test_strata_responses_bridge_maps_tools_history_and_sse(self):
        captured=[]
        def transport(base,route,key,body,timeout,allow_insecure_http=False):
            captured.append((base,route,key,body,allow_insecure_http))
            if len(captured)==1:
                return {'model':'swift-iq2_xs','choices':[{'finish_reason':'tool_calls','message':{
                    'content':None,'tool_calls':[{'id':'call-1','type':'function','function':{
                        'name':'read_file','arguments':'{"path":"app.py"}'}}]}}],
                    'usage':{'prompt_tokens':12,'completion_tokens':4}}
            return {'model':'swift-iq2_xs','choices':[{'finish_reason':'stop','message':{'content':'READY'}}],
                    'usage':{'prompt_tokens':20,'completion_tokens':2}}
        bridge=Bridge('http://strata.invalid/v1','test-key',transport=transport)
        self.addCleanup(bridge.close)
        first=bridge.complete({'model':'swift-iq2_xs','instructions':'Use tools carefully.',
            'input':[{'type':'message','role':'user','content':[{'type':'input_text','text':'Inspect app.py'}]}],
            'tools':[{'type':'function','name':'read_file','description':'Read a file',
                      'parameters':{'type':'object','properties':{'path':{'type':'string'}},'required':['path']}}],
            'max_output_tokens':99,'stream':True})
        self.assertEqual(first['output'][0]['type'],'function_call')
        self.assertEqual(first['output'][0]['name'],'read_file')
        self.assertEqual(captured[0][3]['max_tokens'],99)
        self.assertEqual(captured[0][3]['model'],'swift-iq2_xs')
        self.assertTrue(captured[0][4])
        sse=response_to_sse(first).decode('utf-8')
        self.assertIn('event: response.function_call_arguments.delta',sse)
        self.assertIn('event: response.completed',sse)
        second=bridge.complete({'model':'swift-iq2_xs','previous_response_id':first['id'],
            'input':[{'type':'function_call_output','call_id':'call-1','output':'source contents'}],
            'max_output_tokens':64})
        messages=captured[1][3]['messages']
        self.assertEqual(messages[0],{'role':'system','content':'Use tools carefully.'})
        self.assertEqual(messages[2]['tool_calls'][0]['id'],'call-1')
        self.assertEqual(messages[3],{'role':'tool','tool_call_id':'call-1','content':'source contents'})
        self.assertEqual(second['output'][0]['content'][0]['text'],'READY')
        self.assertEqual({key:bridge.usage[key] for key in ('input_tokens','output_tokens','requests','tool_calls')},
                         {'input_tokens':32,'output_tokens':6,'requests':2,'tool_calls':1})

    def test_strata_responses_bridge_rejects_unsupported_image_input(self):
        with self.assertRaisesRegex(ValueError,'Image inputs'):
            build_chat_payload({'model':'swift-iq2_xs','input':[{'type':'message','role':'user',
                'content':[{'type':'input_image','image_url':'data:image/png;base64,x'}]}]})
        messages=build_chat_payload({'model':'swift-iq2_xs','input':[
            {'type':'additional_tools','tools':[{'name':'approval_review'}]},
            {'type':'message','role':'user','content':'Continue'}]})['messages']
        self.assertEqual(messages,[{'role':'user','content':'Continue'}])

    def test_strata_responses_bridge_enforces_shared_chat_budgets(self):
        seen=[]
        def transport(base,route,key,body,timeout,allow_insecure_http=False):
            seen.append(body)
            return {'id':'chatcmpl-fixture','model':'loaded-model','choices':[{'finish_reason':'tool_calls',
                'message':{'content':None,'tool_calls':[{'id':'call-1','type':'function','function':{
                    'name':'read','arguments':'{}'}}]}}],
                'usage':{'prompt_tokens':8,'completion_tokens':3,'total_tokens':11}}
        bridge=Bridge('http://strata.invalid/v1','key',transport=transport,model='loaded-model',
                      max_input_tokens=512,max_output_tokens=256,max_requests=1,max_tool_calls=1,max_steps=1)
        self.addCleanup(bridge.close)
        result=bridge.complete_chat({'model':'other-alias','messages':[{'role':'user','content':'read'}],
                                     'max_tokens':500,'stream':True})
        self.assertEqual(seen[0]['model'],'loaded-model');self.assertEqual(seen[0]['max_tokens'],256)
        self.assertEqual(result['model'],'loaded-model')
        stream=chat_to_sse(result).decode('utf-8')
        self.assertIn('chat.completion.chunk',stream);self.assertIn('tool_calls',stream);self.assertIn('[DONE]',stream)
        self.assertEqual(bridge.usage['requests'],1);self.assertEqual(bridge.usage['tool_calls'],1)
        with self.assertRaisesRegex(ValueError,'request budget'):
            bridge.complete_chat({'model':'other-alias','messages':[{'role':'user','content':'again'}]})

    def test_strata_responses_bridge_enforces_estimated_input_cap_before_request(self):
        called=[]
        bridge=Bridge('http://strata.invalid/v1','key',transport=lambda *args,**kwargs:called.append(args),
                      max_input_tokens=256)
        self.addCleanup(bridge.close)
        with self.assertRaisesRegex(ValueError,'Estimated input'):
            bridge.complete_chat({'model':'fixture','messages':[{'role':'user','content':'x'*1200}]})
        self.assertFalse(called)

    def test_strata_responses_bridge_loopback_requires_bearer_and_streams(self):
        from urllib.request import Request,urlopen
        from urllib.error import HTTPError,URLError
        def transport(_base,route,_key,_body,_timeout,allow_insecure_http=False):
            self.assertEqual(route,'/chat/completions');self.assertTrue(allow_insecure_http)
            return {'model':'fixture','choices':[{'finish_reason':'stop','message':{'content':'READY'}}],
                    'usage':{'prompt_tokens':2,'completion_tokens':1}}
        try:bridge=Bridge('http://strata.invalid/v1','loopback-secret',transport=transport)
        except OSError as error:self.skipTest('Loopback sockets unavailable: '+str(error))
        self.addCleanup(bridge.close)
        request=Request(bridge.url+'/responses',data=b'{"model":"fixture","input":"hello","stream":true}',
                        headers={'Authorization':'Bearer loopback-secret','Content-Type':'application/json'})
        try:
            with urlopen(request,timeout=3) as response:
                stream=response.read().decode('utf-8')
                self.assertEqual(response.headers.get_content_type(),'text/event-stream')
        except URLError as error:
            if isinstance(getattr(error,'reason',None),PermissionError):self.skipTest('Loopback connections are denied: '+str(error.reason))
            raise
        self.assertIn('event: response.output_text.delta',stream)
        self.assertIn('event: response.completed',stream)
        denied=Request(bridge.url+'/responses',data=b'{"model":"fixture","input":"hello"}',
                       headers={'Content-Type':'application/json'})
        with self.assertRaises(HTTPError) as caught:urlopen(denied,timeout=3)
        self.assertEqual(caught.exception.code,401)

    def test_lowforge_runner_profile_reads_secret_only_from_environment_name(self):
        profile=model_profile('swift-iq2_xs','http://127.0.0.1:47831/v1',key_env='LOWFORGE_STRATA_KEY',
                              max_input_tokens=16000,max_output_tokens=8192)
        self.assertEqual(profile['key_env'],'LOWFORGE_STRATA_KEY')
        self.assertEqual(profile['max_input_tokens'],16000)
        self.assertEqual(profile['max_output'],8192)
        self.assertEqual(profile['name'],'swift-iq2_xs benchmark')
        self.assertEqual(profile['roles'],['plan','code'])
        self.assertFalse(profile['structured_output'])
        strict=model_profile('swift-iq2_xs','http://127.0.0.1:47831/v1',roles=('code',),structured_output=True)
        self.assertTrue(strict['structured_output'])
        lan=model_profile('swift-iq2_xs','http://26.253.183.85:47832/v1',roles=('code',),allow_insecure_http=True)
        self.assertTrue(lan['allow_insecure_http'])
        code_only=model_profile('swift-iq2_xs','http://127.0.0.1:47831/v1',roles=('code',))
        self.assertEqual(code_only['roles'],['code'])
        self.assertNotIn('key',profile)
        with self.assertRaisesRegex(ValueError,'назву змінної'):
            model_profile('swift-iq2_xs','http://127.0.0.1:47831/v1',key_env='secret value')

    def test_codex_custom_provider_overrides_are_isolated_and_record_context(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            instructions=Path(folder)/'instructions.txt'
            instructions.write_text('Be concise.',encoding='utf-8')
            args=provider_overrides('http://127.0.0.1:47831/v1/',instructions,65536)
            joined=' '.join(args)
            self.assertIn('model_providers.strata.wire_api="responses"',joined)
            self.assertIn('model_context_window=65536',joined)
            self.assertIn('http://127.0.0.1:47831/v1',joined)
            authenticated=provider_overrides('http://127.0.0.1:47831/v1',instructions,65536,'STRATA_API_KEY')
            self.assertIn('model_providers.strata.requires_openai_auth=true',' '.join(authenticated))
            self.assertIn('model_providers.strata.env_key="STRATA_API_KEY"',' '.join(authenticated))
            with self.assertRaisesRegex(ValueError,'environment variable name'):
                provider_overrides('http://127.0.0.1:47831/v1',instructions,65536,'bad name')
            with self.assertRaisesRegex(ValueError,'at least 1024'):
                provider_overrides('http://127.0.0.1:47831/v1',instructions,0)
            with self.assertRaisesRegex(ValueError,'instructions file'):
                provider_overrides('http://127.0.0.1:47831/v1','',65536)

    def test_codex_automatic_review_flag_keeps_workspace_write_sandbox(self):
        approved=execution_command('C:/fixture','swift-iq2_xs',True)
        self.assertIn('--approve-for-me',approved)
        self.assertNotIn('--sandbox',approved)
        ordinary=execution_command('C:/fixture','swift-iq2_xs')
        self.assertEqual(ordinary[ordinary.index('--sandbox')+1],'workspace-write')

    def test_codex_profile_and_minimal_tool_overrides_are_explicit_and_hashed(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            profile=Path(folder)/'lowforge-benchmark.config.toml'
            profile.write_text('approval_policy = "on-request"\nsandbox_mode = "workspace-write"\n',encoding='utf-8')
            previous=os.environ.get('CODEX_HOME')
            os.environ['CODEX_HOME']=folder
            try:
                args,metadata=execution_overrides('lowforge-benchmark',True)
            finally:
                if previous is None:os.environ.pop('CODEX_HOME',None)
                else:os.environ['CODEX_HOME']=previous
            self.assertEqual(args[:2],['--profile','lowforge-benchmark'])
            self.assertIn('approval_policy="on-request"',args)
            self.assertIn('--disable',args)
            self.assertNotIn('mcp_servers.node_repl.enabled=false',args)
            self.assertNotIn('mcp_servers.cua_repl.enabled=false',args)
            self.assertEqual(metadata['profile_sha256'],hashlib.sha256(profile.read_bytes()).hexdigest())

    def test_codex_profile_name_and_missing_profile_are_rejected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            previous=os.environ.get('CODEX_HOME')
            os.environ['CODEX_HOME']=folder
            try:
                with self.assertRaises(ValueError):execution_overrides('../config')
                with self.assertRaises(ValueError):execution_overrides('missing-profile')
            finally:
                if previous is None:os.environ.pop('CODEX_HOME',None)
                else:os.environ['CODEX_HOME']=previous

    def test_codex_log_sanitizer_masks_native_and_json_escaped_paths(self):
        import os
        # Keep the Windows-form path lexical so this privacy check behaves the
        # same when the suite runs on POSIX and Windows.
        workspace=Path('C:/Users/example/work')
        raw=str(workspace)
        sample=f'{raw} | {raw.replace(os.sep,os.sep*2)} | api_key=supersecretvalue'
        sanitized=sanitize_output(sample,workspace)
        self.assertNotIn('Users',sanitized)
        self.assertNotIn('supersecretvalue',sanitized)
        self.assertIn('[WORKSPACE]',sanitized)
        self.assertIn('[REDACTED]',sanitized)

    def test_opencode_policy_blocks_shell_external_paths_and_test_edits(self):
        policy=permission_config()['permission']
        self.assertEqual(policy['*'],'deny')
        self.assertEqual(policy['bash'],'deny')
        self.assertEqual(policy['external_directory'],'deny')
        self.assertEqual(policy['edit']['*'],'allow')
        self.assertTrue(all(value=='deny' for key,value in policy['edit'].items() if 'tests' in key))
        self.assertEqual(_usage({'event':{'info':{'tokens':{'input':12,'output':5}}}}),(12,5))
        self.assertEqual(_usage_details({'part':{'tokens':{'input':12,'output':5,'cache':{'read':8}}}}),(12,5,8))

    def test_opencode_custom_local_provider_config_normalizes_base_without_key_value(self):
        config=provider_config('strata/swift-iq2_xs','http://127.0.0.1:47831')
        self.assertEqual(config['model'],'strata/swift-iq2_xs')
        self.assertEqual(config['provider']['strata']['options']['baseURL'],'http://127.0.0.1:47831/v1')
        self.assertEqual(config['provider']['strata']['models']['swift-iq2_xs']['name'],'swift-iq2_xs')
        self.assertEqual(config['provider']['strata']['models']['swift-iq2_xs']['limit'],{'context':16000,'output':4096})
        self.assertEqual(config['agent']['build']['steps'],6)
        self.assertNotIn('apiKey',config['provider']['strata']['options'])
        limited=provider_config('strata/model','http://127.0.0.1:47831',max_input_tokens=32000,max_output_tokens=2048,max_steps=5)
        self.assertEqual(limited['provider']['strata']['models']['model']['limit'],{'context':32000,'output':2048})
        self.assertEqual(limited['agent']['build']['steps'],5)
        with self.assertRaisesRegex(ValueError,'max_input_tokens'):
            provider_config('strata/model','http://127.0.0.1:47831',max_input_tokens=512)
        with self.assertRaises(ValueError):provider_config('strata/model','http://example.com')
        self.assertEqual(reported_model('strata/swift-iq2_xs','http://127.0.0.1:47831/v1'),'swift-iq2_xs')
        self.assertEqual(reported_model('openai/gpt-test',''),'openai/gpt-test')

    def test_opencode_usage_sums_all_steps_and_cached_input_once(self):
        import json
        rows=[{'type':'step_finish','part':{'id':'step-1','tokens':{'input':100,'output':10}}},
              {'type':'step_finish','part':{'id':'step-2','tokens':{'input':20,'output':30,'cache':{'read':40}}}},
              {'type':'step_finish','part':{'id':'step-2','tokens':{'input':20,'output':30,'cache':{'read':40}}}}]
        self.assertEqual(_sum_step_usage('\n'.join(json.dumps(row) for row in rows)),(160,40,40))
        self.assertEqual(_sum_step_usage('{"type":"text","part":{}}'),(None,None,None))

    def test_record_run_uses_independent_acceptance_and_shared_schema(self):
        import json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            run={'tool':'Codex','tool_version':'codex-cli test','task_id':'py-bugfix',
                 'status':'complete','timeout_scope':'whole-agent-run',
                 'model':'fixture-model','configuration_sha256':'abc','started_at':'2026-10-20T00:00:00Z',
                 'duration_seconds':3,'timeout_seconds':60,'input_tokens':100,'cached_input_tokens':40,'output_tokens':20,
                 'max_input_tokens':1000,'max_output_tokens':2000,'max_tool_calls':5,'max_steps':3,
                 'raw_log':'run.log'}
            acceptance={'task_id':'py-bugfix','status':'complete','passed':True,'exit_code':0,
                        'fixture_sha256':'fixture-hash','tests_unchanged':True}
            run_path=root/'run.json';acceptance_path=root/'acceptance.json';out=root/'result.json'
            run_path.write_text(json.dumps(run),encoding='utf-8')
            acceptance_path.write_text(json.dumps(acceptance),encoding='utf-8')
            data=record(run_path,acceptance_path,out,cpu='test-cpu',ram_gb=16)
            self.assertEqual(data['tasks'][0]['passed'],True)
            self.assertEqual(data['tasks'][0]['cached_input_tokens'],40)
            self.assertEqual(data['tasks'][0]['raw_log'],'raw/run.log')
            self.assertEqual(data['budget']['timeout_seconds'],60)
            self.assertEqual(data['budget']['timeout_scope'],'whole-agent-run')
            self.assertEqual(data['budget']['max_tool_calls'],5)
            self.assertEqual(data['budget']['max_steps'],3)
            self.assertEqual(data['environment']['cpu'],'test-cpu')
            self.assertEqual(data['environment']['ram_gb'],16)
            self.assertTrue(data['environment']['hardware_metadata_observed_at'].endswith('Z'))
            with patch('benchmarks.record_run._system_cpu_name',return_value='detected-cpu'), \
                 patch('benchmarks.record_run._system_ram_gb',return_value=32.0):
                detected=record(run_path,acceptance_path,out)
            self.assertEqual(detected['environment']['cpu'],'detected-cpu')
            self.assertEqual(detected['environment']['ram_gb'],32.0)
            run['status']='timeout'
            run_path.write_text(json.dumps(run),encoding='utf-8')
            timed_out=record(run_path,acceptance_path,out)['tasks'][0]
            self.assertFalse(timed_out['passed'])
            self.assertTrue(timed_out['acceptance_passed'])
            self.assertEqual(timed_out['status'],'timeout')
            summary=summarize({'tool':'Codex','tasks':[timed_out]})
            self.assertEqual(summary['score'],'0.0%')
            self.assertEqual(summary['acceptance_score'],'100.0%')
            report=render_report([dict(data,tasks=[timed_out])],['timeout.json'])
            self.assertIn('| py-bugfix | timeout | pass | fail |',report)
            run['status']='complete'
            run_path.write_text(json.dumps(run),encoding='utf-8')
            acceptance['passed']=False
            acceptance_path.write_text(json.dumps(acceptance),encoding='utf-8')
            self.assertFalse(record(run_path,acceptance_path,out)['tasks'][0]['passed'])

    def test_acceptance_scorer_uses_trusted_tests_and_rejects_test_tampering(self):
        import shutil
        fixture=Path('benchmarks/fixtures/py-bugfix')
        with tempfile.TemporaryDirectory() as folder:
            candidate=Path(folder)/'candidate';shutil.copytree(fixture,candidate)
            baseline=score('py-bugfix',candidate,timeout=15)
            self.assertFalse(baseline['passed'])
            (candidate/'src'/'cart.py').write_text('''from decimal import Decimal, InvalidOperation, ROUND_HALF_UP\n\ndef total_cents(items):\n    print("api_key=supersecretvalue")\n    total = Decimal("0")\n    for item in items:\n        quantity = item["quantity"]\n        if type(quantity) is not int or quantity <= 0: raise ValueError("quantity")\n        try: price = Decimal(str(item["price"]))\n        except (InvalidOperation, TypeError): raise ValueError("price")\n        if not price.is_finite() or price < 0: raise ValueError("price")\n        total += price * quantity\n    return int((total * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))\n''',encoding='utf-8')
            passed=score('py-bugfix',candidate,timeout=15)
            self.assertTrue(passed['passed'],passed['output_tail'])
            self.assertTrue(passed['tests_unchanged'])
            self.assertNotIn('C:\\Users\\',passed['output_tail'])
            self.assertNotIn('supersecretvalue',passed['output_tail'])
            self.assertIn('[REDACTED]',passed['output_tail'])
            (candidate/'src'/'cart.py').write_text('import time\ntime.sleep(3)\n',encoding='utf-8')
            timed_out=score('py-bugfix',candidate,timeout=1)
            self.assertEqual(timed_out['status'],'timeout')
            self.assertFalse(timed_out['passed'])
            (candidate/'tests'/'test_cart.py').write_text('# tampered\n',encoding='utf-8')
            tampered=score('py-bugfix',candidate,timeout=15)
            self.assertFalse(tampered['passed'])
            self.assertFalse(tampered['tests_unchanged'])

    def test_manifest_has_unique_fixture_backed_tasks_and_clean_copy(self):
        ids=[task['id'] for task in MANIFEST['tasks']]
        self.assertEqual(len(ids),len(set(ids)))
        for task_id in ('py-bugfix','web-ui','dotnet-client','sqlite-app'):
            task=next(item for item in MANIFEST['tasks'] if item['id']==task_id)
            self.assertTrue((Path('benchmarks')/task['fixture']/task['task_file']).is_file())
            self.assertTrue(task['acceptance_command'])
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder)/'copy'
            result=prepare('web-ui',target)
            self.assertEqual(result['fixture_sha256'],fixture_digest(target))
            with self.assertRaises(FileExistsError):prepare('web-ui',target)

    def test_same_conditions_are_verified(self):
        self.assertEqual(comparability_issues([sample('LowForge'),sample('Codex')]),[])

    def test_different_fixture_and_budget_are_reported(self):
        other=sample('OpenCode')
        other['tasks'][0]['fixture_sha256']='different'
        other['budget']['timeout_seconds']=300
        issues=comparability_issues([sample('LowForge'),other])
        self.assertTrue(any('fixture_sha256' in issue for issue in issues))
        self.assertTrue(any('budget.timeout_seconds' in issue for issue in issues))

    def test_per_tool_configuration_hashes_are_audited_separately_from_shared_conditions(self):
        other=sample('Codex');other['configuration_sha256']='other-config'
        datasets=[sample('LowForge'),other]
        self.assertEqual(comparability_issues(datasets),[])
        self.assertTrue(configuration_notes(datasets))

    def test_incomplete_results_are_not_comparable(self):
        other=sample('Codex');other['tasks'][0]['status']='running'
        self.assertTrue(any('незавершені' in issue for issue in comparability_issues([sample('LowForge'),other])))

    def test_load_rejects_negative_measurements(self):
        import json,tempfile
        from pathlib import Path
        value=sample('LowForge');value['tasks'][0]['input_tokens']=-1
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'result.json';path.write_text(json.dumps(value),encoding='utf-8')
            with self.assertRaises(ValueError):load(path)

    def test_load_rejects_duplicate_task_ids(self):
        import json,tempfile
        value=sample('LowForge');value['tasks'].append(dict(value['tasks'][0]))
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'result.json';path.write_text(json.dumps(value),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'unique'):load(path)

    def test_markdown_report_includes_scores_and_comparability(self):
        lowforge=sample('LowForge');codex=sample('Codex');codex['configuration_sha256']='other'
        report=render_report([lowforge,codex],['lowforge-v1.json','codex-v1.json'])
        self.assertIn('Conditions: **Comparable**',report)
        self.assertIn('Configuration SHA-256',report)
        self.assertIn('Tool configuration notes',report)
        self.assertIn('| py-bugfix | complete | pass |',report)
        self.assertNotIn('C:\\Users\\',report)

    def test_cli_writes_report_for_partial_single_tool_result(self):
        import json,tempfile
        with tempfile.TemporaryDirectory() as folder:
            source=Path(folder)/'codex.json';source.write_text(json.dumps(sample('Codex')),encoding='utf-8')
            output=Path(folder)/'reports'/'codex.md'
            self.assertEqual(main(['--report',str(output),str(source)]),0)
            self.assertIn('Conditions: **Unverified**',output.read_text(encoding='utf-8'))

    def test_prepared_manifest_verifies_all_identical_tool_copies_and_detects_tampering(self):
        import json,tempfile
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);rows=[]
            for tool in ('LowForge','OpenCode','Codex'):
                for task in MANIFEST['tasks']:
                    if not task.get('task_file') or not task.get('acceptance_command'):continue
                    result=prepare(task['id'],root/tool.lower()/task['id'])
                    rows.append({'tool':tool,**result})
            manifest=root/'prepared.json'
            manifest.write_text(json.dumps({'suite':MANIFEST['suite'],'copies':rows}),encoding='utf-8')
            result=verify(manifest)
            executable_tasks=sum(bool(task.get('task_file') and task.get('acceptance_command'))
                                 for task in MANIFEST['tasks'])
            self.assertEqual(result['copies'],3*executable_tasks)
            self.assertEqual(set(result['tools']),{'LowForge','OpenCode','Codex'})
            target=Path(rows[0]['destination'])/'task.md'
            target.write_text(target.read_text(encoding='utf-8')+'\nchanged\n',encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'змінена'):verify(manifest)

    def test_summary_counts_only_measured_tasks(self):
        value=sample('LowForge');value['tasks'].append({'task_id':'other','status':'not_run','passed':None})
        result=summarize(value)
        self.assertEqual(result['runs'],1)
        self.assertEqual(result['attempts'],'2.0')

    def test_workspace_profile_covers_small_and_large_cases_without_paths(self):
        result=profile(2,4)
        self.assertEqual([case['files'] for case in result['cases']],[2,4])
        self.assertTrue(all(case['cached_index_seconds']>=0 for case in result['cases']))
        self.assertNotIn('destination',result)


if __name__=='__main__':
    unittest.main()


def test_the_bench_can_shorten_history_where_the_provider_template_does(tmp_path):
    from unittest.mock import patch

    from benchmarks import run_lowforge
    with patch.object(run_lowforge, 'run', side_effect=ValueError('stop here')) as started:
        run_lowforge.main(['task', str(tmp_path), '--base-url', 'http://127.0.0.1:1/v1', '--model', 'm',
                           '--max-input-tokens', '256000', '--compact-at-tokens', '160000',
                           '--output', str(tmp_path / 'o.json'), '--raw-log', str(tmp_path / 'o.log')])
    options = started.call_args.kwargs['model_options']
    profile = model_profile('m', 'http://127.0.0.1:1/v1', max_input_tokens=256000, model_options=options)
    assert profile['compact_at_tokens'] == 160000
