"""Run the preregistered 8-task x 3-repeat readiness trial (old suite only)."""
from __future__ import annotations

import difflib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

HERE=Path(__file__).resolve().parent
REPO=HERE.parent
WORKSPACE=REPO.parent
HOLDOUT=WORKSPACE/'benchmarks'/'holdout-20261022-v2'
BENCH=WORKSPACE/'benchmarks'/'container-bench'
ARMS={
    'baseline':{'image':'lowforge-agent:v1.2.0-bench-restored','fast_path':False},
    'v1.3.3':{'image':'lowforge-agent:v1.3.3-bench','fast_path':False},
    'fast_path':{'image':'lowforge-agent:v1.3.3-bench','fast_path':True},
}
TASKS=('slugify','parse_duration','unique_ordered','parse_bool',
       'reading_list','inventory_api','file_catalog','hash_manifest')
REPEATS=3
MAX_LOG=1_000_000
SEED=202610241337


def import_helper_module():
    path=HERE/'results'/'v13-preflight'/'diagnose_v131_old_pairs.py'
    spec=importlib.util.spec_from_file_location('v131_diag_helpers',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def sha256(path:Path)->str:return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_diff(before:Path,after:Path)->str:
    old={p.relative_to(before).as_posix():p for p in before.rglob('*') if p.is_file()}
    new={p.relative_to(after).as_posix():p for p in after.rglob('*') if p.is_file()}
    chunks=[]
    for name in sorted(set(old)|set(new)):
        a=old.get(name);b=new.get(name)
        a_lines=a.read_text(encoding='utf-8',errors='replace').splitlines(keepends=True) if a else []
        b_lines=b.read_text(encoding='utf-8',errors='replace').splitlines(keepends=True) if b else []
        chunks.extend(difflib.unified_diff(a_lines,b_lines,fromfile='fixture/'+name if a else '/dev/null',
                     tofile='candidate/'+name if b else '/dev/null'))
    return ''.join(chunks)


def main()->int:
    helper=import_helper_module()
    scorer_helpers=helper.import_smoke_helpers()
    verified=subprocess.run([sys.executable,str(HOLDOUT/'verify_manifest.py')],
        capture_output=True,text=True,check=True)
    suite_sha=sha256(HOLDOUT/'manifest.sha256')
    expected=(HOLDOUT/'manifest.sha256').read_text(encoding='ascii').split()[0]
    if sha256(HOLDOUT/'manifest.json')!=expected:raise RuntimeError('old holdout manifest lock mismatch')
    credential,source,env_configured,state_configured,keys_match=helper.get_strata_credential()
    bench_key=secrets.token_urlsafe(32);luna_key=secrets.token_urlsafe(32)
    cli_key=secrets.token_urlsafe(32);secret_values=[credential,bench_key,luna_key,cli_key]
    env_key=os.environ.get('LOWFORGE_STRATA_KEY','')
    if env_key:secret_values.append(env_key)
    run_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-v133-old-readiness'
    output=REPO/'benchmarks'/'results'/'v13-readiness'/run_id
    output.mkdir(parents=True,exist_ok=False)
    tmp_root=WORKSPACE/'.test-temp';tmp_root.mkdir(exist_ok=True)
    work_root=Path(tempfile.mkdtemp(prefix='lowforge-v133-readiness-',dir=tmp_root))
    compose_path=output/'compose.json';compose_data=helper.compose_config()
    base_command=list(compose_data['services']['agent']['command'])
    compose_path.write_text(json.dumps(compose_data,indent=2),encoding='utf-8')
    project='lf-v133-'+secrets.token_hex(4)
    compose=['docker','compose','-p',project,'-f',str(compose_path)]
    env=os.environ.copy()
    env.update({'BENCH_KEY':bench_key,'LOWFORGE_MATRIX_KEY':bench_key,'REAL_KEY':credential,
        'LUNA_BENCH_KEY':luna_key,'CLIPROXY_KEY':cli_key,'CLIPROXY_PORT':'8317',
        'CADDY_FILE':str(BENCH/'Caddyfile').replace('\\','/'),
        'WORK_DIR':str(work_root/'preflight').replace('\\','/'),
        'ARTIFACTS_DIR':str(output/'preflight').replace('\\','/'),
        'AGENT_IMAGE':ARMS['baseline']['image']})
    schedule=[{'task':task,'rep':rep,'arm':arm} for rep in range(1,REPEATS+1)
              for task in TASKS for arm in ARMS]
    random.Random(SEED).shuffle(schedule)
    (output/'schedule.json').write_text(json.dumps({'seed':SEED,'tasks':TASKS,'repeats':REPEATS,
        'arms':list(ARMS),'total_cells':len(schedule),'schedule':schedule},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    image_ids={}
    for arm,config in ARMS.items():
        proc=subprocess.run(['docker','image','inspect','--format','{{.Id}}',config['image']],
                            capture_output=True,text=True,check=True)
        image_ids[config['image']]=proc.stdout.strip()
    source_commit=subprocess.run(['git','-C',str(REPO),'rev-parse','v1.3.3-bench^{commit}'],
        capture_output=True,text=True,check=True).stdout.strip()
    source_tree=subprocess.run(['git','-C',str(REPO),'rev-parse','v1.3.3-bench^{tree}'],
        capture_output=True,text=True,check=True).stdout.strip()
    report={'schema':'v133-old-readiness-v1','run_id':run_id,'seed':SEED,
        'source_commit':source_commit,'source_tree':source_tree,
        'registration_sha256':sha256(REPO/'benchmarks'/'v13-readiness-registration.md'),
        'runner_sha256':sha256(Path(__file__).resolve()),
        'new_suite_used':False,'new_suite_model_calls':0,'old_suite_manifest_sha256':expected,
        'manifest_lock_file_sha256':suite_sha,'manifest_verification':verified.stdout.strip(),
        'model':'swift-iq2_xs','reasoning_effort':None,'budgets':{
            'request_timeout_seconds':240,'max_calls':12,'max_steps':6,'max_input_tokens':16000,
            'max_output_tokens':4096,'whole_run_timeout_seconds':600,'resource_profile':'low',
            'planner':False,'public_check':'{python} -m compileall -q .'},
        'images':image_ids,'scorer_image':helper.SCORER_IMAGE,
        'infrastructure_retry_policy':'rerun the entire matched task/repeat triple once; never rerun a single arm',
        'strata':{'desktop_version':'0.2.2','credential_source':source,
            'environment_key_configured':env_configured,'state_key_configured':state_configured,
            'environment_and_state_keys_match':keys_match,'process_samples':[]},
        'network':'agent internal-only to Caddy proxy; scorer network none','cells':[]}
    secret_values.extend([credential,bench_key,luna_key,cli_key])
    try:
        pre=work_root/'preflight';pre.mkdir();(output/'preflight').mkdir()
        (pre/'task.md').write_text('Internal connectivity readiness probe.\n',encoding='utf-8')
        (pre/'tasks.json').write_text(json.dumps({'tasks':[{'id':'py-bugfix','task_file':'task.md',
            'acceptance_command':'{python} -m compileall -q .'}]}),encoding='utf-8')
        code,_,_=helper.run_checked(compose+['config','--quiet'],env,secret_values,timeout=30)
        if code:raise RuntimeError('Compose validation failed; details withheld')
        code,_,_=helper.run_checked(compose+['up','-d','proxy'],env,secret_values,timeout=120)
        if code:raise RuntimeError('proxy startup failed; details withheld')
        probe="""import json,os,sys,time,urllib.request
u='http://proxy:8080/v1/models';r=urllib.request.Request(u,headers={'Authorization':'Bearer '+os.environ['LOWFORGE_MATRIX_KEY']})
for n in range(6):
 try:
  x=urllib.request.urlopen(r,timeout=8);d=json.loads(x.read());print(json.dumps({'status':x.status,'model_listed':any(z.get('id')=='swift-iq2_xs' for z in d.get('data',[]) if isinstance(z,dict))}));sys.exit(0)
 except Exception as e:
  if n==5:print(json.dumps({'status':None,'error_type':type(e).__name__}));sys.exit(2)
  time.sleep(1)
"""
        code,out,err=helper.run_checked(compose+['run','--rm','--no-deps','--entrypoint',
            '/opt/agent-python/bin/python','agent','-c',probe],env,secret_values,timeout=60)
        if code:raise RuntimeError('model endpoint preflight failed; safe diagnostic withheld')
        probe_result=json.loads(out.strip().splitlines()[-1])
        if probe_result.get('status')!=200 or not probe_result.get('model_listed'):
            raise RuntimeError('model endpoint preflight did not confirm requested model')
        report['strata']['catalog_preflight']=probe_result
        report['strata']['process_samples'].append({'stage':'before-cells',**helper.strata_processes()})
        for index,item in enumerate(schedule,1):
            task,rep,arm=item['task'],item['rep'],item['arm'];config=ARMS[arm]
            fixture=HOLDOUT/'fixtures'/task;prompt=HOLDOUT/'tasks'/(task+'.md')
            cell=output/task/f'rep-{rep}'/arm;cell.mkdir(parents=True,exist_ok=False)
            work=work_root/f'{task}-rep-{rep}-{arm}';shutil.copytree(fixture,work)
            shutil.copyfile(prompt,work/'task.md')
            (work/'tasks.json').write_text(json.dumps({'tasks':[{'id':'py-bugfix','task_file':'task.md',
                'acceptance_command':'{python} -m compileall -q .'}]}),encoding='utf-8')
            cell_env=env.copy();cell_env.update({'AGENT_IMAGE':config['image'],
                'WORK_DIR':str(work).replace('\\','/'),'ARTIFACTS_DIR':str(cell).replace('\\','/')})
            before=helper.strata_processes();data=json.loads(compose_path.read_text(encoding='utf-8'))
            data['services']['agent']['command']=base_command+(['--fast-path'] if config['fast_path'] else [])
            compose_path.write_text(json.dumps(data,indent=2),encoding='utf-8')
            started=time.monotonic()
            code,stdout,stderr=helper.run_checked(compose+['run','--rm','--no-deps','agent'],
                cell_env,secret_values,timeout=720)
            elapsed=round(time.monotonic()-started,3)
            (cell/'compose.stdout.log').write_text(stdout[-MAX_LOG:],encoding='utf-8')
            (cell/'compose.stderr.log').write_text(stderr[-MAX_LOG:],encoding='utf-8')
            result_path=cell/'result.json'
            if not result_path.is_file():
                metrics={'task':task,'rep':rep,'arm':arm,'status':'launch-failed',
                         'failure_class':'infrastructure','before_model_response':True,
                         'compose_exit_code':code,'duration_seconds':elapsed}
                (cell/'summary.json').write_text(json.dumps(metrics,indent=2)+'\n',encoding='utf-8')
                report['cells'].append(metrics);continue
            for path in [result_path,cell/'raw.log',work/'task.md']:
                if path.is_file():
                    text=path.read_text(encoding='utf-8',errors='replace')
                    if any(secret and secret in text for secret in secret_values):
                        raise RuntimeError('secret scan failed; artifact contents suppressed')
            for path in work.rglob('*'):
                if path.is_file():
                    text=path.read_text(encoding='utf-8',errors='replace')
                    if any(secret and secret in text for secret in secret_values):
                        raise RuntimeError('secret scan failed; workspace contents suppressed')
            result=json.loads(result_path.read_text(encoding='utf-8'))
            shutil.copytree(work,cell/'candidate')
            (cell/'candidate.diff').write_text(tree_diff(fixture,work),encoding='utf-8')
            acceptance=scorer_helpers.hidden_score(work,task,cell_env,secret_values)
            scorer_text=json.dumps(acceptance,ensure_ascii=False,indent=2)+'\n'
            if any(secret and secret in scorer_text for secret in secret_values):
                raise RuntimeError('secret scan failed in scorer artifact; contents suppressed')
            (cell/'scorer.json').write_text(scorer_text,encoding='utf-8')
            after=helper.strata_processes()
            metrics={'task':task,'rep':rep,'arm':arm,'image':config['image'],
                'image_id':image_ids[config['image']],'duration_seconds':result.get('duration_seconds',elapsed),
                'status':result.get('status'),'engine_verification_status':result.get('verification_status'),
                'completion_status':result.get('completion_status'),'exit_code':result.get('exit_code'),
                'calls':result.get('calls'),'input_tokens':result.get('input_tokens'),
                'output_tokens':result.get('output_tokens'),'public_check':result.get('check_metrics'),
                'hidden_acceptance':acceptance.get('status'),'hidden_passed':acceptance.get('passed'),
                'compose_exit_code':code,'strata_processes_before':before,
                'strata_processes_after':after,'strata_processes_stable':before==after,
                'candidate_diff_sha256':sha256(cell/'candidate.diff')}
            (cell/'summary.json').write_text(json.dumps(metrics,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            report['cells'].append(metrics)
            report['strata']['process_samples'].append({'stage':f'after-{index}-{task}-r{rep}-{arm}',**after})
            print(json.dumps({'event':'old_readiness_cell','index':index,'total':len(schedule),
                'task':task,'rep':rep,'arm':arm,'seconds':metrics['duration_seconds'],
                'passed':metrics['hidden_passed']},ensure_ascii=False),flush=True)
        (output/'readiness-summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(json.dumps({'event':'readiness_complete','cells':len(report['cells']),
                          'artifact_dir':str(output),'new_suite_used':False}),flush=True)
        return 0
    finally:
        subprocess.run(compose+['down','--remove-orphans'],env=env,capture_output=True,text=True,timeout=120)
        shutil.rmtree(work_root,ignore_errors=True)


if __name__=='__main__':raise SystemExit(main())
