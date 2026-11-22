"""Apply the final hidden scorer to preserved completed workspaces, without agent input."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.audit_environment import save
from benchmarks.hidden_acceptance import score


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('directories',nargs='+',type=Path)
    args=p.parse_args()
    fingerprint=hashlib.sha256()
    for name in ('hidden_acceptance.py','hidden_browser.cjs'):
        fingerprint.update((ROOT/'benchmarks'/name).read_bytes())
    revision=fingerprint.hexdigest()
    for directory in args.directories:
        directory=directory.resolve()
        for file in sorted(directory.glob('*/result.json')):
            data=json.loads(file.read_text(encoding='utf-8'))
            if data.get('acceptance_scorer_sha256')==revision and 'verification_duration_seconds' in data:continue
            work=(ROOT/'.test-temp'/directory.name/file.parent.name/'workspace').resolve()
            if not work.is_relative_to((ROOT/'.test-temp').resolve()) or not work.is_dir():
                raise ValueError('Preserved isolated workspace is unavailable: '+str(work))
            started=time.monotonic()
            result=score(data['task_id'],work,file.parent/'acceptance-final')
            verification_seconds=round(time.monotonic()-started,3)
            data.setdefault('acceptance_before_final_scorer',data['acceptance_result'])
            data.update(acceptance_result=result,acceptance=result['acceptance'],
                        acceptance_scorer_sha256=revision,
                        verification_duration_seconds=verification_seconds,
                        validated_duration_seconds=round(data['duration_seconds']+verification_seconds,3))
            save(file,data)
            print(file.parent.name,result['acceptance'],flush=True)
        # Keep the runner's schedule-ordered summary consistent with the final
        # per-run acceptance. Preserve originals inside each result record.
        summary=directory/'summary.json'
        if summary.exists():
            old=json.loads(summary.read_text(encoding='utf-8'))
            if isinstance(old,list):
                def identity(row):
                    return tuple(row.get(key,default) for key,default in (
                        ('model',None),('tool',None),('task_id',None),('round',None),
                        ('language','en'),('compaction',True)))+(row.get('budgets',{}).get('input_per_call',16000),)
                current={}
                for file in directory.glob('*/result.json'):
                    row=json.loads(file.read_text(encoding='utf-8'))
                    if not row.get('diagnostic_only'):current[identity(row)]=row
                save(summary,[current.get(identity(row),row) for row in old])


if __name__=='__main__':main()
