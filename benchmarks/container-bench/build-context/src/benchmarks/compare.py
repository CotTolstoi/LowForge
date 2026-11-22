"""Summarize manually or automatically collected benchmark result JSON files."""
import argparse
import json
from pathlib import Path
import statistics
import sys


def load(path):
    data=json.loads(Path(path).read_text(encoding='utf-8'))
    if data.get('schema_version')!=1 or not isinstance(data.get('tasks'),list):
        raise ValueError(f'{path}: unsupported result format')
    tool=data.get('tool')
    if tool not in ('LowForge','OpenCode','Codex','Claude Code'):
        raise ValueError(f'{path}: unsupported benchmark tool')
    for row in data['tasks']:
        if not isinstance(row,dict) or not isinstance(row.get('task_id'),str):
            raise ValueError(f'{path}: each task needs task_id')
        if row.get('passed') not in (True,False,None):
            raise ValueError(f'{path}: passed must be true, false or null')
        if row.get('status','not_run') not in ('not_run','running','complete','failed','timeout'):
            raise ValueError(f'{path}: invalid task status')
        for key in ('duration_seconds','input_tokens','output_tokens','attempts','human_repairs','regressions'):
            value=row.get(key)
            if value is not None and (type(value) not in (int,float) or value<0):
                raise ValueError(f'{path}: {key} must be a non-negative number or null')
    task_ids=[row['task_id'] for row in data['tasks']]
    if len(task_ids)!=len(set(task_ids)):
        raise ValueError(f'{path}: task_id values must be unique')
    return data


def comparability_issues(datasets):
    """Explain whether result files share the same benchmark conditions."""
    issues=[]
    if len(datasets)<2:return ['Потрібно щонайменше два інструменти.']
    base=datasets[0]
    meta_fields=('suite','benchmark_revision','model','model_version')
    env_fields=('os','cpu','ram_gb','network')
    budget_fields=('timeout_seconds','timeout_scope','max_input_tokens','max_output_tokens','max_model_requests','max_tool_calls','max_steps')
    for other in datasets[1:]:
        label=other.get('tool','?')
        if base.get('model_settings')!=other.get('model_settings'):
            issues.append(f'{label}: model_settings різниться.')
        for dataset in (base,other):
            if not dataset.get('tool_version'):
                issues.append(f'{dataset.get("tool","?")}: не зафіксовано tool_version.')
            if not dataset.get('configuration_sha256'):
                issues.append(f'{dataset.get("tool","?")}: не зафіксовано configuration_sha256.')
        for field in meta_fields:
            if not base.get(field) or not other.get(field):
                issues.append(f'{label}: немає метаданих {field}.')
            elif base.get(field)!=other.get(field):
                issues.append(f'{label}: {field} відрізняється від {base.get("tool")}.')
        for group,fields in (('environment',env_fields),('budget',budget_fields)):
            left=base.get(group,{}) or {};right=other.get(group,{}) or {}
            for field in fields:
                if field not in left or field not in right or left[field] is None or right[field] is None or left[field]=='' or right[field]=='':
                    issues.append(f'{label}: немає {group}.{field}.')
                elif left[field]!=right[field]:
                    issues.append(f'{label}: {group}.{field} різниться.')
        left={row['task_id']:row.get('fixture_sha256','') for row in base['tasks']}
        right={row['task_id']:row.get('fixture_sha256','') for row in other['tasks']}
        if set(left)!=set(right):issues.append(f'{label}: набір task_id відрізняється.')
        elif any(not left[key] or not right[key] for key in left):
            issues.append(f'{label}: не зафіксовано fixture_sha256 для кожної задачі.')
        elif left!=right:issues.append(f'{label}: fixture_sha256 задач відрізняється.')
        if any(row.get('status') in ('not_run','running') for row in other['tasks']):
            issues.append(f'{label}: є незавершені задачі.')
    if any(row.get('status') in ('not_run','running') for row in base['tasks']):
        issues.append(f'{base.get("tool")}: є незавершені задачі.')
    return list(dict.fromkeys(issues))


def configuration_notes(datasets):
    """Report per-tool config hash differences without confusing them with shared conditions."""
    hashes=[data.get('configuration_sha256') for data in datasets]
    if len(datasets)>1 and all(hashes) and len(set(hashes))>1:
        return ['Configuration SHA-256 values differ by tool; inspect each recorded hash below. Comparability is determined from the explicit shared model, environment, budget, and fixture fields.']
    return []


def summarize(data):
    rows=[row for row in data['tasks'] if row.get('status')!='not_run']
    scored=[row for row in rows if isinstance(row.get('passed'),bool)]
    accepted=[row.get('acceptance_passed',row.get('passed')) for row in rows
              if isinstance(row.get('acceptance_passed',row.get('passed')),bool)]
    durations=[row['duration_seconds'] for row in rows if isinstance(row.get('duration_seconds'),(int,float)) and row['duration_seconds']>=0]
    tokens=[row['input_tokens']+row.get('output_tokens',0) for row in rows
            if isinstance(row.get('input_tokens'),int) and isinstance(row.get('output_tokens'),int)
            and row['input_tokens']>=0 and row['output_tokens']>=0]
    def average(key):
        values=[row[key] for row in rows if isinstance(row.get(key),(int,float)) and row[key]>=0]
        return f'{statistics.mean(values):.1f}' if values else 'n/a'
    return {'tool':data['tool'],'version':data.get('tool_version',''),'runs':len(rows),
            'pass':sum(row['passed'] is True for row in scored),
            'score':f'{100*sum(row["passed"] is True for row in scored)/len(scored):.1f}%' if scored else 'n/a',
            'acceptance_score':f'{100*sum(accepted)/len(accepted):.1f}%' if accepted else 'n/a',
            'seconds':f'{statistics.mean(durations):.1f}' if durations else 'n/a',
            'tokens':str(round(statistics.mean(tokens))) if tokens else 'n/a',
            'attempts':average('attempts'),'repairs':average('human_repairs'),'regressions':average('regressions')}


def render_report(datasets, sources):
    summaries=[summarize(data) for data in datasets]
    issues=comparability_issues(datasets)
    lines=['# LowForge coding-agent comparison','',
           f'Suite: `{datasets[0].get("suite", "")}`  ',
           f'Benchmark revision: `{datasets[0].get("benchmark_revision", "")}`  ',
           f'Conditions: **{"Comparable" if len(datasets)>1 and not issues else "Unverified"}**','',
           '| Tool | Version | Tasks | Acceptance | Completed + passed | Avg seconds | Avg tokens | Attempts | Repairs | Regressions |',
           '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for row in summaries:
        lines.append(f'| {row["tool"]} | {row["version"] or "n/a"} | {row["runs"]} | {row["acceptance_score"]} | {row["score"]} | {row["seconds"]} | {row["tokens"]} | {row["attempts"]} | {row["repairs"]} | {row["regressions"]} |')
    if issues:
        lines.extend(['','## Comparability findings','',*[f'- {issue}' for issue in issues]])
    notes=configuration_notes(datasets)
    if notes:
        lines.extend(['','## Tool configuration notes','',*[f'- {note}' for note in notes]])
    lines.extend(['','## Task results',''])
    for data,source in zip(datasets,sources):
        lines.extend([f'### {data["tool"]} {data.get("tool_version", "")}'.rstrip(),
                      f'Configuration SHA-256: `{data.get("configuration_sha256") or "missing"}`',
                      f'Source: `{Path(source).name}`','',
                      '| Task | Status | Acceptance | Completed + passed | Seconds | Input tokens | Output tokens |',
                      '|---|---|---:|---:|---:|---:|---:|'])
        for row in data['tasks']:
            passed='pass' if row.get('passed') is True else 'fail' if row.get('passed') is False else 'unscored'
            accepted=row.get('acceptance_passed',row.get('passed'))
            acceptance='pass' if accepted is True else 'fail' if accepted is False else 'unscored'
            lines.append(f'| {row["task_id"]} | {row.get("status", "not_run")} | {acceptance} | {passed} | {row.get("duration_seconds") if row.get("duration_seconds") is not None else "n/a"} | {row.get("input_tokens") if row.get("input_tokens") is not None else "n/a"} | {row.get("output_tokens") if row.get("output_tokens") is not None else "n/a"} |')
        lines.append('')
    lines.extend(['Acceptance is scored only from the independent acceptance command. Completed + passed additionally requires a successful agent run within its limits. Unverified conditions must not be treated as a ranking.',''])
    return '\n'.join(lines)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('results',nargs='+',help='result JSON files from separate tool runs')
    parser.add_argument('--require-comparable',action='store_true',help='fail unless metadata proves runs used comparable conditions')
    parser.add_argument('--report',type=Path,help='write a Markdown comparison report to this path')
    args=parser.parse_args(argv)
    try:
        datasets=[load(path) for path in args.results]
        summaries=[summarize(data) for data in datasets]
    except (OSError,ValueError,json.JSONDecodeError) as error:
        print(f'Invalid benchmark data: {error}',file=sys.stderr);return 2
    print(f'{"Tool":<12} {"Version":<14} {"Runs":>5} {"Pass rate":>10} {"Avg sec":>9} {"Avg tokens":>11} {"Attempts":>9} {"Repairs":>8} {"Regress":>8}')
    for row in summaries:
        print(f'{row["tool"]:<12} {row["version"][:14]:<14} {row["runs"]:>5} {row["score"]:>10} {row["seconds"]:>9} {row["tokens"]:>11} {row["attempts"]:>9} {row["repairs"]:>8} {row["regressions"]:>8}')
    issues=comparability_issues(datasets)
    if len(args.results)>1:
        print('Comparability: '+('OK' if not issues else 'UNVERIFIED'))
        for issue in issues:print(' - '+issue)
        for note in configuration_notes(datasets):print('Configuration note: '+note)
    elif args.require_comparable:
        print('Comparability: UNVERIFIED')
        for issue in issues:print(' - '+issue)
    if args.report:
        args.report.parent.mkdir(parents=True,exist_ok=True)
        args.report.write_text(render_report(datasets,args.results),encoding='utf-8')
        print(f'Report written: {args.report.name}')
    if issues and args.require_comparable:return 3
    return 0


if __name__=='__main__':
    raise SystemExit(main())
