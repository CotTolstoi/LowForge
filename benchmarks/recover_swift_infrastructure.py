"""Recover exactly the 31 audited infrastructure losses, preserving the old cohort."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'benchmarks/results/matrix-swift-infra-recovery-20261021'
AUDIT=ROOT/'benchmarks/results/swift-audit-129-20261021'


def save(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def report():
    manifest=json.loads((OUT/'recovery-manifest.json').read_text())
    lines=['# Відновлення 31 інфраструктурної втрати','',
           'Окрема cohort: LowForge baseline frozen до патчів формату/тестів; Codex — новий явно запитаний no-review/no-sandbox profile. '
           'Усі нові спроби мають cap 600 с; scorer hash записаний. Старі результати не замінюються.','',
           '| Harness | Готово / план | Повний pass | Infrastructure/preflight failures |','|---|---:|---:|---:|']
    done=0
    for tool in ['LowForge','Pi','OpenCode','Codex']:
        jobs=[j for j in manifest['jobs'] if j['tool']==tool]
        rs=[json.loads(p.read_text()) for j in jobs if (p:=OUT/j['id']/'result.json').exists()]
        done+=len(rs)
        infra=sum(r.get('bridge_usage',{}).get('requests',0)==0 for r in rs)
        lines.append(f'| {tool} | {len(rs)}/{len(jobs)} | {sum(r["acceptance_result"]["passed"] for r in rs)}/{len(rs)} | {infra} |')
    (OUT/'recovery-results.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return done


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    frozen=OUT/'baseline-source'
    if not frozen.exists():
        frozen.mkdir()
        shutil.copytree(ROOT/'router',frozen/'router',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        save(frozen/'hashes.json',{str(p.relative_to(frozen)):hashlib.sha256(p.read_bytes()).hexdigest() for p in frozen.rglob('*.py')})
    sys.path.insert(0,str(frozen))
    import router.engine  # Keep this process on the frozen baseline package.
    sys.path.insert(0,str(ROOT))
    from benchmarks.run_extended import one
    from benchmarks.audit_environment import load_key
    from benchmarks.strata_responses_bridge import Bridge
    from benchmarks.network_preflight import preflight
    key=load_key()
    if not key:raise RuntimeError('LOWFORGE_STRATA_KEY unavailable')
    base='http://127.0.0.1:47831/v1'
    os.environ.update(LOWFORGE_CODEX_PROFILE='no-review-no-sandbox',LOWFORGE_CODEX_AUTO_REVIEW='0')
    with_bridge=Bridge(base,key,timeout=30,max_requests=1)
    try:preflight(base,key,with_bridge,OUT/'network-confirmation.json',repeats=100)
    finally:with_bridge.close()
    snapshot=json.loads((AUDIT/'snapshot.json').read_text())['runs']
    jobs=[{'id':r['id'],'tool':r['result']['tool'],'task':r['result']['task_id'],
           'round_':r['result']['round'],'language':r['result']['language'],
           'original_result_sha256':r['result_sha256']}
          for r in snapshot if r['result']['tool'] in ('LowForge','Pi','OpenCode','Codex') and r['result']['bridge_usage']['requests']==0]
    assert len(jobs)==31
    jobs.sort(key=lambda j:['LowForge','Pi','OpenCode','Codex'].index(j['tool']))
    save(OUT/'recovery-manifest.json',{'jobs':jobs,'baseline_source':str(frozen),'timeout':600,
                                    'codex_profile':'no-review-no-sandbox','created_unix':time.time()})
    report()
    smoke=one('Codex','swift-iq2_xs','py-bugfix',1,'en',base,key,
              ROOT/'benchmarks/results/codex-swift-noreview-smoke-20261021',timeout=180)
    save(OUT/'codex-smoke-gate.json',{'passed':smoke['acceptance_result']['passed'],
                                   'bridge_requests':smoke['bridge_usage']['requests'],'status':smoke['status']})
    if not smoke['acceptance_result']['passed']:
        raise RuntimeError('Codex compatibility smoke did not pass; do not include Codex in a quality comparison')
    for job in jobs:
        print('RECOVER',job['id'],flush=True)
        one(job['tool'],'swift-iq2_xs',job['task'],job['round_'],job['language'],base,key,OUT,timeout=600)
        report()
    print('RECOVERY_COMPLETE',report(),flush=True)


if __name__=='__main__':main()
