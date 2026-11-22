"""Check captured benchmark invariants without displaying credentials or prompts."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.audit_environment import load_key,save
from benchmarks.report_extended import load


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories',nargs='+',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    rows=load(args.directories)
    prompts=defaultdict(set);fixtures=defaultdict(set);issues=[];requests=0
    over_cap=[];missing_usage=0
    for row in rows:
        label=Path(row['evidence']).parent.name
        prompts[row['task_id'],row['language']].add(row['prompt_sha256'])
        fixtures[row['task_id']].add(row['fixture_sha256'])
        if row.get('human_interventions')!=0:issues.append({'run':label,'issue':'human_interventions'})
        wire=ROOT/'benchmarks/results'/Path(row['evidence']).parent/'wire.json'
        for index,call in enumerate(json.loads(wire.read_text(encoding='utf-8')) if wire.exists() else [],1):
            requests+=1;body=call['request']
            expected={'model':row['model'],'parallel_tool_calls':False}
            if row['model']=='swift-iq2_xs':expected.update(temperature=.2)
            for key,value in expected.items():
                if body.get(key)!=value:issues.append({'run':label,'request':index,'issue':key+'_mismatch'})
            caps=[body[k] for k in ('max_tokens','max_completion_tokens','max_output_tokens') if k in body]
            cap=row['budgets']['output_per_call']
            if not caps or any(value>cap for value in caps):
                issues.append({'run':label,'request':index,'issue':'output_cap_mismatch'})
            effort=body.get('reasoning_effort',(body.get('reasoning') or {}).get('effort'))
            expected_effort='none' if row['model']=='swift-iq2_xs' else 'low'
            if effort!=expected_effort:
                issues.append({'run':label,'request':index,'issue':'reasoning_effort_mismatch'})
            usage=(call.get('response') or {}).get('usage') or {}
            tokens=usage.get('prompt_tokens',usage.get('input_tokens'))
            if tokens is None:missing_usage+=1
            elif tokens>row['budgets']['input_per_call']:
                over_cap.append({'run':label,'request':index,'actual_input_tokens':tokens})
    for (task,language),values in prompts.items():
        if len(values)!=1:issues.append({'task':task,'language':language,'issue':'prompt_hash_mismatch'})
    for task,values in fixtures.items():
        if len(values)!=1:issues.append({'task':task,'issue':'fixture_hash_mismatch'})
    secrets=[load_key()]
    auth=Path.home()/'.codex/auth.json'
    if auth.exists():
        tokens=json.loads(auth.read_text(encoding='utf-8')).get('tokens') or {}
        secrets.extend(tokens.get(name) for name in ('access_token','id_token','refresh_token'))
    needles=[value.encode() for value in secrets if value and len(value)>=8]
    leaks=[];scanned=0
    roots=[*args.directories,ROOT/'benchmarks/results/harness-audit-20261021',args.output.parent]
    seen=set()
    for directory in roots:
        for file in Path(directory).resolve().rglob('*'):
            if not file.is_file() or file in seen:continue
            seen.add(file)
            if file.suffix.lower() in ('.png','.jpg','.zip','.exe','.dll'):continue
            data=file.read_bytes();scanned+=1
            if any(needle in data for needle in needles):leaks.append(file.relative_to(ROOT).as_posix())
    save(args.output,{'curated_runs':len(rows),'captured_requests':requests,
        'prompt_groups':len(prompts),'fixture_groups':len(fixtures),'issues':issues,
        'actual_input_cap_exceeded':over_cap,'requests_missing_usage':missing_usage,
        'credential_scan':{'files_checked':scanned,'known_credential_matches':leaks,
            'scope':'provided result directories, generated report directory and audit evidence; values never emitted'},
        'note':'Known-credential scan is not a general secret detector. Actual over-cap responses are admission-estimator failures, not silently discarded samples.'})
    print(json.dumps({'runs':len(rows),'requests':requests,'invariant_issues':len(issues),
        'actual_over_input_cap':len(over_cap),'known_credential_matches':len(leaks)}))


if __name__=='__main__':main()
