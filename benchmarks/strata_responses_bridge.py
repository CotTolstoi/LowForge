"""Loopback-only bridge from Codex Responses requests to Strata Chat Completions."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hmac
import logging
import threading
import time
import uuid
from pathlib import Path
from router.telemetry import encode, request_fields, response_fields

from router.providers import request, json_object
from benchmarks.anthropic_protocol import messages_to_chat,chat_to_messages,messages_to_sse


def _text_content(content):
    if isinstance(content,str):return content
    if not isinstance(content,list):raise ValueError('Unsupported Responses content')
    chunks=[]
    for item in content:
        if not isinstance(item,dict):continue
        kind=item.get('type')
        if kind in ('input_text','output_text','text','summary_text'):
            value=item.get('text')
            if isinstance(value,str):chunks.append(value)
        elif kind in ('input_image','computer_screenshot'):
            raise ValueError('Image inputs are not supported by the Strata bridge')
    return '\n'.join(chunks)


def responses_input_to_chat(payload, history=()):
    """Translate a bounded Responses input array into Chat Completions messages."""
    messages=[dict(item) for item in history]
    instructions=payload.get('instructions')
    if isinstance(instructions,str) and instructions.strip():
        if messages and messages[0].get('role')=='system':
            if messages[0].get('content')!=instructions:messages[0]={'role':'system','content':instructions}
        else:messages.insert(0,{'role':'system','content':instructions})
    source=payload.get('input',[])
    if isinstance(source,str):source=[{'type':'message','role':'user','content':source}]
    if not isinstance(source,list):raise ValueError('Responses input must be text or an item array')
    pending_calls=[]
    for item in source:
        if not isinstance(item,dict):raise ValueError('Invalid Responses input item')
        kind=item.get('type','message')
        if kind=='message':
            role=item.get('role','user')
            if role=='developer':role='system'
            if role not in ('system','user','assistant'):raise ValueError('Unsupported message role')
            content=_text_content(item.get('content',''))
            if content or role!='assistant':messages.append({'role':role,'content':content})
        elif kind in ('function_call','custom_tool_call'):
            pending_calls.append({'id':str(item.get('call_id') or item.get('id') or uuid.uuid4().hex),
                'type':'function','function':{'name':tool_alias(item.get('name',''),item.get('namespace','')),
                'arguments':json.dumps({'input':item.get('input','')}) if kind=='custom_tool_call' else str(item.get('arguments','{}'))}})
        elif kind in ('function_call_output','custom_tool_call_output'):
            if pending_calls:messages.append({'role':'assistant','content':None,'tool_calls':pending_calls});pending_calls=[]
            output=item.get('output','')
            if not isinstance(output,str):output=json.dumps(output,ensure_ascii=False)
            messages.append({'role':'tool','tool_call_id':str(item.get('call_id','')),'content':output})
        elif kind=='reasoning':
            summary=item.get('summary',[])
            text=_text_content(summary)
            if text:messages.append({'role':'assistant','content':text})
        elif kind in ('item_reference','additional_tools'):
            continue
        else:raise ValueError('Unsupported Responses input item: '+str(kind))
    if pending_calls:messages.append({'role':'assistant','content':None,'tool_calls':pending_calls})
    if not messages:messages=[{'role':'user','content':''}]
    return messages


def tool_alias(name,namespace=''):
    return str(namespace)+'__'+str(name) if namespace else str(name)


def tool_mapping(tools,namespace=''):
    result={}
    if not isinstance(tools,list):return result
    for item in tools:
        if not isinstance(item,dict) or not item.get('type'):continue
        if item['type']=='namespace':
            nested=tool_mapping(item.get('tools',[]),item['name'])
            if set(result)&set(nested):raise ValueError('Duplicate tool alias')
            result.update(nested);continue
        if item['type'] not in ('function','custom'):raise ValueError('Unsupported Responses tool: '+item['type'])
        if not isinstance(item.get('name'),str) or not item['name']:raise ValueError('Function tool needs a name')
        alias=tool_alias(item['name'],namespace)
        if alias in result:raise ValueError('Duplicate tool alias')
        result[alias]={**item,'namespace':namespace}
    return result


def payload_tool_mapping(payload):
    tools=list(payload.get('tools') or [])
    for item in payload.get('input',[]) if isinstance(payload.get('input'),list) else []:
        if isinstance(item,dict) and item.get('type')=='additional_tools':tools.extend(item.get('tools',[]))
    # These comparison runs are network-isolated; Codex may advertise native
    # web search even though the other file-only harnesses have no web tool.
    return tool_mapping([item for item in tools if item.get('type')!='web_search'])


def mapped_tools_to_chat(mapping):
    result=[]
    for alias,item in mapping.items():
        function={key:item[key] for key in ('description','parameters','strict') if key in item}
        function['name']=alias
        if item['type']=='custom':
            function['parameters']={'type':'object','properties':{'input':{'type':'string'}},'required':['input'],'additionalProperties':False}
            function['description']=function.get('description','')+' Pass the raw custom-tool source in input.'
        result.append({'type':'function','function':function})
    return result or None


def responses_tool_choice_to_chat(value):
    if not isinstance(value,dict):return value
    if value.get('type') in ('function','custom') and isinstance(value.get('name'),str):
        return {'type':'function','function':{'name':tool_alias(value['name'],value.get('namespace',''))}}
    return value


def build_chat_payload(payload,history=(),max_output_tokens=4096,model_override=''):
    model=payload.get('model')
    if not isinstance(model,str) or not model:raise ValueError('Responses request needs a model')
    result={'model':model_override or model,'messages':responses_input_to_chat(payload,history),'stream':False}
    output=payload.get('max_output_tokens',payload.get('max_tokens',max_output_tokens))
    if type(output) is int and output>0:result['max_tokens']=min(output,max_output_tokens)
    for field in ('temperature','top_p','parallel_tool_calls'):
        if field in payload:result[field]=payload[field]
    tools=mapped_tools_to_chat(payload_tool_mapping(payload))
    if tools:result['tools']=tools
    choice=responses_tool_choice_to_chat(payload.get('tool_choice'))
    if choice is not None:result['tool_choice']=choice
    return result


def chat_to_response(chat,request_id=None,tool_map=None):
    if not isinstance(chat,dict) or not isinstance(chat.get('choices'),list) or not chat['choices']:
        raise ValueError('Chat Completions response has no choice')
    choice=chat['choices'][0]
    message=choice.get('message') or {}
    output=[]
    reasoning=message.get('reasoning_content')
    if isinstance(reasoning,str) and reasoning.strip():
        output.append({'id':'rs_'+uuid.uuid4().hex,'type':'reasoning','summary':[{'type':'summary_text','text':reasoning}],
                       'status':'completed'})
    content=message.get('content')
    if isinstance(content,str) and content:
        output.append({'id':'msg_'+uuid.uuid4().hex,'type':'message','status':'completed','role':'assistant',
                       'content':[{'type':'output_text','text':content,'annotations':[]}]})
    for call in message.get('tool_calls') or []:
        function=call.get('function') or {}
        mapping=(tool_map or {}).get(function.get('name'),{})
        item={'id':'fc_'+uuid.uuid4().hex,'type':'function_call','status':'completed',
                       'call_id':str(call.get('id') or uuid.uuid4().hex),
                       'name':mapping.get('name',str(function.get('name',''))),'arguments':str(function.get('arguments','{}'))}
        if mapping.get('namespace'):item['namespace']=mapping['namespace']
        if mapping.get('type')=='custom':
            arguments=json.loads(item.pop('arguments'))
            if not isinstance(arguments,dict) or not isinstance(arguments.get('input'),str):raise ValueError('Custom tool requires string input')
            item.update(type='custom_tool_call',input=arguments['input'])
        output.append(item)
    usage=chat.get('usage') or {}
    input_tokens=usage.get('prompt_tokens',0);output_tokens=usage.get('completion_tokens',0)
    if type(input_tokens) is not int:input_tokens=0
    if type(output_tokens) is not int:output_tokens=0
    finish=choice.get('finish_reason')
    status='incomplete' if finish in ('length','max_tokens') else 'completed'
    response={'id':request_id or 'resp_'+uuid.uuid4().hex,'object':'response',
              'created_at':int(time.time()),'status':status,
              'model':str(chat.get('model','')),'output':output,
              'usage':{'input_tokens':input_tokens,'output_tokens':output_tokens,
                       'total_tokens':input_tokens+output_tokens}}
    if status=='incomplete':response['incomplete_details']={'reason':'max_output_tokens'}
    return response


def response_to_sse(response):
    """Serialize a completed non-stream response as Responses-compatible SSE."""
    sequence=0
    def emit(kind,**values):
        nonlocal sequence
        item={'type':kind,'sequence_number':sequence,**values};sequence+=1
        return 'event: '+kind+'\ndata: '+json.dumps(item,ensure_ascii=False,separators=(',',':'))+'\n\n'
    initial={key:value for key,value in response.items() if key!='output'}
    initial.update(status='in_progress',output=[])
    chunks=[emit('response.created',response=initial),emit('response.in_progress',response=initial)]
    final_output=[]
    for index,original in enumerate(response['output']):
        item=dict(original);item_id=item['id']
        if item['type']=='message':
            part={'type':'output_text','text':'','annotations':[]}
            chunks.append(emit('response.output_item.added',output_index=index,item={**item,'status':'in_progress','content':[]}))
            chunks.append(emit('response.content_part.added',item_id=item_id,output_index=index,content_index=0,part=part))
            value=item['content'][0]['text']
            chunks.append(emit('response.output_text.delta',item_id=item_id,output_index=index,content_index=0,delta=value))
            chunks.append(emit('response.output_text.done',item_id=item_id,output_index=index,content_index=0,text=value))
            chunks.append(emit('response.content_part.done',item_id=item_id,output_index=index,content_index=0,part={**part,'text':value}))
            chunks.append(emit('response.output_item.done',output_index=index,item=item))
        elif item['type']=='function_call':
            chunks.append(emit('response.output_item.added',output_index=index,item={**item,'status':'in_progress','arguments':''}))
            chunks.append(emit('response.function_call_arguments.delta',item_id=item_id,output_index=index,delta=item['arguments']))
            chunks.append(emit('response.function_call_arguments.done',item_id=item_id,output_index=index,arguments=item['arguments']))
            chunks.append(emit('response.output_item.done',output_index=index,item=item))
        elif item['type']=='custom_tool_call':
            chunks.append(emit('response.output_item.added',output_index=index,item={**item,'status':'in_progress','input':''}))
            chunks.append(emit('response.custom_tool_call_input.delta',item_id=item_id,output_index=index,delta=item['input']))
            chunks.append(emit('response.custom_tool_call_input.done',item_id=item_id,output_index=index,input=item['input']))
            chunks.append(emit('response.output_item.done',output_index=index,item=item))
        elif item['type']=='reasoning':
            chunks.append(emit('response.output_item.added',output_index=index,item={**item,'status':'in_progress','summary':[]}))
            for summary_index,summary in enumerate(item['summary']):
                value=summary.get('text','')
                chunks.append(emit('response.reasoning_summary_text.delta',item_id=item_id,output_index=index,summary_index=summary_index,delta=value))
                chunks.append(emit('response.reasoning_summary_text.done',item_id=item_id,output_index=index,summary_index=summary_index,text=value))
            chunks.append(emit('response.output_item.done',output_index=index,item=item))
        final_output.append(item)
    final={**response,'output':final_output}
    chunks.append(emit('response.completed',response=final))
    return ''.join(chunks).encode('utf-8')


def chat_to_sse(chat,include_usage=False):
    """Serialize a completed chat completion as OpenAI-compatible SSE chunks."""
    choice=chat['choices'][0];message=choice.get('message') or {}
    created=int(time.time());identifier=chat.get('id') or 'chatcmpl_'+uuid.uuid4().hex
    model=str(chat.get('model',''))
    chunks=[]
    def emit(delta,finish=None,usage=None):
        value={'id':identifier,'object':'chat.completion.chunk','created':created,'model':model,
               'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}
        if usage is not None:value['usage']=usage
        chunks.append('data: '+json.dumps(value,ensure_ascii=False,separators=(',',':'))+'\n\n')
    emit({'role':'assistant'})
    if isinstance(message.get('content'),str) and message['content']:
        emit({'content':message['content']})
    for index,call in enumerate(message.get('tool_calls') or []):
        function=call.get('function') or {}
        emit({'tool_calls':[{'index':index,'id':call.get('id'),'type':'function',
             'function':{'name':function.get('name',''),'arguments':function.get('arguments','{}')}}]})
    emit({},choice.get('finish_reason') or 'stop')
    if include_usage:
        usage=chat.get('usage') or {}
        emit({},None,{'prompt_tokens':usage.get('prompt_tokens',0),
                      'completion_tokens':usage.get('completion_tokens',0),
                      'total_tokens':usage.get('total_tokens',0)})
    chunks.append('data: [DONE]\n\n')
    return ''.join(chunks).encode('utf-8')


class Bridge:
    """Ephemeral loopback service; body capture is opt-in for fixture diagnostics."""
    def __init__(self,base_url,key,timeout=240,max_output_tokens=4096,transport=request,model='',
                 max_input_tokens=16000,max_requests=12,max_tool_calls=12,max_steps=6,lowforge_actions=False,reasoning_effort='',client_key=None,capture_dir=None,upstream_stream=None,parallel_tool_calls=None,max_response_bytes=1024*1024,max_stream_response_bytes=8*1024*1024):
        if not isinstance(key,str) or not key:raise ValueError('Bridge requires an API key')
        if type(max_input_tokens) is not int or max_input_tokens<256:raise ValueError('Invalid bridge input-token cap')
        if type(max_output_tokens) is not int or max_output_tokens<256:raise ValueError('Invalid bridge output-token cap')
        if type(max_response_bytes) is not int or max_response_bytes<1:raise ValueError('Invalid bridge response-byte cap')
        if type(max_stream_response_bytes) is not int or max_stream_response_bytes<1:raise ValueError('Invalid bridge stream-byte cap')
        if any(type(value) is not int or value<1 for value in (timeout,max_requests,max_tool_calls,max_steps)):
            raise ValueError('Bridge timeout and request/tool/step caps must be positive integers')
        if client_key is not None and (not isinstance(client_key,str) or not client_key):raise ValueError('Bridge client key must be non-empty')
        self.base_url=base_url;self.key=key;self.client_key=client_key if client_key is not None else key;self.timeout=timeout
        self.max_output_tokens=max_output_tokens;self.transport=transport;self.model=model
        self.max_response_bytes=max_response_bytes
        self.max_stream_response_bytes=max_stream_response_bytes
        if upstream_stream is not None and type(upstream_stream) is not bool:raise ValueError('Invalid upstream stream mode')
        self.upstream_stream=upstream_stream
        if parallel_tool_calls is not None and type(parallel_tool_calls) is not bool:raise ValueError('Invalid parallel_tool_calls')
        self.parallel_tool_calls=parallel_tool_calls
        self.max_input_tokens=max_input_tokens;self.max_requests=max_requests
        self.max_tool_calls=max_tool_calls;self.max_steps=max_steps
        self.lowforge_actions=lowforge_actions
        if reasoning_effort not in ('','none','low','medium','high','xhigh','max'):raise ValueError('Invalid reasoning effort')
        self.reasoning_effort=reasoning_effort
        self.histories={};self.tool_aliases={};self.usage={'input_tokens':0,'output_tokens':0,'requests':0,'tool_calls':0,'tool_steps':0,
                                     'max_prompt_tokens':0,'max_completion_tokens':0,'auth_failures':0,
                                     'last_auth_headers':[],'excluded_web_search_tools':0,'request_timings':[],
                                     'request_parameters':[]}
        self.models_requested=[]
        self.capture_dir=Path(capture_dir) if capture_dir else None
        if self.capture_dir:self.capture_dir.mkdir(parents=True,exist_ok=True)
        self._capture_lock=threading.Lock();self._capture_number=0
        self._request_lock=threading.Lock()
        outer=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*_args):pass
            def do_GET(self):
                if self.path=='/health':self._send(200,{'ok':True})
                elif self.path.rstrip('/')=='/v1/models':
                    if not outer._authorized(self):return self._send(401,{'error':'unauthorized'})
                    try:self._send(200,outer._call('/models'))
                    except Exception as error:self._send(502,{'error':outer._safe_error(error)})
                else:self._send(404,{'error':'not found'})
            def do_POST(self):
                path=self.path.split('?',1)[0].rstrip('/')
                if path not in ('/v1/responses','/responses','/v1/chat/completions','/chat/completions','/v1/messages','/v1/messages/count_tokens'):
                    return self._send(404,{'error':'not found'})
                if not outer._authorized(self):
                    outer.usage['auth_failures']+=1
                    outer.usage['last_auth_headers']=sorted(key.lower() for key in self.headers.keys())
                    return self._send(401,{'error':'unauthorized'})
                try:
                    length=int(self.headers.get('Content-Length','0'))
                    if length<1 or length>8*1024*1024:raise ValueError('Request size is invalid')
                    raw=self.rfile.read(length)
                    payload=json.loads(raw)
                    outer._capture('client',payload,raw)
                    if path=='/v1/messages/count_tokens':
                        return self._send(200,{'input_tokens':(len(json.dumps(payload,ensure_ascii=False).encode())+2)//3})
                    if path=='/v1/messages':
                        result=chat_to_messages(outer._request_chat(messages_to_chat(payload,outer.model,outer.max_output_tokens)),outer.model)
                        if payload.get('stream'):data=messages_to_sse(result);content_type='text/event-stream'
                        else:data=json.dumps(result,ensure_ascii=False).encode();content_type='application/json'
                    elif path.endswith('/chat/completions'):
                        if payload.get('stream') and outer.upstream_stream is not False:
                            return outer._relay_chat(self,payload)
                        result=outer.complete_chat(payload)
                        if payload.get('stream'):
                            data=chat_to_sse(result,bool((payload.get('stream_options') or {}).get('include_usage')))
                            content_type='text/event-stream'
                        else:content_type='application/json';data=json.dumps(result,ensure_ascii=False).encode('utf-8')
                    else:
                        result=outer.complete(payload)
                        if payload.get('stream'):
                            data=response_to_sse(result);content_type='text/event-stream'
                        else:content_type='application/json';data=json.dumps(result,ensure_ascii=False).encode('utf-8')
                    if payload.get('stream'):
                        self.send_response(200);self.send_header('Content-Type','text/event-stream')
                        self.send_header('Cache-Control','no-cache');self.send_header('Content-Length',str(len(data)))
                        self.end_headers();self.wfile.write(data)
                    else:
                        self.send_response(200);self.send_header('Content-Type',content_type)
                        self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store')
                        self.end_headers();self.wfile.write(data)
                except ValueError as error:
                    try:self._send(400,{'error':{'message':str(error),'type':'invalid_request_error'}})
                    except OSError:pass
                except Exception as error:
                    try:self._send(502,{'error':{'message':outer._safe_error(error),
                        'type':getattr(error,'kind','upstream_error')}})
                    except OSError:pass
            def _send(self,status,payload):
                raw=json.dumps(payload,ensure_ascii=False).encode('utf-8')
                self.send_response(status);self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store')
                self.end_headers();self.wfile.write(raw)
        self.httpd=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.httpd.daemon_threads=True
        self.thread=threading.Thread(target=self.httpd.serve_forever,daemon=True)
        self.thread.start()
    @property
    def url(self):return f'http://127.0.0.1:{self.httpd.server_port}/v1'
    def _relay_chat(self,handler,payload):
        started=False
        def emit(event):
            nonlocal started
            if not started:
                handler.send_response(200);handler.send_header('Content-Type','text/event-stream')
                handler.send_header('Cache-Control','no-cache');handler.send_header('Connection','close')
                handler.end_headers();handler.close_connection=True;started=True
            handler.wfile.write(b'data: '+encode(event)+b'\n\n');handler.wfile.flush()
        try:
            result=self._request_chat(payload,on_event=emit)
            if not started:
                # Injected transports used by offline tests need not implement event delivery.
                handler.send_response(200);handler.send_header('Content-Type','text/event-stream')
                handler.send_header('Connection','close');handler.end_headers();handler.close_connection=True
                handler.wfile.write(chat_to_sse(result,True))
            else:handler.wfile.write(b'data: [DONE]\n\n')
            handler.wfile.flush()
        except OSError:
            raise
        except Exception as error:
            if not started:raise
            emit({'error':{'message':self._safe_error(error),'type':getattr(error,'kind','upstream_error')}})
            handler.wfile.write(b'data: [DONE]\n\n');handler.wfile.flush()

    def _call(self,route,payload=None,on_event=None):
        started=time.monotonic()
        status='ok'
        measured={}
        try:
            kwargs={'allow_insecure_http':True}
            if self.transport is request or getattr(self.transport,'stream_events',False):
                kwargs.update(telemetry=measured,on_event=on_event)
                if route.endswith('/chat/completions'):
                    kwargs['response_limit_bytes']=self.max_stream_response_bytes if payload and payload.get('stream') else self.max_response_bytes
            if (self.transport is request or getattr(self.transport,'stream_events',False)) and payload is not None and self.capture_dir:
                kwargs['response_capture']=self.capture_dir/f'request-{self.usage["requests"]:03d}-wire-prefix.bin'
            result=self.transport(self.base_url,route,self.key,payload,self.timeout,**kwargs)
            if payload is not None:self._capture('response',result)
            if payload is not None:measured.update(response_fields(result))
            return result
        except Exception as error:
            status='error:'+type(error).__name__
            raise
        finally:
            self.usage['request_timings'].append({'route':route,'status':status,
                'seconds':round(time.monotonic()-started,3),**measured})
            self._capture('metric',self.usage['request_timings'][-1])
    def _capture(self,stage,payload,raw=None):
        if self.capture_dir is None:return
        # Never capture Authorization headers or gateway/session configuration.
        with self._capture_lock:
            self._capture_number+=1
            target=self.capture_dir/f'{self._capture_number:03d}-{stage}.json'
            target.write_bytes(raw if raw is not None else encode(payload))
    def _authorized(self,handler):
        if not self.client_key:return False
        return (hmac.compare_digest(handler.headers.get('Authorization',''),'Bearer '+self.client_key) or
                hmac.compare_digest(handler.headers.get('x-api-key',''),self.client_key))
    def _safe_error(self,error):
        value=str(error)
        for secret in (self.key,self.client_key):
            if secret:value=value.replace(secret,'[KEY]')
        return value[:1000]
    def estimate_input_tokens(self,body):
        return (len(json.dumps(body,ensure_ascii=False,separators=(',',':')).encode('utf-8'))+2)//3
    def _request_chat(self,payload,on_event=None):
        # Serialize admission and accounting: simultaneous main/reviewer requests
        # must not both reserve the final slot.
        with self._request_lock:
            return self._request_chat_locked(payload,on_event)
    def _request_chat_locked(self,payload,on_event=None):
        if self.usage['requests']>=self.max_requests:raise ValueError('Model request budget exceeded')
        body=dict(payload)
        body['model']=self.model or str(body.get('model',''))
        if self.reasoning_effort:
            body['reasoning_effort']=self.reasoning_effort
            if self.reasoning_effort!='none':
                for field in ('temperature','top_p','top_logprobs','logprobs'):body.pop(field,None)
        markers=request_fields(body)
        if markers['image_generation_detected'] or markers['image_content_detected']:
            logging.getLogger(__name__).warning(
                'Coding bridge rejected image_generation or image content in request')
            from router.providers import ProviderError
            raise ProviderError('Coding request contains image-generation or image content',False,
                                kind='unexpected_image',error_type='unexpected_image')
        body['stream']=bool(body.get('stream')) if self.upstream_stream is None else self.upstream_stream
        if body['stream']:body['stream_options']={'include_usage':True}
        if self.parallel_tool_calls is not None:body['parallel_tool_calls']=self.parallel_tool_calls
        caps=[self.max_output_tokens]
        for field in ('max_tokens','max_completion_tokens','max_output_tokens'):
            if field in body:
                if type(body[field]) is not int or body[field]<1:raise ValueError('Invalid output-token cap')
                caps.append(body[field])
        cap=min(caps);body['max_tokens']=cap
        if 'max_completion_tokens' in body:body['max_completion_tokens']=cap
        body.pop('max_output_tokens',None)
        estimate=self.estimate_input_tokens(body)
        if estimate>self.max_input_tokens:raise ValueError(f'Estimated input {estimate} exceeds {self.max_input_tokens} tokens')
        self.usage['requests']+=1
        self.usage['request_parameters'].append({
            'request':self.usage['requests'],'model':body.get('model'),
            'max_tokens':body.get('max_tokens'),'reasoning_effort':body.get('reasoning_effort'),
            'parallel_tool_calls':body.get('parallel_tool_calls'),
            'tool_count':len(body.get('tools') or []),'stream':body.get('stream',False),
            **request_fields(body),
        })
        self._capture('upstream',body)
        result=self._call('/chat/completions',body,on_event)
        self._account_result(result)
        return result
    def _account_result(self,result):
        choice=result['choices'][0];message=choice.get('message') or {}
        calls=message.get('tool_calls') or []
        if self.lowforge_actions:
            try:
                from router.protocol import normalize_code
                if len(calls)==1 and calls[0].get('function',{}).get('name')=='submit_actions':
                    actions=normalize_code(json_object(calls[0]['function']['arguments'],allow_action_array=True)).get('actions',[])
                    calls=[]
                else:
                    actions=normalize_code(json_object(message.get('content',''),allow_action_array=True)).get('actions',[])
            except ValueError:actions=[]
            if isinstance(actions,list):calls=list(calls)+actions
        usage=result.get('usage') or {}
        input_tokens=usage.get('prompt_tokens',0);output_tokens=usage.get('completion_tokens',0)
        if type(input_tokens) is not int:input_tokens=0
        if type(output_tokens) is not int:output_tokens=0
        self.usage['input_tokens']+=input_tokens;self.usage['output_tokens']+=output_tokens
        details=usage.get('prompt_tokens_details') or usage.get('input_tokens_details') or {}
        cached=details.get('cached_tokens') if isinstance(details,dict) else None
        if type(cached) is int and cached>=0:
            self.usage['cached_input_tokens']=self.usage.get('cached_input_tokens',0)+cached
        self.usage['max_prompt_tokens']=max(self.usage['max_prompt_tokens'],input_tokens)
        self.usage['max_completion_tokens']=max(self.usage['max_completion_tokens'],output_tokens)
        if input_tokens>self.max_input_tokens:raise ValueError(f'Provider input {input_tokens} exceeds {self.max_input_tokens} tokens')
        if output_tokens>self.max_output_tokens:raise ValueError('Provider output-token budget exceeded')
        if self.usage['tool_calls']+len(calls)>self.max_tool_calls:
            raise ValueError('Model tool-call budget exceeded')
        if calls and self.usage['tool_steps']>=self.max_steps:
            raise ValueError('Model step budget exceeded')
        self.usage['tool_calls']+=len(calls)
        self.usage['tool_steps']+=bool(calls)
    def complete_chat(self,payload):
        if not isinstance(payload,dict):raise ValueError('Chat request must be a JSON object')
        body=dict(payload);body['model']=self.model or str(body.get('model',''))
        result=self._request_chat(body)
        result['model']=self.model or result.get('model','')
        return result
    def complete(self,payload):
        if not isinstance(payload,dict):raise ValueError('Responses request must be a JSON object')
        previous=payload.get('previous_response_id')
        history=self.histories.get(previous,[]) if previous else []
        requested_model=payload.get('model')
        if isinstance(requested_model,str) and requested_model not in self.models_requested:
            self.models_requested=(self.models_requested+[requested_model])[-10:]
        advertised=list(payload.get('tools') or [])
        if isinstance(payload.get('input'),list):
            advertised.extend(tool for item in payload['input'] if isinstance(item,dict) and item.get('type')=='additional_tools'
                              for tool in item.get('tools',[]))
        self.usage['excluded_web_search_tools']+=sum(isinstance(item,dict) and item.get('type')=='web_search' for item in advertised)
        chat=build_chat_payload(payload,history,self.max_output_tokens,self.model)
        self.tool_aliases.update(payload_tool_mapping(payload))
        if self.tool_aliases:chat['tools']=mapped_tools_to_chat(self.tool_aliases)
        result=self._request_chat(chat)
        response=chat_to_response(result,tool_map=self.tool_aliases)
        choice=result['choices'][0];message=choice.get('message') or {}
        prior=[dict(item) for item in chat['messages']]
        if message.get('content'):
            prior.append({'role':'assistant','content':message['content']})
        if message.get('tool_calls'):
            prior.append({'role':'assistant','content':None,'tool_calls':message['tool_calls']})
        self.histories[response['id']]=prior
        if len(self.histories)>64:self.histories.pop(next(iter(self.histories)))
        return response
    def close(self):
        self.httpd.shutdown();self.httpd.server_close();self.thread.join(timeout=2)
