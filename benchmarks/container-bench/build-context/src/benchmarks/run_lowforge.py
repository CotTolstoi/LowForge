"""Run LowForge's real engine against one prepared benchmark fixture."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from benchmarks.run_codex import sanitize_output
from benchmarks.strata_responses_bridge import Bridge
from router.engine import Engine, validate_project
from router.providers import validate_model
from router.store import Store, ident

ROOT = Path(__file__).resolve().parent


def wait_for_engine(engine, deadline=None, clock=time.monotonic, sleep=time.sleep):
    """Stop at the shared whole-run deadline, independent of the call budget."""
    while engine.active:
        remaining = deadline - clock() if deadline is not None else 0.2
        if deadline is None:
            sleep(0.2)
            continue
        if remaining <= 0:
            engine.stop()
            if engine.thread:
                engine.thread.join(timeout=15)
            return True
        sleep(min(0.2, remaining))
    return False


def model_profile(model_id, base_url, timeout=240, key_env='', max_input_tokens=16000,
                  max_output_tokens=4096, roles=('plan','code'), structured_output=False,
                  allow_insecure_http=False):
    """Build a validated, secret-free provider profile for a benchmark run."""
    return validate_model({'id': ident(), 'name': f'{model_id} benchmark', 'model': model_id,
        'base': base_url, 'roles': list(roles), 'enabled': True, 'key_env': key_env,
        'timeout': timeout, 'max_output': max_output_tokens, 'context_chars': 48000,
        'max_input_tokens': max_input_tokens, 'structured_output': structured_output,
        'allow_insecure_http': allow_insecure_http})


def select_route(gateway_base,direct_base,bypass_gateway):
    if bypass_gateway:
        if not direct_base:raise ValueError('--bypass-gateway requires --direct-base-url')
        return direct_base
    if direct_base:raise ValueError('--direct-base-url requires --bypass-gateway')
    return gateway_base


def run(task_id, workspace, base_url, model_id, timeout=240, max_calls=12, max_steps=5,
        key_env='', max_input_tokens=16000, max_output_tokens=4096,strata_chat_bridge=False,
        bridge_max_requests=12,bridge_max_tool_calls=12,run_timeout=None,
        resource_profile='balanced',planner=True,structured_output=False,allow_insecure_http=False,
        direct_base_url='',direct_key_env='',bypass_gateway=False,model_options=None,editable_test_files=(),
        output_tail_limit=12000):
    catalog = json.loads((ROOT / 'tasks.json').read_text(encoding='utf-8'))
    task = next((row for row in catalog['tasks'] if row['id'] == task_id), None)
    folder = Path(workspace).resolve()
    if task is None or not task.get('task_file') or not (folder / 'task.md').is_file():
        raise ValueError('workspace must be a prepared fixture containing task.md')
    goal = (folder / 'task.md').read_text(encoding='utf-8')
    source_hash=hashlib.sha256()
    import router.engine as engine_module
    hashed_sources=sorted(Path(engine_module.__file__).parent.glob('*.py'))
    for path in hashed_sources:
        source_hash.update(path.name.encode());source_hash.update(path.read_bytes())
    harness_sha256=source_hash.hexdigest()
    data_dir = ROOT.parent / '.test-temp' / ('lowforge-benchmark-' + ident())
    store = Store(data_dir)
    engine = None
    bridge=None
    started_at = datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    started = time.monotonic()
    effective_base=select_route(base_url,direct_base_url,bypass_gateway)
    effective_key_env=(direct_key_env or key_env) if bypass_gateway else key_env
    route_mode='bridge' if strata_chat_bridge else 'direct' if bypass_gateway else 'configured'
    if strata_chat_bridge:
        if bypass_gateway:raise ValueError('--bypass-gateway cannot be combined with --strata-chat-bridge')
        key=__import__('os').environ.get(key_env,'') if key_env else ''
        if not key:raise ValueError('Strata bridge requires --key-env with a saved key')
        bridge=Bridge(base_url,key,timeout,max_output_tokens,model=model_id,max_input_tokens=max_input_tokens,
                      max_requests=bridge_max_requests,max_tool_calls=bridge_max_tool_calls,max_steps=max_steps,
                      lowforge_actions=True)
        effective_base=bridge.url
    if resource_profile not in ('low','balanced','deep'):
        raise ValueError('resource_profile must be low, balanced, or deep')
    roles=('plan','code') if planner else ('code',)
    profile = model_profile(model_id, effective_base, timeout, effective_key_env,
                            max_input_tokens, max_output_tokens, roles, structured_output,allow_insecure_http)
    if model_options:profile=validate_model({**profile,**model_options})
    project = validate_project({'id': ident(), 'name': 'Benchmark ' + task_id,
        'goal': goal, 'root': str(folder), 'commands': task.get('acceptance_command', ''),
        'max_steps': max_steps, 'max_calls': max_calls, 'check_timeout': 120,
        'review': False, 'publish_approval': False, 'model_preflight': False,
        'resource_profile': resource_profile, 'command_sandbox': 'none',
        'editable_test_files':list(editable_test_files)}, data_dir)
    store.put('model', profile)
    store.put('project', project)
    try:
        engine = Engine(store)
        run_record = engine.start(project['id'])
        if wait_for_engine(engine, started + run_timeout if run_timeout is not None else None):
            status = 'timeout'
            run_record = store.get('run', run_record['id'])
        else:
            run_record = store.get('run', run_record['id'])
            status = 'complete' if run_record.get('status') == 'done' else run_record.get('status', 'failed')
        elapsed = round(time.monotonic() - started, 3)
        events = json.dumps(store.events(run_record['id']), ensure_ascii=False)
        log = sanitize_output(events, folder)
        raw_usage = run_record.get('usage') or {}
        input_tokens = raw_usage.get('input_tokens')
        output_tokens = raw_usage.get('output_tokens')
        config = {'base_url': effective_base.rstrip('/'), 'route_mode':route_mode,
                  'model': model_id,'harness_sha256':harness_sha256,
                  'timeout_seconds': run_timeout, 'request_timeout_seconds':timeout,
                  'timeout_scope': 'whole-agent-run' if run_timeout is not None else 'none', 'max_calls': max_calls, 'max_steps': max_steps,
                  'context_chars': profile['context_chars'], 'max_input_tokens': profile['max_input_tokens'],
                  'auto_compact':profile['auto_compact'],
                  'max_output': profile['max_output'], 'command_sandbox': 'none', 'review': False,
                  'resource_profile':resource_profile,'planner_enabled':planner,
                  'structured_output':structured_output,
                  'response_protocol':profile.get('response_protocol','text'),
                  'editable_test_files':project.get('editable_test_files',[]),
                  'allow_insecure_http':allow_insecure_http,
                  'stream':profile['stream'],
                  'reasoning_effort':profile['reasoning_effort'],'idle_timeout':profile['idle_timeout'],
                  'key_env_configured': bool(key_env)}
        if strata_chat_bridge:
            config['protocol_bridge']='chat-completions-budget-proxy'
            config['bridge_max_requests']=bridge_max_requests
            config['bridge_max_tool_calls']=bridge_max_tool_calls
            config['bridge_action_protocol']='lowforge-actions'
        config_hash = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
        result = {'schema_version': 1, 'tool': 'LowForge', 'tool_version': '1.2.0',
            'task_id': task_id, 'model': model_id, 'started_at': started_at,
            'endpoint': effective_base.rstrip('/')+'/chat/completions',
            'route_mode':route_mode,
            'status': status, 'exit_code': 0 if status == 'complete' else 1,
            'duration_seconds': elapsed, 'timeout_seconds': run_timeout, 'request_timeout_seconds':timeout,
            'timeout_scope': 'whole-agent-run' if run_timeout is not None else 'none',
            'configuration_sha256': config_hash, 'calls': run_record.get('calls'),
            'harness_hash_scope':[p.name for p in hashed_sources],
            'harness_sha256':harness_sha256,'model_metrics':run_record.get('model_metrics',{}),
            'performance_metrics':run_record.get('performance_metrics',{}),
            'tool_metrics':run_record.get('tool_metrics',[]),
            'check_metrics':run_record.get('check_metrics',{}),'retry_metrics':run_record.get('retry_metrics',{}),
            'steps': run_record.get('step'), 'input_tokens': input_tokens if type(input_tokens) is int else None,
            'output_tokens': output_tokens if type(output_tokens) is int else None,
            'max_input_tokens': profile['max_input_tokens'], 'max_output_tokens': profile['max_output'],
            'auto_compact':profile['auto_compact'],
            'context_compactions':run_record.get('context_compactions',[]),
            'max_tool_calls': max_calls, 'max_steps': max_steps,
            'resource_profile':resource_profile,'planner_enabled':planner,
            'structured_output':structured_output,
            'response_protocol':profile.get('response_protocol','text'),
            'editable_test_files':project.get('editable_test_files',[]),
            'allow_insecure_http':allow_insecure_http,
            'output_tail': log[-max(12000,min(int(output_tail_limit),300000)):]} 
        if bridge:
            result['max_tool_calls']=bridge_max_tool_calls
            result['max_model_requests']=bridge_max_requests
            result['bridge_usage']=dict(bridge.usage)
            result['input_tokens']=bridge.usage['input_tokens']
            result['output_tokens']=bridge.usage['output_tokens']
        return result
    finally:
        if engine:
            engine.close()
        store.close()
        if bridge:
            bridge.close()
        shutil.rmtree(data_dir, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task_id'); parser.add_argument('workspace', type=Path)
    parser.add_argument('--base-url', default='',help='configured gateway Base URL; optional with --bypass-gateway')
    parser.add_argument('--model', required=True)
    parser.add_argument('--timeout', type=int, default=240, help='per-model-request timeout in seconds')
    parser.add_argument('--run-timeout', type=int, default=None,
                        help='optional whole-agent timeout in seconds; omitted means no whole-run timeout')
    parser.add_argument('--resource-profile',choices=('low','balanced','deep'),default='balanced')
    parser.add_argument('--no-planner',action='store_true',help='skip the separate planning model call')
    parser.add_argument('--structured-output',action='store_true',
                        help='request provider-enforced JSON Schema for each LowForge role')
    parser.add_argument('--allow-insecure-http',action='store_true',
                        help='allow HTTP for the explicitly configured private provider URL')
    parser.add_argument('--max-calls', type=int, default=12)
    parser.add_argument('--max-steps', type=int, default=5)
    parser.add_argument('--key-env', default='', help='environment variable holding the provider API key')
    parser.add_argument('--max-input-tokens', type=int, default=16000)
    parser.add_argument('--max-output-tokens', type=int, default=4096)
    parser.add_argument('--strata-chat-bridge',action='store_true',help='route requests through a loopback Strata budget proxy')
    parser.add_argument('--bypass-gateway',action='store_true',
                        help='send requests to --direct-base-url instead of the configured --base-url gateway')
    parser.add_argument('--direct-base-url',default='',help='explicit provider endpoint used only with --bypass-gateway')
    parser.add_argument('--direct-key-env',default='',help='key environment variable for direct endpoint; defaults to --key-env')
    parser.add_argument('--bridge-max-requests',type=int,default=12)
    parser.add_argument('--bridge-max-tool-calls',type=int,default=12)
    parser.add_argument('--output', type=Path, required=True); parser.add_argument('--raw-log', type=Path, required=True)
    args = parser.parse_args(argv)
    if min(args.timeout, args.max_calls, args.max_steps, args.max_input_tokens, args.max_output_tokens) < 1:
        parser.error('timeouts and call/step/token budgets must be positive')
    if args.run_timeout is not None and args.run_timeout < 1:
        parser.error('--run-timeout must be positive when supplied')
    if not args.base_url and not args.bypass_gateway:parser.error('--base-url is required unless --bypass-gateway is used')
    if args.bypass_gateway and not args.direct_base_url:parser.error('--bypass-gateway requires --direct-base-url')
    if args.direct_base_url and not args.bypass_gateway:parser.error('--direct-base-url requires --bypass-gateway')
    if args.direct_key_env and not args.bypass_gateway:parser.error('--direct-key-env requires --bypass-gateway')
    if args.bypass_gateway and args.strata_chat_bridge:parser.error('--bypass-gateway cannot be combined with --strata-chat-bridge')
    if args.max_input_tokens < 256 or args.max_input_tokens > 500000:
        parser.error('--max-input-tokens must be between 256 and 500000')
    if args.max_output_tokens < 256 or args.max_output_tokens > 32768:
        parser.error('--max-output-tokens must be between 256 and 32768')
    try:
        result = run(args.task_id, args.workspace, args.base_url, args.model,
                     args.timeout, args.max_calls, args.max_steps, args.key_env,
                     args.max_input_tokens, args.max_output_tokens,args.strata_chat_bridge,
                     args.bridge_max_requests,args.bridge_max_tool_calls,args.run_timeout,
                     args.resource_profile,not args.no_planner,args.structured_output,args.allow_insecure_http,
                     args.direct_base_url,args.direct_key_env,args.bypass_gateway)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f'LowForge run failed: {error}', file=sys.stderr); return 2
    args.output.parent.mkdir(parents=True, exist_ok=True); args.raw_log.parent.mkdir(parents=True, exist_ok=True)
    args.raw_log.write_text(result.pop('output_tail'), encoding='utf-8')
    result['raw_log'] = 'raw/' + args.raw_log.name
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
