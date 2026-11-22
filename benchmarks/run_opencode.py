"""Run OpenCode on one fixture with project-scoped file permissions."""
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from router.checks import kill
from router.providers import normalize_base
from benchmarks.run_codex import sanitize_output
from benchmarks.strata_responses_bridge import Bridge
from benchmarks.safe_environment import environment as safe_environment

ROOT=Path(__file__).resolve().parent
DEFAULT_EXE=ROOT.parent/'.test-temp'/'opencode-runtime'/'node_modules'/'@opencode'/'cli'/'bin'/'opencode.exe'


def permission_config(max_steps=6):
    if type(max_steps) is not int or max_steps<1:
        raise ValueError('max_steps must be a positive integer')
    return {'$schema':'https://opencode.ai/config.json','agent':{'build':{'steps':max_steps}},'permission':{
        '*':'deny','read':'allow','glob':'allow','grep':'allow',
        'edit':{'*':'allow','tests/*':'deny','tests/**':'deny','*/tests/*':'deny',
                '**/tests/**':'deny','*\\tests\\*':'deny'},
        'bash':'deny','external_directory':'deny','webfetch':'deny',
        'websearch':'deny','task':'deny','skill':'deny','lsp':'deny','question':'deny'}}


def provider_config(model,base_url,key='',max_input_tokens=16000,max_output_tokens=4096,max_steps=6,
                    allow_insecure_http=False):
    if type(max_input_tokens) is not int or max_input_tokens<1024:
        raise ValueError('max_input_tokens must be an integer of at least 1024')
    if type(max_output_tokens) is not int or max_output_tokens<1:
        raise ValueError('max_output_tokens must be a positive integer')
    if '/' not in model:raise ValueError('custom OpenAI-compatible model must use provider/model-id form')
    provider,model_id=model.split('/',1)
    if not provider or not model_id or not all(char.isalnum() or char in '-_' for char in provider):
        raise ValueError('custom provider id/model id is invalid')
    config=permission_config(max_steps)
    config['provider']={provider:{'npm':'@ai-sdk/openai-compatible','name':provider,
        'options':{'baseURL':normalize_base(base_url,allow_insecure_http=allow_insecure_http),**({'apiKey':key} if key else {})},
        'models':{model_id:{'name':model_id,
            'limit':{'context':max_input_tokens,'output':max_output_tokens}}}}}
    config['model']=model
    return config


def reported_model(model,base_url):
    """Use the server's model ID in shared results, omitting OpenCode's provider alias."""
    if base_url and '/' in model:
        return model.split('/',1)[1]
    return model


def _usage(value):
    input_tokens,output_tokens,_=_usage_details(value)
    return input_tokens,output_tokens


def _usage_details(value):
    if isinstance(value,dict):
        for key in ('usage','tokens'):
            item=value.get(key)
            if isinstance(item,dict):
                input_tokens=item.get('input_tokens',item.get('input',item.get('prompt_tokens')))
                output_tokens=item.get('output_tokens',item.get('output',item.get('completion_tokens')))
                cache=item.get('cache',{})
                cached_input=cache.get('read') if isinstance(cache,dict) else None
                if type(input_tokens) is int or type(output_tokens) is int or type(cached_input) is int:
                    return input_tokens,output_tokens,cached_input
        for item in value.values():
            result=_usage_details(item)
            if result!=(None,None,None):return result
    elif isinstance(value,list):
        for item in value:
            result=_usage_details(item)
            if result!=(None,None,None):return result
    return None,None,None


def _sum_step_usage(output):
    """Sum per-generation usage events without losing earlier model steps."""
    input_total=output_total=cache_total=0
    usage_seen=False;seen_steps=set()
    for line_number,line in enumerate(output.splitlines()):
        try:event=json.loads(line)
        except ValueError:continue
        if event.get('type') not in ('step_finish','step-finish'):continue
        part=event.get('part',{})
        step_id=part.get('id') or part.get('partID') or f'line-{line_number}'
        if step_id in seen_steps:continue
        seen_steps.add(step_id)
        found_input,found_output,found_cache=_usage_details(event)
        if any(type(value) is int for value in (found_input,found_output,found_cache)):
            usage_seen=True
            input_total+=(found_input or 0)+(found_cache or 0)
            output_total+=found_output or 0
            cache_total+=found_cache or 0
    if not usage_seen:return None,None,None
    return input_total,output_total,cache_total


def run(task_id,workspace,model,timeout=600,executable=DEFAULT_EXE,base_url='',key_env='',
        max_input_tokens=16000,max_output_tokens=4096,max_steps=6,strata_chat_bridge=False,
        bridge_max_requests=12,bridge_max_tool_calls=12):
    catalog=json.loads((ROOT/'tasks.json').read_text(encoding='utf-8'))
    task=next((row for row in catalog['tasks'] if row['id']==task_id),None)
    if task is None or not task.get('task_file'):
        raise ValueError(f'Unknown or unprepared task: {task_id}')
    folder=Path(workspace).resolve();exe=Path(executable).resolve()
    if not folder.is_dir() or not (folder/'task.md').is_file():
        raise ValueError('workspace must be a prepared fixture directory containing task.md')
    if not exe.is_file():raise ValueError('OpenCode executable was not found')
    for parent,dirs,files in os.walk(folder,followlinks=False):
        if any((Path(parent)/name).is_symlink() for name in dirs+files):
            raise ValueError('workspace cannot contain symbolic links')
    prompt=(folder/'task.md').read_text(encoding='utf-8')
    prompt+='\n\nImplement this task in the current workspace. Do not modify or remove any tests. Do not run shell commands; an independent acceptance scorer will run the task tests after you finish. Report what changed and any limitations.'
    if key_env:
        import re
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',key_env):raise ValueError('key environment variable name is invalid')
        key=os.environ.get(key_env,'')
        if not key:raise ValueError(f'environment variable {key_env} is not set')
    else:key=''
    if strata_chat_bridge and (not base_url or not key):raise ValueError('Strata bridge requires --base-url and --key-env')
    bridge=Bridge(base_url,key,timeout,max_output_tokens,model=reported_model(model,base_url),
                  max_input_tokens=max_input_tokens,max_requests=bridge_max_requests,
                  max_tool_calls=bridge_max_tool_calls,max_steps=max_steps) if strata_chat_bridge else None
    effective_base=bridge.url if bridge else base_url
    config=provider_config(model,effective_base,key,max_input_tokens,max_output_tokens,max_steps) if effective_base else permission_config(max_steps)
    started_at=datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')
    started=time.monotonic()
    temp_root=ROOT.parent/'.test-temp';temp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='lowforge-opencode-',dir=temp_root) as temporary:
        isolated_home=Path(temporary)
        environment=safe_environment(isolated_home)
        config_path=isolated_home/'opencode.json'
        config_path.write_text(json.dumps(config),encoding='utf-8')
        command=[str(exe),'run','--standalone','--auto','--format','json','--model',model,
                 '--title','LowForge benchmark '+task_id,prompt]
        environment['OPENCODE_CONFIG']=str(config_path)
        environment['OPENCODE_PERMISSION']=json.dumps(config['permission'])
        environment.pop('OPENCODE_CONFIG_CONTENT',None)
        # Bun's Windows build otherwise tries to write logs beneath the user's
        # real home directory, which is outside the benchmark's writable scope.
        environment['HOME']=str(isolated_home)
        environment['USERPROFILE']=str(isolated_home)
        environment['XDG_CONFIG_HOME']=str(isolated_home/'config')
        environment['XDG_DATA_HOME']=str(isolated_home/'data')
        environment['XDG_CACHE_HOME']=str(isolated_home/'cache')
        environment['XDG_STATE_HOME']=str(isolated_home/'state')
        try:
            process=subprocess.Popen(command,cwd=folder,env=environment,stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',
                                     start_new_session=os.name!='nt')
            try:
                output,_=process.communicate(timeout=timeout)
                status='complete' if process.returncode==0 else 'failed'
            except subprocess.TimeoutExpired:
                kill(process);output,_=process.communicate();status='timeout'
        finally:
            if bridge:bridge.close()
        version=subprocess.run([str(exe),'--version'],capture_output=True,text=True,timeout=15,
                               env=environment).stdout.strip()
    elapsed=round(time.monotonic()-started,3)
    output=sanitize_output(output,folder)
    input_tokens,output_tokens,cache_total=_sum_step_usage(output)
    hash_config={'permission':config['permission'],'agent':config['agent'],'auto':True,'standalone':True,
                 'timeout_seconds':timeout,'timeout_scope':'whole-agent-run','max_input_tokens':max_input_tokens,
                 'max_output_tokens':max_output_tokens,'max_steps':max_steps,
                 'network':'host-default','model':model}
    if base_url:hash_config['base_url']=base_url.rstrip('/')
    if bridge:hash_config.update(protocol_bridge='chat-completions-budget-proxy',
        bridge_max_requests=bridge_max_requests,bridge_max_tool_calls=bridge_max_tool_calls)
    config_hash=hashlib.sha256(json.dumps(hash_config,sort_keys=True).encode()).hexdigest()
    reported_input_tokens=input_tokens;reported_output_tokens=output_tokens
    if bridge:input_tokens=bridge.usage['input_tokens'];output_tokens=bridge.usage['output_tokens']
    result={'schema_version':1,'tool':'OpenCode','tool_version':version,'task_id':task_id,
            'model':reported_model(model,base_url),'started_at':started_at,'status':status,
            'exit_code':process.returncode if status!='timeout' else None,
            'duration_seconds':elapsed,'timeout_seconds':timeout,'timeout_scope':'whole-agent-run',
            'max_input_tokens':max_input_tokens,'max_output_tokens':max_output_tokens,
            'max_model_requests':bridge_max_requests if bridge else None,
            'max_tool_calls':bridge_max_tool_calls if bridge else None,'max_steps':max_steps,
            'configuration_sha256':config_hash,
            'input_tokens':input_tokens,'output_tokens':output_tokens,
            'cached_input_tokens':cache_total,
            'command':['opencode','run','--standalone','--auto','--format','json',
                       '--model',model,'--title','LowForge benchmark '+task_id,'[task.md content]'],
            'output_tail':output[-12000:]}
    if bridge:
        result['bridge_usage']=dict(bridge.usage)
        result['bridge_usage']['requested_models']=bridge.models_requested
        result['opencode_reported_tokens']={'input_tokens':reported_input_tokens,'output_tokens':reported_output_tokens}
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task_id');parser.add_argument('workspace',type=Path)
    parser.add_argument('--model',required=True);parser.add_argument('--timeout',type=int,default=600)
    parser.add_argument('--executable',type=Path,default=DEFAULT_EXE)
    parser.add_argument('--base-url',default='',help='custom OpenAI-compatible base URL (for example http://127.0.0.1:47831/v1)')
    parser.add_argument('--key-env',default='',help='environment variable name holding an optional provider key')
    parser.add_argument('--max-input-tokens',type=int,default=16000)
    parser.add_argument('--max-output-tokens',type=int,default=4096)
    parser.add_argument('--max-steps',type=int,default=6)
    parser.add_argument('--strata-chat-bridge',action='store_true',help='route model requests through a loopback Strata budget proxy')
    parser.add_argument('--bridge-max-requests',type=int,default=12)
    parser.add_argument('--bridge-max-tool-calls',type=int,default=12)
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--raw-log',type=Path,required=True)
    args=parser.parse_args(argv)
    if min(args.timeout,args.max_input_tokens,args.max_output_tokens,args.max_steps)<1:parser.error('timeouts and token/step budgets must be positive')
    if args.max_input_tokens<1024:parser.error('--max-input-tokens must be at least 1024')
    try:result=run(args.task_id,args.workspace,args.model,args.timeout,args.executable,args.base_url,args.key_env,
                   args.max_input_tokens,args.max_output_tokens,args.max_steps,args.strata_chat_bridge,
                   args.bridge_max_requests,args.bridge_max_tool_calls)
    except (OSError,ValueError,json.JSONDecodeError,subprocess.SubprocessError) as error:
        print(f'OpenCode run failed: {error}',file=sys.stderr);return 2
    args.output.parent.mkdir(parents=True,exist_ok=True);args.raw_log.parent.mkdir(parents=True,exist_ok=True)
    args.raw_log.write_text(result.pop('output_tail'),encoding='utf-8')
    result['raw_log']='raw/'+args.raw_log.name
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if result['status']=='complete' else 1


if __name__=='__main__':raise SystemExit(main())
