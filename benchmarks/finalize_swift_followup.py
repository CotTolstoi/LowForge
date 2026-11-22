"""Read-only final analysis after all requested runs; never invokes a model."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'benchmarks/results/swift-protocol-experiment-20261021'
RECOVERY=ROOT/'benchmarks/results/matrix-swift-infra-recovery-20261021'


def save(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def main():
    last=None
    while not (OUT/'completed.json').exists():
        manifest=OUT/'experiment-manifest.json'
        jobs=json.loads(manifest.read_text())['jobs']if manifest.exists()else[]
        done=sum((Path(j['output'])/j['slug']/'result.json').exists()for j in jobs)
        if done!=last:
            save(OUT/'followup-finalization.json',{'status':'waiting','protocol_completed':done,'protocol_planned':110})
            print('FINALIZER_WAIT',done,'/110',flush=True);last=done
        if '--wait'not in sys.argv:return
        time.sleep(5)
    for script in ['report_swift_recovery.py','report_swift_protocol.py']:
        subprocess.run([sys.executable,str(ROOT/'benchmarks'/script)],cwd=ROOT,check=True)
    manifest=json.loads((OUT/'experiment-manifest.json').read_text())
    protocol=[(Path(j['output'])/j['slug']/'result.json')for j in manifest['jobs']]
    recovery_manifest=json.loads((RECOVERY/'recovery-manifest.json').read_text())
    recovery=[RECOVERY/j['id']/'result.json'for j in recovery_manifest['jobs']]
    assert len(protocol)==110 and len(recovery)==31
    problems=[]
    for path in protocol+recovery:
        value=json.loads(path.read_text())
        if not value.get('network_preflight',{}).get('success'):problems.append(str(path)+': failed preflight')
        if value.get('bridge_usage',{}).get('requests',0)==0:problems.append(str(path)+': zero bridge traffic')
        if re.search(r'(?:WinError|Errno)\s*10013\b',(path.parent/'harness.log').read_text()):problems.append(str(path)+': WinError10013')
    snapshot=json.loads((ROOT/'benchmarks/results/swift-audit-129-20261021/snapshot.json').read_text())['runs']
    for old in snapshot:
        if hashlib.sha256((ROOT/old['evidence']).read_bytes()).hexdigest()!=old['result_sha256']:problems.append('old129 result changed: '+old['id'])
    integrity=json.loads((OUT/'integrity.json').read_text());problems.extend(integrity['frozen_mismatches'])
    sys.path.insert(0,str(ROOT))
    from benchmarks.audit_environment import load_key
    key=load_key();leaks=[]
    if key:
        for directory in [OUT,RECOVERY]:
            for path in directory.rglob('*'):
                if path.is_file()and path.suffix in ('.json','.md','.log','.diff')and key.encode()in path.read_bytes():leaks.append(str(path.relative_to(ROOT)))
    problems.extend('credential leak: '+p for p in leaks)
    save(OUT/'followup-finalization.json',{'status':'complete'if not problems else'failed-integrity',
        'protocol_completed':110,'recovery_completed':31,'old129_hashes_unchanged':not any('old129'in p for p in problems),
        'credential_scan_performed':bool(key),'credential_leaks':leaks,'problems':problems,'finished_unix':time.time()})
    print('FOLLOWUP_FINALIZED',len(problems),'integrity issues',flush=True)
    if problems:raise SystemExit(1)


if __name__=='__main__':main()
