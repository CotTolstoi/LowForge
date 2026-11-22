"""Sequential preregistered protocol experiment; waits for infrastructure recovery."""
import ast
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'benchmarks/results/swift-protocol-experiment-20261021'
RECOVERY=ROOT/'benchmarks/results/matrix-swift-infra-recovery-20261021'
VARIANTS=('strict-text','tolerant-text','json-object','json-schema','native')


def save(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def report(jobs):
    lines=['# Swift: варіанти контракту LowForge','',
           'Текстовий strict control має ті самі нові приклади й дозволи на авторські тести, але старий парсер. '
           'Тому відмінність між strict/tolerant тут стосується parser; це не старий product baseline. '
           'Нові задачі заморожені до першого результату. Кожна має 5 повторів на варіант. '
           'Різні caps/інфраструктурні невдачі не перетворюються на рейтинг.','',
           '| Варіант | Відтворення: готово/7 | Повний pass | Нові: готово/15 | Повний pass |','|---|---:|---:|---:|---:|']
    for variant in VARIANTS:
        groups={}
        for cohort in ['reproduction','holdout']:
            rs=[]
            for j in jobs:
                if j['variant']!=variant or j['cohort']!=cohort:continue
                path=Path(j['output'])/j['slug']/'result.json'
                if path.exists():rs.append(json.loads(path.read_text()))
            groups[cohort]=rs
        a,b=groups['reproduction'],groups['holdout']
        lines.append(f'| {variant} | {len(a)}/7 | {sum(r["acceptance_result"]["passed"] for r in a)}/{len(a)} | {len(b)}/15 | {sum(r["acceptance_result"]["passed"] for r in b)}/{len(b)} |')
    (OUT/'protocol-results.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')


def retryable_unloaded_model(job):
    """Only retry captures whose upstream explicitly reported the model absent."""
    target=Path(job['output'])/job['slug']
    result_path=target/'result.json'
    wire_path=target/'wire.json'
    if not result_path.exists() or not wire_path.exists():return False
    result=json.loads(result_path.read_text(encoding='utf-8'))
    if result.get('status') not in ('failed','timeout'):return False
    wire=wire_path.read_text(encoding='utf-8')
    return 'That model ID is not loaded' in wire


def probe_capabilities(base,key):
    from router.providers import request,json_object
    from router.protocol import native_answer
    from router.schemas import response_schema
    path=OUT/'capability-probes.json'
    if path.exists():return json.loads(path.read_text())
    results=[]
    for mode in ['json_object','json_schema','native']:
        payload={'model':'swift-iq2_xs','messages':[{'role':'system','content':'Follow the supplied JSON format or declared function schema. Return JSON, not prose.'},
                {'role':'user','content':'Submit an empty actions array and finish=false. Use summary=probe, verify=false, check_stage=null, blocked=null.'}],
                 'max_tokens':512,'temperature':0.2,'reasoning_effort':'none','parallel_tool_calls':False}
        if mode=='json_object':payload['response_format']={'type':'json_object'}
        elif mode=='json_schema':payload['response_format']=response_schema('code')
        else:
            payload['tools']=[{'type':'function','function':{'name':'submit_actions','parameters':response_schema('code')['json_schema']['schema']}}]
            payload['tool_choice']={'type':'function','function':{'name':'submit_actions'}}
        row={'mode':mode,'request':payload,'supported_observation':False}
        try:
            response=request(base,'/chat/completions',key,payload,timeout=120,allow_insecure_http=True)
            row['response']=response
            message=response['choices'][0]['message']
            value=native_answer(message,json_object) if mode=='native' else json_object(message.get('content'))
            row['supported_observation']=isinstance(value.get('actions'),list) and type(value.get('finish'))is bool
        except Exception as error:row['error']=str(error).replace(key,'[KEY]')
        results.append(row)
        save(path,results)
    return results


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    last=None
    while True:
        manifest_path=RECOVERY/'recovery-manifest.json'
        recovery=json.loads(manifest_path.read_text()) if manifest_path.exists() else {'jobs':[]}
        done=sum((RECOVERY/j['id']/'result.json').exists() for j in recovery['jobs'])
        if done!=last:print('WAIT_RECOVERY',done,'/31',flush=True);last=done
        validated=OUT/'implementation-validated.json'
        if done==31 and validated.exists() and json.loads(validated.read_text()).get('passed'):break
        time.sleep(5)
    sys.path.insert(0,str(ROOT))
    from benchmarks.holdout_protocol_20261021 import freeze,score as holdout_score,TASKS
    freeze()
    from benchmarks import run_extended as runner
    from benchmarks.audit_environment import load_key
    from router import protocol
    original_decode=protocol.decode_answer
    source=(RECOVERY/'baseline-source/router/providers.py').read_text(encoding='utf-8')
    fn=next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name=='json_object')
    namespace={'json':json,'re':re};exec(compile(ast.Module(body=[fn],type_ignores=[]),'frozen-parser','exec'),namespace)
    legacy=namespace['json_object']
    oldscore=runner.score
    runner.score=lambda task,work,out:holdout_score(task,work,out) if task in TASKS else oldscore(task,work,out)
    key=load_key();base='http://127.0.0.1:47831/v1'
    failures=json.loads((ROOT/'benchmarks/results/swift-audit-129-20261021/failures-classified.json').read_text())
    historic=[r['job'] for r in failures if r['result']['tool']=='LowForge' and r['primary_category']=='protocol']
    assert len(historic)==7
    replay=[]
    from router.providers import json_object
    for old in failures:
        if old['result']['tool']!='LowForge' or old['primary_category']!='protocol':continue
        wire=json.loads((ROOT/Path(old['evidence']).parent/'wire.json').read_text())
        answers=[]
        for i,w in enumerate(wire,1):
            message=w.get('response',{}).get('choices',[{}])[0].get('message',{})
            row={'response':i,'native_calls_received':len(message.get('tool_calls')or[])}
            for variant,decoder in [('strict-text',lambda text:legacy(text)),('tolerant-text',lambda text:original_decode(text,json_object))]:
                try:decoder(message.get('content'));row[variant]={'accepted':True}
                except Exception as error:row[variant]={'accepted':False,'error':str(error)}
            answers.append(row)
        replay.append({'id':old['id'],'responses':answers,'note':'Frame acceptance is not executable correctness or task pass; native/schema alternatives require live reruns.'})
    save(OUT/'historical-response-replay.json',replay)
    jobs=[]
    for variant in VARIANTS:
        output=OUT/('matrix-'+variant+'-20261021')
        for cohort,group in [('reproduction',historic),('holdout',[{'task':t,'round_':r,'language':'en'} for r in range(1,6) for t in TASKS])]:
            for job in group:
                slug=f'swift-iq2_xs-{job["task"]}-lowforge-{job["language"]}-{job["round_"]}'
                jobs.append({'variant':variant,'cohort':cohort,'task':job['task'],'round_':job['round_'],
                             'language':job['language'],'slug':slug,'output':str(output)})
    random.Random(20261021).shuffle(jobs)
    codehash={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT/'router').glob('*.py')}
    manifest={'jobs':jobs,'timeout':600,'input':16000,'output':4096,'source_sha256':codehash,
              'authored_tests_policy':'same explicit allowlist in every variant','seed':20261021}
    path=OUT/'experiment-manifest.json'
    if path.exists() and json.loads(path.read_text())!=manifest:raise RuntimeError('Experiment manifest or code changed after registration')
    save(path,manifest)
    capabilities=probe_capabilities(base,key)
    save(OUT/'capability-summary.json',{r['mode']:r['supported_observation'] for r in capabilities})
    report(jobs)
    os.environ['LOWFORGE_ALLOW_AUTHORED_TESTS']='1'
    for j in jobs:
        target=Path(j['output'])/j['slug']
        if (target/'result.json').exists():
            if retryable_unloaded_model(j):
                print('RETRY_UNLOADED_MODEL',j['variant'],j['task'],j['round_'],flush=True)
                from benchmarks.network_preflight import archive_interrupted
                archive_interrupted(target,Path(j['output']))
                archive_interrupted(ROOT/'.test-temp'/Path(j['output']).name/j['slug'],ROOT/'.test-temp')
            else:
                continue
        variant=j['variant']
        protocol.decode_answer=(lambda text,parse_object,role='code':legacy(text)) if variant=='strict-text' else original_decode
        os.environ['LOWFORGE_RESPONSE_PROTOCOL']={'strict-text':'text','tolerant-text':'text','json-object':'json_object','json-schema':'json_schema','native':'native'}[variant]
        print('EXPERIMENT',variant,j['cohort'],j['task'],j['round_'],flush=True)
        result=runner.one('LowForge','swift-iq2_xs',j['task'],j['round_'],j['language'],base,key,Path(j['output']),timeout=600)
        result['experiment']={'variant':variant,'cohort':j['cohort'],'frozen_manifest':str(OUT/'frozen-holdout.json')}
        if j['task'] in TASKS:
            result['scorer_sha256']=hashlib.sha256((ROOT/'benchmarks/holdout_protocol_20261021.py').read_bytes()).hexdigest()
        save(Path(j['output'])/j['slug']/'result.json',result)
        report(jobs)
    save(OUT/'completed.json',{'runs':len(jobs),'completed_unix':time.time()})
    print('EXPERIMENT_COMPLETE',len(jobs),flush=True)


if __name__=='__main__':main()
