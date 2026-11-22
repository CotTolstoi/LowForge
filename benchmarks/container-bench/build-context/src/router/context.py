"""Bounded context without duplicate history or partial source files."""
import copy
import json
from pathlib import Path
import re

from .redaction import redact
from .workspace import files


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def initial_observations(workspace, max_files=12, max_chars=8000):
    """Preload small code-only repositories; larger projects use normal tools."""
    tree=files(workspace.work)
    if len(tree)>max_files:return {}
    suffixes={'.py','.js','.mjs','.cjs','.ts','.tsx','.jsx','.cs','.rs','.go','.html','.css','.sql'}
    result={};used=2
    for name in tree:
        if Path(name).suffix.lower() not in suffixes:continue
        try:text=workspace.text(name)
        except (OSError,ValueError,UnicodeError):continue
        # Never preload credentials or a truncated file that could be overwritten.
        if redact(text)!=text:continue
        size=len(compact_json({name:text}))
        if used+size>max_chars:continue
        result[name]=text;used+=size
    return result


def step_context(steps, fallback=''):
    """Send each recent step once; keep a short digest of older decisions."""
    recent=steps[-4:]
    older='\n'.join(str(item.get('summary',''))[:180] for item in steps[:-4])[-1500:]
    markers=list(re.finditer(r'(?m)^(?:Step|Крок) (\d+):',str(fallback)))
    recent_ids={str(item.get('step')) for item in recent}
    historical=[]
    for i,match in enumerate(markers):
        if match.group(1) not in recent_ids:
            end=markers[i+1].start() if i+1<len(markers) else len(fallback)
            historical.append(fallback[match.start():end].strip())
    if historical:older='\n'.join(historical)[-1500:]
    return recent, older if steps else str(fallback)[-1500:]


def compact_evidence(evidence):
    result={}
    for name,item in evidence.items():
        row=dict(item)
        if row.get('status')=='passed' and len(row.get('report',''))>350:
            row['report']=row['report'][-350:]
            row['report_excerpt']=True
        result[name]=row
    return result


def fit_context(payload, model, system):
    """Prune expendable context before the hard limit, keeping source files whole.

    Uses the same conservative UTF-8/3 estimate as Router. The goal, plan,
    acceptance criteria, verification status/signatures and tool contracts are
    never shortened. If these alone exceed the limit, Router rejects the call.
    This is deterministic compaction; it consumes no additional model calls.
    """
    original = compact_json(payload)
    if not model.get('auto_compact', True):
        return original, None
    char_limit = max(0, int(model['context_chars'] * .8) - len(system))
    byte_limit = max(0, int(model['max_input_tokens'] * 3 * .8) - len(system.encode('utf-8')))
    def fits(value):
        text = compact_json(value)
        return len(text) <= char_limit and len(text.encode('utf-8')) <= byte_limit
    if fits(payload):
        return original, None
    value = copy.deepcopy(payload)
    removed = []
    def excerpt(text, limit):
        text = str(text)
        if len(text) <= limit:return text
        marker = '\n[Middle omitted; re-read the source or rerun the check for full output.]\n'
        return text[:limit//2] + marker + text[-limit//2:]
    # Older complete observations are removed, never presented as truncated files.
    observations = value.get('observations', {})
    for name in reversed(list(observations)):
        if fits(value):break
        del observations[name]
        omitted = value.setdefault('omitted_observations', [])
        if name not in omitted:omitted.append(name)
        removed.append('observation:' + name)
    recent = value.get('recent_steps', [])
    while len(recent) > 1 and not fits(value):
        step = recent.pop(0)
        line = f"Step {step.get('step', '?')}: {str(step.get('summary', ''))[:200]}"
        value['history_digest'] = (str(value.get('history_digest', '')) + '\n' + line)[-1500:]
        removed.append('old_step')
    if not fits(value):
        for name, item in value.get('verification', {}).items():
            report = item.get('report')
            if isinstance(report, str) and len(report) > 800:
                item['report'] = excerpt(report, 800)
                item['report_excerpt'] = True
                removed.append('check_report:' + name)
        for key, limit in (('feedback', 1400), ('repository_index', 1500), ('history_digest', 700)):
            if not fits(value) and isinstance(value.get(key), str) and len(value[key]) > limit:
                value[key] = excerpt(value[key], limit)
                removed.append(key)
    if not fits(value) and len(value.get('files', [])) > 30:
        value['omitted_file_count'] = len(value['files']) - 30
        value['files'] = value['files'][:30]
        value['file_tree_excerpt'] = True
        removed.append('file_tree')
    compacted = compact_json(value)
    metric = {'before_bytes': len(original.encode('utf-8')),
              'after_bytes': len(compacted.encode('utf-8')),
              'before_chars': len(original), 'after_chars': len(compacted),
              'removed': removed, 'target_met': fits(value)}
    return compacted, metric
