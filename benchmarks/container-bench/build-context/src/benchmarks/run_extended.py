"""Resumable randomized matrix; native protocols, independent acceptance, fresh state."""
import argparse
import base64
import contextlib
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import random
import secrets
import shutil
import socket
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.audit_environment import load_key, save
from benchmarks.extended_fixtures import MODE1, MODE2, UKRAINIAN
from benchmarks.hidden_acceptance import score
from benchmarks.prepare import prepare
from benchmarks.run_lowforge import run as lowforge
from benchmarks.run_opencode import DEFAULT_EXE, provider_config
from benchmarks.strata_responses_bridge import Bridge
from benchmarks.native_responses_bridge import NativeResponsesBridge
from benchmarks.run_luna_pair import coding_gateway_config
from router.checks import kill
from router.providers import request
from router.redaction import redact
from benchmarks.english_context import localize_request
from benchmarks.network_preflight import preflight, archive_interrupted


def native_content_estimate(body,encoder):
    """Count model content, excluding HTTP/API JSON escaping and client metadata."""
    def tokens(value):
        return len(encoder.encode(str(value),disallowed_special=()))
    total=tokens(body.get('instructions',''))
    for item in body.get('input',[]):
        if item.get('type')=='additional_tools':
            total+=tokens(json.dumps(item.get('tools',[]),ensure_ascii=False,separators=(',',':')))
        elif isinstance(item.get('content'),list):
            total+=sum(tokens(part.get('text','')) for part in item['content'] if isinstance(part,dict))
        elif isinstance(item.get('content'),str):total+=tokens(item['content'])
        elif 'output' in item:total+=tokens(item['output'])
        elif 'input' in item:total+=tokens(item['input'])
        else:total+=tokens(json.dumps(item,ensure_ascii=False,separators=(',',':')))
    if body.get('tools'):total+=tokens(json.dumps(body['tools'],ensure_ascii=False,separators=(',',':')))
    return total+12*len(body.get('input',[]))


class TokenizedNativeBridge(NativeResponsesBridge):
    """A benchmark estimator, not a claim about the model's exact tokenizer."""
    def estimate_input_tokens(self,body):
        sys.path.insert(0,str(ROOT/'.test-temp/benchmark-runtime'))
        import tiktoken
        os.environ.setdefault('TIKTOKEN_CACHE_DIR',str(ROOT/'.test-temp/tiktoken-cache'))
        encoder=tiktoken.get_encoding('o200k_base')
        return native_content_estimate(body,encoder)


@contextlib.contextmanager
def luna_gateway():
    private=(ROOT/'.test-temp'/('matrix-private-'+secrets.token_hex(8))).resolve()
    private.mkdir(parents=True)
    process=None;handles=[]
    try:
        auth=json.loads((Path.home()/'.codex/auth.json').read_text(encoding='utf-8'))
        tokens=auth.get('tokens') or {};access=tokens.get('access_token','')
        if not access:raise RuntimeError('No saved ChatGPT access session')
        segment=access.split('.')[1]
        claims=json.loads(base64.urlsafe_b64decode(segment+'='*(-len(segment)%4)))
        if claims.get('exp',0)<=time.time():raise RuntimeError('Saved ChatGPT access session expired')
        auth_dir=private/'auth';auth_dir.mkdir()
        copied={k:tokens[k] for k in ('access_token','id_token','account_id') if tokens.get(k)}
        copied['type']='codex'
        copied['expired']=datetime.fromtimestamp(claims['exp'],timezone.utc).isoformat()
        save(auth_dir/'session.json',copied)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        key=secrets.token_urlsafe(32)
        path=private/'config.yaml';save(path,coding_gateway_config(port,auth_dir,key,True))
        handles=[(private/name).open('wb') for name in ('stdout.log','stderr.log')]
        exe=ROOT/'.test-temp/cliproxyapi-runtime/cli-proxy-api.exe'
        process=subprocess.Popen([str(exe),'-config',str(path),'-local-model'],cwd=private,
            env=environment(private),stdout=handles[0],stderr=handles[1],
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        base=f'http://127.0.0.1:{port}/v1'
        for _ in range(60):
            if process.poll() is not None:raise RuntimeError('CLIProxyAPI exited at startup')
            try:request(base,'/models',key,timeout=2);break
            except Exception:time.sleep(.25)
        else:raise RuntimeError('CLIProxyAPI readiness timeout')
        yield base,key
    finally:
        if process:
            process.terminate()
            try:process.wait(10)
            except subprocess.TimeoutExpired:process.kill();process.wait(5)
        for handle in handles:handle.close()
        # Only this invocation's verified private directory is removed.
        if private.is_relative_to((ROOT/'.test-temp').resolve()):shutil.rmtree(private,ignore_errors=True)


def environment(home):
    home=Path(home).resolve()
    # Start from a small Windows runtime allowlist. Copying os.environ would
    # expose provider credentials, proxy settings and user-specific app config
    # to the benchmark agent process.
    allowed={'PATH','SYSTEMROOT','WINDIR','COMSPEC','PATHEXT','SYSTEMDRIVE'}
    env={name:value for name,value in os.environ.items() if name.upper() in allowed}
    temp=home/'temp';appdata=home/'appdata'
    isolated={'HOME':home,'USERPROFILE':home,'CODEX_HOME':home/'codex',
        'XDG_CONFIG_HOME':home/'config','XDG_DATA_HOME':home/'data',
        'XDG_CACHE_HOME':home/'cache','XDG_STATE_HOME':home/'state',
        'APPDATA':appdata/'roaming','LOCALAPPDATA':appdata/'local',
        'TEMP':temp,'TMP':temp,'USERNAME':'LowForgeBenchmark'}
    for name,value in isolated.items():
        env[name]=str(value)
        Path(value).mkdir(parents=True,exist_ok=True)
    drive,tail=os.path.splitdrive(str(home))
    if drive:
        env['HOMEDRIVE']=drive
        env['HOMEPATH']=tail or os.sep
    env.update(LANG='en_US.UTF-8',LC_ALL='C',LANGUAGE='en',PYTHONIOENCODING='utf-8',
               DOTNET_CLI_UI_LANGUAGE='en',NO_COLOR='1',GIT_TERMINAL_PROMPT='0')
    return env


def external(tool,task,work,prompt,bridge,key,home,timeout,input_cap,output_cap,steps,model):
    env=environment(home);env['LOWFORGE_MATRIX_KEY']=key
    env['OPENAI_API_KEY']=key
    if tool=='OpenCode':
        config=provider_config('matrix/'+model,bridge.url,'{env:LOWFORGE_MATRIX_KEY}',input_cap,output_cap,steps)
        if task in MODE2:config['permission']['bash']='allow'
        save(home/'opencode.json',config)
        env['OPENCODE_CONFIG']=str(home/'opencode.json')
        env['OPENCODE_PERMISSION']=json.dumps(config['permission'])
        env.pop('OPENCODE_CONFIG_CONTENT',None)
        command=[str(DEFAULT_EXE),'run','--standalone','--auto','--format','json','--model','matrix/'+model,prompt]
        stdin=None
    elif tool=='Codex':
        # Retain the installed CLI's own instructions/tools. Do not silently replace its system prompt.
        command=[shutil.which('codex'),'exec','--json','--ephemeral','--skip-git-repo-check',
            '--sandbox','workspace-write','--cd',str(work),'--model',model,
            '-c','approval_policy="never"','-c','model_provider="matrix"',
            '-c','model_providers.matrix.name="Benchmark"',
            '-c',f'model_providers.matrix.base_url={json.dumps(bridge.url)}',
            '-c','model_providers.matrix.env_key="LOWFORGE_MATRIX_KEY"',
            '-c','model_providers.matrix.wire_api="responses"',
            '-c',f'model_context_window={input_cap}',
            '-c','model_providers.matrix.request_max_retries=0',
            '-c','model_providers.matrix.stream_max_retries=0','--disable','apps','--disable','multi_agent']
        if 'luna' in model:command+=['-c','model_reasoning_effort="low"']
        if env.get('LOWFORGE_CODEX_PROFILE')=='no-review-no-sandbox':
            position=command.index('--sandbox');command[position+1]='danger-full-access'
        elif env.get('LOWFORGE_CODEX_AUTO_REVIEW','1')=='1':
            position=command.index('--sandbox');del command[position:position+2]
            position=command.index('approval_policy="never"');del command[position-1:position+1]
            command.append('--approve-for-me')
        command+=['-'];stdin=prompt
    elif tool=='Pi':
        agent=home/'pi';agent.mkdir(parents=True,exist_ok=True)
        env['PI_CODING_AGENT_DIR']=str(agent)
        save(agent/'models.json',{'providers':{'matrix':{'baseUrl':bridge.url,
            'api':'openai-completions','apiKey':'$LOWFORGE_MATRIX_KEY','models':[{
                'id':model,'name':model,'reasoning':'luna' in model,'input':['text'],
                'contextWindow':input_cap,'maxTokens':output_cap,
                'cost':{'input':0,'output':0,'cacheRead':0,'cacheWrite':0}}]}}})
        cli=ROOT/'.test-temp/pi-runtime/node_modules/@earendil-works/pi-coding-agent/dist/cli.js'
        command=['node',str(cli),'--provider','matrix','--model',model,'--print',
            '--mode','json','--no-session','--no-mcp','--exclude-tools','ask_question',
            '--thinking','low' if 'luna' in model else 'off',prompt]
        stdin=None
    elif tool=='Aider':
        env['OPENAI_API_BASE']=bridge.url
        # Do not let a user-level Aider GUI/browser setting open a visible
        # browser during unattended benchmark runs.
        env['AIDER_GUI']='0'
        path=home/'prompt.txt';path.write_text(prompt,encoding='utf-8')
        command=[shutil.which('aider'),'--model','openai/'+model,'--openai-api-base',bridge.url,
            '--yes-always','--no-git','--no-auto-commits','--no-check-update','--no-show-model-warnings',
            '--no-show-release-notes',
            '--no-browser','--no-stream','--edit-format','whole','--map-tokens','1024','--message-file',str(path)]
        if 'luna' in model:command+=['--reasoning-effort','low']
        # Supply existing editable source, without task.md or hidden tests.
        command += [p.relative_to(work).as_posix() for p in sorted(work.rglob('*'))
            if p.is_file() and p.suffix in ('.py','.js','.html','.css','.cs') and 'tests' not in p.parts]
        stdin=None
    else:raise ValueError('Unknown harness')
    started=time.monotonic()
    process=subprocess.Popen(command,env=env,cwd=work,stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',
        start_new_session=os.name!='nt')
    try:
        log,_=process.communicate(stdin,timeout=timeout)
        status='complete' if process.returncode==0 else 'failed'
    except subprocess.TimeoutExpired:
        kill(process);log,_=process.communicate();status='timeout'
    return {'status':status,'exit_code':process.returncode,'duration_seconds':round(time.monotonic()-started,3),
            'output_tail':log,'command':command,'permissions':('danger-full-access, approval_policy=never, no reviewer' if env.get('LOWFORGE_CODEX_PROFILE')=='no-review-no-sandbox' else 'workspace-write, automatic review') if tool=='Codex' else
                'isolated fixture directory; no permission questions'}


def snapshot(work):
    return {p.relative_to(work).as_posix():p.read_bytes() for p in work.rglob('*') if p.is_file()
        and not any(part in ('__pycache__','.git','bin','obj','node_modules') for part in p.relative_to(work).parts)}


def changes(before,after):
    result=[]
    for name in sorted(before.keys()|after.keys()):
        old=before.get(name,b'');new=after.get(name,b'')
        if old==new:continue
        diff=list(difflib.ndiff(old.decode(errors='replace').splitlines(),new.decode(errors='replace').splitlines()))
        result.append({'path':name,'added_lines':sum(s.startswith('+ ') for s in diff),
                       'removed_lines':sum(s.startswith('- ') for s in diff)})
    return result


def one(tool,model,task,round_,language,base,key,output,timeout=600,compaction=True,input_cap=16000):
    slug=f'{model}-{task}-{tool.lower()}-{language}-{round_}'+('' if compaction else '-uncompacted')
    if input_cap!=16000:slug+=f'-input{input_cap}'
    target=output/slug
    if (target/'result.json').exists():return json.loads((target/'result.json').read_text(encoding='utf-8'))
    archive_interrupted(target,output)
    target.mkdir(parents=True,exist_ok=True)
    work=ROOT/'.test-temp'/output.name/slug/'workspace'
    archive_interrupted(work.parent,ROOT/'.test-temp')
    prepared=prepare(task,work)
    if language=='uk':(work/'task.md').write_text(UKRAINIAN[task]+'\n',encoding='utf-8')
    prompt=(work/'task.md').read_text(encoding='utf-8')
    before=snapshot(work)
    output_cap=4096 if model=='swift-iq2_xs' else 8192
    steps=30 if task in MODE2 else 12
    requests=40 if task in MODE2 else 24
    total_token_cap=240000 if task in MODE2 else 120000
    client_key=secrets.token_urlsafe(24);os.environ['LOWFORGE_MATRIX_KEY']=client_key
    wire=[];total_tokens=0
    def transport(base,route,key,body,timeout,**kwargs):
        nonlocal total_tokens
        if total_tokens>=total_token_cap:raise ValueError('Cumulative token budget exceeded')
        body=dict(body)
        if tool=='LowForge':body=localize_request(body)
        if model=='swift-iq2_xs':body['temperature']=0.2
        body['parallel_tool_calls']=False
        row={'route':route,'request':body,'started_at':datetime.now(timezone.utc).isoformat()}
        wire.append(row)
        metric=kwargs.pop('telemetry',{});started=time.monotonic()
        try:
            kwargs.pop('allow_insecure_http',None)
            kwargs.setdefault('idle_timeout',300)
            response=request(base,route,key,body,timeout,telemetry=metric,allow_insecure_http=True,**kwargs)
            row['response']=response
            usage=response.get('usage') or {}
            total_tokens+=usage.get('total_tokens',0)
            return response
        except Exception as error:
            row['error']=str(error).replace(key,'[KEY]')
            raise
        finally:
            row['seconds']=round(time.monotonic()-started,4);row['telemetry']=metric
            save(target/'wire.json',wire)
    transport.stream_events=True
    cls=TokenizedNativeBridge if tool=='Codex' else Bridge
    bridge=cls(base,key,timeout=timeout,max_output_tokens=output_cap,model=model,
        max_input_tokens=input_cap,max_requests=requests,max_tool_calls=120,max_steps=steps,
        lowforge_actions=tool=='LowForge',reasoning_effort='low' if 'luna' in model else 'none',
        client_key=client_key,capture_dir=target/'capture',upstream_stream=True,
        parallel_tool_calls=False,transport=transport)
    try:
        network=preflight(base,key,bridge,target/'preflight.json')
    except Exception:
        bridge.close()
        raise
    started=time.monotonic()
    try:
        if tool=='LowForge':
            result=lowforge(task,work,bridge.url,model,timeout=timeout,max_calls=requests,max_steps=steps,
                key_env='LOWFORGE_MATRIX_KEY',max_input_tokens=input_cap,max_output_tokens=output_cap,
                run_timeout=timeout,resource_profile='low',planner=False,
                model_options={'stream':True,'idle_timeout':300,
                    'reasoning_effort':'low' if 'luna' in model else 'none',
                    'response_protocol':os.environ.get('LOWFORGE_RESPONSE_PROTOCOL','text'),
                    **({'auto_compact':False} if not compaction else {})},
                editable_test_files=['test_names.py'] if task=='add-parameter' and os.environ.get('LOWFORGE_ALLOW_AUTHORED_TESTS')=='1' else
                                    ['test_authored.py'] if task.startswith('holdout-') else [])
        else:
            result=external(tool,task,work,prompt,bridge,client_key,work.parent/'home',timeout,
                input_cap,output_cap,steps,model)
    except Exception as error:
        result={'status':'error','error':str(error).replace(key,'[KEY]'),
                'duration_seconds':round(time.monotonic()-started,3)}
    finally:bridge.close()
    log=result.pop('output_tail','')
    for secret in (key,client_key):
        if secret:log=log.replace(secret,'[KEY]')
    (target/'harness.log').write_text(redact(log),encoding='utf-8')
    result.update(network_preflight=network,attempt_id=str(time.time_ns()),
        scorer_sha256=hashlib.sha256((ROOT/'benchmarks/hidden_acceptance.py').read_bytes()).hexdigest(),
        tool=tool,model=model,task_id=task,mode=2 if task in MODE2 else 1,
        round=round_,language=language,prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
        fixture_sha256=prepared['fixture_sha256'],bridge_usage=bridge.usage,
        route=base,protocol='Responses (native)' if tool=='Codex' else 'Chat Completions',
        budgets={'time_seconds':timeout,'input_per_call':input_cap,'output_per_call':output_cap,
                 'requests':requests,'steps':steps,'tool_calls':120,'total_tokens':total_token_cap},
        changed=changes(before,snapshot(work)),human_interventions=0,compaction=compaction,
        harness_log='harness.log',wire_requests=len(wire))
    result['model_settings']={'reasoning_effort':'low' if 'luna' in model else 'none',
        'temperature':None if 'luna' in model else 0.2,'parallel_tool_calls':False,
        'english_host_metadata':tool=='LowForge','host_localization_revision':2 if tool=='LowForge' else None}
    result['phase']='context-pressure' if input_cap!=16000 else 'language' if language=='uk' else 'main'
    result['acceptance_result']=score(task,work,target/'acceptance')
    result['acceptance']=result['acceptance_result']['acceptance']
    # usage zero is not evidence of zero consumption when a request failed.
    result['usage_complete']=all('error' not in item for item in wire)
    save(target/'result.json',result)
    print('RESULT',slug,result['status'],round(result['acceptance'],3),result['duration_seconds'],flush=True)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--models',nargs='+',default=['gpt-6-luna','swift-iq2_xs'])
    p.add_argument('--tools',nargs='+',default=['LowForge','OpenCode','Codex','Aider'])
    p.add_argument('--tasks',nargs='+',default=list(MODE1+MODE2))
    p.add_argument('--rounds',type=int,default=3)
    p.add_argument('--timeout',type=int,default=600)
    p.add_argument('--seed',type=int,default=20261021)
    p.add_argument('--language',choices=['en','uk'],default='en')
    p.add_argument('--no-compaction',action='store_true')
    p.add_argument('--input-cap',type=int,default=16000)
    p.add_argument('--hard-rounds',type=int,default=0,help='extra repetitions for the 100+ file task')
    p.add_argument('--language-check',action='store_true',help='append one Ukrainian run of four tasks per harness/model')
    p.add_argument('--compaction-check',action='store_true',help='append a 4000-input-token pressure A/B for LowForge')
    args=p.parse_args();output=args.output.resolve();output.mkdir(parents=True,exist_ok=True)
    os.environ.update(LANG='en_US.UTF-8',LC_ALL='C',LANGUAGE='en',PYTHONIOENCODING='utf-8',
                      DOTNET_CLI_UI_LANGUAGE='en')
    maximum=max(args.rounds,args.hard_rounds)
    jobs=[{'tool':tool,'model':model,'task':task,'round_':round_,'language':args.language}
        for round_ in range(1,maximum+1) for model in args.models for tool in args.tools for task in args.tasks
        if round_<=args.rounds or task=='large-function']
    rng=random.Random(args.seed)
    # Complete the first round for every combination before adding repetitions.
    schedule=[]
    for round_ in range(1,maximum+1):
        group=[job for job in jobs if job['round_']==round_];rng.shuffle(group);schedule+=group
    if args.language_check:
        language=[{'tool':tool,'model':model,'task':task,'round_':1,'language':'uk'}
            for model in args.models for tool in args.tools for task in UKRAINIAN]
        rng.shuffle(language);schedule+=language
    if args.compaction_check:
        schedule += [{'tool':'LowForge','model':model,'task':'autonomous-auth','round_':1,
                      'language':'en','input_cap':4000,'compaction':enabled}
            for model in args.models for enabled in (False,True)]
    save(output/'schedule.json',{'seed':args.seed,'jobs':schedule})
    results=[]
    with contextlib.ExitStack() as stack:
        routes={}
        if 'swift-iq2_xs' in args.models:
            key=load_key()
            if not key:raise RuntimeError('LOWFORGE_STRATA_KEY is unavailable')
            routes['swift-iq2_xs']=('http://127.0.0.1:47831/v1',key)
        if 'gpt-6-luna' in args.models:
            routes['gpt-6-luna']=stack.enter_context(luna_gateway())
        for job in schedule:
            print('START',json.dumps(job),flush=True)
            settings={'compaction':not args.no_compaction,'input_cap':args.input_cap,**job}
            row=one(**settings,base=routes[job['model']][0],key=routes[job['model']][1],
                output=output,timeout=args.timeout)
            results.append(row)
            save(output/'summary.json',results)
            if any('rate_limit' in str(item).lower() or 'usage_limit' in str(item).lower()
                   for item in row.get('bridge_usage',{}).get('request_timings',[])):
                raise RuntimeError('Provider quota reached; schedule is resumable')


if __name__=='__main__':main()
