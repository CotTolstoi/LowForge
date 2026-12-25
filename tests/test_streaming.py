import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from router.providers import ProviderError, Router, request, validate_model
from router.streaming import ChatStream
from router.telemetry import request_fields
from tests.test_router import Base, model


def event(delta=None, finish=None, usage=None):
    value={'model':'gpt-6-luna','choices':[] if usage else [
        {'index':0,'delta':delta or {},'finish_reason':finish}]}
    if usage:value['usage']=usage
    return ('data: '+json.dumps(value,ensure_ascii=False)+'\r\n\r\n').encode()


class StreamTests(unittest.TestCase):
    def test_json_trailing_offset_distinguishes_sse_event_boundary(self):
        from router.providers import json_failure_shape
        first, extra = '{"actions":[]}', '{"summary":"fixture-private-marker"}'
        for chunks, expected in (([first, extra], 'at_event_boundary'),
                                 ([first + extra], 'inside_event')):
            with self.subTest(expected=expected):
                metric = {}
                stream = ChatStream(metric, time.monotonic(), 1000)
                for chunk in chunks:
                    stream.event(json.dumps({'choices': [{'delta': {'content': chunk}}]}).encode())
                text = stream.message['content']
                with self.assertRaises(json.JSONDecodeError) as error:
                    json.loads(text)
                shape = json_failure_shape(error.exception, text, metric)
                self.assertEqual(shape['sse_boundary'], expected)
                self.assertEqual(shape['sse_content_offset'], len(first))
                self.assertNotIn('fixture-private-marker', str(metric))

    def test_coding_stream_keeps_bounded_text_when_sse_framing_exceeds_one_mib(self):
        import hashlib
        from benchmarks.strata_responses_bridge import Bridge
        summary=''.join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(65))
        content=json.dumps({'summary':summary,'finish':True})
        blocks=[]
        for char in content:
            chunk={'id':'resp_'+'a'*64,'object':'chat.completion.chunk','created':1,
                'model':'gpt-6-luna','choices':[{'index':0,'delta':{'role':'assistant','content':char},
                'finish_reason':None,'native_finish_reason':None}],'service_tier':'auto'}
            blocks.append(('data: '+json.dumps(chunk)+'\n\n').encode())
        blocks += [event(finish='stop'),event(usage={'prompt_tokens':100,'completion_tokens':2500}),b'data: [DONE]\n\n']
        self.assertGreater(sum(map(len,blocks)),1024*1024)
        self.assertLess(len(content.encode()),8192*4)
        bridge=Bridge(self.serve(blocks),'dummy',max_output_tokens=8192,upstream_stream=True,timeout=30)
        self.addCleanup(bridge.close)
        profile={**model(stream=True,max_output=8192,timeout=30),'base':bridge.url}
        router=Router([profile],threading.Event(),lambda _:None,keys={profile['id']:'dummy'})
        answer,_=router.complete('code','Return JSON',lambda _:'Complete the task')
        self.assertEqual(answer,{'summary':summary,'finish':True})
        self.assertGreater(router.metrics['requests'][0]['response_bytes'],1024*1024)
        self.assertGreater(router.metrics['requests'][0]['sse_raw_bytes'],1024*1024)
        self.assertEqual(router.metrics['requests'][0]['sse_raw_bytes'],router.metrics['requests'][0]['response_bytes'])
        self.assertEqual(router.metrics['requests'][0]['decoded_text_bytes'],len(content.encode('utf-8')))
        self.assertGreater(bridge.usage['request_timings'][0]['response_bytes'],1024*1024)

    def test_code_role_respects_profile_and_has_a_bounded_global_ceiling(self):
        seen=[]
        def transport(*args,**kwargs):
            seen.append(args[3]['max_tokens'])
            return {'choices':[{'message':{'content':'{"summary":"ok","finish":true}'},'finish_reason':'stop'}]}
        for cap in (256,8192,20000,32768):
            router=Router([model(max_output=cap)],threading.Event(),lambda _:None,transport)
            router.complete('code','system',lambda _: 'task')
        with self.assertRaises(ValueError):model(max_output=65536)
        self.assertEqual(seen,[256,8192,20000,32768])

    def test_large_complete_stream_fits_explicit_profile_but_stays_bounded(self):
        import hashlib
        content=''.join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(870))[:55611]
        stream=self.decoder(32768)
        stream.feed(event({'content':content})+event(finish='stop')+
                    event(usage={'completion_tokens':10497})+b'data: [DONE]\n\n')
        self.assertEqual(stream.result()['choices'][0]['message']['content'],content)
        with self.assertRaises(ProviderError) as caught:
            self.decoder(8192).feed(event({'content':content}))
        self.assertEqual(caught.exception.kind,'output_limit')
        oversized=''.join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(2049))
        with self.assertRaises(ProviderError) as caught:
            self.decoder(32768).feed(event({'content':oversized}))
        self.assertEqual(caught.exception.kind,'output_limit')

    def test_bridge_clamps_every_output_alias_and_does_not_repeat_truncation(self):
        from benchmarks.strata_responses_bridge import Bridge
        seen=[]
        def transport(*args,**kwargs):
            seen.append(args[3])
            return {'choices':[{'message':{'content':'{}'},'finish_reason':'length'}]}
        bridge=Bridge('http://fixture.invalid/v1','dummy',max_output_tokens=256,transport=transport)
        self.addCleanup(bridge.close)
        bridge.complete_chat({'messages':[],'max_completion_tokens':8192,'max_tokens':4096,'max_output_tokens':2048})
        self.assertEqual(seen[0]['max_tokens'],256)
        self.assertEqual(seen[0]['max_completion_tokens'],256)
        self.assertNotIn('max_output_tokens',seen[0])
        router=Router([model()],threading.Event(),lambda _:None,transport)
        with self.assertRaises(ProviderError) as caught:router.complete('code','system',lambda _: '{}')
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(router.metrics['requests'][0]['finish_reason'],'length')

    def test_stream_profile_settings_validate_and_preserve_opt_out(self):
        base={**model(),'model':'gpt-6-luna'}
        base.pop('stream')
        profile=validate_model(base)
        self.assertTrue(profile['stream'])
        self.assertEqual(profile['idle_timeout'],45)
        self.assertFalse(validate_model({**base,'stream':False})['stream'])
        for settings in ({'stream':'yes'},{'idle_timeout':0},{'reasoning_effort':'unknown'}):
            with self.assertRaises(ValueError):validate_model({**base,**settings})

    def test_coding_gateway_disables_image_injection_without_changing_retry_policy(self):
        from benchmarks.run_luna_pair import coding_gateway_config
        before=coding_gateway_config(1234,'fixture-auth','dummy-key',False)
        after=coding_gateway_config(1234,'fixture-auth','dummy-key',True)
        self.assertNotIn('multimedia',before)
        self.assertEqual(after.pop('multimedia'),{'disable-image-generation':'chat'})
        self.assertEqual(before,after)
        self.assertEqual(coding_gateway_config(1234,'fixture-auth','dummy-key')['multimedia'],
                         {'disable-image-generation':'chat'})

    def test_connect_timeout_is_not_mislabeled_as_stream_idle_timeout(self):
        from unittest.mock import patch
        error=TimeoutError('connect timeout');error.lowforge_phase='connect'
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=error
            with self.assertRaises(ProviderError) as caught:
                request('http://localhost/v1','/chat/completions',body={'stream':True,'max_tokens':64},timeout=30)
        self.assertEqual(caught.exception.error_type,'connect_timeout')

    def test_bridge_really_relays_stream_and_keeps_raw_fixture_capture(self):
        import tempfile
        from pathlib import Path
        from benchmarks.strata_responses_bridge import Bridge
        base=self.serve([event({'content':'{}'}),event(finish='stop'),b'data: [DONE]\n\n'],.08)
        with tempfile.TemporaryDirectory() as temp:
            bridge=Bridge(base,'private-key',max_output_tokens=256,capture_dir=temp)
            try:
                metric={}
                result=request(bridge.url,'/chat/completions','private-key',body={'model':'gpt-6-luna',
                               'messages':[],'stream':True,'max_tokens':256},timeout=3,telemetry=metric)
                self.assertEqual(result['choices'][0]['message']['content'],'{}')
                self.assertLess(metric['time_to_first_token_seconds'],metric['total_seconds']-.05)
                captured=list(Path(temp).glob('*client.json'))
                self.assertEqual(len(captured),1)
                self.assertTrue(json.loads(captured[0].read_text())['stream'])
                self.assertNotIn('private-key',''.join(p.read_text() for p in Path(temp).iterdir()))
            finally:
                # Stop bridge/server workers before TemporaryDirectory removes
                # capture files. Windows cannot rename/remove open files.
                bridge.close()

    def test_instrumented_transport_preserves_live_stream_instead_of_buffering(self):
        from benchmarks.strata_responses_bridge import Bridge
        seen=[]
        def instrumented(*args,**kwargs):
            seen.append(bool(kwargs.get('on_event')))
            return request(*args,**kwargs)
        instrumented.stream_events=True
        base=self.serve([event({'content':'{}'}),event(finish='stop'),b'data: [DONE]\n\n'],.12)
        bridge=Bridge(base,'private-key',max_output_tokens=256,transport=instrumented)
        self.addCleanup(bridge.close)
        metric={}
        response=request(bridge.url,'/chat/completions','private-key',body={'model':'fixture-model',
            'messages':[],'stream':True,'max_tokens':256},timeout=3,telemetry=metric)
        self.assertEqual(response['choices'][0]['message']['content'],'{}')
        self.assertEqual(seen,[True])
        self.assertLess(metric['time_to_first_token_seconds'],metric['total_seconds']-.1)

    def test_eight_mib_limit_is_provider_read_guard_then_bridge_502(self):
        from benchmarks.strata_responses_bridge import Bridge
        base=self.serve([b' '*(8*1024*1024)+b'{}'],content_type='application/json')
        bridge=Bridge(base,'dummy',upstream_stream=False,max_response_bytes=8*1024*1024)
        self.addCleanup(bridge.close)
        with self.assertRaises(ProviderError) as caught:
            request(bridge.url,'/chat/completions','dummy',body={'messages':[]},timeout=5)
        self.assertEqual(caught.exception.status_code,502)
        self.assertEqual(caught.exception.kind,'response_too_large')
        self.assertFalse(caught.exception.retryable)
        metric=bridge.usage['request_timings'][0]
        self.assertEqual(metric['http_status'],200)
        self.assertEqual(metric['response_bytes'],8*1024*1024+1)

    def test_coding_response_limit_stops_before_eight_mib(self):
        base=self.serve([b'x'*1024+b'{}'],content_type='application/json')
        metric={}
        with self.assertRaises(ProviderError) as caught:
            request(base,'/chat/completions',body={'messages':[]},timeout=5,
                    telemetry=metric,response_limit_bytes=512)
        self.assertEqual(caught.exception.kind,'response_too_large')
        self.assertEqual(metric['response_bytes'],513)

    def test_image_generation_and_image_payload_are_detected_without_logging_content(self):
        tool=request_fields({'messages':[],'tools':[{'type':'function','function':{'name':'image_generation'}}]})
        image=request_fields({'messages':[{'role':'user','content':[{'type':'image_url','image_url':{'url':'data:image/png;base64,secret'}}]}]})
        self.assertTrue(tool['image_generation_detected'])
        self.assertFalse(tool['image_content_detected'])
        self.assertTrue(image['image_content_detected'])
        self.assertFalse(image['image_generation_detected'])
        self.assertNotIn('secret',json.dumps(image))

    def test_router_warns_and_stops_on_image_request_and_response(self):
        logs=[]
        router=Router([model()],threading.Event(),logs.append,lambda *args,**kwargs:None)
        with self.assertRaises(ProviderError) as caught:
            router.complete('code','system',lambda _: 'data:image/png;base64,secret')
        self.assertEqual(caught.exception.kind,'unexpected_image')
        self.assertTrue(any('image-вміст' in line for line in logs))
        logs.clear()
        def image_response(*args,**kwargs):
            return {'model':'test-model','choices':[{'message':{'content':'{}'},'finish_reason':'stop'}],
                    'images':[{'url':'data:image/png;base64,secret'}]}
        router=Router([model()],threading.Event(),logs.append,image_response)
        with self.assertRaises(ProviderError) as caught:
            router.complete('code','system',lambda _: 'normal request')
        self.assertEqual(caught.exception.kind,'unexpected_image')
        self.assertTrue(any('coding-відповідь містить' in line for line in logs))
        self.assertNotIn('secret','\n'.join(logs))

    def test_bridge_rejects_image_generation_request_without_upstream_call(self):
        from benchmarks.strata_responses_bridge import Bridge
        calls=[]
        bridge=Bridge('http://fixture.invalid/v1','dummy',transport=lambda *args,**kwargs:calls.append(args))
        self.addCleanup(bridge.close)
        with self.assertRaises(ProviderError) as caught:
            bridge.complete_chat({'model':'gpt-6-luna','messages':[],
                'tools':[{'type':'function','function':{'name':'image_generation'}}]})
        self.assertEqual(caught.exception.kind,'unexpected_image')
        self.assertEqual(calls,[])

    def test_http_image_error_is_not_retried_and_sets_response_warning_flags(self):
        from unittest.mock import patch
        import io,urllib.error
        error=urllib.error.HTTPError('http://fixture.invalid',502,'bad gateway',{},io.BytesIO(
            b'{"error":{"type":"unexpected_image","message":"image rejected"}}'))
        metric={}
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=error
            with self.assertRaises(ProviderError) as caught:
                request('http://localhost/v1','/chat/completions',body={'stream':False},telemetry=metric)
        self.assertEqual(caught.exception.kind,'unexpected_image')
        self.assertFalse(caught.exception.retryable)
        self.assertTrue(metric['response_image_content_detected'])

    def test_stream_image_output_is_rejected_before_callback(self):
        metric={};emitted=[];stream=ChatStream(metric,time.monotonic(),8192,on_event=emitted.append)
        with self.assertRaises(ProviderError) as caught:
            stream.feed(event({'images':[{'image_url':{'url':'data:image/png;base64,secret'}}]}))
        self.assertEqual(caught.exception.kind,'unexpected_image')
        self.assertTrue(metric['response_image_content_detected'])
        self.assertEqual(emitted,[])

    def test_oversized_image_sse_line_is_classified_as_image_before_size_guard(self):
        metric={};stream=ChatStream(metric,time.monotonic(),8192)
        wire=b'data: {"choices":[{"delta":{"images":[{"image_url":{"url":"data:image/png;base64,'+b'x'*(1024*1024)+b'"}}]}}]}'
        with self.assertRaises(ProviderError) as caught:stream.feed(wire)
        self.assertEqual(caught.exception.kind,'unexpected_image')
        self.assertTrue(metric['response_image_content_detected'])

    def decoder(self, cap=8192):
        return ChatStream({'time_to_first_token_seconds':None},time.monotonic(),cap)

    def test_utf8_split_heartbeats_usage_and_finish(self):
        stream=self.decoder()
        wire=b': ping\r\n\r\n'+event({'role':'assistant'})+event({'content':'Привіт'})
        wire+=event(finish='stop')+event(usage={'prompt_tokens':9,'completion_tokens':3,
            'completion_tokens_details':{'reasoning_tokens':1}})+b'data: [DONE]\n\n'
        for byte in wire:stream.feed(bytes([byte]))
        value=stream.result()
        self.assertEqual(value['choices'][0]['message']['content'],'Привіт')
        self.assertEqual(value['usage']['completion_tokens'],3)
        self.assertIsNotNone(stream.metric['time_to_first_token_seconds'])

    def test_interleaved_tool_arguments(self):
        stream=self.decoder()
        stream.feed(event({'tool_calls':[{'index':1,'id':'b','function':{'name':'read','arguments':'{"path":'}},
                                         {'index':0,'id':'a','function':{'name':'read','arguments':'{}'}}]}))
        stream.feed(event({'tool_calls':[{'index':1,'function':{'arguments':'"a.py"}'}}]}))
        stream.feed(event(finish='tool_calls')+b'data: [DONE]\n\n')
        calls=stream.result()['choices'][0]['message']['tool_calls']
        self.assertEqual([c['id'] for c in calls],['a','b'])
        self.assertEqual(json.loads(calls[1]['function']['arguments']),{'path':'a.py'})

    def test_truncated_or_missing_finish_never_returns_partial_action(self):
        for tail in (b'',b'data: [DONE]\n\n',b'data: {'):
            stream=self.decoder();stream.feed(event({'content':'{"actions":['})+tail)
            with self.assertRaises(ProviderError) as caught:stream.result()
            self.assertEqual(caught.exception.kind,'incomplete_stream')
            self.assertTrue(caught.exception.retryable)

    def test_repetition_and_byte_budget_abort_before_callback(self):
        for text,cap,kind in [('repeat this fragment '*80,8192,'repetition'),('x'*300,64,'output_limit')]:
            emitted=[];stream=self.decoder(cap);stream.on_event=emitted.append
            with self.assertRaises(ProviderError) as caught:stream.feed(event({'content':text}))
            self.assertEqual(caught.exception.kind,kind)
            self.assertEqual(emitted,[])

    def test_repetition_in_tool_arguments_is_detected(self):
        stream=self.decoder()
        with self.assertRaises(ProviderError) as caught:
            stream.feed(event({'tool_calls':[{'index':0,'function':{'arguments':'abcde'*400}}]}))
        self.assertEqual(caught.exception.kind,'repetition')

    def test_normal_repeated_short_code_is_allowed(self):
        stream=self.decoder();stream.feed(event({'content':'    pass\n'*20})+event(finish='stop')+b'data: [DONE]\n\n')
        self.assertEqual(stream.result()['choices'][0]['finish_reason'],'stop')

    def test_usage_over_cap_and_upstream_errors(self):
        for wire,kind in [(event(usage={'completion_tokens':65}),'output_limit'),
                          (b'data: {"error":{"message":"busy"}}\n\n','stream_error')]:
            with self.assertRaises(ProviderError) as caught:self.decoder(64).feed(wire)
            self.assertEqual(caught.exception.kind,kind)

    def serve(self, blocks, pause=0, content_type='text/event-stream'):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200);self.send_header('Content-Type',content_type);self.end_headers()
                for block in blocks:
                    try:
                        self.wfile.write(block);self.wfile.flush();time.sleep(pause)
                    except OSError:break
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(thread.join);self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}/v1'

    def test_transport_streams_before_completion_and_measures_ttft(self):
        base=self.serve([event({'role':'assistant'}),event({'content':'{}'}),event(finish='stop'),b'data: [DONE]\n\n'],.04)
        metric={};seen=[];started=time.monotonic()
        result=request(base,'/chat/completions',body={'stream':True,'max_tokens':64},timeout=2,
                       telemetry=metric,on_event=lambda e:seen.append(time.monotonic()-started))
        self.assertEqual(result['choices'][0]['message']['content'],'{}')
        self.assertLess(seen[0],metric['total_seconds'])
        self.assertGreater(metric['time_to_first_token_seconds'],.02)
        self.assertGreater(metric['response_bytes'],0)
        self.assertEqual(metric['sse_raw_bytes'],metric['response_bytes'])
        self.assertEqual(metric['decoded_text_bytes'],2)

    def test_idle_timeout_and_total_timeout_are_distinct(self):
        base=self.serve([event({'content':'x'}),event(finish='stop')],.2)
        with self.assertRaises(ProviderError) as caught:
            request(base,'/chat/completions',body={'stream':True,'max_tokens':64},timeout=2,idle_timeout=.05)
        self.assertEqual(caught.exception.error_type,'idle_timeout')
        self.assertTrue(caught.exception.retryable)
        base=self.serve([b': ping\n\n']*20,.03)
        with self.assertRaises(ProviderError) as caught:
            request(base,'/chat/completions',body={'stream':True,'max_tokens':64},timeout=.12,idle_timeout=.1)
        self.assertEqual(caught.exception.error_type,'total_timeout')

    def test_stream_requires_cap_and_sse_content_type(self):
        with self.assertRaises(ProviderError):request('http://localhost:1/v1','/chat/completions',body={'stream':True})
        base=self.serve([b'{}'],content_type='application/json')
        with self.assertRaises(ProviderError) as caught:
            request(base,'/chat/completions',body={'stream':True,'max_tokens':64})
        self.assertEqual(caught.exception.kind,'invalid_stream')


class EngineStreamTests(Base):
    def test_engine_applies_only_complete_stream_and_reports_real_ttft(self):
        from router.engine import Engine, validate_project
        from router.store import Store
        self.write('calc.py','def add(a,b):\n    return a-b\n')
        self.write('tests/test_calc.py','import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2,3),5)\n')
        answer={'summary':'Fix addition','actions':[{'type':'edit','path':'calc.py','old':'return a-b','new':'return a+b'}],'finish':True}
        base=StreamTests.serve(self,[event({'content':json.dumps(answer)}),event(finish='stop'),b'data: [DONE]\n\n'])
        store=Store(self.base/'data');self.addCleanup(store.close)
        project=validate_project({'id':'p','name':'Stream fix','goal':'Fix addition','root':str(self.root),
            'commands':'{python} -m unittest discover -s tests -v','review':False,'model_preflight':False,
            'command_sandbox':'none'},store.folder)
        store.put('project',project);store.put('model',validate_model({**model(),'base':base,'stream':True}))
        engine=Engine(store);self.addCleanup(engine.close)
        run=engine.start('p');engine.thread.join(15)
        result=store.get('run',run['id'])
        self.assertEqual(result['status'],'done',result.get('error'))
        self.assertTrue(result['performance_metrics']['time_to_first_token_available'])
        self.assertEqual(result['model_metrics']['requests'][0]['finish_reason'],'stop')
        self.assertEqual(result['calls'],1)


if __name__=='__main__':unittest.main()
