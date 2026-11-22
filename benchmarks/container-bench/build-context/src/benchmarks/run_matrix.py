"""Run the four file-scoped harnesses against GPT-6 Luna and local Strata."""
import argparse
import json
import os
from pathlib import Path
import secrets
import sys
import winreg

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.prepare import prepare
from benchmarks.score_task import score
from benchmarks.record_run import record
from benchmarks.strata_responses_bridge import Bridge
from benchmarks import run_lowforge,run_opencode,run_codex,run_claude

TASKS=('py-bugfix','web-ui','dotnet-client','sqlite-app')
TOOLS=('LowForge','OpenCode','Codex','Claude Code')
OUT=ROOT/'benchmarks/results/luna-local-matrix-v1'
BASE=ROOT/'.test-temp/luna-local-matrix-v1'
KEY_ENV='LOWFORGE_MATRIX_GATEWAY_KEY'
LIMITS={'whole_run_timeout_seconds':None,'request_timeout_seconds':600,
        'max_input_tokens':16000,'max_output_tokens':8192,
        'max_model_requests':12,'max_tool_calls':12,'max_steps':6}

def user_env(name):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,r'Environment') as key:
        return winreg.QueryValueEx(key,name)[0]

def provider(model_name):
    if model_name=='gpt-6-luna':
        local=json.loads((ROOT/'.test-temp/oauth-gateway-private/client.json').read_text())
        return local['url'],local['key'],'low'
    return 'http://26.253.183.85:47832/v1',user_env('LOWFORGE_STRATA_KEY'),''

def run_one(tool,task,model_name,lowforge_resource_profile='balanced',lowforge_skip_planner=False,
            lowforge_structured_output=False):
    label='gpt-6-luna' if model_name=='gpt-6-luna' else 'swift-iq2_xs'
    # The currently connected Strata instance accepts a 1,024-token completion
    # budget but rejects larger values.
    max_output_tokens=1024 if model_name=='swift-iq2_xs' else LIMITS['max_output_tokens']
    slug='claude' if tool=='Claude Code' else tool.lower()
    tag=f'{label}-{slug}-{task}'
    workspace=BASE/label/slug/task
    paths={name:OUT/(tag+'-'+name+'.json') for name in ('run','acceptance','result')}
    raw=OUT/'raw'/(tag+'.log')
    if paths['result'].exists():
        print('RESUME '+tag,flush=True);return
    if not workspace.exists():prepare(task,workspace)
    upstream,upstream_key,effort=provider(model_name)
    model=label
    if tool=='OpenCode':model='matrix/'+label
    budget_key=secrets.token_urlsafe(24)
    os.environ[KEY_ENV]=budget_key
    bridge=Bridge(upstream,upstream_key,timeout=LIMITS['request_timeout_seconds'],
        max_output_tokens=max_output_tokens,model=label,
        max_input_tokens=LIMITS['max_input_tokens'],max_requests=LIMITS['max_model_requests'],
        max_tool_calls=LIMITS['max_tool_calls'],max_steps=LIMITS['max_steps'],
        lowforge_actions=(tool=='LowForge'),reasoning_effort=effort,client_key=budget_key)
    try:
        if tool=='LowForge':
            result=run_lowforge.run(task,workspace,bridge.url,model,timeout=LIMITS['request_timeout_seconds'],
                max_calls=12,max_steps=6,key_env=KEY_ENV,max_input_tokens=16000,max_output_tokens=max_output_tokens,
                run_timeout=LIMITS['whole_run_timeout_seconds'],resource_profile=lowforge_resource_profile,
                planner=not lowforge_skip_planner,structured_output=lowforge_structured_output)
        elif tool=='OpenCode':
            result=run_opencode.run(task,workspace,model,timeout=LIMITS['whole_run_timeout_seconds'],base_url=bridge.url,key_env=KEY_ENV,
                max_input_tokens=16000,max_output_tokens=max_output_tokens,max_steps=6)
        elif tool=='Codex':
            result=run_codex.run(task,workspace,model,timeout=LIMITS['whole_run_timeout_seconds'],base_url=bridge.url,
                instructions_file=ROOT/'.test-temp/codex-strata-instructions.txt',context_window=24576,
                profile='lowforge-benchmark',minimal_tools=True,isolated_home=True,key_env=KEY_ENV,
                approve_for_me=False)
        else:
            result=run_claude.run(task,workspace,model,bridge.url.removesuffix('/v1'),KEY_ENV,
                timeout=LIMITS['whole_run_timeout_seconds'],max_steps=6,
                request_timeout=LIMITS['request_timeout_seconds'])
        result['model']=model_name
        result['reasoning_effort']=effort or 'provider-default (Strata server configuration)'
        result['protocol_gateway']='temporary loopback budget bridge'
        result['timeout_seconds']=LIMITS['whole_run_timeout_seconds']
        result['request_timeout_seconds']=LIMITS['request_timeout_seconds']
        result['timeout_scope']='none'
        result['max_input_tokens']=LIMITS['max_input_tokens']
        result['max_output_tokens']=max_output_tokens
        result['max_model_requests']=LIMITS['max_model_requests']
        result['max_tool_calls']=LIMITS['max_tool_calls']
        result['max_steps']=LIMITS['max_steps']
        result['bridge_usage']=dict(bridge.usage)
        result['input_tokens']=bridge.usage['input_tokens']
        result['output_tokens']=bridge.usage['output_tokens']
        result['raw_log']='raw/'+raw.name
        result['upstream_model_ids_requested']=list(dict.fromkeys(bridge.models_requested))
        raw.parent.mkdir(parents=True,exist_ok=True)
        text=result.pop('output_tail','')
        for secret in (budget_key,upstream_key):
            if secret:text=text.replace(secret,'[REDACTED]')
        raw.write_text(text,encoding='utf-8')
        paths['run'].write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        acceptance=score(task,workspace)
        paths['acceptance'].write_text(json.dumps(acceptance,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        combined=record(paths['run'],paths['acceptance'],paths['result'])
        combined['reasoning_effort']=result['reasoning_effort']
        combined['budget'].update(LIMITS)
        combined['budget']['max_output_tokens']=max_output_tokens
        combined['budget']['timeout_scope']='none'
        combined['gateway_usage']=dict(bridge.usage)
        paths['result'].write_text(json.dumps(combined,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(f"SCORED {tag}: run={result['status']} acceptance={acceptance['passed']} duration={result['duration_seconds']}s requests={bridge.usage['requests']}",flush=True)
    except Exception as error:
        failure={'schema_version':1,'tool':tool,'tool_version':'unknown','task_id':task,
                 'model':model_name,'reasoning_effort':effort or 'provider-default (Strata server configuration)',
                 'status':'failed','error':str(error)[:1000],'acceptance_status':'not-scored'}
        paths['run'].write_text(json.dumps(failure,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(f'ERROR {tag}: {type(error).__name__}: {str(error)[:220]}',flush=True)
    finally:
        bridge.close()
        os.environ.pop(KEY_ENV,None)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--models',nargs='+',choices=['gpt-6-luna','swift-iq2_xs'],default=['gpt-6-luna','swift-iq2_xs'])
    parser.add_argument('--tools',nargs='+',choices=TOOLS,default=list(TOOLS))
    parser.add_argument('--tasks',nargs='+',choices=TASKS,default=list(TASKS))
    parser.add_argument('--run-suffix',default='',help='separate a retry from prior infrastructure failures')
    parser.add_argument('--fixture-suffix',default='',help='use a fresh isolated fixture root for this matrix run')
    parser.add_argument('--lowforge-resource-profile',choices=['low','balanced','deep'],default='balanced')
    parser.add_argument('--lowforge-skip-planner',action='store_true',help='skip LowForge separate planning call')
    parser.add_argument('--lowforge-structured-output',action='store_true',
                        help='test provider-enforced JSON Schema on LowForge runs')
    parser.add_argument('--request-timeout',type=int,default=LIMITS['request_timeout_seconds'],
                        help='per-model-request timeout in seconds')
    args=parser.parse_args()
    if args.request_timeout<1:parser.error('--request-timeout must be positive')
    global OUT,BASE
    LIMITS['request_timeout_seconds']=args.request_timeout
    if args.run_suffix:OUT=OUT/args.run_suffix
    if args.fixture_suffix:
        if not all(char.isalnum() or char in '-_' for char in args.fixture_suffix):
            parser.error('--fixture-suffix may contain only letters, numbers, hyphens, and underscores')
        BASE=BASE/args.fixture_suffix
    OUT.mkdir(parents=True,exist_ok=True);BASE.mkdir(parents=True,exist_ok=True)
    for model_name in args.models:
        for tool in args.tools:
            for task in args.tasks:run_one(tool,task,model_name,args.lowforge_resource_profile,
                args.lowforge_skip_planner,args.lowforge_structured_output)
    print('MATRIX RUNS COMPLETE',flush=True)

if __name__=='__main__':main()
