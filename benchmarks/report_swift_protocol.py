"""Evidence-first protocol report, with per-task descriptive Wilson intervals."""
from collections import Counter
import hashlib
import json
import math
import re
from pathlib import Path
import statistics

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'benchmarks/results/swift-protocol-experiment-20261021'


def wilson(k,n):
    if not n:return '—'
    z=1.95996398454;d=1+z*z/n;p=(k/n+z*z/(2*n))/d
    r=z*math.sqrt(k/n*(1-k/n)/n+z*z/(4*n*n))/d
    return f'{max(0,p-r)*100:.1f}–{min(1,p+r)*100:.1f}%'


def main():
    manifest_path=OUT/'experiment-manifest.json'
    if not manifest_path.exists():print('Protocol experiment has not started; waiting for recovery.');return
    manifest=json.loads(manifest_path.read_text());rows=[]
    for job in manifest['jobs']:
        path=Path(job['output'])/job['slug']/'result.json'
        if path.exists():rows.append({'job':job,'result':json.loads(path.read_text()),'path':path})
    variants=list(dict.fromkeys(['strict-text','tolerant-text','json-object','json-schema','native']))
    lines=['# Swift: виміряні результати контракту LowForge','',
           f'Готово {len(rows)}/{len(manifest["jobs"])} запланованих спроб. '
           'Recovery31 і smoke Codex до цього N не включено. Вихід harness не означає acceptance pass.','',
           'Strict-text control має старий parser, але ті самі нові приклади й allowlist авторських тестів. '
           'Native — один оголошений submit_actions batch-tool; це не native tool policy Pi. '
           'Historical reproduction відібрані саме за минулими failures і не є репрезентативним тестом якості.','']
    replay=json.loads((OUT/'historical-response-replay.json').read_text())
    frames=[r for run in replay for r in run['responses']]
    lines += ['## Незмінені старі відповіді: офлайн-розбір','',
              f'З 23 збережених відповідей parser прийняв: strict={sum(f["strict-text"]["accepted"]for f in frames)}/23, '
              f'tolerant={sum(f["tolerant-text"]["accepted"]for f in frames)}/23. '
              'Прийнятий кадр не доводить коректність action contents, дозволів, застосування змін або task pass. '
              'Нативні alternatives оцінюються живими reruns: старі неоголошені calls не перетворюються на дозволені.','',
              '| Старий run | Frames | Strict parsed | Tolerant parsed | Frames із native calls |','|---|---:|---:|---:|---:|']
    for r in replay:
        fs=r['responses']
        lines.append(f'| {r["id"]} | {len(fs)} | {sum(f["strict-text"]["accepted"]for f in fs)} | '
                     f'{sum(f["tolerant-text"]["accepted"]for f in fs)} | {sum(f["native_calls_received"]>0 for f in fs)} |')
    lines.append('')
    for cohort in ['reproduction','holdout']:
        lines += [f'## {cohort}', '',
                  'Клітинка: повний pass/N; 95% Wilson для повторів цієї конкретної задачі. '
                  'Це не інтервал узагальненої якості на нових задачах.','',
                  '| Задача | '+' | '.join(variants)+' |','|---|'+'---|'*len(variants)]
        tasks=sorted({j['task']for j in manifest['jobs']if j['cohort']==cohort})
        for task in tasks:
            cells=[]
            for variant in variants:
                selected=[r for r in rows if r['job']['variant']==variant and r['job']['cohort']==cohort and r['job']['task']==task]
                n=len(selected);k=sum(r['result']['acceptance_result']['passed']for r in selected)
                cells.append(f'{k}/{n}; {wilson(k,n)}'if n else '—')
            lines.append('| '+task+' | '+' | '.join(cells)+' |')
        lines += ['', '| Варіант | Готово | Повний pass | API requests | Format-error events | Verification runs | Медіана harness, с |',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for variant in variants:
            selected=[r['result']for r in rows if r['job']['variant']==variant and r['job']['cohort']==cohort]
            n=len(selected);k=sum(r['acceptance_result']['passed']for r in selected)
            errors=sum(m.get('status')=='error' and m.get('error_kind')in ('json_format','response_format','provider')
                       for r in selected for m in r.get('model_metrics',{}).get('requests',[]))
            median=round(statistics.median(r['duration_seconds']for r in selected),3)if n else '—'
            lines.append(f'| {variant} | {n} | {k}/{n} | {sum(r["bridge_usage"]["requests"]for r in selected)} | '
                         f'{errors} | {sum(r.get("check_metrics",{}).get("runs",0)for r in selected)} | {median} |')
        lines.append('')
    capabilities=OUT/'capability-probes.json'
    lines += ['## Фактичні capability probes','',
              'HTTP 200 / JSON-compliance не доводить внутрішній constrained decoder. '
              'Показано тільки спостережувану сумісність API; не підтримуваний сервером режим не можна '
              'оцінювати як якість розв’язання задач.','']
    if capabilities.exists():
        for c in json.loads(capabilities.read_text()):
            lines.append(f'- {c["mode"]}: observed compliance={c["supported_observation"]}; '+str(c.get('error','response saved in capability-probes.json')))
    lines += ['', '## Кожна невдача', '', '| Run | Стан | Acceptance | Model error kinds | Failed checks |','|---|---|---:|---|---|']
    for row in rows:
        r=row['result']
        if r['acceptance_result']['passed']:continue
        error_kinds=Counter(m.get('error_kind','unknown')for m in r.get('model_metrics',{}).get('requests',[])if m.get('status')=='error')
        cases=r['acceptance_result'].get('cases',[])
        failed=', '.join(c['name']for c in cases if not c['passed']) or 'trusted suite'
        relative=row['path'].relative_to(OUT).as_posix()
        lines.append(f'| [{row["job"]["variant"]}/{row["job"]["slug"]}]({relative}) | {r["status"]} | {r["acceptance"]:.3f} | {dict(error_kinds)} | {failed} |')
    frozen=json.loads((OUT/'frozen-holdout.json').read_text());problems=[]
    for relative,digest in frozen['fixture_sha256'].items():
        if hashlib.sha256((ROOT/'benchmarks/fixtures'/relative).read_bytes()).hexdigest()!=digest:problems.append(relative)
    if hashlib.sha256((ROOT/'benchmarks/holdout_protocol_20261021.py').read_bytes()).hexdigest()!=frozen['score_source_sha256']:problems.append('holdout scorer source')
    for filename,digest in manifest['source_sha256'].items():
        if hashlib.sha256((ROOT/'router'/filename).read_bytes()).hexdigest()!=digest:problems.append('router/'+filename)
    zero_bridge=sum(row['result']['bridge_usage']['requests']==0 for row in rows)
    preflight=sum(bool(row['result'].get('network_preflight',{}).get('success'))for row in rows)
    logs_10013=sum(bool(re.search(r'(?:WinError|Errno)\s*10013\b',(row['path'].parent/'harness.log').read_text()))for row in rows)
    lines += ['', '## Межі висновків', '',
              'П’ять повторів однієї задачі — не п’ять нових задач. Лише три holdout families, '
              'спільний сервер, caching і різні розміри схем обмежують узагальнення. '
              'Не робиться висновок про ранг харнесів. Порівняння старого продукту й патча не можна '
              'підміняти strict-vs-tolerant контролем, у якого prompt/policy вже спільні.', '',
              f'Integrity: frozen mismatches={problems}; successful same-process preflights={preflight}/{len(rows)}; '
              f'zero bridge requests={zero_bridge}; run logs mentioning 10013={logs_10013}.', '',
              'Окремі stages:',
              '- [Recovery31](../matrix-swift-infra-recovery-20261021/audit-129-after-recovery.md)',
              '- [Дизайн](experiment-design.md)',
              '- [Реєстрація](experiment-manifest.json)',
              '- [Диф продукту](product-patch.diff)',
              '- [Історичні кадри](historical-response-replay.json)', '']
    (OUT/'measured-report.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    (OUT/'integrity.json').write_text(json.dumps({'completed':len(rows),'planned':len(manifest['jobs']),'frozen_mismatches':problems,
        'successful_preflights':preflight,'zero_bridge_requests':zero_bridge,'logs_10013':logs_10013},indent=2)+'\n')
    print(f'Protocol report: {len(rows)}/{len(manifest["jobs"])}; frozen mismatches={len(problems)}')


if __name__=='__main__':main()
