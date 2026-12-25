"""Content-free request/response measurements shared by providers and benchmarks."""
import hashlib
import json
from pathlib import Path
from typing import Any


def image_marker_evidence(value):
    """Return content-free flags for image-generation tools or image payloads."""
    generation = False
    image = False
    evidence = []
    safe_keys = {'output','content','tools','type','name','image','images','image_url',
                 'input_image','output_image','image_generation','image-generation',
                 'usage','input_tokens_details','output_tokens_details','text','format',
                 'schema','properties','choices','message','response','metadata'}
    def record(path, rule):
        if len(evidence)<32:evidence.append({'path':path,'rule':rule})
    def shape(item):
        if isinstance(item,dict):
            allowed={'type','url','b64_json','data','result','size','quality','background',
                     'output_format','output_compression','moderation','detail','enabled'}
            return {'kind':'object','fields':[{'name':k if k in allowed else '*',
                    'kind':type(v).__name__,
                    **({'name_sha256':hashlib.sha256(str(k).encode()).hexdigest()} if k not in allowed else {})}
                    for k,v in list(item.items())[:16]]}
        return {'kind':type(item).__name__}
    image_types = {'image', 'input_image', 'output_image', 'image_url', 'computer_screenshot'}
    def visit(item, key='', path='$'):
        nonlocal generation, image
        if isinstance(item, dict):
            for name, child in item.items():
                lowered = str(name).lower()
                child_path=path+'.'+(lowered if lowered in safe_keys else '*')
                if lowered in ('image_generation', 'image-generation'):
                    generation = True
                    record(child_path,'generation_key')
                if lowered in ('name', 'type') and isinstance(child, str):
                    normalized = child.lower().replace('-', '_')
                    if normalized == 'image_generation':
                        generation = True;record(child_path,'generation_type')
                    if normalized in image_types:
                        image = True;record(child_path,'image_type')
                if lowered in ('image', 'images', 'image_url', 'input_image', 'output_image') and child:
                    # Responses echoes this effective policy as metadata, not image bytes.
                    # Permit only the exact documented response-root shape; scan all
                    # output/tool content and any extra/unknown image fields normally.
                    policy_metadata=(lowered=='image' and path in ('$', '$.response')
                        and item.get('object')=='response' and isinstance(child,dict)
                        and set(child)=={'context_compression'}
                        and child['context_compression'] in ('enabled','disabled'))
                    if not policy_metadata:
                        image = True
                        record(child_path,'nonempty_image_key')
                        if evidence and evidence[-1]['path']==child_path:
                            evidence[-1]['shape']=shape(child)
                visit(child, lowered, child_path)
        elif isinstance(item, list):
            for child in item: visit(child, key, path+'[]')
        elif isinstance(item, str):
            if item.lower().startswith('data:image/'):
                image = True;record(path,'image_data_uri')
            if key == 'name' and item.lower().replace('-', '_') == 'image_generation': generation = True
    visit(value)
    return {'image_generation_detected': generation, 'image_content_detected': image}, evidence


def image_markers(value):
    return image_marker_evidence(value)[0]


def encode(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def request_fields(body):
    messages = body.get('messages') or (body.get('input') if isinstance(body.get('input'),list) else [])
    system = [m for m in messages if m.get('role') in ('system', 'developer')]
    raw = encode(body)
    markers=image_markers(body)
    return {'request_bytes': len(raw), 'request_sha256': hashlib.sha256(raw).hexdigest(),
            'input_bytes': len(encode(messages if messages else body.get('input', []))),
            'system_prompt_chars': sum(len(m.get('content') or '') for m in system)
                + len(body.get('instructions') or ''),
            'system_sha256': hashlib.sha256(encode(system or body.get('instructions', ''))).hexdigest(),
            'reasoning_effort': body.get('reasoning_effort', (body.get('reasoning') or {}).get('effort')),
            'verbosity': body.get('verbosity', (body.get('text') or {}).get('verbosity')),
            'max_output_tokens': body.get('max_output_tokens', body.get('max_completion_tokens', body.get('max_tokens'))),
            'stream': body.get('stream', False), 'tool_count': len(body.get('tools') or []),
            'parallel_tool_calls': body.get('parallel_tool_calls'),
            'request_field_order': list(body.keys()),
            'input_format': 'messages' if isinstance(body.get('messages'), list) else
                'responses_input' if isinstance(body.get('input'), (list, str)) else 'unknown',
            'prompt_cache_key_present': isinstance(body.get('prompt_cache_key'), str) and bool(body['prompt_cache_key']),
            **markers}


def response_fields(body):
    usage = body.get('usage') or {}
    details = usage.get('completion_tokens_details') or usage.get('output_tokens_details') or {}
    cached = usage.get('prompt_tokens_details') or usage.get('input_tokens_details') or {}
    cached_tokens = cached.get('cached_tokens') if isinstance(cached, dict) else None
    if cached_tokens is None:
        cached_tokens = usage.get('prompt_cache_hit_tokens')
    choices = body.get('choices') or [{}]
    markers,evidence=image_marker_evidence(body)
    return {'image_marker_evidence':evidence,
            'input_tokens': usage.get('prompt_tokens', usage.get('input_tokens')),
            'output_tokens': usage.get('completion_tokens', usage.get('output_tokens')),
            'reasoning_tokens': details.get('reasoning_tokens'), 'cached_input_tokens': cached_tokens,
            'finish_reason': choices[0].get('finish_reason'), **markers}


def otel_request_record(
    run_id: str,
    request_metric: dict[str, Any],
    *,
    agent_name: str = 'executor',
    provider: str = 'openai_compatible',
) -> dict[str, Any]:
    """Build one OpenTelemetry GenAI semantic-convention JSONL record for a request."""
    input_tokens = int(request_metric.get('input_tokens') or 0)
    output_tokens = int(request_metric.get('output_tokens') or 0)
    cached_tokens = int(request_metric.get('cached_input_tokens') or 0)
    reasoning_tokens = int(request_metric.get('reasoning_tokens') or 0)
    cached_ratio = round(cached_tokens / input_tokens, 4) if input_tokens > 0 else 0.0
    rid = str(run_id or '')
    return {
        'gen_ai.operation.name': 'chat',
        'gen_ai.provider.name': provider,
        'gen_ai.agent.name': agent_name,
        'gen_ai.conversation.id': rid,
        'gen_ai.request.model': str(request_metric.get('model') or ''),
        'gen_ai.usage.input_tokens': input_tokens,
        'gen_ai.usage.output_tokens': output_tokens,
        'gen_ai.usage.reasoning_tokens': reasoning_tokens,
        'gen_ai.usage.cache_read.input_tokens': cached_tokens,
        'gen_ai.server.time_to_first_token': float(request_metric.get('wait_seconds') or 0.0),
        'lowforge.run_id': rid,
        'lowforge.call': int(request_metric.get('call') or 0),
        'lowforge.cached_tokens_ratio': cached_ratio,
        'lowforge.cost_usd': round(float(request_metric.get('cost_usd') or 0.0), 8),
    }


def compute_run_kpis(run: dict[str, Any]) -> dict[str, Any]:
    """Compute Release 1.6 KPI metrics from a finished or in-progress run record."""
    model_metrics = run.get('model_metrics') or {}
    requests = model_metrics.get('requests') or []
    total_input = sum(int(r.get('input_tokens') or 0) for r in requests)
    total_output = sum(int(r.get('output_tokens') or 0) for r in requests)
    total_cached = sum(int(r.get('cached_input_tokens') or 0) for r in requests)
    total_reasoning = sum(int(r.get('reasoning_tokens') or 0) for r in requests)
    cache_hit_ratio = round(total_cached / total_input, 4) if total_input > 0 else 0.0

    tool_metrics = run.get('tool_metrics') or []
    batch_rows = [m for m in tool_metrics if m.get('name') == 'apply_batch']
    if batch_rows:
        total_actions = sum(int(m.get('actions') or 0) for m in batch_rows)
        failed_actions = sum(int(m.get('failed') or 0) for m in batch_rows)
    else:
        ws_rows = [m for m in tool_metrics if m.get('name') == 'workspace.apply']
        total_actions = len(ws_rows)
        failed_actions = sum(1 for m in ws_rows if m.get('status') == 'error')
    edit_apply_fail_rate = round(failed_actions / total_actions, 4) if total_actions > 0 else 0.0

    calls = int(run['calls']) if run.get('calls') is not None else len(requests)
    events = run.get('repl_completion_events') or []
    milestone_calls = [
        int(e.get('call') or 0)
        for e in events
        if e.get('event') in ('patch_applied', 'verify_passed') and e.get('call') is not None
    ]
    termination_lag_steps = max(0, calls - max(milestone_calls)) if milestone_calls else 0

    audit_events = [e for e in events if e.get('event') == 'diff_audit_completed']
    if audit_events:
        false_blockers = sum(
            1
            for e in audit_events
            if (
                bool(e.get('false_blocker'))
                if 'false_blocker' in e
                else (run.get('status') == 'done' and int(e.get('blockers') or 0) > 0)
            )
        )
        audit_false_blocker_rate = round(false_blockers / len(audit_events), 4)
    else:
        audit_false_blocker_rate = 0.0

    usage = run.get('usage') or {}
    if isinstance(run.get('cost_usd'), (int, float)) and not isinstance(run.get('cost_usd'), bool):
        total_cost_usd = round(float(run['cost_usd']), 8)
    elif isinstance(usage.get('cost_usd'), (int, float)) and not isinstance(usage.get('cost_usd'), bool):
        total_cost_usd = round(float(usage['cost_usd']), 8)
    else:
        total_cost_usd = round(sum(float(r.get('cost_usd') or 0.0) for r in requests), 8)

    return {
        'status': str(run.get('status') or ''),
        'calls': calls,
        'requests': len(requests),
        'requests_usage_missing': sum(1 for r in requests if r.get('usage_missing')),
        'total_input_tokens': total_input,
        'total_output_tokens': total_output,
        'total_cached_input_tokens': total_cached,
        'total_reasoning_tokens': total_reasoning,
        'total_cost_usd': total_cost_usd,
        'cache_hit_ratio': cache_hit_ratio,
        'edit_apply_fail_rate': edit_apply_fail_rate,
        'termination_lag_steps': termination_lag_steps,
        'audit_false_blocker_rate': audit_false_blocker_rate,
    }


def export_otel_jsonl(
    path: Path | str,
    run: dict[str, Any],
    *,
    agent_name: str = 'executor',
    provider: str = 'openai_compatible',
) -> Path:
    """Write per-request OTel GenAI records and a KPI summary line as JSONL."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    run_id = str(run.get('id') or '')
    requests = (run.get('model_metrics') or {}).get('requests') or []
    lines = [
        json.dumps(
            otel_request_record(run_id, req, agent_name=agent_name, provider=provider),
            ensure_ascii=False,
        )
        for req in requests
    ]
    summary_record = {
        'gen_ai.operation.name': 'run_summary',
        'gen_ai.provider.name': provider,
        'gen_ai.agent.name': agent_name,
        'gen_ai.conversation.id': run_id,
        'lowforge.run_id': run_id,
        'lowforge.kpis': compute_run_kpis(run),
    }
    lines.append(json.dumps(summary_record, ensure_ascii=False))
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return target
