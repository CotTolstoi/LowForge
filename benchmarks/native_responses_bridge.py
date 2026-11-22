"""Responses-native upstream transport preserving Codex's full tool protocol."""
import json,time
from benchmarks.strata_responses_bridge import Bridge,tool_alias


def chat_to_native(payload,cached_outputs=None):
    items=[];instructions=[];cached_outputs=cached_outputs or {}
    for message in payload.get('messages',[]):
        role=message['role'];content=message.get('content') or ''
        if role in ('system','developer'):
            instructions.append(content);continue
        if role=='tool':
            items.append({'type':'function_call_output','call_id':message['tool_call_id'],'output':content});continue
        calls=message.get('tool_calls') or []
        cached=cached_outputs.get(calls[0]['id']) if calls else None
        if cached:
            expected={item['call_id'] for item in cached if item.get('type')=='function_call'}
            if expected!={call['id'] for call in calls}:raise ValueError('Cached tool response does not match history')
            items.extend(cached);continue
        if content:items.append({'type':'message','role':role,'content':content})
        for call in calls:
            function=call['function']
            items.append({'type':'function_call','call_id':call['id'],'name':function['name'],'arguments':function['arguments']})
    body={'model':payload['model'],'input':items,'instructions':'\n\n'.join(instructions),
          'stream':False,'store':False,'max_output_tokens':payload.get('max_tokens',8192),
          'include':['reasoning.encrypted_content']}
    if payload.get('reasoning_effort'):body['reasoning']={'effort':payload['reasoning_effort']}
    tools=[]
    for tool in payload.get('tools',[]):
        if tool.get('type')!='function':raise ValueError('Unsupported Chat tool')
        tools.append({'type':'function',**tool['function']})
    if tools:body['tools']=tools
    choice=payload.get('tool_choice')
    if isinstance(choice,dict):choice={'type':'function','name':choice['function']['name']}
    if choice is not None:body['tool_choice']=choice
    if 'parallel_tool_calls' in payload:body['parallel_tool_calls']=payload['parallel_tool_calls']
    if payload.get('response_format'):
        fmt=payload['response_format']
        body['text']={'format':{'type':'json_schema',**fmt['json_schema']} if fmt.get('type')=='json_schema' else fmt}
    return body


def native_to_chat(response):
    content=[];calls=[]
    for item in response.get('output',[]):
        if item.get('type')=='message':
            content.extend(part.get('text','') for part in item.get('content',[]) if part.get('type')=='output_text')
        elif item.get('type') in ('function_call','custom_tool_call'):
            arguments=item.get('arguments','{}') if item['type']=='function_call' else json.dumps({'input':item['input']})
            calls.append({'id':item['call_id'],'type':'function','function':{
                'name':tool_alias(item['name'],item.get('namespace','')),'arguments':arguments}})
    message={'role':'assistant','content':'\n'.join(content) or None}
    if calls:message['tool_calls']=calls
    usage=response.get('usage') or {}
    return {'id':response.get('id'),'model':response.get('model'),'choices':[{'index':0,'message':message,
        'finish_reason':'length' if response.get('status')=='incomplete' else 'tool_calls' if calls else 'stop'}],
        'usage':{'prompt_tokens':usage.get('input_tokens',0),'completion_tokens':usage.get('output_tokens',0)}}


class NativeResponsesBridge(Bridge):
    def __init__(self,*args,**kwargs):
        self.cached_outputs={}
        super().__init__(*args,**kwargs)
        self.deadline=time.monotonic()+self.timeout

    def _native_call(self,body):
        remaining=min(self.timeout,self.deadline-time.monotonic())
        if remaining<=0:raise ValueError('Whole-run upstream deadline exceeded')
        return self.transport(self.base_url,'/responses',self.key,body,max(.1,remaining),allow_insecure_http=True)

    def _call(self,route,payload=None):
        if route!='/chat/completions':return super()._call(route,payload)
        response=self._native_call(chat_to_native(payload,self.cached_outputs))
        if response.get('status')=='failed':raise ValueError('Upstream Responses request failed')
        for item in response.get('output',[]):
            if item.get('type')=='function_call':self.cached_outputs[item['call_id']]=response['output']
        while len(self.cached_outputs)>64:self.cached_outputs.pop(next(iter(self.cached_outputs)))
        return native_to_chat(response)

    def complete(self,payload):
        if not isinstance(payload,dict):raise ValueError('Responses request must be an object')
        with self._request_lock:
            body=dict(payload);body.update(model=self.model or payload['model'],stream=False,store=False)
            if self.reasoning_effort:body['reasoning']={**(body.get('reasoning') or {}),'effort':self.reasoning_effort}
            if self.reasoning_effort and self.reasoning_effort!='none':
                for field in ('temperature','top_p','top_logprobs','logprobs'):body.pop(field,None)
            body['max_output_tokens']=min(body.get('max_output_tokens') or self.max_output_tokens,self.max_output_tokens)
            if self.usage['requests']>=self.max_requests:raise ValueError('Model request budget exceeded')
            estimate=self.estimate_input_tokens(body)
            if estimate>self.max_input_tokens:raise ValueError('Estimated input exceeds token budget')
            self.usage['requests']+=1
            response=self._native_call(body)
            self._account_result(native_to_chat(response))
            return response
