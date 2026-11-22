"""Content-free request/response measurements shared by providers and benchmarks."""
import hashlib
import json


def image_markers(value):
    """Return content-free flags for image-generation tools or image payloads."""
    generation = False
    image = False
    image_types = {'image', 'input_image', 'output_image', 'image_url', 'computer_screenshot'}
    def visit(item, key=''):
        nonlocal generation, image
        if isinstance(item, dict):
            for name, child in item.items():
                lowered = str(name).lower()
                if lowered in ('image_generation', 'image-generation'):
                    generation = True
                if lowered in ('name', 'type') and isinstance(child, str):
                    normalized = child.lower().replace('-', '_')
                    if normalized == 'image_generation': generation = True
                    if normalized in image_types: image = True
                if lowered in ('image', 'images', 'image_url', 'input_image', 'output_image') and child:
                    image = True
                visit(child, lowered)
        elif isinstance(item, list):
            for child in item: visit(child, key)
        elif isinstance(item, str):
            if item.lower().startswith('data:image/'): image = True
            if key == 'name' and item.lower().replace('-', '_') == 'image_generation': generation = True
    visit(value)
    return {'image_generation_detected': generation, 'image_content_detected': image}


def encode(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def request_fields(body):
    messages = body.get('messages') or []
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
    choices = body.get('choices') or [{}]
    markers=image_markers(body)
    return {'input_tokens': usage.get('prompt_tokens', usage.get('input_tokens')),
            'output_tokens': usage.get('completion_tokens', usage.get('output_tokens')),
            'reasoning_tokens': details.get('reasoning_tokens'), 'cached_input_tokens': cached.get('cached_tokens'),
            'finish_reason': choices[0].get('finish_reason'), **markers}
