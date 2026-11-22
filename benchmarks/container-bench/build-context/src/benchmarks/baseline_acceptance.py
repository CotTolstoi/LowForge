"""Calibrate hidden acceptance on untouched fixtures, without model calls."""
import hashlib
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.audit_environment import save
from benchmarks.extended_fixtures import MODE1,MODE2
from benchmarks.hidden_acceptance import score
from benchmarks.prepare import prepare


def main():
    workspace=ROOT/'.test-temp/hidden-baseline-20261021'
    if workspace.exists():raise FileExistsError('Refusing to reuse baseline workspace')
    output=ROOT/'benchmarks/results/harness-audit-20261021/baseline-acceptance'
    fingerprint=hashlib.sha256()
    for name in ('hidden_acceptance.py','hidden_browser.cjs'):
        fingerprint.update((ROOT/'benchmarks'/name).read_bytes())
    rows=[]
    for task in MODE1+MODE2:
        work=workspace/task
        prepare(task,work)
        result=score(task,work,output/task)
        rows.append({'task_id':task,'acceptance':result['acceptance'],'result':result})
        print(task,result['acceptance'],flush=True)
    save(output/'results.json',{'scorer_sha256':fingerprint.hexdigest(),'fixtures':rows,
        'note':'Untouched fixtures. Partial acceptance may already pass preservation cases; it is not feature completion or an improvement score.'})


if __name__=='__main__':main()
