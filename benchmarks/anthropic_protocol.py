"""Text/tool-only Anthropic Messages adapter for controlled harness benchmarks."""
import json
import uuid

def text(blocks):
    if isinstance(blocks,str):return blocks
    if not isinstance(blocks,list):raise ValueError('Messages content must be text or blocks')
    result=[]
    for block in blocks:
        kind=block.get('type')
        if kind=='text':result.append(block.get('text',''))
        elif kind not in ('tool_use','tool_result','thinking','redacted_thinking'):
            raise ValueError('Unsupported Messages content: '+str(kind))
    return '\n'.join(result)

def messages_to_chat(payload,model,max_output_tokens):
    messages=[]
    system=text(payload.get('system',[]))
    if system:messages.append({'role':'system','content':system})
    for message in payload.get('messages',[]):
        role=message['role'];content=message.get('content',[])
        if role not in ('user','assistant','system'):raise ValueError('Unsupported Messages role')
        blocks=content if isinstance(content,list) else []
        if role=='user':
            for block in blocks:
                if block.get('type')=='tool_result':
                    messages.append({'role':'tool','tool_call_id':block['tool_use_id'],
                                     'content':text(block.get('content',''))})
        value=text(content)
        calls=[{'id':block['id'],'type':'function','function':{'name':block['name'],
                'arguments':json.dumps(block.get('input',{}),ensure_ascii=False)}}
               for block in blocks if block.get('type')=='tool_use']
        if value or calls:
            row={'role':role,'content':value or None}
            if calls:row['tool_calls']=calls
            messages.append(row)
    result={'model':model,'messages':messages,'stream':False,
            'max_tokens':min(payload.get('max_tokens',max_output_tokens),max_output_tokens)}
    tools=[]
    for tool in payload.get('tools',[]):
        if 'name' not in tool or 'input_schema' not in tool:raise ValueError('Unsupported built-in Messages tool')
        tools.append({'type':'function','function':{'name':tool['name'],
            'description':tool.get('description',''),'parameters':tool['input_schema']}})
    if tools:result['tools']=tools
    choice=payload.get('tool_choice') or {}
    if choice.get('type')=='tool':result['tool_choice']={'type':'function','function':{'name':choice['name']}}
    elif choice.get('type') in ('auto','none'):result['tool_choice']=choice['type']
    elif choice.get('type')=='any':result['tool_choice']='required'
    return result

def chat_to_messages(chat,model):
    choice=chat['choices'][0];message=choice.get('message') or {};content=[]
    if message.get('content'):content.append({'type':'text','text':message['content']})
    for call in message.get('tool_calls') or []:
        function=call['function']
        arguments=json.loads(function.get('arguments') or '{}')
        if not isinstance(arguments,dict):raise ValueError('Tool input must be a JSON object')
        content.append({'type':'tool_use','id':call['id'],'name':function['name'],'input':arguments})
    usage=chat.get('usage') or {}
    reason='tool_use' if any(block['type']=='tool_use' for block in content) else 'max_tokens' if choice.get('finish_reason')=='length' else 'end_turn'
    return {'id':'msg_'+uuid.uuid4().hex,'type':'message','role':'assistant','model':model,
            'content':content,'stop_reason':reason,'stop_sequence':None,
            'usage':{'input_tokens':usage.get('prompt_tokens',0),'output_tokens':usage.get('completion_tokens',0)}}

def messages_to_sse(message):
    def event(kind,value):return 'event: '+kind+'\ndata: '+json.dumps(value,ensure_ascii=False)+'\n\n'
    initial={**message,'content':[],'stop_reason':None,'usage':{**message['usage'],'output_tokens':0}}
    chunks=[event('message_start',{'type':'message_start','message':initial})]
    for index,block in enumerate(message['content']):
        if block['type']=='text':
            start={'type':'text','text':''};delta={'type':'text_delta','text':block['text']}
        else:
            start={**block,'input':{}};delta={'type':'input_json_delta','partial_json':json.dumps(block['input'],ensure_ascii=False)}
        chunks += [event('content_block_start',{'type':'content_block_start','index':index,'content_block':start}),
                   event('content_block_delta',{'type':'content_block_delta','index':index,'delta':delta}),
                   event('content_block_stop',{'type':'content_block_stop','index':index})]
    chunks += [event('message_delta',{'type':'message_delta','delta':{'stop_reason':message['stop_reason'],'stop_sequence':None},'usage':{'output_tokens':message['usage']['output_tokens']}}),
               event('message_stop',{'type':'message_stop'})]
    return ''.join(chunks).encode('utf-8')
