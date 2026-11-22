"""Audit and summarize the four-harness, two-model benchmark matrix."""
import argparse,hashlib,json,statistics
from pathlib import Path
from benchmarks.compare import load,comparability_issues,render_report

TASKS=('py-bugfix','web-ui','dotnet-client','sqlite-app')
TOOLS=('lowforge','opencode','codex','claude')
GROUPS={'luna':('gpt-6-luna','low'),'local':('swift-iq2_xs','provider-default')}

def build(folder):
    folder=Path(folder);summary=[];manifest={};all_rows=[]
    for group,(model,effort) in GROUPS.items():
        datasets=[];sources=[]
        for tool in TOOLS:
            pieces=[]
            for task in TASKS:
                path=folder/f'{group}-{tool}-{task}-result.json'
                data=load(path)
                run_path=folder/f'{group}-{tool}-{task}-run.json'
                run=json.loads(run_path.read_text(encoding='utf-8'))
                if run.get('disk_free_before_bytes',0)<512*1024**2:
                    raise ValueError('Disk preflight missing or failed: '+run_path.name)
                if run.get('status')!=data['tasks'][0].get('run_status'):
                    raise ValueError('Run status mismatches recorded result: '+path.name)
                acceptance_path=folder/f'{group}-{tool}-{task}-acceptance.json'
                acceptance=json.loads(acceptance_path.read_text(encoding='utf-8'))
                recorded=data['tasks'][0]
                for key in ('fixture_sha256','tests_unchanged'):
                    if acceptance.get(key)!=recorded.get(key):
                        raise ValueError('Acceptance metadata mismatch: '+path.name)
                if acceptance.get('passed') is not recorded.get('acceptance_passed'):
                    raise ValueError('Acceptance verdict mismatch: '+path.name)
                if recorded.get('passed') is not (acceptance.get('passed') is True and run.get('status')=='complete'):
                    raise ValueError('Combined verdict mismatch: '+path.name)
                if data['model']!=model or data.get('model_settings')!={'reasoning_effort':effort}:
                    raise ValueError('Unexpected model/settings: '+path.name)
                row=data['tasks'][0]
                if row['task_id']!=task:
                    raise ValueError('Task mismatched: '+path.name)
                if row.get('tests_unchanged') is not True and row.get('passed') is not False:
                    raise ValueError('Changed tests must fail scoring: '+path.name)
                if row['status'] not in ('complete','failed','timeout'):
                    raise ValueError('Unfinished run: '+path.name)
                pieces.append(data)
                for artifact in (path,run_path,folder/f'{group}-{tool}-{task}-acceptance.json',folder/'raw'/f'{group}-{tool}-{task}.log'):
                    manifest[str(artifact.relative_to(folder))]=hashlib.sha256(artifact.read_bytes()).hexdigest()
                all_rows.append({'group':group,'tool':data['tool'],**row})
            aggregate=dict(pieces[0]);aggregate['tasks']=[part['tasks'][0] for part in pieces]
            aggregate['configuration_sha256']=hashlib.sha256(json.dumps([part['configuration_sha256'] for part in pieces]).encode()).hexdigest()
            aggregate['per_task_configuration_sha256']={task:part['configuration_sha256'] for task,part in zip(TASKS,pieces)}
            target=folder/f'{group}-{tool}-suite.json'
            target.write_text(json.dumps(aggregate,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            datasets.append(aggregate);sources.append(target.name)
            rows=aggregate['tasks']
            summary.append({'model':model,'effort':effort,'tool':aggregate['tool'],
                'acceptance':sum(row['acceptance_passed'] is True for row in rows),
                'complete_pass':sum(row['passed'] is True for row in rows),
                'seconds':round(statistics.mean(row['duration_seconds'] for row in rows),1)})
        issues=comparability_issues(datasets)
        if issues:raise ValueError('Incomparable shared conditions: '+str(issues))
        (folder/f'{group}-report.md').write_text(render_report(datasets,sources),encoding='utf-8')
    for task in TASKS:
        hashes={row.get('fixture_sha256') for row in all_rows if row['task_id']==task}
        if len(hashes)!=1 or not next(iter(hashes)):
            raise ValueError('Fixture changed across models: '+task)
    lines=['# LowForge, OpenCode, Codex та Claude Code — 20 жовтня 2026','',
       '32 запуски: 4 інструменти × 2 моделі × 4 задачі. Кожна задача — нова копія незмінного fixture, одна спроба, без ручного ремонту.',
       '', '| Модель | Thinking | Інструмент | Тести пройдено | Завершено + тести | Середній час, с |',
       '|---|---|---|---:|---:|---:|']
    for row in summary:
        lines.append(f"| {row['model']} | {row['effort']} | {row['tool']} | {row['acceptance']}/4 | {row['complete_pass']}/4 | {row['seconds']} |")
    lines += ['', '## Умови та межі висновків','',
       '- Історичні запуски цього звіту мали загальну межу 240 секунд. Нові повторні запуски не мають загального таймауту; для одного запиту до моделі лишається мережевий ліміт 600 секунд. На задачу діють окремі межі: до 12 запитів моделі, 12 операцій інструментів і 6 ходів з операціями; до 16 000 вхідних та 8192 вихідних токенів на запит. Попередня оцінка входу — UTF-8 JSON bytes / 3; перевіряються також токени провайдера.',
       '- GPT-6 Luna: `low` примусово передається через спільний транспорт і шлюз CLIProxyAPI з ChatGPT OAuth. Локальна swift-iq2_xs: налаштування сервера, без твердження про еквівалентність thinking.',
       '- Порівнюваність перевірено всередині кожної моделі. Між моделями відрізняються також провайдер і транспорт, тому час не є чистим вимірюванням швидкості моделі.',
       '- Інструменти мають власні системні інструкції та політики: OpenCode/Claude Code використовують файлові інструменти без shell; Codex може запускати перевірки у workspace-write із автоматичним reviewer; LowForge використовує власний набір actions. Запити reviewer також входять у бюджет.',
       '- Acceptance запускає незалежний scorer; зміна тестів не зараховується. «Завершено + тести» додатково вимагає успішного завершення агента: досягнення ліміту ходів може дати робочий код, але незавершений запуск.',
       '- Час включає роботу агента та запуск CLI. Ціна, яку Claude Code оцінює для сторонньої моделі, не використовується; фактичну вартість не виміряно.',
       '- Токени у вихідних JSON та окремих звітах — лише usage отриманих відповідей. Скасований або незавершений upstream-запит може не повернути usage, тому його фактичні токени невідомі.',
       '- Перед кожною задачею перевірено запас диска не менше 512 МіБ. Попередню серію v1 перервано через ENOSPC; вона збережена окремо і не входить у ці 32 результати.',
       '- Це вузький baseline із чотирьох задач та однією спробою на комбінацію. Він не доводить загальну перевагу для великих застосунків.',
       '', '## Деталі задач','', '| Модель | Інструмент | Задача | Тести | Агент |', '|---|---|---|---|---|']
    for row in all_rows:lines.append(f"| {GROUPS[row['group']][0]} | {row['tool']} | {row['task_id']} | {'PASS' if row['acceptance_passed'] else 'FAIL'} | {row['run_status']} |")
    (folder/'report.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    audit={'runs':len(all_rows),'all_tests_unchanged':all(row.get('tests_unchanged') is True for row in all_rows),
           'shared_conditions_verified_per_model':True,'results_sha256':manifest,'summary':summary}
    (folder/'audit.json').write_text(json.dumps(audit,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return audit

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('folder',type=Path)
    audit=build(parser.parse_args().folder)
    print(json.dumps({key:audit[key] for key in ('runs','all_tests_unchanged','summary')},ensure_ascii=False))
