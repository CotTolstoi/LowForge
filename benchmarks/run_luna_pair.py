"""Matched LowForge/OpenCode runs using the user's authorized temporary ChatGPT session copy."""
import argparse
import base64
from datetime import datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.prepare import prepare
from benchmarks.run_lowforge import run as lowforge
from benchmarks.run_opencode import run as opencode
from benchmarks.score_task import score
from benchmarks.strata_responses_bridge import Bridge
from benchmarks.safe_environment import environment as safe_environment
from router.providers import request


def coding_gateway_config(port, auth_dir, key, disable_images=True):
    config={'config-version':8,'server':{'host':'127.0.0.1','port':port},
        'access':{'api-keys':[key]},'oauth':{'auth-dir':str(auth_dir)},
        'management':{'secret-key':'','allow-remote':False,'disable-control-panel':True,
                      'disable-auto-update-panel':True},
        'routing':{'retry':{'request-retry':0,'max-retry-interval':0,'max-retry-credentials':1}},
        'observability':{'logs':{'debug':False,'request-log':False,'logging-to-file':False},
                         'usage':{'usage-statistics-enabled':False}}}
    if disable_images:config['multimedia']={'disable-image-generation':'chat'}
    return config


def run_pair(rounds=3, phase='after', replay_body=None, replay_variants=None, disable_images=False,
             task_ids=('py-bugfix','web-ui','dotnet-client','sqlite-app')):
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    output=ROOT/'benchmarks/results'/('luna-diagnostic-'+phase+'-'+stamp)
    output.mkdir(parents=True,exist_ok=False)
    sources=('router/providers.py','router/engine.py','router/streaming.py','router/telemetry.py',
             'router/schemas.py','benchmarks/strata_responses_bridge.py','benchmarks/run_lowforge.py',
             'benchmarks/run_opencode.py','benchmarks/run_luna_pair.py')
    (output/'source-sha256.json').write_text(json.dumps({name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
        for name in sources if (ROOT/name).exists()},indent=2)+'\n',encoding='utf-8')
    temp_root=(ROOT/'.test-temp').resolve()
    private=temp_root/('luna-pair-private-'+secrets.token_hex(6))
    private.mkdir(parents=True,exist_ok=False)
    auth_dir=private/'auth';auth_dir.mkdir()
    gateway=None;handles=[];summary={'model':'gpt-6-luna','reasoning_effort':'low',
        'tasks':list(task_ids),'phase':phase,'runs':[],
        'disable_image_injection':disable_images or phase=='after',
        'limits':{'input_tokens':16000,'output_tokens':8192,'requests':12,
                  'tool_calls':12,'tool_steps':6,'request_timeout_seconds':240,'whole_run_timeout':None}}
    gateway_key=secrets.token_urlsafe(32)
    try:
        auth=json.loads((Path.home()/'.codex/auth.json').read_text(encoding='utf-8'))
        tokens=auth.get('tokens') or {}
        access=tokens.get('access_token','')
        if not access:raise RuntimeError('No saved ChatGPT access session is available')
        parts=access.split('.')
        claims=json.loads(base64.urlsafe_b64decode(parts[1]+'='*(-len(parts[1])%4))) if len(parts)==3 else {}
        expiry=claims.get('exp')
        if expiry and expiry<=time.time():raise RuntimeError('ChatGPT access session expired; renew login in the official app')
        copied={k:tokens[k] for k in ('access_token','id_token','account_id') if tokens.get(k)}
        copied['type']='codex'
        if expiry:copied['expired']=datetime.fromtimestamp(expiry,timezone.utc).isoformat()
        # The session owner authorized this temporary copy. Never copy the refresh token.
        (auth_dir/'session.json').write_text(json.dumps(copied),encoding='utf-8')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
        config=coding_gateway_config(port,auth_dir,gateway_key,disable_images or phase=='after')
        config_file=private/'config.yaml';config_file.write_text(json.dumps(config),encoding='utf-8')
        handles=[(private/name).open('wb') for name in ('stdout.log','stderr.log')]
        executable=ROOT/'.test-temp/cliproxyapi-runtime/cli-proxy-api.exe'
        gateway=subprocess.Popen([str(executable),'-config',str(config_file),'-local-model'],
            cwd=private,env=safe_environment(private),stdout=handles[0],stderr=handles[1],
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        url=f'http://127.0.0.1:{port}/v1'
        readiness_error='no response'
        for _ in range(40):
            if gateway.poll() is not None:raise RuntimeError('Temporary ChatGPT gateway exited during startup')
            try:
                catalog=request(url,'/models',gateway_key,timeout=2)
                break
            except Exception as error:
                readiness_error=str(error).replace(gateway_key,'[REDACTED]')
                time.sleep(.25)
        else:raise RuntimeError('Temporary ChatGPT gateway did not become ready: '+readiness_error[:500])
        ids=[item.get('id') for item in catalog.get('data',[])]
        print('GATEWAY_READY requested model advertised:', 'gpt-6-luna' in ids,flush=True)
        probe=request(url,'/chat/completions',gateway_key,{'model':'gpt-6-luna',
            'reasoning_effort':'low','max_tokens':128,'stream':False,
            'messages':[{'role':'user','content':'Reply with exactly READY.'}]},timeout=60)
        print('MODEL_READY returned model:',probe.get('model','not provided'),flush=True)
        summary['probe_server_model']=probe.get('model')
        if replay_body:
            source=Path(replay_body).resolve()
            payload=json.loads(source.read_text(encoding='utf-8'))
            summary['replay_source']=str(source)
            summary['replays']=[]
            variants=[('as-is',{}),('stream',{'stream':True}),
                      ('stream-capped',{'stream':True,'max_tokens':2048}),
                      ('stream-lower-reasoning',{'stream':True,'max_tokens':2048,'reasoning_effort':'none'})]
            if replay_variants:variants=[pair for pair in variants if pair[0] in replay_variants]
            for label,changes in variants:
                bridge=Bridge(url,gateway_key,timeout=240,max_output_tokens=8192,model='gpt-6-luna',
                    max_input_tokens=16000,upstream_stream=None,capture_dir=output/label)
                print('REPLAY',label,flush=True)
                try:
                    result=bridge.complete_chat({**payload,**changes})
                    row={'variant':label,'status':'ok','finish_reason':result['choices'][0].get('finish_reason')}
                except Exception as error:
                    row={'variant':label,'status':'error','error':bridge._safe_error(error),'error_kind':getattr(error,'kind',None)}
                finally:
                    row['metrics']=bridge.usage['request_timings']
                    summary['replays'].append(row)
                    (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
                    print('REPLAY_RESULT',json.dumps(row),flush=True)
                    bridge.close()
            return summary
        for task_id in task_ids:
          for round_ in range(1,rounds+1):
            order=('LowForge','OpenCode') if round_%2 else ('OpenCode','LowForge')
            for tool in order:
                slug=f'{task_id}-round-{round_}-{tool.lower()}'
                workspace=temp_root/output.name/slug
                prepared=prepare(task_id,workspace)
                client_key=secrets.token_urlsafe(24)
                env_name='LOWFORGE_LUNA_PAIR_KEY'
                os.environ[env_name]=client_key
                observed=[]
                bridge=Bridge(url,gateway_key,timeout=240,max_output_tokens=8192,model='gpt-6-luna',
                    max_input_tokens=16000,max_requests=12,max_tool_calls=12,max_steps=6,
                    lowforge_actions=tool=='LowForge',reasoning_effort='low',client_key=client_key,
                    capture_dir=output/slug,upstream_stream=phase=='after',
                    parallel_tool_calls=False if phase=='after' else None)
                print('START',slug,flush=True)
                try:
                    if tool=='LowForge':
                        result=lowforge(task_id,workspace,bridge.url,'gpt-6-luna',timeout=240,
                            max_calls=12,max_steps=6,key_env=env_name,max_input_tokens=16000,
                            max_output_tokens=8192,resource_profile='low',planner=False,structured_output=False,
                            model_options={'stream':phase=='after'})
                    else:
                        result=opencode(task_id,workspace,'matrix/gpt-6-luna',timeout=None,
                            base_url=bridge.url,key_env=env_name,max_input_tokens=16000,
                            max_output_tokens=8192,max_steps=6)
                    result.update(round=round_,reasoning_effort='low',model='gpt-6-luna',
                        server_models=list(dict.fromkeys(item['server_model'] for item in bridge.usage['request_timings'] if item.get('server_model'))),
                        bridge_usage=dict(bridge.usage),
                        fixture_sha256=prepared['fixture_sha256'],acceptance=score(task_id,workspace))
                    result['input_tokens']=bridge.usage['input_tokens'];result['output_tokens']=bridge.usage['output_tokens']
                    failed_requests=sum(item['status']!='ok' for item in bridge.usage['request_timings'])
                    result['token_usage_complete']=failed_requests==0
                    result['reported_input_tokens']=result['input_tokens']
                    result['reported_output_tokens']=result['output_tokens']
                    if failed_requests:
                        result['input_tokens']=None;result['output_tokens']=None
                        result['usage_note']='Failed upstream usage was not returned; total token consumption is unknown.'
                    raw=result.pop('output_tail','')
                    for credential in (gateway_key,client_key,access,tokens.get('id_token','')):
                        if credential:raw=raw.replace(credential,'[REDACTED]')
                    (output/(slug+'.log')).write_text(raw,encoding='utf-8')
                    result['raw_log']=slug+'.log'
                    (output/(slug+'.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
                    row={k:result.get(k) for k in ('tool','round','duration_seconds','status','input_tokens','output_tokens','server_models')}
                    row['task']=task_id
                    timings=bridge.usage['request_timings']
                    row['reasoning_tokens']=sum(item.get('reasoning_tokens') or 0 for item in timings)
                    row['cached_input_tokens']=sum(item.get('cached_input_tokens') or 0 for item in timings)
                    row.update(acceptance_passed=result['acceptance']['passed'],tests_unchanged=result['acceptance']['tests_unchanged'],
                               requests=bridge.usage['requests'],result_file=slug+'.json',
                               token_usage_complete=result['token_usage_complete'],failed_upstream_requests=failed_requests)
                    summary['runs'].append(row)
                    (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
                    print('RESULT',json.dumps(row,ensure_ascii=True),flush=True)
                finally:
                    bridge.close();os.environ.pop(env_name,None)
        summary['medians_seconds_by_task']={task:{tool:statistics.median(r['duration_seconds'] for r in summary['runs'] if r['task']==task and r['tool']==tool) for tool in ('LowForge','OpenCode')} for task in task_ids}
        summary['medians_seconds_overall']={tool:statistics.median(r['duration_seconds'] for r in summary['runs'] if r['tool']==tool) for tool in ('LowForge','OpenCode')}
    except Exception as error:
        summary['error_type']=type(error).__name__
        # Only explicit safe startup errors; never persist raw OAuth/server output.
        summary['error']=str(error) if isinstance(error,RuntimeError) else 'See error type; sensitive details omitted.'
        raise
    finally:
        if gateway:
            gateway.terminate()
            try:gateway.wait(timeout=10)
            except subprocess.TimeoutExpired:gateway.kill();gateway.wait(timeout=10)
        for handle in handles:handle.close()
        if handles and output.exists():
            for source,name in zip((private/'stdout.log',private/'stderr.log'),('gateway-stdout.log','gateway-stderr.log')):
                if source.exists():
                    content=source.read_text(encoding='utf-8',errors='replace')
                    for credential in (gateway_key,locals().get('client_key',''),locals().get('access',''),locals().get('tokens',{}).get('id_token','')):
                        if credential:content=content.replace(credential,'[REDACTED]')
                    (output/name).write_text(content,encoding='utf-8')
        # Only remove the private directory created by this invocation under the workspace.
        resolved=private.resolve()
        if resolved.is_relative_to(temp_root) and resolved!=temp_root and private.name.startswith('luna-pair-private-'):
            shutil.rmtree(resolved)
        summary['temporary_credentials_removed']=not private.exists()
        (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print('SUMMARY',output/'summary.json','credentials_removed',summary['temporary_credentials_removed'],flush=True)
    return summary


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rounds',type=int,default=3,choices=(1,2,3))
    parser.add_argument('--phase',default='after',choices=('baseline','after'))
    parser.add_argument('--replay-body',type=Path)
    parser.add_argument('--replay-variants',nargs='+',choices=('as-is','stream','stream-capped','stream-lower-reasoning'))
    parser.add_argument('--disable-images',action='store_true')
    parser.add_argument('--tasks',nargs='+',default=('py-bugfix','web-ui','dotnet-client','sqlite-app'))
    args=parser.parse_args()
    run_pair(args.rounds,args.phase,args.replay_body,args.replay_variants,args.disable_images,args.tasks)
