"""Generate Ukrainian evidence tables without treating completion as acceptance."""
import argparse
from datetime import datetime,timezone
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from benchmarks.audit_environment import save
from benchmarks.extended_fixtures import MODE1,MODE2


def median(values):
    values=[v for v in values if isinstance(v,(int,float))]
    return f'{statistics.median(values):.3f}' if values else '—'


def usage(response):
    value=response.get('usage') or {}
    return {'input':value.get('input_tokens',value.get('prompt_tokens')),
        'output':value.get('output_tokens',value.get('completion_tokens')),
        'cached':(value.get('input_tokens_details') or value.get('prompt_tokens_details') or {}).get('cached_tokens'),
        'reasoning':(value.get('output_tokens_details') or value.get('completion_tokens_details') or {}).get('reasoning_tokens')}


def prefix_size(left,right):
    count=0
    for a,b in zip(left,right):
        if a!=b:break
        count+=1
    return count


def request_role(body):
    for item in body.get('messages',body.get('input',[])):
        if not isinstance(item,dict) or item.get('role') not in ('system','developer'):continue
        content=item.get('content','')
        value=content if isinstance(content,str) else ' '.join(p.get('text','') for p in content if isinstance(p,dict))
        if value.startswith('You are judging one planned coding-agent action'):return 'approval-review'
        if value.startswith('You are a title generator'):return 'title'
        if value:return 'coding'
    return 'coding'


def inspect_wire(folder):
    path=folder/'wire.json'
    if not path.exists():return {'requests':0,'prefixes':[]}
    rows=json.loads(path.read_text(encoding='utf-8'))
    totals={key:None for key in ('input','output','cached','reasoning')}
    completeness={key:bool(rows) for key in totals}
    ttft=[];prefixes=[];previous=None;previous_messages=None;errors=[];roles=defaultdict(int)
    for index,row in enumerate(rows,1):
        for key,value in usage(row.get('response') or {}).items():
            if isinstance(value,int):totals[key]=(totals[key] or 0)+value
            else:completeness[key]=False
        telemetry=row.get('telemetry') or {}
        if isinstance(telemetry.get('time_to_first_token_seconds'),(int,float)):
            ttft.append(telemetry['time_to_first_token_seconds'])
        body=row['request'];messages=body.get('messages',body.get('input',[]))
        roles[request_role(body)]+=1
        current=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
        if previous is not None:
            prefixes.append({'request':index,'common_body_prefix_bytes':prefix_size(previous,current),
                'previous_messages_are_prefix':messages[:len(previous_messages)]==previous_messages,
                'cached_tokens':usage(row.get('response') or {})['cached']})
        previous=current;previous_messages=messages
        if row.get('error'):errors.append(row['error'])
    return {'requests':len(rows),'totals':totals,'usage_complete_by_field':completeness,
            'ttft_seconds':ttft,'prefixes':prefixes,'errors':errors,'request_roles':dict(roles)}


def load(directories):
    rows=[]
    baseline_file=ROOT/'benchmarks/results/harness-audit-20261021/baseline-acceptance/results.json'
    baselines={}
    if baseline_file.exists():
        baselines={item['task_id']:item['acceptance'] for item in json.loads(baseline_file.read_text(encoding='utf-8'))['fixtures']}
    for directory in directories:
        for file in sorted(Path(directory).resolve().glob('*/result.json')):
            value=json.loads(file.read_text(encoding='utf-8'))
            if value.get('diagnostic_only'):continue
            if Path(directory).name=='matrix-luna-20261021' and value['tool'] in ('LowForge','Codex'):
                continue
            value['evidence']=file.relative_to(ROOT/'benchmarks/results').as_posix()
            value['wire_metrics']=inspect_wire(file.parent)
            value['untouched_baseline_acceptance']=baselines.get(value['task_id'])
            value['acceptance_minus_baseline']=(value['acceptance']-baselines[value['task_id']]) if value['task_id'] in baselines else None
            allowed={'py-bugfix':{'src/cart.py'},'web-ui':{'app.js','index.html'},
                'dotnet-client':{'TextTools.cs'},'sqlite-app':{'todo_store.py'},
                'large-function':{'shipping/rates.py'},
                'rename-callers':{'names.py','greeting.py','account.py','exporter.py'},
                'add-parameter':{'names.py','test_names.py'}}.get(value['task_id'])
            edits=value.get('changed',[])
            extra=[change for change in edits if allowed is not None and change['path'] not in allowed]
            value['scope_metrics']={'changed_files':len(edits),'expected_edit_paths':sorted(allowed) if allowed else None,
                'extra_changed_files':len(extra) if allowed is not None else None,
                'extra_changed_lines':sum(c['added_lines']+c['removed_lines'] for c in extra) if allowed is not None else None,
                'all_added_lines':sum(c['added_lines'] for c in edits),
                'all_removed_lines':sum(c['removed_lines'] for c in edits)}
            log=(file.parent/'harness.log').read_text(encoding='utf-8') if (file.parent/'harness.log').exists() else ''
            command_events=[];tool_errors=[];tool_starts={};declined=0
            for line in log.splitlines():
                try:event=json.loads(line)
                except ValueError:continue
                if not isinstance(event,dict):continue
                item=event.get('item') or {}
                if item.get('type')=='command_execution' and item.get('status')=='completed':
                    command_events.append({'command':item.get('command'),'exit_code':item.get('exit_code')})
                    if item.get('exit_code') not in (0,None):tool_errors.append('command_execution_nonzero')
                if item.get('type')=='command_execution' and item.get('status') in ('failed','declined'):
                    tool_errors.append('command_execution_'+item['status'])
                if item.get('type')=='command_execution' and item.get('status')=='declined':declined+=1
                if event.get('type')=='tool_execution_start':tool_starts[event.get('toolCallId')]=event.get('args') or {}
                if event.get('type')=='tool_execution_end' and event.get('toolName')=='bash':
                    detail=(event.get('result') or {}).get('details') or {}
                    command_events.append({'command':tool_starts.get(event.get('toolCallId'),{}).get('command'),
                        'exit_code':detail.get('exitCode')})
                if event.get('type')=='tool_execution_end' and event.get('isError'):
                    tool_errors.append(event.get('toolName'))
                part=event.get('part') or {};state=part.get('state') or {}
                if event.get('type')=='tool_use' and state.get('status')=='error':tool_errors.append(part.get('tool'))
                if event.get('type')=='tool_use' and part.get('tool') in ('bash','shell') and state.get('status')=='completed':
                    metadata=state.get('metadata') or {}
                    command_events.append({'command':(state.get('input') or {}).get('command'),
                        'exit_code':(metadata.get('metadata') or metadata).get('exit')})
            value['verification_behavior']={'observed_completed_command_events':command_events,
                'observed_tool_error_events':tool_errors,
                'approval_timeout_error_lines':sum('ERROR ' in line and
                    'automatic permission approval review did not finish' in line.lower() for line in log.splitlines()),
                'approval_failed_error_lines':sum('ERROR ' in line and
                    'automatic approval review failed' in line.lower() for line in log.splitlines()),
                'declined_command_events':declined,
                'nonprogressing_approval_chain':declined>=3 and len(edits)==0,
                'host_check_metrics':value.get('check_metrics'),
                'test_command_event_seen':any(any(word in (item.get('command') or '').lower()
                    for word in ('unittest','pytest','node --test','dotnet test','acceptance.csproj','filter.test.js')) for item in command_events),
                'note':'False means no structured proof in this parser; it does not prove no tests were run.'}
            flags=[]
            if not edits:flags.append('no-file-changes')
            lower=log.lower()
            for marker,label in (('model step budget exceeded','model-step-budget'),
                    ('model request budget exceeded','model-request-budget'),
                    ('cumulative token budget exceeded','cumulative-token-budget'),
                    ('estimated input','input-admission-estimate'),
                    ('automatic permission approval review did not finish','approval-timeout'),
                    ('automatic approval review failed','approval-failure'),
                    ('blocked by policy','policy-rejection'),
                    ('1048576','one-mib-limit-observed')):
                if marker in lower:flags.append(label)
            model_errors=[item.get('error_kind') for item in (value.get('model_metrics') or {}).get('requests',[])
                          if item.get('status')=='error']
            if value['status']=='timeout':flags.append('whole-run-timeout')
            value['failure_analysis']={'observed_harness_flags':flags,
                'model_error_kinds':model_errors,'provider_errors':value['wire_metrics'].get('errors',[]),
                'completion_without_acceptance':value['status']=='complete' and not value['acceptance_result']['passed'],
                'note':'Observed evidence flags can coexist; they are not an inferred single root cause.'}
            value['tool_version']={'LowForge':'1.2.0','OpenCode':'2.1.0',
                'Codex':'0.162.1','Aider':'0.86.2','Pi':'1.3.0'}.get(value['tool'])
            rows.append(value)
    # Later, explicitly supplied correction cohorts replace the same planned
    # observation; prior evidence stays on disk and is linked, never cherry-picked.
    unique={}
    for row in rows:
        key=tuple(row.get(name,default) for name,default in (
            ('model',None),('tool',None),('task_id',None),('round',None),('language','en'),
            ('phase','main'),('compaction',True)))+(row.get('budgets',{}).get('input_per_call',16000),)
        if key in unique:row['supersedes_evidence']=unique[key]['evidence']
        unique[key]=row
    return list(unique.values())


def tables(rows,language='en'):
    lines=[]
    for model in ('gpt-6-luna','swift-iq2_xs'):
        for mode,tasks in ((1,MODE1),(2,MODE2)):
            lines += [f'## Режим {mode} · {model}', '',
                '| Fixture | Harness | N | Повний pass | Acceptance, середнє | Медіана всіх, с | Медіана успішних, с | API calls, медіана | Input / output сумарно |',
                '|---|---|---:|---:|---:|---:|---:|---:|---:|']
            for task in tasks:
                for tool in ('LowForge','OpenCode','Codex','Pi','Aider'):
                    selected=[r for r in rows if r['model']==model and r['task_id']==task
                              and r['tool']==tool and r['language']==language
                              and r.get('phase','main')!='context-pressure']
                    if not selected:
                        lines.append(f'| {task} | {tool} | 0 | — | — | — | — | — | — |');continue
                    passed=[r for r in selected if r['acceptance_result']['passed']]
                    ins=[r['wire_metrics'].get('totals',{}).get('input') for r in selected]
                    outs=[r['wire_metrics'].get('totals',{}).get('output') for r in selected]
                    def total(values):
                        return str(sum(v for v in values if isinstance(v,int))) if any(isinstance(v,int) for v in values) else '—'
                    lines.append(f"| {task} | {tool} | {len(selected)} | {len(passed)}/{len(selected)} | "
                        f"{statistics.mean(r['acceptance'] for r in selected):.3f} | "
                        f"{median([r['duration_seconds'] for r in selected])} | "
                        f"{median([r['duration_seconds'] for r in passed])} | "
                        f"{median([r['wire_metrics']['requests'] for r in selected])} | {total(ins)} / {total(outs)} |")
            lines.append('')
    return lines


def overhead(rows,output):
    grouped=defaultdict(list)
    for run in rows:
        file=ROOT/'benchmarks/results'/Path(run['evidence']).parent/'wire.json'
        if file.exists():
            for row in json.loads(file.read_text(encoding='utf-8')):
                grouped[run['model'],run['tool'],request_role(row['request'])].append(row)
    result=[]
    for (model,tool,role),wire in sorted(grouped.items()):
        if not wire:continue
        def score(row):
            body=row['request']
            tools=body.get('tools') or []
            inline=[i for i in body.get('input',[]) if i.get('type')=='additional_tools']
            return len(json.dumps(tools+inline))
        body=max(wire,key=score)['request']
        messages=body.get('messages',body.get('input',[]))
        system=[item for item in messages if item.get('role') in ('system','developer') and item.get('type')!='additional_tools']
        tools=(body.get('tools') or [])+[i for i in messages if i.get('type')=='additional_tools']
        folder=output/'prompts'/model/tool.lower()/role;folder.mkdir(parents=True,exist_ok=True)
        save(folder/'system-messages.json',system);save(folder/'tools.json',tools)
        text=json.dumps(system+tools,ensure_ascii=False,separators=(',',':'))
        estimate=None
        try:
            sys.path.insert(0,str(ROOT/'.test-temp/benchmark-runtime'))
            import os
            os.environ.setdefault('TIKTOKEN_CACHE_DIR',str(ROOT/'.test-temp/tiktoken-cache'))
            import tiktoken
            estimate=len(tiktoken.get_encoding('o200k_base').encode(text,disallowed_special=()))
        except (ImportError,OSError):pass
        result.append({'model':model,'tool':tool,'role':role,'system_and_tools_bytes':len(text.encode()),
            'o200k_estimate':estimate,'token_count_is_estimate':True,
            'native_tool_schema_entries':len(tools),'evidence':str(folder.relative_to(output))})
    save(output/'prompt-overhead.json',result)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories',nargs='+',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--final',action='store_true')
    args=parser.parse_args();out=args.output.resolve();out.mkdir(parents=True,exist_ok=True)
    rows=load(args.directories);save(out/'all-runs.json',rows)
    gallery=['# Браузерні докази', '',
        'Знімки отримано прихованим Playwright-сценарієм. Acceptance — підсумок усіх cases, '
        'включно з API та авторськими тестами; зовнішній вигляд сам по собі не означає pass.', '',
        '| Запуск | Acceptance | 360 px | 1280 px | Після дії / помилки |',
        '|---|---:|---|---|---|']
    for row in rows:
        folder=ROOT/'benchmarks/results'/Path(row['evidence']).parent
        shots=folder/('acceptance-final' if (folder/'acceptance-final').is_dir() else 'acceptance')
        def link(name,label):
            file=shots/name
            return f'[{label}]({Path(os.path.relpath(file,out)).as_posix()})' if file.exists() else '—'
        if not any(shots.glob('*.png')):continue
        after=link('completed.png','завершення')
        if (shots/'failure.png').exists():after+=' '+link('failure.png','помилка')
        gallery.append(f'| {folder.name} | {row["acceptance"]:.3f} | '
            f'{link("viewport-360.png","360")} | {link("viewport-1280.png","1280")} | {after} |')
    (out/'screenshots.md').write_text('\n'.join(gallery)+'\n',encoding='utf-8')
    measured=overhead(rows,out)
    lines=['# LowForge: два режими, дві моделі', '',
        'Дата звіту: 21.10.2026, Europe/Kiev. UTC timestamps залишено в сирих captures.', '',
        f'Звіт сформовано: {datetime.now(timezone.utc).isoformat()}.', '',
        ('Статус: завершені вимірювання нижче; невиконані комбінації явно позначені N=0.' if args.final else
         'Статус: серії тривають. Цей проміжний звіт не є остаточним порівнянням.'), '',
        f'Індекс містить {len(rows)} нових завершених запусків. `complete` означає вихід harness; успіх визначає лише незалежний acceptance.', '',
        '## Межі порівняння', '',
        'Системні промпти, інструменти та перевірки харнесів різні. LowForge використовує текстові JSON actions і host checks; '
        'OpenCode та Pi мають native tools; Codex працює через Responses з автоматичним review і Windows sandbox; '
        'Aider використовує whole-file edits, --no-git та map budget 1024, отже це не оцінка його Git repository map. '
        'Aider --auto-test/--auto-lint не ввімкнені; OpenCode bash у режимі 1 заборонений цією конфігурацією. '
        'Ці профілі не представляють усі можливості автономного тестування відповідних продуктів. '
        'Title/допоміжні model calls включено до бюджету та кількості запитів. Кілька діагностичних Luna-серій '
        'могли працювати одночасно; час описує цю сесію й не доводить загальної переваги. '
        'Малі N, shared prefix caching, різні API-протоколи та backend load обмежують причинні висновки.', '',
        'Вхідні завдання і LowForge system prompt англійські. У фінальній LowForge-серії перекладено лише '
        'host-метадані та стандартні tool errors, зі збереженням goal і source files. '
        'Ранню LowForge-серію з українськими Git-метаданими збережено як діагностичну й виключено з основних таблиць. '
        'Сирі запити не перекладалися заднім числом.', '',
        'Повторний language audit знайшов залишкові локалізовані host errors LowForge '
        '(test protection, structural reports та API timeout). Виправлено benchmark-localizer; '
        'окрема correction cohort повторює всі три EN спостереження зачеплених задач, а не вибирає найкраще. '
        'При збігу planned run пізніша явно передана cohort замінює ранню; supersedes_evidence веде до оригіналу. '
        'Unicode-літерал «три» в старому .NET тесті — тестові дані. Спонтанна українська відповідь моделі '
        'в Aider збережена як відхилення моделі від англійського середовища; її не перекладено.', '',
        '## Конфігурація', '',
        '| Harness | Версія | Запуск / протокол | Дозволи |',
        '|---|---|---|---|',
        '| LowForge | 1.2.0 | Engine, без окремого planner; Chat Completions | isolated working copy, host-configured checks |',
        '| OpenCode | 2.1.0 | run --standalone --auto --format json; @ai-sdk/openai-compatible | files allow, external deny; bash дозволений у режимі 2 |',
        '| Codex | 0.162.1 | exec --json --ephemeral --approve-for-me; native Responses | workspace sandbox, automatic review |',
        '| Pi | 1.3.0 | --print --mode json --no-session --no-mcp; openai-completions | ізольований каталог, власної пісочниці немає |',
        '| Aider | 0.86.2 | --yes-always --no-git --no-auto-commits --edit-format whole --message-file | ізольований каталог |', '',
        'Кожен запуск має свіжу fixture та окремий home/state. Порядок рандомізовано seed=20261021; спочатку round 1, потім повтори. '
        'Часовий cap 1200 с на весь run; mode 1: 24 model requests, 12 tool steps; mode 2: 40 requests, 30 steps. '
        'Tool cap 120. Input cap 16000; output Luna 8192, swift 4096. Luna reasoning=low, sampling не задано; '
        'swift temperature=0.2, reasoning_effort=none (підтверджено вимкнення reasoning). parallel_tool_calls=false. '
        'Cumulative reported-token stop threshold: 120000 / 240000; це припинення перед наступним запитом, а не гарантія нульового перевищення останнім запитом. '
        'Фактичні тіла після нормалізації й до API: wire.json у кожному run.', '',
        'Час у головних таблицях — весь harness run. Фінальний verifier вимірюється окремо; '
        'validated_duration_seconds = harness duration + тривалість фінальної незалежної перевірки. '
        'Це двофазний показник, а не приписування часу браузерного скорера роботі моделі. '
        'Нове benchmark streaming idle=300 с; ранній OpenCode/swift CLI run завершився з початковим upstream idle=45 с, '
        'що явно видно в його wire metrics. LowForge idle=45 діагностика з TTFT=50.812 с виключена з основних даних.', '',
        'Доведено ще один транспортний confound: 1 MiB guard рахував увесь SSE, а не лише відповідь моделі. '
        'У збереженому 64 KiB prefix частка framing=98.49%, ознак images немає '
        '([доказ](../harness-audit-20261021/sse-framing-evidence.json)). '
        'Справжній HTTP regression відтворив хибну відмову з малим JSON; після патчу pass. '
        'SSE wire cap тепер 8 MiB; decoded text/reasoning/tool arguments мають окремий byte cap=4×output tokens, '
        'single-event cap 1 MiB та image guards залишені. LowForge non-stream coding guard лишається 1 MiB. '
        'Усі три зачеплені LF/Luna auth спостереження повторені в matrix-sse-guard-corrected-20261021; '
        'supersedes_evidence зберігає зв’язок із хибними відмовами. '
        'У завершених Swift-запусках до перезапуску жодного спрацювання межі 1048577 bytes не знайдено; '
        'їх збережено. Незавершений Swift Codex/auth під час перезапуску позначено diagnostic і виконано заново.', '',
        'Luna: loopback budget/capture service → CLIProxyAPI (image injection off) → ChatGPT. '
        'swift: loopback budget/capture service → Strata 127.0.0.1:47831/v1. '
        'Обидва Strata listener-и мають однаковий instanceId; адреса 26.253.183.85:47832/v1 також перевірена HTTP 200. '
        'Ключі читаються з env і не записуються у captures. Claude/Anthropic credentials не використовувалися.', '']
    lines+=['Стенд: Ryzen 7 5700X3D, близько 48 GiB RAM, RTX 3090 24 GiB, Windows build 26200, '
        'Python 3.12.2; Node CLI 26.8.1, Strata Node 24.12.0. CLIProxyAPI 8.0.35 '
        '(ae3ee3be). Повний знімок: [hardware-versions.json](../harness-audit-20261021/hardware-versions.json).', '']
    lines+=tables(rows)
    lines+=['## Покриття запланованої матриці', '',
        '| Модель | Основна EN серія / 175 | Окрема UK серія / 20 | Context pressure |',
        '|---|---:|---:|---:|']
    for model in ('gpt-6-luna','swift-iq2_xs'):
        group=[r for r in rows if r['model']==model]
        lines.append(f'| {model} | {sum(r.get("phase","main")=="main" for r in group)} / 175 | '
            f'{sum(r.get("phase")=="language" for r in group)} / 20 | '
            f'{sum(r.get("phase")=="context-pressure" for r in group)} |')
    lines+=['','175 основних запусків на модель: п’ять харнесів × (7 вузьких задач × 3 повтори '
        '+ 2 додаткові повтори large-function + 4 автономні задачі × 3 повтори). '
        'Діагностичні та виключені серії не збільшують ці N.', '']
    lines+=['## LowForge: що показала ця вибірка', '']
    for model in ('gpt-6-luna','swift-iq2_xs'):
        for mode in (1,2):
            group=[r for r in rows if r['model']==model and r['tool']=='LowForge' and r['mode']==mode
                   and r['language']=='en' and r.get('phase','main')=='main']
            if not group:continue
            passed=[r for r in group if r['acceptance_result']['passed']]
            lines.append(f"{model}, режим {mode}: {len(passed)}/{len(group)} повних pass, "
                f"середній acceptance={statistics.mean(r['acceptance'] for r in group):.3f}; "
                f"медіана часу успішних {median([r['duration_seconds'] for r in passed])} с, "
                f"медіана API calls {median([r['wire_metrics']['requests'] for r in group])}.")
            lines.append('')
    lines += ['Сильна сторона налаштованого LowForge — невеликий текстовий tool protocol, batching і host verification '
        'дозволяють інколи завершувати вузькі правки за один model call. Це не замінює acceptance. '
        'Слабке місце, яке перевіряє новий add-parameter fixture: реалізація може пройти поведінкові перевірки без потрібного '
        'оновлення авторських тестів. LowForge за замовчуванням захищає початковий test_names.py від редагування, '
        'хоча цей fixture прямо просить його оновити; відповідні failures слід відносити до політики harness, '
        'а не приписувати нездатності моделі написати тест. У режимі 2 однієї компіляції недостатньо для доказу HTTP/UI/auth correctness; '
        'скорер окремо запускає функціональні й браузерні перевірки. '
        'Наявні failure logs дозволяють розрізняти JSON/protocol error, tool failure, context guard, budget timeout '
        'і поведінкові дефекти. Висновки стосуються resource_profile=low, planner=false, review=false; '
        'режим з окремим planner/reviewer у цю матрицю не входить.', '',
        '## Додаткові виміряні метрики', '',
        '| Модель | Режим | Harness | TTFT, медіана с | Native tool steps, медіана | Cached / reasoning, повернуто API | Зайві файли / рядки, медіана |',
        '|---|---:|---|---:|---:|---:|---:|']
    for model in ('gpt-6-luna','swift-iq2_xs'):
        for mode in (1,2):
            for tool in ('LowForge','OpenCode','Codex','Pi','Aider'):
                group=[r for r in rows if r['model']==model and r['mode']==mode and r['tool']==tool
                       and r['language']=='en' and r.get('phase','main')=='main']
                if not group:continue
                ttft=[x for r in group for x in r['wire_metrics'].get('ttft_seconds',[])]
                def returned(field):
                    values=[r['wire_metrics'].get('totals',{}).get(field) for r in group]
                    valid=[v for v in values if isinstance(v,int)]
                    return str(sum(valid)) if valid else '—'
                lines.append(f'| {model} | {mode} | {tool} | {median(ttft)} | '
                    f'{median([r.get("bridge_usage",{}).get("tool_steps") for r in group])} | '
                    f'{returned("cached")} / {returned("reasoning")} | '
                    f'{median([r["scope_metrics"]["extra_changed_files"] for r in group])} / '
                    f'{median([r["scope_metrics"]["extra_changed_lines"] for r in group])} |')
    lines += ['', 'Token totals — сума лише повернутих API лічильників; якщо usage частини викликів недоступний, '
        'це нижня межа. Повнота окремо в wire_metrics.usage_complete_by_field. '
        'TTFT вимірюється на upstream SSE; для буферизованого native Responses unavailable. '
        'Зайві файли визначено відносно явного списку очікуваних шляхів у scope_metrics; '
        'harness state files також видимі в повному changed. Для створення нового застосунку scope не зводиться до такого списку. '
        'LF steps, native tool steps та Aider generations не є тотожними одиницями; всі сирі значення залишено в all-runs.json. '
        'retry_metrics, check_metrics, structured command events і failure logs містять докази повторів/перевірок. '
        'Повторний tool signature сам по собі не доводить зациклення; навмисної ін’єкції помилок ця серія не робить.', '']
    lines+=['| Модель | Harness | Runs з доказом запуску тестової команди | Runs з tool errors | Approval timeout error lines |',
        '|---|---|---:|---:|---:|']
    for model in ('gpt-6-luna','swift-iq2_xs'):
        for tool in ('LowForge','OpenCode','Codex','Pi','Aider'):
            group=[r for r in rows if r['model']==model and r['tool']==tool
                and r['language']=='en' and r.get('phase','main')=='main']
            if not group:continue
            lines.append(f'| {model} | {tool} | '
                f'{sum(r["verification_behavior"]["test_command_event_seen"] for r in group)} / {len(group)} | '
                f'{sum(bool(r["verification_behavior"]["observed_tool_error_events"]) for r in group)} | '
                f'{sum(r["verification_behavior"]["approval_timeout_error_lines"] for r in group)} |')
    lines+=['','Це нижня межа структурованих доказів: parser читає command events Codex/OpenCode/Pi. '
        'LowForge host checks окремо в check_metrics; для автономних fixtures у цій low-конфігурації '
        'вони запускають compileall. Відсутність розпізнаної команди не доводить відсутності перевірки. '
        'Рядки про deadline automatic approval review позначають збій перевірки дозволів, '
        'а не рішення про небезпечність команди.', '']
    lines+=['## Контекст swift: фактичний сервер', '',
        '| Повторених слів | Prompt tokens сервера | HTTP | Факт із середини | Час, с |',
        '|---:|---:|---:|---|---:|']
    audit=ROOT/'benchmarks/results/harness-audit-20261021'
    quality=audit/'context-quality.json'
    if quality.exists():
        for row in json.loads(quality.read_text(encoding='utf-8')):
            count=(row.get('response',{}).get('usage') or {}).get('prompt_tokens','—')
            lines.append(f"| {row['target_repeated_words']} | {count} | {row['status']} | {'так' if row['recall_passed'] else 'відмова'} | {row['seconds']} |")
    lines+=['','Сервер відхилив 33084 prompt tokens: context=32768, requests are never truncated. '
        'На 32084 input tokens відповідь збережено. Це одна повторювана needle-проба на розмір, '
        'а не доказ якості довільного довгого коду. Початкові 64-output-token проби завершувалися length у reasoning; '
        'їх не використано як доказ втрати пам’яті. У quality-пробах cap=512. '
        '32000-word повтор мав 32079 cached tokens, тому його 10.969 с не є cold-prefill latency.', '',
        '## System prompt і tool overhead', '',
        '| Модель | Harness | Роль | System + schemas, bytes | o200k estimate, tokens |',
        '|---|---|---|---:|---:|']
    for item in measured:
        lines.append(f"| {item['model']} | {item['tool']} | {item['role']} | {item['system_and_tools_bytes']} | {item['o200k_estimate']} |")
    lines+=['','Це оцінка serialized system messages + tools, не точний tokenizer swift і не повний input. '
        'Фактичний input/output/cached/reasoning з API збережено в all-runs.json; unavailable залишено null. '
        'System messages та schemas окремо в prompts/. '
        'Доведена похибка старого byte/3 guard: Codex request оцінювався понад 16k, а сервер повернув input=10355; '
        'o200k estimate того body=12259. Рядки з хибним guard і read-only/never конфігурацією є діагностичними, '
        'вони не входять до основної Codex-серії --approve-for-me.', '',
        'Друга перевірка Native guard: serialized estimate=16175, фактичний Luna input=11747. '
        'Фінальний estimator рахує content/tool declarations, без HTTP JSON escaping і client_metadata. '
        'Це все ще o200k estimate, не точний tokenizer swift. Фактичний input cap додатково перевіряється за usage API. '
        'Це обмеження оцінювання, його не можна називати відмовою фізичного context window моделі.', '',
        'Codex автоматично запитує окремий alias codex-auto-review. У same-model серії цей alias явним чином '
        'нормалізовано до gpt-6-luna або swift-iq2_xs на тому самому native Responses маршруті; '
        'вхідні оригінальні aliases видно в capture/*client.json. Отже, це вимірювання coding + approval review '
        'тією самою benchmark-моделлю, а не оцінка окремої штатної OpenAI review-моделі. '
        'Automatic review не обходився; його failures/declined commands залишено окремими метриками.', '',
        '## Prefix і кешування LowForge', '']
    lf=[row for row in rows if row['tool']=='LowForge']
    prefixes=[p for row in lf for p in row['wire_metrics']['prefixes']]
    lines += [f"Перевірено {len(prefixes)} пар послідовних запитів LowForge. "
        f"Повний попередній messages-масив залишився префіксом у {sum(p['previous_messages_are_prefix'] for p in prefixes)} пар. "
        'Engine перебудовує system+user context, а не append-only chat history. '
        'Поле step, files, observations і feedback змінюються; стабільний system prefix не означає стабільності всього user context. '
        'Спільний byte prefix і cached_tokens кожного наступного запиту наведено в all-runs.json → wire_metrics.prefixes.', '',
        'Автостискання детерміноване, без додаткового LLM-виклику: поріг 80% від context_chars та UTF-8/3 input estimate; '
        'прибираються старі повні observations, старі кроки, середини великих reports та надлишок file tree. '
        'Goal, plan, acceptance criteria, tool contracts і статус/підпис verification збережено. '
        'Пропущені файли позначаються для повторного читання. Неподільний надвеликий goal не обрізається; hard guard лишається. '
        'auto_compact=false дає контроль для A/B. Телеметрія: context_compactions у run result. '
        'Механічна коректність не доводить приросту acceptance на довгих задачах.', '',
        'Окремі context-pressure runs з input cap=4000 містяться в all-runs.json і не входять до основних таблиць; '
        'вони порівнюють той самий автономний auth fixture з auto_compact=false/true. '
        'Це контроль при штучному тиску на контекст, а не оцінка продуктивності при стандартному cap=16000.', '',
        '| Модель | Auto compact | Status | Acceptance | Час, с | API calls | Події стискання |',
        '|---|---|---|---:|---:|---:|---:|']
    for row in rows:
        if row.get('phase')!='context-pressure':continue
        compactions=row.get('context_compactions') or []
        lines.append(f'| {row["model"]} | {row["compaction"]} | {row["status"]} | '
            f'{row["acceptance"]:.3f} | {row["duration_seconds"]:.3f} | '
            f'{row["wire_metrics"]["requests"]} | {len(compactions)} |')
    lines += ['',
        '## Окрема українська серія', '',
        '| Модель | Harness | Fixture | EN N / UK N | Медіана EN / UK, с | Acceptance EN / UK | API calls EN / UK | Tool steps EN / UK | Input tokens EN / UK | Output tokens EN / UK |',
        '|---|---|---|---:|---:|---:|---:|---:|---:|---:|']
    for model in ('gpt-6-luna','swift-iq2_xs'):
        for tool in ('LowForge','OpenCode','Codex','Pi','Aider'):
            for task in ('py-bugfix','large-function','rename-callers','add-parameter'):
                en=[r for r in rows if (r['model'],r['tool'],r['task_id'],r['language'])==(model,tool,task,'en')]
                uk=[r for r in rows if (r['model'],r['tool'],r['task_id'],r['language'])==(model,tool,task,'uk')]
                if not uk:continue
                score_mean=lambda group:f'{statistics.mean(r["acceptance"] for r in group):.3f}' if group else '—'
                lines.append(f'| {model} | {tool} | {task} | {len(en)} / {len(uk)} | '
                    f'{median([r["duration_seconds"] for r in en])} / {median([r["duration_seconds"] for r in uk])} | '
                    f'{score_mean(en)} / {score_mean(uk)} | '
                    f'{median([r["wire_metrics"]["requests"] for r in en])} / {median([r["wire_metrics"]["requests"] for r in uk])} | '
                    f'{median([r.get("bridge_usage",{}).get("tool_steps") for r in en])} / {median([r.get("bridge_usage",{}).get("tool_steps") for r in uk])} | '
                    f'{median([r["wire_metrics"].get("totals",{}).get("input") for r in en])} / {median([r["wire_metrics"].get("totals",{}).get("input") for r in uk])} | '
                    f'{median([r["wire_metrics"].get("totals",{}).get("output") for r in en])} / {median([r["wire_metrics"].get("totals",{}).get("output") for r in uk])} |')
    lines+=['','Мовна серія має чотири перекладені контракти; решта коду, tools і тестів англійські. '
        'Input/output tokens кожного run збережено в all-runs.json. Без парних повторів і контролю кешу відсоток «втрати через мову» не встановлюється.', '',
        '## Acceptance та причини провалів', '',
        'Приховані тести поза fixture не передавалися агенту. Для Web є Playwright, viewport 360/1280 і PNG. '
        'Скорер перевіряє реальний HTTP/CLI contract, persistence, input validation, authentication cookies/хешування, '
        'існування й запуск авторських тестів. Тести не покривають повний security audit або всю специфікацію. '
        'Для legacy fixtures наявні незалежні тести видимі агенту, але scorer відновлює trusted copies. '
        'Контроль тестів для нового add-parameter перевіряє додані cases; old тестові fixtures не можна послаблювати.', '',
        'Acceptance — частка case-груп, а не частка окремих assertions або відсоток готових features. '
        'Калібрування [незмінених fixtures](../harness-audit-20261021/baseline-acceptance/results.json) '
        'дало 0 для всіх задач, крім rename-callers: там baseline=0.5, бо перевірка збереження старої поведінки '
        'проходить ще до перейменування. Отже, 0.5 без змін у файлах не є прогресом агента. '
        'Повний pass потребує також нового символу без старого alias; baseline та різниця до нього є в all-runs.json.', '',
        '| Run | Status | Acceptance | Причина / доказ |','|---|---|---:|---|']
    for row in rows:
        if row['acceptance_result']['passed']:continue
        problems=[str(c.get('error',c.get('name',''))) for c in row['acceptance_result'].get('cases',[]) if not c['passed']]
        if not problems:
            details=row['acceptance_result'].get('details') or {}
            problems=[details.get('output_tail','Unknown; inspect harness and wire logs')[-600:]]
        reason='; '.join(problems).replace('\n',' ').replace('|','/')[:280]
        flags=row['failure_analysis']['observed_harness_flags']
        if flags:reason+='; observed: '+', '.join(flags)
        lines.append(f"| [{Path(row['evidence']).parent.name}](../{row['evidence']}) | {row['status']} | {row['acceptance']:.3f} | {reason} |")
    lines += ['', '## Відоме blocked / не виконано', '',
        'OpenHands: CLI не встановлено; Docker client є, daemon pipe docker_engine відсутній. '
        'Це блокування середовища, а не доведена протокольна несумісність. '
        'Goose: необов’язковий додатковий harness не встановлено й не виміряно. '
        'Історичний Claude Code через Anthropic→ChatGPT bridge — «інша зв’язка», збережена лише в historical-inventory.json.', '',
        'OpenCode + swift: правильна конфігурація збережена у harness-audit-20261021/opencode-strata.json; '
        'provider @ai-sdk/openai-compatible, baseURL /v1, apiKey {env:LOWFORGE_STRATA_KEY}. '
        'Діагностичний retry записав HTTP 200 і реальні requests; перший дослід з DEBUG був помилкою регістру CLI logging flag, '
        'після виправлення debug виник timeout на 180 с під час паралельних context probes. '
        'Це не доводить причину минулої незбереженої помилки. Дослівні логи та curl replay лежать у '
        'harness-audit-20261021/opencode-retry/. Protocol probes окремо підтвердили URL, model id, auth, stream, '
        'tools, token aliases і system/developer. Підміни Strata на інший upstream не було.', '',
        '## Квота та вартість', '',
        'Usage snapshots: harness-audit-20261021/usage-snapshots.json. Це account-wide Plus usage, '
        'до якого входять цей чат і діагностика; приписувати всю різницю одному harness не можна. '
        'Грошова ціна subscription route не обчислюється з вигаданих тарифів. Aider/Pi price metadata не є виміряною вартістю.', '',
        '## Відтворення та докази', '',
        'Runner: benchmarks/run_extended.py; fixtures: benchmarks/extended_fixtures.py та benchmarks/fixtures/; '
        'hidden scorer: benchmarks/hidden_acceptance.py + hidden_browser.cjs. '
        'Кожен run містить result.json, harness.log, wire.json і capture/. '
        'Браузерні знімки зібрані в [окремому індексі](screenshots.md). '
        'Фікстури ніколи не перезаписуються повторним run: runner має resume для завершених записів і відмовляється повторно використати незавершений workspace. '
        'Початкові джерела до патчів: harness-audit-20261021/prepatch-source/. '
        'До зміни: 219 tests OK. Після context compaction та розширення fixtures: 225 tests OK; '
        'після language regressions: 227 tests OK. Остаточний suite, включно з instrumented SSE regression, '
        'та regression SSE framing дав 232 tests OK; лог: harness-audit-20261021/tests-final.log.', '',
        '## Інвентаризація попередніх результатів', '',
        'Індекс [historical-inventory.json](../harness-audit-20261021/historical-inventory.json) '
        'зберігає file + JSON pointer для кожного знайденого evidence record. '
        'Suite, run і acceptance можуть посилатися на той самий запуск, тому кількість records не є N і не додається до нової матриці.', '',
        '| Harness | Модель | Знайдені fixtures | Evidence records (не N) |',
        '|---|---|---|---:|']
    archive=ROOT/'benchmarks/results/harness-audit-20261021/historical-inventory.json'
    if archive.exists():
        grouped=defaultdict(list)
        for item in json.loads(archive.read_text(encoding='utf-8')).get('records',[]):
            grouped[str(item.get('tool') or item.get('harness') or 'не вказано'),
                    str(item.get('model') or 'не вказано')].append(item)
        for (tool,model),records in sorted(grouped.items()):
            tasks=sorted({str(r.get('task_id') or r.get('task') or 'не вказано') for r in records})
            label=tool+' (інша зв’язка)' if 'claude' in tool.lower() else tool
            lines.append(f'| {label.replace("|","/")} | {model.replace("|","/")} | '
                f'{", ".join(tasks).replace("|","/")} | {len(records)} |')
    lines += ['',
        'Офіційні джерела перевірено 21.10.2026: '
        '[OpenCode providers](https://dev.opencode.ai/docs/providers), '
        '[Codex providers / Responses](https://learn.chatgpt.com/docs/config-file/config-reference), '
        '[Codex Windows sandbox](https://learn.chatgpt.com/docs/windows/windows-sandbox), '
        '[Aider OpenAI-compatible](https://aider.chat/docs/llms/openai-compat.html), '
        '[Pi models](https://pi.dev/docs/latest/models-configuration), '
        '[OpenHands local LLMs](https://github.com/OpenHands/docs/blob/main/openhands/usage/llms/local-llms.mdx), '
        '[Goose providers](https://github.com/aaif-goose/goose/blob/main/documentation/docs/getting-started/providers.md).', '']
    (out/'lowforge-two-mode-20261021.md').write_text('\n'.join(lines),encoding='utf-8')
    print('Report runs:',len(rows))


if __name__=='__main__':main()
