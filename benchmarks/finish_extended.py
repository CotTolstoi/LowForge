"""Finalize the captured study only after every scheduled Swift run has a result."""
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.audit_environment import save


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wait',action='store_true')
    args=parser.parse_args()
    campaign=ROOT/'benchmarks/results/matrix-swift-streamed-20261021'
    out=ROOT/'benchmarks/results/two-mode-study-20261021'
    jobs=json.loads((campaign/'schedule.json').read_text(encoding='utf-8'))['jobs']
    expected=[]
    for job in jobs:
        slug=f'{job["model"]}-{job["task"]}-{job["tool"].lower()}-{job["language"]}-{job["round_"]}'
        if job.get('compaction',True) is False:slug+='-uncompacted'
        if job.get('input_cap',16000)!=16000:slug+=f'-input{job["input_cap"]}'
        expected.append(campaign/slug/'result.json')
    while True:
        missing=[str(file.parent.name) for file in expected if not file.is_file()]
        save(out/'finalization-state.json',{'status':'waiting' if missing else 'verifying',
            'expected_swift_runs':len(expected),'completed_swift_runs':len(expected)-len(missing),
            'pending':missing,'updated_at':datetime.now(timezone.utc).isoformat()})
        if not missing:break
        if not args.wait:
            print('Pending runs:',len(missing));return
        time.sleep(15)
    directories=[ROOT/'benchmarks/results'/name for name in (
        'matrix-luna-20261021','matrix-luna-english-final-20261021',
        'matrix-codex-content-20261021','matrix-swift-streamed-20261021',
        'matrix-lowforge-localization-v2-20261021','matrix-sse-guard-corrected-20261021')]
    with (out/'finalization.log').open('w',encoding='utf-8') as log:
        commands=[['benchmarks/rescore_extended.py',*map(str,directories)],
            ['benchmarks/report_extended.py',*map(str,directories),'--output',str(out),'--final'],
            ['benchmarks/audit_integrity.py',*map(str,directories),'--output',str(out/'integrity.json')]]
        for command in commands:
            result=subprocess.run([sys.executable,*command],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT)
            log.flush()
            if result.returncode:
                save(out/'finalization-state.json',{'status':'verification_failed',
                    'script':command[0],'exit_code':result.returncode})
                raise SystemExit(result.returncode)
    audit=json.loads((out/'integrity.json').read_text(encoding='utf-8'))
    clean=not audit['issues'] and not audit['credential_scan']['known_credential_matches']
    save(out/'finalization-state.json',{'status':'complete' if clean else 'audit_needs_attention',
        'expected_swift_runs':len(expected),'completed_swift_runs':len(expected),
        'curated_runs':audit['curated_runs'],'invariant_issues':len(audit['issues']),
        'credential_matches':len(audit['credential_scan']['known_credential_matches']),
        'finished_at':datetime.now(timezone.utc).isoformat()})
    print('Finalization complete' if clean else 'Audit needs attention',flush=True)


if __name__=='__main__':main()
