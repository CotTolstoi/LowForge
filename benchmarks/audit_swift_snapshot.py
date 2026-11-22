"""Read-only audit of a fixed schedule prefix; never reruns or rescores candidates."""
from __future__ import annotations

import collections
import hashlib
import json
import math
from pathlib import Path
import re
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
CAMPAIGN = ROOT / 'benchmarks/results/matrix-swift-streamed-20261021'
OUT = ROOT / 'benchmarks/results/swift-audit-129-20261021'
TOOLS = ('LowForge', 'OpenCode', 'Codex', 'Pi', 'Aider')
LIMIT = 129


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def slug(job):
    value = f"{job['model']}-{job['task']}-{job['tool'].lower()}-{job['language']}-{job['round_']}"
    if job.get('compaction', True) is False:
        value += '-uncompacted'
    if job.get('input_cap', 16000) != 16000:
        value += f"-input{job['input_cap']}"
    return value


def wilson(k, n):
    if not n:
        return None
    z = 1.959963984540054
    den = 1 + z*z/n
    center = (k/n + z*z/(2*n))/den
    radius = z*math.sqrt(k/n*(1-k/n)/n + z*z/(4*n*n))/den
    return [max(0, center-radius), min(1, center+radius)]


def events(text):
    try:
        value = json.loads(text)
        return value if isinstance(value, list) else [value]
    except ValueError:
        result = []
        for line_no, line in enumerate(text.splitlines(), 1):
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    value['_line'] = line_no
                    result.append(value)
            except ValueError:
                pass
        return result


def tool_events(ev, tool):
    result = []
    for e in ev:
        if tool == 'Pi' and e.get('type') == 'tool_execution_start':
            result.append({'name': e.get('toolName'), 'args': e.get('args'),
                           'line': e.get('_line'), 'id': e.get('toolCallId')})
        elif tool == 'OpenCode' and e.get('type') == 'tool_use':
            part = e.get('part') or {}
            state = part.get('state') or {}
            result.append({'name': part.get('tool'), 'args': state.get('input'),
                           'line': e.get('_line'), 'status': state.get('status'),
                           'error': state.get('error'), 'output': state.get('output')})
        elif tool == 'Codex' and e.get('type') == 'item.completed':
            item = e.get('item') or {}
            if item.get('type') == 'command_execution':
                result.append({'name': 'exec_command', 'args': {'command': item.get('command')},
                               'line': e.get('_line'), 'status': item.get('status'),
                               'output': item.get('aggregated_output'), 'exit_code': item.get('exit_code')})
    return result


def inspect(job, index):
    folder = CAMPAIGN / slug(job)
    file = folder / 'result.json'
    r = load(file)
    text = (folder/'harness.log').read_text(encoding='utf-8')
    ev = events(text)
    wire = load(folder/'wire.json') if (folder/'wire.json').exists() else []
    captures = [load(f) for f in sorted((folder/'capture').glob('*response.json'))]
    stale_capture = bool(captures or wire) and r.get('bridge_usage', {}).get('requests') == 0
    # Resuming an interrupted run reused the result directory, not the workspace.
    # Old wire/capture files can remain when the resumed run never reached the bridge.
    # They must not be attributed to the final run.
    if stale_capture:
        captures, wire = [], []
    tools = tool_events(ev, r['tool'])
    ends = {e.get('toolCallId'): e for e in ev if e.get('type') == 'tool_execution_end'}
    for t in tools:
        end = ends.get(t.get('id'))
        if end:
            t.update(result=end.get('result'), isError=end.get('isError'))
    test_tools = [t for t in tools if t['name'] in ('bash', 'shell', 'exec_command')
                  and re.search(r'unittest|pytest|test[\w./\\-]*\.(?:py|js)|node\s+--test|dotnet\s+(?:test|run)|npm\s+test',
                                str((t.get('args') or {}).get('command', '')), re.I)]
    response_reasons = []
    empty = 0
    native_calls = []
    for response in captures:
        for c in response.get('choices', []):
            response_reasons.append(c.get('finish_reason'))
            m = c.get('message') or {}
            empty += int(not m.get('content') and not m.get('tool_calls'))
            native_calls.extend(m.get('tool_calls') or [])
    wire_errors = [w['error'] for w in wire if w.get('error')]
    pi_errors = []
    for e in ev:
        candidates = list(e.get('messages', [])) + ([e['message']] if isinstance(e.get('message'), dict) else [])
        for m in candidates:
            if isinstance(m, dict) and m.get('role') == 'assistant' and m.get('errorMessage'):
                pi_errors.append(m['errorMessage'])
    terminal = []
    if r['tool'] == 'LowForge':
        terminal = [e.get('text', '') for e in ev[-4:]]
    else:
        terminal = [str(e.get('error') or e.get('message')) for e in ev
                    if e.get('type') in ('error', 'turn.failed')]
    lower = (text + '\n' + '\n'.join(wire_errors)).lower()
    repeats = collections.Counter(json.dumps([t['name'], t.get('args')], sort_keys=True) for t in tools)
    findings = []
    if stale_capture:
        findings.append('stale wire/captures excluded: final result has 0 bridge requests')
    if '10013' in lower:
        findings.append('WinError10013')
    if pi_errors:
        findings.append('Pi errors: ' + ' | '.join(sorted(set(pi_errors))))
    if r.get('bridge_usage', {}).get('requests') == 0:
        findings.append('0 bridge requests')
    if 'local byte budget' in lower:
        findings.append('decoded output byte cap exceeded')
    if 'length' in response_reasons or any(w.get('response', {}).get('status') == 'incomplete' for w in wire):
        findings.append('explicit length/incomplete')
    if re.search(r'estimated input.*(?:exceed|budget)', lower):
        findings.append('local estimated input cap')
    if 'blocked by policy' in lower:
        findings.append('policy rejected commands')
    if 'automatic permission approval review did not finish' in lower:
        findings.append('approval review deadline')
    if 'порожня відповідь' in lower:
        findings.append('text parser saw empty content')
    if 'зміна початкового тесту заборонена' in lower:
        findings.append('original test edit blocked')
    if native_calls:
        findings.append(f'{len(native_calls)} native tool calls in upstream Chat responses')
    if max(repeats.values(), default=0) >= 3:
        findings.append(f'max identical tool signature repeats={max(repeats.values())}; loop not inferred automatically')
    ar = r['acceptance_result']
    cases = ar.get('cases')
    counts = {'passed': sum(c['passed'] for c in cases), 'total': len(cases), 'unit': 'explicit-case'} if cases is not None else {
        'passed': int(ar['passed']), 'total': 1, 'unit': 'trusted-suite'}
    errors = [{'name': c['name'], 'error': c.get('error', '')} for c in cases or [] if not c['passed']]
    if cases is None and not ar['passed']:
        errors = [{'name': 'trusted-suite', 'error': ar.get('details', {}).get('output_tail', '')}]
    return {'id': slug(job), 'schedule_index': index, 'job': job, 'result': r,
            'result_sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
            'log_sha256': hashlib.sha256((folder/'harness.log').read_bytes()).hexdigest(),
            'counts': counts, 'full_pass': bool(ar['passed']), 'findings': findings,
            'terminal_errors': terminal, 'acceptance_failures': errors,
            'wire_errors': wire_errors, 'pi_errors': sorted(set(pi_errors)), 'tool_events': tools,
            'test_tool_events': test_tools, 'native_calls': native_calls,
            'finish_reasons': dict(collections.Counter(response_reasons)),
            'empty_chat_responses': empty, 'max_identical_tool_signature': max(repeats.values(), default=0),
            'log_line_count': len(text.splitlines()), 'evidence': str(file.relative_to(ROOT)).replace('\\', '/')}


LABELS = {
    'infrastructure': 'Збій інфраструктури / з’єднання',
    'protocol': 'Формат / контракт дій LowForge',
    'context': 'Локальний input cap, не серверний context overflow',
    'truncation': 'Обрізання local decoded-output guard',
    'unverified': 'Завершив без створення та запуску тестів',
    'behavior': 'Код не виконав перевірений контракт',
    'timeout': 'Таймаут як самостійна встановлена причина',
    'loop': 'Доведене непродуктивне зациклення',
    'correct-code': 'Доведено правильний код, помилковий scorer',
}


def classify(row):
    r = row['result']
    tool, task = r['tool'], r['task_id']
    req = r['bridge_usage']['requests']
    if req == 0:
        return 'infrastructure', 'Фінальний result: 0 bridge requests. ' + (
            'Лог містить WinError 10013; три безуспішні спроби з’єднання з loopback API.' if tool == 'LowForge' else
            'Pi повідомляє Connection error.; код виходу 0 не означає успіх моделі.' if tool == 'Pi' else
            'Лог: Transport: Unable to connect. Увесь run вичерпав час; точний мережевий шар із цього логу не встановлено.')
    if tool == 'LowForge':
        if task == 'add-parameter':
            return 'protocol', ('4 із 5 відповідей не є об’єктом потрібного контракту. Єдиний об’єкт містить sep замість separator '
                                'і literal \\n; batch зупинено захистом test_names.py до застосування. Змін і перевірок 0. '
                                'Супутня причина: конфлікт protect_tests із вимогою редагувати цей тест.')
        return 'protocol', ('Upstream повертає native tool_calls із порожнім content, хоча LowForge чекає текстовий JSON actions. '
                            'Подальші відповіді — неправильний JSON/escaping/кілька блоків. Entry point не створено. '
                            'Це не доведено порожня відповідь сервера: tool_calls містять дії.')
    if tool == 'OpenCode':
        detail = {'autonomous-api': 'Авторські тести падають; ' + ('ServerTest.base відсутній.' if r['round'] == 1 else 'HTTP connection закривається, тести керування сервером теж падають.'),
                  'autonomous-auth': 'HTTP/browser/syntax пройдені; авторські тести мають socket/DB cleanup errors на Windows.'}[task]
        return 'context', 'Остання відмова: Estimated input перевищує 16000, HTTP 400 від локального admission guard. ' + detail
    if task in ('autonomous-api', 'autonomous-auth') and r['round'] == 1:
        detail = 'server.py не створено; у трасі також є помилки шляхів і доступ до sibling workspace.' if task == 'autonomous-api' else 'Файл створено, але wrong-password HTTP контракт не пройдено; останній запит обірвано guard-ом.'
        return 'truncation', 'wire.json: Streaming output exceeded the local byte budget. Це decoded-output guard, не SSE framing cap. ' + detail
    if task == 'autonomous-site' and r['round'] == 1:
        return 'context', 'Estimated input 16316 > 16000. Browser і syntax пройдені; авторський JS-набір має 3 failures після кількох спроб виправлення.'
    if task == 'autonomous-auth' and r['round'] == 2:
        return 'context', ('Estimated input 16144 > 16000. Раніше був finish_reason=length; згодом файл переписано. '
                           'HTTP/browser/syntax pass, авторський test_session_expires очікує 401, отримує 200. '
                           'Відсутність помилки у shell exit не є pass: команда з tail приховала код завершення тестів.')
    if task == 'autonomous-site' and r['round'] == 2:
        return 'unverified', ('Фінальна відповідь закінчилася фразою “I’ll write a test suite using Node’s built-”, '
                              'finish_reason=stop, не length. Тестів немає; browser/syntax pass. '
                              'Причину передчасного stop сервер не пояснює; назвати це обрізанням без доказу не можна.')
    if task == 'autonomous-cli' and r['round'] == 1:
        return 'behavior', ('8 авторських тестів пройшли, але для відсутнього ID програма повертає nonzero без stderr. '
                            'Незалежний persistent_command_flow відхилив це: Missing IDs need an English error. '
                            'Це завершення з перевіркою, але неповним покриттям контракту.')
    raise AssertionError('Unclassified failure: ' + row['id'])


def link(row, name='result.json', label=None):
    return f'[{label or row["id"]}](../matrix-swift-streamed-20261021/{row["id"]}/{name})'


def matrix(rows, strict=False, require_traffic=False):
    tasks = sorted({r['result']['task_id'] for r in rows})
    selected = []
    lines = ['| Завдання | Повтори | ' + ' | '.join(TOOLS) + ' |', '|---|---|' + '---|'*len(TOOLS)]
    for task in tasks:
        group = [r for r in rows if r['result']['task_id'] == task]
        common = set.intersection(*[{r['result']['round'] for r in group if r['result']['tool'] == t} for t in TOOLS])
        if strict:
            common = {rep for rep in common if len({r['result']['budgets']['time_seconds'] for r in group if r['result']['round'] == rep}) == 1}
            if require_traffic:
                common = {rep for rep in common if all(r['result']['bridge_usage']['requests'] > 0 for r in group if r['result']['round'] == rep)}
        else:
            common = None
        cells = []
        for tool in TOOLS:
            sel = [r for r in group if r['result']['tool'] == tool and (common is None or r['result']['round'] in common)]
            selected.extend(sel)
            n, k = len(sel), sum(r['full_pass'] for r in sel)
            cp = sum(r['counts']['passed'] for r in sel)
            ct = sum(r['counts']['total'] for r in sel)
            suite = '†' if sel and sel[0]['counts']['unit'] == 'trusted-suite' else ''
            infra = sum(r['result']['bridge_usage']['requests'] == 0 for r in sel)
            cells.append(f'{n}; {cp}/{ct}{suite}; {k}/{n}' + (f' (I={infra})' if infra else ''))
        lines.append(f'| {task} | {",".join(map(str, sorted(common))) if common is not None else "наявні"} | ' + ' | '.join(cells) + ' |')
    return lines, selected


def codex_audit(rows):
    result = []
    for row in rows:
        if row['result']['tool'] != 'Codex':
            continue
        folder = CAMPAIGN/row['id']
        text = (folder/'harness.log').read_text(encoding='utf-8')
        wire = load(folder/'wire.json') if (folder/'wire.json').exists() else []
        if row['result']['bridge_usage']['requests'] == 0:
            wire = []
        reviewers = [w for w in wire if 'You are judging one planned coding-agent action' in json.dumps(w['request'])]
        outputs = [o for w in wire for o in w.get('response', {}).get('output', [])]
        review_calls = [o for w in reviewers for o in w.get('response', {}).get('output', []) if o.get('type') in ('custom_tool_call','function_call')]
        decisions = []
        for w in reviewers:
            response = w.get('response', {})
            content = ''.join(c.get('text', '') for o in response.get('output', []) if o.get('type') == 'message' for c in o.get('content', []))
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict) and parsed.get('outcome') in ('allow', 'deny'):
                    decisions.append(parsed['outcome'])
            except ValueError:
                pass
        responses = [w['response'] for w in wire if 'response' in w]
        result.append({'id': row['id'], 'requests_accounted': row['result']['bridge_usage']['requests'],
                       'wire_requests': len(wire), 'routes': dict(collections.Counter(w['route'] for w in wire)),
                       'valid_response_objects': sum(r.get('object') == 'response' for r in responses),
                       'empty_response_outputs': sum(not r.get('output') for r in responses),
                       'response_output_types': dict(collections.Counter(o.get('type') for o in outputs)),
                       'review_requests': len(reviewers), 'review_tool_calls': len(review_calls),
                       'review_json_decisions': decisions,
                       'policy_rejection_log_lines': sum('ERROR ' in l and 'blocked by policy' in l for l in text.splitlines()),
                       'review_deadline_log_lines': sum('ERROR ' in l and 'automatic permission approval review did not finish' in l for l in text.splitlines()),
                       'review_failure_log_lines': sum('ERROR ' in l and 'automatic approval review failed' in l.lower() for l in text.splitlines()),
                       'terminal_errors': row['terminal_errors'], 'command_events': row['tool_events'],
                       'changed': row['result'].get('changed', [])})
    save(OUT/'codex-diagnostics.json', result)
    return result


def build_report(rows, totals):
    failures = [r for r in rows if not r['full_pass'] and r['result']['tool'] in ('LowForge', 'Pi', 'OpenCode')]
    counts = collections.Counter()
    ledger = ['# Кожен невдалий запуск: LowForge, Pi, OpenCode', '',
              'Одна основна категорія — остання встановлена перешкода; супутні дефекти наведено окремо. '
              'Вона не доводить, що усунення лише цієї причини автоматично дасть pass.', '',
              '| Запуск / сирі докази | Основна категорія | Пояснення |', '|---|---|---|']
    for r in failures:
        category, detail = classify(r)
        r['primary_category'], r['classification_detail'] = category, detail
        counts[r['result']['tool'], category] += 1
        ledger.append(f'| {link(r)} · {link(r,"harness.log","log")} | {LABELS[category]} | {detail} |')
    assert sum(counts.values()) == len(failures) == 42
    save(OUT/'failures-classified.json', failures)
    (OUT/'failure-ledger.md').write_text('\n'.join(ledger)+'\n', encoding='utf-8')
    raw, _ = matrix(rows)
    balanced, selected = matrix(rows, strict=True)
    traffic_table, traffic_selected = matrix(rows, strict=True, require_traffic=True)
    assert len(selected) == 80
    assert len(traffic_selected) == 55
    intro = ['Формат клітинки: **N запусків; пройдені/виконані перевірки; повні проходження/N**. '
             '† — один результат trusted suite, а не один внутрішній unit test. '
             'I — спроби з 0 bridge requests: це інфраструктурні втрати, не оцінка коду. '
             'Codex показано лише як діагностику конфігурації.', '']
    (OUT/'matrix-all.md').write_text('\n'.join(['# Усі 129 спроб', '']+intro+raw)+'\n', encoding='utf-8')
    (OUT/'matrix-balanced.md').write_text('\n'.join(['# Спільні повтори та однакові часові бюджети', '']+intro+balanced)+'\n', encoding='utf-8')
    (OUT/'matrix-common-traffic.md').write_text('\n'.join(['# Однакові бюджети, спільні повтори, ненульовий traffic у всіх', '']+intro+traffic_table)+'\n', encoding='utf-8')
    codex = codex_audit(rows)
    save(OUT/'matched-runs.json', {'selection': 'task + language + repeat shared by all five; identical time cap across five',
                                 'runs': [r['id'] for r in selected]})
    lines = ['# Swift: аудит зафіксованих 129/197 спроб', '',
             '21.10.2026, Europe/Kyiv. Зріз — перші 129 записів schedule.json; це саме попередньо наведені '
             '25 LowForge, 24 OpenCode, 24 Codex, 27 Pi, 29 Aider. Нові результати не домішано. '
             'Джерела перечитано, кандидати не запускалися та не перескорювалися. '
             'snapshot.json містить результати, індекси розкладу, SHA-256 результатів і логів.', '',
             '## 1. Виправлення попередніх цифр', '',
             'У попередньому PowerShell-зведенні відсутній cases перетворився на @($null) з Count=1, '
             'але passed=false. Тому кожен із 47 legacy suite-результатів був помилково порахований як одна '
             'невдала перевірка; 25 успішних suite-результатів пропущено. '
             'Також повні проходження для цих задач не враховано: їх 45/129, а не 20/129. '
             'Старі 10/38, 27/49, 2/33, 33/54, 19/49 не є коректними acceptance-частками.', '',
             '| Harness | N | Явні cases pass/total | Trusted suites pass/total | Повний pass/N |',
             '|---|---:|---:|---:|---:|']
    for r in totals:
        lines.append(f'| {r["tool"]} | {r["runs"]} | {r["explicit_pass"]}/{r["explicit_total"]} | {r["suite_pass"]}/{r["suite_total"]} | {r["full_pass"]}/{r["runs"]} |')
    lines += ['', 'Це облік, не порівняння якості. Cases усередині запуску залежні; suite — інша одиниця. '
              'Тому глобальний відсоток із змішаних знаменників не використано.', '',
              '## 2. Спільні завдання × харнес', '',
              'Усі 11 задач мають повтори EN-1 і EN-2 в кожного харнесу: 110 спроб. '
              'У 6 задач часовий cap повтору 2 відрізняється між харнесами (600 проти 1200 с); '
              'ці 30 спроб додатково вилучено зі зіставної таблиці. Залишилося 80 спроб: '
              '16 спільних task/repeat × 5. Для кожної зіставної групи prompt_sha256 і fixture_sha256 збігаються. '
              'У [матриці 80 спроб](matrix-balanced.md) нуль запитів до bridge явно позначено I; '
              'такі спроби не дають свідчень про здатність моделі. '
              'Тому основна таблиця нижче додатково вимагає ненульових запитів у всіх: '
              'це EN-1 усіх 11 задач, 55 спроб, N=1 у кожній клітинці. '
              'Codex показано як діагностику, але вилучено з висновків про якість через зламаний approval workflow.', ''] + intro + traffic_table
    lines += ['', 'У [повній матриці](matrix-all.md) наведено всі наявні спроби, включно з непарними повторами 3. '
              'Окремий збалансований перелік: [matched-runs.json](matched-runs.json). '
              'Після вилучення Codex зі статистики якості залишається 44 спроби з API traffic, '
              'по одному спостереженню на харнес × задачу. Цю таблицю не підсумовано в рейтинг.', '',
              '### Невизначеність', '',
              '95% інтервали Вілсона наведено для бінарного повного проходження запуску, не для залежних cases. '
              'Це умовні описові інтервали: повтори тих самих fixtures і спільний сервер не забезпечують '
              'незалежної вибірки нових задач.', '',
              '| Повні проходження | 95% Wilson |', '|---|---:|']
    for k,n in [(0,1),(1,1),(0,2),(1,2),(2,2)]:
        lo,hi=wilson(k,n)
        lines.append(f'| {k}/{n} | {100*lo:.1f}–{100*hi:.1f}% |')
    lines += ['', 'Усі ці інтервали перекриваються. Це саме по собі не є тестом різниці; '
              'доказу відмінності та рангу немає. Не виконувались post-hoc тести по багатьох парах '
              'і не видається похибка одного fixture за узагальнення на coding tasks.', '',
              '## 3. Знаменники й 41 проти 39', '',
              '39 запланованих спроб на харнес = 7 вузьких задач × 3 повтори + 2 додаткові large-function '
              '+ 4 автономні × 3 повтори + 4 UK language probes = 35 EN + 4 UK. '
              'LowForge має додаткові 2 context-pressure спроби autonomous-auth при input_cap=4000 '
              '(compaction off/on), отже 41. У цьому зрізі 129 немає жодної UK або pressure-спроби. '
              'Тому 41 — план, фактично тут 25 LowForge; додаткові pressure probes треба звітувати окремо.', '',
              'Знаменники cases різняться з трьох причин: різні задачі/повтори в незавершеному розкладі; '
              'різна гранулярність oracle (suite проти named cases); early return required_entry_point '
              'після відсутнього app.py/server.py/index.html. Для створеного CLI є 5 named checks, '
              'для відсутнього app.py — лише 1. Це зменшує число виконаних перевірок, не пом’якшує failure. '
              'Rename-callers має baseline 1/2 без жодних змін: частковий pass не доводить роботу моделі.', '',
              '## 4. Кожна невдача та зведення причин', '',
              'Повний [реєстр 42 невдач](failure-ledger.md) має окремий рядок для кожного run, '
              'посилання на result/log, основну перешкоду та супутні дефекти; машинний [JSON](failures-classified.json).', '',
              '| Основна зафіксована перешкода | LowForge | Pi | OpenCode |', '|---|---:|---:|---:|']
    for category,label in LABELS.items():
        lines.append(f'| {label} | {counts["LowForge",category]} | {counts["Pi",category]} | {counts["OpenCode",category]} |')
    lines += [f'| Разом | {sum(counts["LowForge",c] for c in LABELS)} | {sum(counts["Pi",c] for c in LABELS)} | {sum(counts["OpenCode",c] for c in LABELS)} |', '',
              'Не плутати основні категорії та супутні події. OpenCode має 8 whole-run timeout, '
              'але в цих 8 лог містить Unable to connect і фінальний result має 0 bridge requests: '
              'їх віднесено до infrastructure, а не двічі до timeout. У LowForge 9 таких втрат мають '
              'прямий WinError 10013; у Pi — 9 Connection error. Точну першопричину заборони сокетів '
              '(sandbox/firewall/process token тощо) логи не встановлюють.', '',
              'Input cap: OpenCode 16114, 16802, 17669 > 16000; Pi 16316 і 16144 > 16000. '
              'Це локальний estimator/admission, не відмова сервера на межі 32k. '
              'Окремо Pi auth-2 мав earlier finish_reason=length, але продовжився; фінальне припинення — input cap. '
              'Pi auth-1/api-1 обірвані decoded-output byte guard; це не попередній SSE-framing bug.', '',
              'В OpenCode api-1/auth-1 та Pi site-1/auth-2 зовнішні функціональні кейси пройдені, '
              'але авторські тести впали. Це не доказ повністю правильного коду чи помилки hidden oracle: '
              'наприклад ServerTest.base відсутній; SQLite не закрито перед Windows cleanup; '
              'session-expiry assertion отримує 200 замість 401. У Pi CLI-1 свої 8 тестів пройшли, '
              'але незалежний тест знайшов nonzero без English stderr для відсутнього ID.', '',
              'Повторні виклики існують, але сам повтор команди не доводить зациклення. '
              'В цих 42 невдачах не встановлено окремої причини «зациклення»; вона не підставлена за таймаутом. '
              'Так само не доведено жодного «код правильний, помилковий scorer». '
              'Історичний scorer hash не записано в result.json, тому за цими файлами не можна '
              'довести одну й ту саму ревізію scorer для всіх спроб. Збережені results — історичні оцінки, '
              'не нова перевірка поточною версією hidden_acceptance.py. Хеш поточної '
              'версії додається до metadata; для наступної серії потрібен заморожений scorer revision.', '',
              'Виявлено також залишкові captures від попередньої перерваної спроби OpenCode site-2: '
              'фінальний result має 0 requests, але в каталозі лишилися старі wire/capture. '
              'Їх вилучено з attribution у цьому аудиті. Доказ current run — його harness.log/result.json; '
              'кількість залишкових файлів не використано як фактичні запити.', '',
              '## 5. Повні траси: add-parameter, EN-1, Pi проти LowForge', '',
              'Це один і той самий prompt та fixture SHA, output 4096, input 16000, timeout 1200. '
              'Вибір цілеспрямований: діагностичний приклад requested divergence, не оцінка частоти причин.', '',
              '| Етап | Pi | LowForge |', '|---|---|---|',
              '| Початкова інформація | bash ls/find; read names.py, test_names.py, app.py | Усі три тексти вже передані host у observations першого запиту |',
              '| Model calls | 5 | 5 |',
              '| Реальні інструменти | 7: 2 bash, 3 read, 2 write | 0 застосованих дій; check_metrics.runs=0 |',
              '| Перша відповідь | Починає огляд | Масив actions замість об’єкта; parser reject |',
              '| Правка | names.py: keyword-only separator; test_names.py: 3 тести | Call 2: формально об’єкт, але sep замість separator і literal \\n; batch rejected через protect_tests |',
              '| Подальші кроки | Після write виконує unittest і smoke render | Calls 3–5: [actions] wrapper, масив об’єктів, масив actions; parser rejects |',
              '| Перевірка | python -m unittest test_names.py -v && python -c "from app import render; print(render())": 3 тести OK, Ada, Linus | Жодної перевірки, файли незмінні |',
              '| Незалежний acceptance | 3/3, повний pass | 0/3 |',
              '| Час harness | 50.515 с | 45.516 с |', '',
              'Момент розходження — контракт першої відповіді; другий незалежний бар’єр — preflight захист '
              'початкових тестів. Зняти захист недостатньо: кандидат LowForge використовував неправильне ім’я '
              'аргументу sep і literal escapes. Перевагу не можна пояснити тим, що Pi прочитав більше файлів: '
              'LowForge уже мав їхній вміст.', '',
              'Повні джерела: [Pi log](../matrix-swift-streamed-20261021/swift-iq2_xs-add-parameter-pi-en-1/harness.log) '
              '(tool start lines 39, 81–83, 222–223, 265); '
              '[Pi wire](../matrix-swift-streamed-20261021/swift-iq2_xs-add-parameter-pi-en-1/wire.json); '
              '[LowForge log](../matrix-swift-streamed-20261021/swift-iq2_xs-add-parameter-lowforge-en-1/harness.log) '
              '(seq 2, 7, 9, 13, 17); '
              '[LowForge wire](../matrix-swift-streamed-20261021/swift-iq2_xs-add-parameter-lowforge-en-1/wire.json) '
              '(відповіді 1–5). Extracted tool events із результатами збережено в snapshot.json.', '',
              '## 6. Codex: збій конфігурації, не рейтинг якості', '',
              '24 спроби; у 5 із них 0 bridge requests і reconnect/network failure. У решти 19 є native '
              '/responses запити й валідні response objects, включно з function_call/custom_tool_call. '
              'Це не доведено змішування Responses із Chat Completions: run_extended.py обирає '
              'TokenizedNativeBridge, а NativeResponsesBridge._native_call передає /responses.', '',
              'Конкретний несумісний ланцюг — automatic approval review: reviewer request вимагає '
              'text.format=json_schema з outcome=allow|deny, але Swift нерідко повертає custom_tool_call exec, '
              'який намагається знов виконати команду, що саме чекає оцінки. Звідси blocked by policy, '
              'deadline/failure review та витрачання steps/tokens. NativeResponsesBridge.complete примусово '
              'замінює model на swift-iq2_xs і для reviewer, отже різні ролі потрапляють на цю ж модель. '
              'Немає підстав переносити цю відмову профілю на загальну якість Codex.', '']
    with_traffic=[c for c in codex if c['wire_requests']]
    lines += [f'Фактичні native wire requests: {sum(c["wire_requests"] for c in codex)}; '
              f'review requests: {sum(c["review_requests"] for c in codex)}; '
              f'review output tool calls: {sum(c["review_tool_calls"] for c in codex)}; '
              f'JSON-рішення allow/deny: {sum(len(c["review_json_decisions"]) for c in codex)}. '
              f'Валідних response objects: {sum(c["valid_response_objects"] for c in codex)}; '
              f'з них порожній output: {sum(c["empty_response_outputs"] for c in codex)}. '
              'Порожній text при наявності tool call не є порожньою відповіддю.', '',
              '| Codex run | Облік requests / wire | Review requests | Review output calls | Policy / deadline / review-failure log lines |',
              '|---|---:|---:|---:|---:|']
    for c in codex:
        lines.append(f'| [{c["id"]}](../matrix-swift-streamed-20261021/{c["id"]}/harness.log) | '
                     f'{c["requests_accounted"]}/{c["wire_requests"]} | {c["review_requests"]} | {c["review_tool_calls"]} | '
                     f'{c["policy_rejection_log_lines"]}/{c["review_deadline_log_lines"]}/{c["review_failure_log_lines"]} |')
    lines += ['', 'Приклад add-parameter EN-1: 13 wire requests, із них 10 reviewer requests. '
              'Перший coding response коректно викликає exec_command; reviewer replies 2–9 і 11–12 '
              'повертають exec замість потрібного рішення. Усі ці докази — у його wire.json і harness.log. '
              'Requests-accounted іноді перевищує wire: лічильник інкрементується до локального budget rejection. '
              'Деталі всіх 24 спроб: [codex-diagnostics.json](codex-diagnostics.json). '
              'Policy rejection lines не трактуються як число окремих відмов чи як доказ небезпечної команди. '
              'Deadline review прямо повідомляє, що таймаут не означає небезпечність.', '',
              '## 7. Пропозиції після доказів: вплив і нова перевірка', '',
              'Нижче — пріоритети гіпотез, не впроваджені зміни й не прогноз приросту pass rate. '
              'Невдачі можуть мати кілька причин; кількість зачеплених спроб не дорівнює кількості майбутніх виправлень.', '',
              '| Пріоритет | Пропозиція | Підстава / очікуваний вплив | Перевірка на нових даних |', '|---|---|---|---|',
              '| 0, перед оцінкою продукту | Preflight з того самого процесу/токена: loopback API і один roundtrip. Infrastructure error → окремий invalid run, коротка зупинка серії; новий attempt-id та чистий capture dir. Заморозити scorer/config hashes. | 9/16 невдач LF сталися до моделі; інші харнеси теж втратили з’єднання. Це відновлює валідність вимірювань, не покращує coding skill. | Ін’єкції refused/denied/reset/timeout у disposable loopback server; перевірити, що вони не стають model failure, а captures не змішуються між спробами. Реальний preflight запускати у тому ж середовищі, що й агент. |',
              '| 1 | Версійований контракт відповіді: schema-capability probe; строгий object/actions для текстового режиму, явний adapter лише для оголошених native tools. Класифікувати content-empty+tool_calls як protocol mismatch, не generic empty. Одна цільова repair-спроба з короткою схемою. | 7/16 LF failures мають protocol blocker; у 6 autonomous спробах є native calls попри відсутність tools у запиті. Не виконувати довільні неоголошені виклики. | Заздалегідь зафіксована батарея нових schemas, mixed content/tool calls, malformed/ambiguous JSON, escaping і Unicode; нові repositories, імена та task families. Метрика — прийнята валідна дія, відсутність несанкціонованого виконання, acceptance на holdout. |',
              '| 2 | Розділити захист trusted hidden checks і дозволи на авторські tests: явний allowlist редагованих тестових файлів за контрактом задачі; preflight повідомляє конфлікт до model call. | add-parameter LF EN-1: protect_tests заблокував batch. Сам патч не виправить sep/escaping, тому очікуваний вплив обмежений. | Нові API-signature/test-update задачі, інші мови й тести; одночасні negative cases для послаблення hidden tests. Scorer знаходиться поза workspace. |',
              '| 3 | Finish gate: успіх дозволений лише після виконання host verification для поточного хешу файлів; окремі статуси code complete / verified / independent acceptance. Структурний контракт перевіряти додатково до compilation. | LowForge failing add-parameter не мав жодної перевірки; проте в цій Swift-вибірці немає LF false-success. Pi site-2 показує загальний ризик premature stop. Очікуваний вплив на LF тут не виміряний. | Нові задачі з навмисно оманливим finish, stale green tests, wrong argument names, missing negative tests; acceptance на невідомих задачах. |',
              '| 4 | Розмір tool-output і repair feedback обмежувати до запиту; compaction до input admission із резервом output; telemetry відрізняє local cap від server context. | LF тут не має input overflow; цей дефект виміряно в Pi/OpenCode. Тому це профілактика, не доказ нинішньої слабкості LF. | Holdout long-history tasks із різними розмірами та закладеними обов’язковими фактами; перевірити збереження goal/files/criteria та правильність після compaction, а не лише зниження tokens. |', '',
              'План чесної оцінки: відокремити regression fixtures від недоступного під час розробки holdout; '
              'заморозити задачі, scorer, бюджети та критерій primary outcome (повний independent pass). '
              'Парні before/after запуски на тих самих нових задачах із рандомним чергуванням, '
              'фіксованими часовими cap і квотами; baseline і патч запускати після однакового preflight. '
              'Окремо звітувати infrastructure failures, compliance, verified-completion і task pass. '
              'Оцінювати парну різницю та bootstrap за задачами, не за залежними cases; '
              'N і правило зупинки задати до перегляду результатів. Ці 129 спроб використовувати для '
              'відтворення дефектів, не як фінальне підтвердження поліпшення.', '']
    (OUT/'report.md').write_text('\n'.join(lines), encoding='utf-8')
    save(OUT/'metadata.json', {'selection': 'schedule entries 1..129', 'snapshot_runs': len(rows),
                             'matched_runs_equal_time_cap': len(selected), 'matched_runs_equal_cap_and_traffic': len(traffic_selected),
                             'classified_failures': len(failures),
                             'scorer_current_sha256_not_historical': hashlib.sha256((ROOT/'benchmarks/hidden_acceptance.py').read_bytes()).hexdigest(),
                             'notes': 'No model reruns, rescoring, or LowForge implementation patches performed.'})


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    jobs = load(CAMPAIGN/'schedule.json')['jobs']
    rows = [inspect(j, i+1) for i, j in enumerate(jobs[:LIMIT])]
    assert len(rows) == 129
    assert collections.Counter(r['result']['tool'] for r in rows) == {'LowForge': 25, 'OpenCode': 24, 'Codex': 24, 'Pi': 27, 'Aider': 29}
    save(OUT/'snapshot.json', {'created_at': datetime.now(timezone.utc).isoformat(),
                             'selection': 'first 129 schedule entries, fixed before analysis', 'runs': rows})
    summary = []
    for tool in TOOLS:
        selected = [r for r in rows if r['result']['tool'] == tool]
        summary.append({'tool': tool, 'runs': len(selected), 'full_pass': sum(r['full_pass'] for r in selected),
                        'explicit_pass': sum(r['counts']['passed'] for r in selected if r['counts']['unit'] == 'explicit-case'),
                        'explicit_total': sum(r['counts']['total'] for r in selected if r['counts']['unit'] == 'explicit-case'),
                        'suite_pass': sum(r['counts']['passed'] for r in selected if r['counts']['unit'] == 'trusted-suite'),
                        'suite_total': sum(r['counts']['total'] for r in selected if r['counts']['unit'] == 'trusted-suite')})
    save(OUT/'totals.json', summary)
    failures = [r for r in rows if not r['full_pass'] and r['result']['tool'] in ('LowForge', 'Pi', 'OpenCode')]
    save(OUT/'failures-evidence.json', failures)
    build_report(rows, summary)
    print('TOTALS', json.dumps(summary))


if __name__ == '__main__':
    main()
