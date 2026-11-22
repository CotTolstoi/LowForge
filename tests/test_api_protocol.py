import json
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from router.providers import Router, ProviderError, Cancelled, validate_model, profile_request


def profile(**kwargs):
    return validate_model({'id':'p','name':'Fixture','model':'gpt-6-luna',
        'base':'http://127.0.0.1:1/v1','roles':['code'],**kwargs})


def native(text='{"actions":[],"finish":true}'):
    return {'object':'response','model':'fixture','status':'completed',
        'image':{'context_compression':'disabled'},
        'output':[{'type':'message','role':'assistant','phase':'commentary',
                   'content':[{'type':'output_text','text':'{"draft":true}'}]},
                  {'type':'message','role':'assistant','phase':'final_answer',
                   'content':[{'type':'output_text','text':text}]}],
        'usage':{'input_tokens':7,'output_tokens':4}}


class ApiProtocolTests(unittest.TestCase):
    def test_legacy_defaults_and_explicit_selection(self):
        old=profile()
        self.assertEqual(old['api_protocol'],'chat_completions')
        self.assertTrue(old['stream'])
        new=profile(api_protocol='responses')
        self.assertFalse(new['stream'])
        self.assertEqual(validate_model(new),new)

    def test_unsupported_modes_rejected_before_dispatch(self):
        for options in ({'api_protocol':'unknown'}, {'api_protocol':'responses','stream':True},
                        {'api_protocol':'responses','response_protocol':'native'},
                        {'base':'http://127.0.0.1:1/v1/responses'}):
            with self.subTest(options=options),self.assertRaises(ValueError):profile(**options)

    def test_real_router_native_mapping_phase_usage_and_budget(self):
        seen=[]
        def transport(base,route,key,body,timeout):
            seen.append((route,body));return native()
        router=Router([profile(api_protocol='responses',response_protocol='json_schema')],
                      threading.Event(),lambda _:None,transport)
        router.limit=1
        answer,_=router.complete('code','Exact system contract',lambda _:'Exact source context')
        self.assertTrue(answer['finish']);self.assertNotIn('draft',answer)
        self.assertEqual(router.calls,1)
        self.assertEqual(seen[0][0],'/responses')
        self.assertEqual(seen[0][1]['input'][1]['content'],'Exact source context')
        self.assertIn('schema',seen[0][1]['text']['format'])
        self.assertEqual(router.usage,{'input_tokens':7,'output_tokens':4})
        metric=router.metrics['requests'][0]
        self.assertTrue(metric['endpoint'].endswith('/responses'))
        self.assertEqual(metric['input_format'],'responses_input')
        self.assertEqual(metric['system_prompt_chars'],len('Exact system contract'))
        self.assertEqual([x['phase'] for x in metric['response_output_shapes']],['commentary','final_answer'])
        with self.assertRaises(ProviderError):router.complete('code','contract',lambda _:'context')
        self.assertEqual(len(seen),1)

    def test_refusal_and_invalid_prompt_never_try_second_profile(self):
        for kind in ('refusal','invalid_prompt'):
            seen=[]
            def transport(*args):
                seen.append(args[1]);raise ProviderError('synthetic',True,kind=kind)
            models=[profile(api_protocol='responses'),profile(id='other',priority=20,stream=False)]
            router=Router(models,threading.Event(),lambda _:None,transport)
            with self.subTest(kind=kind),self.assertRaises(ProviderError) as caught:
                router.complete('code','contract',lambda _:'context')
            self.assertEqual(caught.exception.kind,kind)
            self.assertFalse(caught.exception.retryable)
            self.assertEqual(seen,['/responses'])
            self.assertEqual(router.metrics['retries'],0)

    def test_cancellation_before_native_request_sends_nothing(self):
        stop=threading.Event();stop.set()
        with patch('router.providers.request') as transport:
            with self.assertRaises(Cancelled):
                profile_request(profile(api_protocol='responses'),'fake',
                    {'model':'fixture','messages':[{'role':'user','content':'hi'}],'max_tokens':32},stop=stop)
            transport.assert_not_called()

    def test_profile_request_passes_shared_timeout_cancel_and_wire_limit(self):
        stop=threading.Event();measured={}
        model=profile(api_protocol='responses',timeout=90,max_output=1024)
        with patch('router.providers.request',return_value=native()) as transport:
            profile_request(model,'test-key-000',{'model':'fixture','messages':[{'role':'user','content':'hi'}],
                'max_tokens':1024},timeout=12,stop=stop,telemetry=measured,response_limit_bytes=1234)
        self.assertEqual(transport.call_args.args[1],'/responses')
        self.assertEqual(transport.call_args.args[4],12)
        self.assertIs(transport.call_args.kwargs['stop'],stop)
        self.assertEqual(transport.call_args.kwargs['response_limit_bytes'],1234)
        self.assertNotIn('test-key-000',json.dumps(measured))

    def test_real_loopback_native_response_and_terminal_refusal(self):
        seen=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                value=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                seen.append((self.path,value))
                data=native() if len(seen)==1 else {'status':'failed','error':{'code':'invalid_prompt'}}
                raw=json.dumps(data).encode();self.send_response(200)
                self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)))
                self.end_headers();self.wfile.write(raw)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            model=profile(api_protocol='responses',base=f'http://127.0.0.1:{server.server_address[1]}/v1')
            body={'model':'fixture','messages':[{'role':'user','content':'hi'}],'max_tokens':32}
            result=profile_request(model,'test-key-000',body,timeout=5)
            self.assertTrue(json.loads(result['choices'][0]['message']['content'])['finish'])
            router=Router([model],threading.Event(),lambda _:None,keys={'p':'test-key-000'})
            with self.assertRaises(ProviderError) as caught:
                router.complete('code','Synthetic contract',lambda _:'Synthetic context')
            self.assertEqual(caught.exception.kind,'invalid_prompt');self.assertFalse(caught.exception.retryable)
            self.assertEqual(router.metrics['requests'][0]['http_status'],200)
            self.assertEqual([x[0] for x in seen],['/v1/responses','/v1/responses'])
            self.assertEqual(seen[0][1]['max_output_tokens'],32)
        finally:
            server.shutdown();thread.join(3);server.server_close()
