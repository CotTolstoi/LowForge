import io
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import time
import threading
import unittest
import urllib.request
from unittest.mock import patch
from urllib.error import HTTPError

from router.context import compact_evidence, initial_observations, step_context
from router.engine import Engine, code_prompt, retry_delay, validate_project
from router.providers import ProviderError, Router, _TimedHTTPSConnection, _TimedHTTPSHandler, request
from router.store import Store
from router.workspace import Workspace
from benchmarks.diagnose_network import diagnose
from tests.test_router import Base, completion, model


class ContextTests(Base):
    def test_small_repository_preloads_complete_source_and_skips_credentials(self):
        self.write('app.py','def main():\n    return 1\n')
        self.write('tests/test_app.py','assert True\n')
        self.write('keys.py','api_key="abcdefghijklmnop"\n')
        self.write('task.md','User goal already supplied elsewhere')
        work=Workspace(self.root,self.base/'work')
        observed=initial_observations(work)
        self.assertEqual(observed['app.py'],self.root.joinpath('app.py').read_text())
        self.assertIn('tests/test_app.py',observed)
        self.assertNotIn('keys.py',observed)
        self.assertNotIn('task.md',observed)
        self.assertNotIn('app.py',initial_observations(work,max_chars=10))

    def test_large_repository_uses_tools_instead_of_prefetching(self):
        for i in range(13):self.write(f'module{i}.py','x=1\n')
        self.assertEqual(initial_observations(Workspace(self.root,self.base/'work')), {})

    def test_compaction_keeps_recent_actions_and_current_failure_evidence(self):
        steps=[{'summary':f'step {i}','actions':[['read',f'{i}.py']]} for i in range(7)]
        recent,older=step_context(steps,'duplicate history')
        self.assertEqual(recent,steps[-4:])
        self.assertIn('step 0',older);self.assertNotIn('step 6',older)
        numbered=[dict(item,step=i+1) for i,item in enumerate(steps)]
        digest='\n'.join(f'Крок {i+1}: step {i} | verification detail {i}' for i in range(7))
        _,history=step_context(numbered,digest)
        self.assertIn('verification detail 0',history)
        self.assertNotIn('verification detail 6',history)
        evidence={'fast':{'status':'failed','current':True,'report':'failure'*1000,'signature':'abc'},
                  'static':{'status':'passed','current':False,'report':'ok'*1000,'signature':'old'}}
        compact=compact_evidence(evidence)
        self.assertEqual(compact['fast'],evidence['fast'])
        self.assertEqual(compact['static']['signature'],'old')
        self.assertFalse(compact['static']['current'])
        self.assertLess(len(compact['static']['report']),len(evidence['static']['report']))

    def test_optional_tool_instructions_follow_project_configuration(self):
        prompt=code_prompt({})
        self.assertNotIn('LSP action',prompt);self.assertNotIn('MCP action',prompt)
        self.assertIn('LSP action',code_prompt({'lsp_python':'pylsp'}))
        self.assertIn('MCP action',code_prompt({'mcp_servers':[{'allowed_tools':['search']}]}))

    def test_supplied_source_can_be_fixed_in_one_model_call_with_host_checks(self):
        self.write('calc.py','def add(a,b):\n    return a-b\n')
        self.write('tests/test_calc.py','import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2,3),5)\n')
        store=Store(self.base/'data');self.addCleanup(store.close)
        project=validate_project({'id':'p','name':'Fix','goal':'Fix addition','root':str(self.root),
                                  'commands':'{python} -m unittest discover -s tests -v'},store.folder)
        store.put('project',project);store.put('model',model())
        def transport(base,route,key,body,timeout):
            context=json.loads(body['messages'][1]['content'])
            self.assertIn('return a-b',context['observations']['calc.py'])
            self.assertIn('tests/test_calc.py',context['observations'])
            return completion({'summary':'Fix addition','actions':[{'type':'edit','path':'calc.py',
                'old':'return a-b','new':'return a+b'}],'finish':True})
        engine=Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport))
        self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(15)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertEqual(result['calls'],1)
        self.assertTrue(result['verification']['fast']['current'])
        self.assertIn('Ran 1 test',result['report'])
        self.assertEqual(result['calls'],1)
        self.assertEqual(result['performance_metrics']['model_wait_seconds'],
                         result['model_metrics']['requests'][0]['wait_seconds'])
        self.assertGreaterEqual(result['performance_metrics']['harness_seconds'],0)
        action=result['performance_metrics']['tool_calls'][0]['actions'][0]
        self.assertEqual(action['name'],'edit')
        self.assertGreaterEqual(action['seconds'],0)


class RequestMetricsTests(unittest.TestCase):
    def test_https_handler_uses_configured_context_and_connect_timeout(self):
        handler=_TimedHTTPSHandler(7)
        req=urllib.request.Request('https://example.invalid/v1')
        with patch.object(handler,'do_open',return_value='opened') as do_open:
            self.assertEqual(handler.https_open(req),'opened')
        args,kwargs=do_open.call_args
        self.assertIs(args[0],_TimedHTTPSConnection)
        self.assertIs(args[1],req)
        self.assertEqual(kwargs['connect_timeout'],7)
        self.assertIs(kwargs['context'],handler._context)

    def test_network_diagnostic_reports_all_phases_without_response_content(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length','0')))
                body=b'{"choices":[{"message":{"content":"OK"}}]}'
                self.send_response(200);self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(thread.join);self.addCleanup(server.shutdown)
        result=diagnose(f'http://127.0.0.1:{server.server_port}/v1','fixture-model','secret-value',timeout=2)
        self.assertEqual(result['status'],200)
        for name in ('dns_seconds','connect_seconds','tls_seconds','first_byte_seconds','total_seconds'):
            self.assertIsNotNone(result[name])
        self.assertNotIn('OK',json.dumps(result))
        self.assertNotIn('secret-value',json.dumps(result))

    def test_provider_enforces_total_deadline_during_slow_response_body(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length','0')))
                self.send_response(200);self.send_header('Content-Length','20');self.end_headers()
                for _ in range(20):
                    try:self.wfile.write(b'x');self.wfile.flush();time.sleep(.04)
                    except OSError:break
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(thread.join);self.addCleanup(server.shutdown)
        started=time.perf_counter()
        with self.assertRaises(ProviderError) as caught:
            request(f'http://127.0.0.1:{server.server_port}/v1','/chat/completions',body={},timeout=.15)
        elapsed=time.perf_counter()-started
        self.assertEqual(caught.exception.error_type,'total_timeout')
        self.assertLess(elapsed,.7)

    def test_success_and_invalid_json_record_safe_separate_timings(self):
        for valid in (True,False):
            def transport(*args):
                return {'choices':[{'message':{'content':'{"finish":true}' if valid else '{broken'}}],
                        'usage':{'prompt_tokens':20,'completion_tokens':5,
                                 'prompt_tokens_details':{'cached_tokens':3}}}
            router=Router([model(key_env='TEST_KEY')],threading.Event(),lambda _:None,transport,keys={'m1':'secret-value'})
            if valid:router.complete('code','system',lambda _: 'private task contents')
            else:
                with self.assertRaises(ProviderError):router.complete('code','system',lambda _: 'private task contents')
            row=router.metrics['requests'][0]
            self.assertEqual(row['status'],'ok' if valid else 'error')
            self.assertGreaterEqual(row['wait_seconds'],0)
            self.assertGreaterEqual(row['parse_seconds'],0)
            self.assertEqual(row['output_tokens'],5)
            self.assertEqual(row['cached_input_tokens'],3)
            self.assertEqual(row['stream'],False)
            self.assertIsNone(row['time_to_first_token_seconds'])
            self.assertIsNone(row['parallel_tool_calls'])
            self.assertNotIn('private task contents',json.dumps(row))
            self.assertNotIn('secret-value',json.dumps(row))

    def test_request_failure_preserves_status_retry_after_and_elapsed(self):
        error=HTTPError('http://localhost/v1/chat/completions',429,'rate limited',
                        {'Retry-After':'3'},io.BytesIO(b'{"error":"busy"}'))
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=error
            with self.assertRaises(ProviderError) as caught:
                request('http://localhost/v1','/chat/completions',body={},timeout=12)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.status_code,429)
        self.assertEqual(caught.exception.retry_after,3)
        self.assertEqual(caught.exception.error_type,'http_status')
        self.assertGreaterEqual(caught.exception.elapsed_seconds,0)
        self.assertEqual(caught.exception.kind,'http')

    def test_retry_delay_is_jittered_and_never_precedes_retry_after(self):
        with patch('router.engine.random.uniform',return_value=0.6):
            self.assertEqual(retry_delay(1,0),0.6)
            self.assertEqual(retry_delay(2,4),4.0)

    def test_model_failure_metric_records_endpoint_attempt_and_timeout_policy(self):
        def transport(*args):raise ProviderError('rate limited',True,2,'http',status_code=429,
                                                   error_type='http_status',elapsed_seconds=.2)
        router=Router([model()],threading.Event(),lambda _:None,transport)
        with self.assertRaises(ProviderError) as caught:
            router.complete('code','system',lambda _: '{}',attempt=2)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.status_code,429)
        row=router.metrics['requests'][0]
        self.assertEqual(row['attempt'],2)
        self.assertEqual(row['max_attempts'],3)
        self.assertEqual(row['endpoint'],'http://127.0.0.1:1234/v1/chat/completions')
        self.assertEqual(row['connect_timeout_seconds'],8)
        self.assertEqual(row['read_timeout_seconds'],300)
        self.assertEqual(row['total_timeout_seconds'],300)
        self.assertEqual(row['http_status'],429)
        self.assertEqual(row['retry_after_seconds'],2)

    def test_structured_output_limit_does_not_repeat_same_budget(self):
        error=HTTPError('http://localhost/v1',502,'bad gateway',{},io.BytesIO(
            b'{"error":{"type":"structured_output_failed","message":"incomplete (finish_reason=length); increase the output budget"}}'))
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=error
            with self.assertRaises(ProviderError) as caught:request('http://localhost/v1','/chat/completions',body={})
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(caught.exception.kind,'structured_output_limit')


if __name__=='__main__':unittest.main()
