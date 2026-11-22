"""Explicitly report replacements without modifying any historical result."""
import hashlib
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'benchmarks/results/matrix-swift-infra-recovery-20261021'
AUDIT=ROOT/'benchmarks/results/swift-audit-129-20261021'


def main():
    snapshot=json.loads((AUDIT/'snapshot.json').read_text())['runs']
    jobs=json.loads((OUT/'recovery-manifest.json').read_text())['jobs']
    recovered={}
    provenance=[]
    for job in jobs:
        path=OUT/job['id']/'result.json'
        if path.exists():
            recovered[job['id']]=json.loads(path.read_text())
            provenance.append({'id':job['id'],'old_sha256':job['original_result_sha256'],
                               'new_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                               'new_file':str(path.relative_to(ROOT))})
    lines=['# Аудит 129: окрема таблиця після infrastructure recovery','',
           f'Відновлено {len(recovered)}/31. Старі результати збережено; заміни використано лише для обліку нижче. '
           'Нові caps 600 с, старі інколи 1200 с; це не повністю контрольоване порівняння якості. '
           'Codex: тільки відновлені спроби з новим профілем можуть враховуватись як якість; '
           'старі 19 спроб зі зламаним review виключені.','',
           '| Харнес | Відновлено / план | Повний pass у recovery | 0 bridge requests у recovery |','|---|---:|---:|---:|']
    for tool in ['LowForge','Pi','OpenCode','Codex']:
        planned=[j for j in jobs if j['tool']==tool]
        rs=[recovered[j['id']] for j in planned if j['id']in recovered]
        lines.append(f'| {tool} | {len(rs)}/{len(planned)} | {sum(r["acceptance_result"]["passed"] for r in rs)}/{len(rs)} | {sum(r["bridge_usage"]["requests"]==0 for r in rs)} |')
    lines+=['','| Харнес | Початковий повний pass | Облік після наявних замін | Невідновлені infrastructure losses |','|---|---:|---:|---:|']
    for tool in ['LowForge','Pi','OpenCode','Aider']:
        old=[r for r in snapshot if r['result']['tool']==tool]
        adjusted=[recovered.get(r['id'],r['result']) for r in old]
        pending=sum(j['tool']==tool and j['id']not in recovered for j in jobs)
        lines.append(f'| {tool} | {sum(r["full_pass"]for r in old)}/{len(old)} | {sum(r["acceptance_result"]["passed"]for r in adjusted)}/{len(adjusted)} | {pending} |')
    lines+=['','Не підсумовувати ці дроби в ранг: task/repeat balance і час відрізняються. '
            'Partial pass untouched baseline теж не означає виконану зміну.','',
            '| Відновлений запуск | Повний pass | Cases або suite | API requests | Час, с |','|---|---:|---:|---:|---:|']
    for job in jobs:
        if job['id']not in recovered:continue
        r=recovered[job['id']];a=r['acceptance_result'];cases=a.get('cases')
        checks=f'{sum(c["passed"]for c in cases)}/{len(cases)}'if cases is not None else f'{int(a["passed"])}/1 suite'
        lines.append(f'| [{job["id"]}]({job["id"]}/result.json) | {int(a["passed"])} | {checks} | {r["bridge_usage"]["requests"]} | {r["duration_seconds"]} |')
    (OUT/'audit-129-after-recovery.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    (OUT/'replacement-provenance.json').write_text(json.dumps(provenance,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    codex=['# Codex після зміни профілю','',
           'Smoke py-bugfix pass (9 requests, 141.125 с) є gate, не частиною recovery N=5. '
           'API-compatible не означає, що модель завжди правильно використовує інструменти. '
           'Never вимикає reviewer/запити дозволу; статичні заборони команд і помилки неоголошених tools не приховуються.','',
           '| Run | Full pass | Requests | Reviewer requests | Returned undeclared tool names |','|---|---:|---:|---:|---|']
    diagnostics=[]
    for job in jobs:
        if job['tool']!='Codex' or job['id']not in recovered:continue
        r=recovered[job['id']];folder=OUT/job['id'];wire=json.loads((folder/'wire.json').read_text())
        review=sum('You are judging one planned coding-agent action'in json.dumps(w['request'])for w in wire)
        unknown=[]
        for w in wire:
            declared=set()
            for tool in w['request'].get('tools',[]):
                if tool.get('name'):declared.add(tool['name'])
                for nested in tool.get('tools',[]):
                    if nested.get('name'):declared.add(nested['name']);declared.add(tool['name']+'.'+nested['name'])
            for item in w.get('response',{}).get('output',[]):
                if item.get('type')in ('function_call','custom_tool_call') and item.get('name')not in declared:
                    unknown.append(item.get('name'))
        diagnostics.append({'id':job['id'],'review_requests':review,'undeclared_tool_names':unknown,
                            'status':r['status'],'acceptance':r['acceptance']})
        codex.append(f'| [{job["id"]}]({job["id"]}/harness.log) | {int(r["acceptance_result"]["passed"])} | '
                     f'{r["bridge_usage"]["requests"]} | {review} | {sorted(set(unknown))} |')
    (OUT/'codex-observations.md').write_text('\n'.join(codex)+'\n',encoding='utf-8')
    (OUT/'codex-observations.json').write_text(json.dumps(diagnostics,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(f'Recovery results recorded: {len(recovered)}/31')


if __name__=='__main__':main()
