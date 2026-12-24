"""Run LowForge's real engine against one prepared benchmark fixture."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from benchmarks.run_codex import sanitize_output
from benchmarks.strata_responses_bridge import Bridge
from router.checks import run_checks
from router.workspace import Workspace, files, safe
from router.verification import Verification
from router.redaction import redact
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
                  allow_insecure_http=False, model_options=None):
    """Build a validated, secret-free provider profile for a benchmark run."""
    record = {'id': ident(), 'name': f'{model_id} benchmark', 'model': model_id,
        'base': base_url, 'roles': list(roles), 'enabled': True, 'key_env': key_env,
        'timeout': timeout, 'max_output': max_output_tokens, 'context_chars': min(500000, max(48000, max_input_tokens * 3)),
        'max_input_tokens': max_input_tokens, 'structured_output': structured_output,
        'allow_insecure_http': allow_insecure_http}
    if model_options:
        record.update({k: v for k, v in model_options.items() if v not in ('', None)})
    return validate_model(record)


def select_route(gateway_base,direct_base,bypass_gateway):
    if bypass_gateway:
        if not direct_base:raise ValueError('--bypass-gateway requires --direct-base-url')
        return direct_base
    if direct_base:raise ValueError('--direct-base-url requires --bypass-gateway')
    return gateway_base


def verification_sandbox(image=''):
    """Select isolated no-network Docker checks when an image is supplied."""
    return {'command_sandbox': 'docker' if image else 'none',
            'sandbox_image': image, 'sandbox_network': False}


def save_candidate_snapshot(work_dir, destination):
    """Export exactly the project files that LowForge tracks, plus their hashes."""
    destination = Path(destination).resolve()
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    manifest = files(work_dir)
    with tempfile.TemporaryDirectory(prefix='snapshot-', dir=destination.parent) as temporary:
        staged = Path(temporary) / 'tree'
        staged.mkdir()
        for name, digest in manifest.items():
            target = staged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(safe(work_dir, name), target)
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise RuntimeError(f'Candidate file changed during snapshot: {name}')
        staged.rename(destination)
    return manifest


def verify_interrupted_candidate(workspace, project, termination, checker=run_checks, final_verifier=None):
    """Check the retained work tree without another model call or publication."""
    if termination not in {'invalid_prompt', 'step_budget', 'call_budget'} or not workspace.changes():
        return None
    before = files(workspace.work)
    verification = Verification(workspace, project, threading.Event(), lambda _: None, checker=checker,
                                final_verifier=final_verifier)
    try:
        ok, report = verification.run_all(final=True, force=True)
        if files(workspace.work) != before:
            ok, report = False, 'Final verification changed the candidate tree.'
    except Exception as error:
        ok, report = False, redact(error)
    return {
        'status': 'verified_after_interruption' if ok else 'verification_failed',
        'termination_kind': termination,
        'tree_sha256': before,
        'report': redact(report),
        'checks': verification.evidence(),
    }


def run(task_id, workspace, base_url, model_id, timeout=240, max_calls=12, max_steps=5,
        key_env='', max_input_tokens=16000, max_output_tokens=4096,strata_chat_bridge=False,
        bridge_max_requests=12,bridge_max_tool_calls=12,run_timeout=None,
        resource_profile='balanced',planner=True,structured_output=False,allow_insecure_http=False,
        direct_base_url='',direct_key_env='',bypass_gateway=False,model_options=None,editable_test_files=(),
        output_tail_limit=12000,fast_path=False,sandbox_image='',
        runtime_root=None, candidate_snapshot=None, sandbox_preflight=False, verify_on_interruption=False, implementation_stages=(), benchmark_read_recovery=False,
        host_final_verifier=None, host_final_verifier_sha256='', v16_micro=False, otel_output=None,
        lite_host_checks=False, audit_model='', audit_base_url='', audit_key_env='',
        audit_reasoning_effort='', audit_api_protocol='', task_file=None):
    if host_final_verifier is not None:
        if not callable(host_final_verifier) or not isinstance(host_final_verifier_sha256, str) or len(host_final_verifier_sha256) != 64 or any(
                c not in '0123456789abcdef' for c in host_final_verifier_sha256):
            raise ValueError('A host final verifier requires a callable and its registered SHA-256')
    elif host_final_verifier_sha256:
        raise ValueError('Host final verifier SHA-256 supplied without a verifier')
    folder = Path(workspace).resolve()
    explicit_task_path = Path(task_file).resolve() if task_file is not None else None
    if explicit_task_path is not None and not explicit_task_path.is_file():
        raise ValueError(f'task_file does not exist: {explicit_task_path}')
    if v16_micro:
        manifest = json.loads((folder.parent / 'manifest.json').read_text(encoding='utf-8'))
        matched = next((row for row in manifest if row['id'] == task_id and Path(row['path']).resolve() == folder), None)
        if matched is None:
            raise ValueError('workspace does not match the generated v1.6 micro fixture manifest')
        task = {
            'task_file': str(explicit_task_path) if explicit_task_path is not None else 'task.md',
            'acceptance_command': matched.get('acceptance_command') or '{python} -m pytest -q -p no:cacheprovider',
            'editable_test_files': matched.get('editable_test_files') or [],
        }
    else:
        catalog = json.loads((ROOT / 'tasks.json').read_text(encoding='utf-8'))
        task = next((row for row in catalog['tasks'] if row['id'] == task_id), None)
    task_prompt_path = explicit_task_path if explicit_task_path is not None else (folder / 'task.md')
    if task is None or not task.get('task_file') or not task_prompt_path.is_file():
        raise ValueError('workspace must be a prepared fixture containing task.md or a valid --task-file')
    goal = task_prompt_path.read_text(encoding='utf-8')
    merged_editable_tests = list(dict.fromkeys([*(task.get('editable_test_files') or []), *editable_test_files]))
    source_hash=hashlib.sha256()
    import router.engine as engine_module
    hashed_sources=sorted(Path(engine_module.__file__).parent.glob('*.py'))
    for path in hashed_sources:
        source_hash.update(path.name.encode());source_hash.update(path.read_bytes())
    harness_sha256=source_hash.hexdigest()
    if sandbox_preflight and not sandbox_image:
        raise ValueError('Sandbox preflight requires a Docker image')
    if runtime_root is not None:
        runtime_root = Path(runtime_root).resolve()
        runtime_root.mkdir(parents=True, exist_ok=True)
    data_dir = Path(tempfile.mkdtemp(prefix='lfb-', dir=runtime_root))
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
                            max_input_tokens, max_output_tokens, roles, structured_output,
                            allow_insecure_http, model_options=model_options)
    project = validate_project({'id': ident(), 'name': 'Benchmark ' + task_id,
        'goal': goal, 'root': str(folder), 'commands': task.get('acceptance_command', ''),
        'max_steps': max_steps, 'max_calls': max_calls, 'check_timeout': 120,
        'review': False, 'publish_approval': False, 'model_preflight': False,
        'resource_profile': resource_profile, 'lite_host_checks': bool(lite_host_checks),
        **verification_sandbox(sandbox_image),
        'fast_path':fast_path,
        'benchmark_stages': list(implementation_stages),
        'benchmark_read_recovery': benchmark_read_recovery,
        'editable_test_files': merged_editable_tests}, data_dir)
    store.put('model', profile)
    if audit_model:
        audit_opts = {
            'api_protocol': audit_api_protocol or profile.get('api_protocol', 'chat_completions'),
        }
        if audit_reasoning_effort:
            audit_opts['reasoning_effort'] = audit_reasoning_effort
        audit_profile = model_profile(
            audit_model,
            audit_base_url or effective_base,
            timeout,
            audit_key_env or effective_key_env,
            max_input_tokens,
            max_output_tokens,
            roles=('audit',),
            structured_output=structured_output,
            allow_insecure_http=allow_insecure_http,
            model_options=audit_opts,
        )
        store.put('model', audit_profile)
    store.put('project', project)
    try:
        if sandbox_preflight:
            probe = data_dir / 'probe'
            probe.mkdir()
            (probe / 'mount.txt').write_text('lowforge-preflight', encoding='ascii')
            ok, report = run_checks(
                probe, [['{python}', '-c', "from pathlib import Path; assert Path('mount.txt').read_text() == 'lowforge-preflight'"]],
                30, threading.Event(), lambda _: None,
                sandbox={'backend': 'docker', 'image': sandbox_image, 'network': False},
            )
            if not ok:
                raise RuntimeError('Docker mount preflight failed: ' + report)
        engine = Engine(store) if host_final_verifier is None else Engine(store, final_verifier=host_final_verifier)
        run_record = engine.start(project['id'])
        if wait_for_engine(engine, started + run_timeout if run_timeout is not None else None):
            status = 'timeout'
            run_record = store.get('run', run_record['id'])
        else:
            run_record = store.get('run', run_record['id'])
            status = 'complete' if run_record.get('status') == 'done' else run_record.get('status', 'failed')
        interrupted_verification = None
        if verify_on_interruption and status == 'failed' and run_record.get('work_dir') and not engine.thread.is_alive():
            termination = run_record.get('termination_kind')
            if termination in {'invalid_prompt', 'step_budget', 'call_budget'}:
                try:
                    retained = Workspace.resume(folder, Path(run_record['work_dir']).parent)
                    interrupted_verification = verify_interrupted_candidate(retained, project, termination,
                                                                            final_verifier=host_final_verifier)
                except (ValueError, OSError) as error:
                    interrupted_verification = {
                        'status': 'verification_failed', 'termination_kind': termination,
                        'report': redact(error),
                    }
        elapsed = round(time.monotonic() - started, 3)
        events = json.dumps(store.events(run_record['id']), ensure_ascii=False)
        log = sanitize_output(events, folder)
        raw_usage = run_record.get('usage') or {}
        input_tokens = raw_usage.get('input_tokens')
        output_tokens = raw_usage.get('output_tokens')
        endpoint=profile['base'].rstrip('/')+('/responses' if profile.get('api_protocol')=='responses' else '/chat/completions')
        config = {'base_url': profile['base'].rstrip('/'), 'route_mode':route_mode,
                  'api_protocol':profile.get('api_protocol','chat_completions'),
                  'model': model_id,'harness_sha256':harness_sha256,
                  'timeout_seconds': run_timeout, 'request_timeout_seconds':timeout,
                  'timeout_scope': 'whole-agent-run' if run_timeout is not None else 'none', 'max_calls': max_calls, 'max_steps': max_steps,
                  'context_chars': profile['context_chars'], 'max_input_tokens': profile['max_input_tokens'],
                  'auto_compact':profile['auto_compact'],
                  'max_output': profile['max_output'], 'command_sandbox': project['command_sandbox'],
                  'sandbox_image':project['sandbox_image'],'sandbox_network':project['sandbox_network'],'review': False,
                  'resource_profile':resource_profile,'planner_enabled':planner,
                  'lite_host_checks':project['lite_host_checks'],
                  'structured_output':profile['structured_output'],
                  'response_protocol':profile.get('response_protocol','text'),
                  'editable_test_files':project.get('editable_test_files',[]),
                  'allow_insecure_http':profile['allow_insecure_http'],
                  'stream':profile['stream'],
                  'reasoning_effort':profile['reasoning_effort'],'idle_timeout':profile['idle_timeout'],
                  'audit_model': audit_model or None,
                  'key_env_configured': bool(effective_key_env),'fast_path':fast_path}
        if host_final_verifier is not None:
            config['host_final_verifier_sha256'] = host_final_verifier_sha256
        if strata_chat_bridge:
            config['protocol_bridge']='chat-completions-budget-proxy'
            config['bridge_max_requests']=bridge_max_requests
            config['bridge_max_tool_calls']=bridge_max_tool_calls
            config['bridge_action_protocol']='lowforge-actions'
        config_hash = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
        result = {'schema_version': 1, 'tool': 'LowForge', 'tool_version': '1.6.6',
            'task_id': task_id, 'model': model_id, 'started_at': started_at,
            'endpoint': endpoint,'api_protocol':profile.get('api_protocol','chat_completions'),
            'command_sandbox':project['command_sandbox'],'sandbox_image':project['sandbox_image'],
            'sandbox_network':project['sandbox_network'],
            'route_mode':route_mode,
            'status': status, 'exit_code': 0 if status == 'complete' else 1,
            'completion_status': run_record.get('completion_status'),
            'verification_status': run_record.get('verification_status'),
            'verification_passed': run_record.get('verification_status') == 'verified',
            'published_unverified': run_record.get('published_unverified', False),
            'duration_seconds': elapsed, 'timeout_seconds': run_timeout, 'request_timeout_seconds':timeout,
            'timeout_scope': 'whole-agent-run' if run_timeout is not None else 'none',
            'configuration_sha256': config_hash, 'calls': run_record.get('calls'),
            'harness_hash_scope':[p.name for p in hashed_sources],
            'harness_sha256':harness_sha256,'model_metrics':run_record.get('model_metrics',{}),
            'performance_metrics':run_record.get('performance_metrics',{}),
            'tool_metrics':run_record.get('tool_metrics',[]),
            'termination_kind': run_record.get('termination_kind'),
            'progress_metrics': run_record.get('progress_metrics', {}),
            'implementation_stage_results': run_record.get('implementation_stage_results', []),
            'implementation_stage_entry_checks': run_record.get('implementation_stage_entry_checks', []),
            'interrupted_verification': interrupted_verification,
            'verification_evidence': run_record.get('verification', {}),
            'check_metrics':run_record.get('check_metrics',{}),'retry_metrics':run_record.get('retry_metrics',{}),
            'steps': run_record.get('step'), 'input_tokens': input_tokens if type(input_tokens) is int else None,
            'output_tokens': output_tokens if type(output_tokens) is int else None,
            'max_input_tokens': profile['max_input_tokens'], 'max_output_tokens': profile['max_output'],
            'auto_compact':profile['auto_compact'],
            'context_compactions':run_record.get('context_compactions',[]),
            'context_deliveries':run_record.get('context_deliveries',[]),
            'context_policy_events':run_record.get('context_policy_events',[]),
            'max_tool_calls': max_calls, 'max_steps': max_steps,
            'resource_profile':resource_profile,'planner_enabled':planner,
            'lite_host_checks':project['lite_host_checks'],
            'structured_output':profile['structured_output'],
            'response_protocol':profile.get('response_protocol','text'),
            'editable_test_files':project.get('editable_test_files',[]),
            'allow_insecure_http':profile['allow_insecure_http'],
            'fast_path':fast_path,
            'audit_model': audit_model or None,
            'kpis': run_record.get('kpis'),
            'repl_completion_events': run_record.get('repl_completion_events', []),
            'otel_telemetry_path': str(otel_output) if otel_output else run_record.get('otel_telemetry_path'),
            'output_tail': log[-max(12000,min(int(output_tail_limit),300000)):]}
        if otel_output is not None:
            otel_src = run_record.get('otel_telemetry_path')
            if otel_src and Path(otel_src).is_file():
                otel_dest = Path(otel_output)
                otel_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(otel_src, otel_dest)
        if candidate_snapshot is not None:
            check_dir = data_dir / 'runs' / run_record['id'] / 'checks'
            if not engine.thread.is_alive():
                result['check_history'] = [
                    json.loads(path.read_text(encoding='utf-8'))
                    for path in sorted(check_dir.glob('check-*.json'))
                ]
            result['candidate_snapshot_sha256'] = None
            work_dir = run_record.get('work_dir')
            if work_dir and not engine.thread.is_alive():
                result['candidate_snapshot_sha256'] = save_candidate_snapshot(Path(work_dir), candidate_snapshot)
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
    parser.add_argument('--lite-host-checks', action='store_true', help='allow LITE host checks for a trusted workspace')
    parser.add_argument('--v16-micro', action='store_true', help='load task from generated v1.6 micro fixture manifest')
    parser.add_argument('--fast-path',action='store_true',
                        help='enable the one-request LowForge fast-path treatment')
    parser.add_argument('--structured-output',action='store_true',
                        help='request provider-enforced JSON Schema for each LowForge role')
    parser.add_argument('--allow-insecure-http',action='store_true',
                        help='allow HTTP for the explicitly configured private provider URL')
    parser.add_argument('--max-calls', type=int, default=12)
    parser.add_argument('--max-steps', type=int, default=5)
    parser.add_argument('--key-env', default='', help='environment variable holding the provider API key')
    parser.add_argument('--api-key-env', default='', help='alias for --key-env')
    parser.add_argument('--api-protocol', choices=('chat_completions', 'responses'), default='',
                        help='override provider wire protocol')
    parser.add_argument('--reasoning-effort', default='', help='override model reasoning effort')
    parser.add_argument('--audit-model', default='', help='optional isolated role=audit model run after green tests')
    parser.add_argument('--audit-base-url', default='', help='optional base URL for the isolated audit model')
    parser.add_argument('--audit-key-env', default='', help='optional API key env var for the isolated audit model')
    parser.add_argument('--audit-reasoning-effort', default='', help='optional reasoning effort for role=audit')
    parser.add_argument('--audit-api-protocol', choices=('chat_completions', 'responses'), default='',
                        help='optional API protocol for role=audit')
    parser.add_argument('--max-input-tokens', type=int, default=16000)
    parser.add_argument('--max-output-tokens', type=int, default=4096)
    parser.add_argument('--strata-chat-bridge',action='store_true',help='route requests through a loopback Strata budget proxy')
    parser.add_argument('--bypass-gateway',action='store_true',
                        help='send requests to --direct-base-url instead of the configured --base-url gateway')
    parser.add_argument('--direct-base-url',default='',help='explicit provider endpoint used only with --bypass-gateway')
    parser.add_argument('--direct-key-env',default='',help='key environment variable for direct endpoint; defaults to --key-env')
    parser.add_argument('--bridge-max-requests',type=int,default=12)
    parser.add_argument('--bridge-max-tool-calls',type=int,default=12)
    parser.add_argument('--otel-output', type=Path, default=None, help='optional path to copy otel_genai.jsonl')
    parser.add_argument('--task-file', type=Path, default=None, help='optional external task prompt path (avoids copying task.md into workspace)')
    parser.add_argument('--output', type=Path, required=True); parser.add_argument('--raw-log', type=Path, required=True)
    args = parser.parse_args(argv)
    effective_cli_key_env = args.key_env or args.api_key_env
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
    cli_model_options = {}
    if args.api_protocol:
        cli_model_options['api_protocol'] = args.api_protocol
    if args.reasoning_effort:
        cli_model_options['reasoning_effort'] = args.reasoning_effort
    try:
        result = run(args.task_id, args.workspace, args.base_url, args.model,
                     args.timeout, args.max_calls, args.max_steps, effective_cli_key_env,
                     args.max_input_tokens, args.max_output_tokens,args.strata_chat_bridge,
                     args.bridge_max_requests,args.bridge_max_tool_calls,args.run_timeout,
                     args.resource_profile,not args.no_planner,args.structured_output,args.allow_insecure_http,
                     args.direct_base_url,args.direct_key_env,args.bypass_gateway,
                     model_options=cli_model_options or None, fast_path=args.fast_path,
                     v16_micro=args.v16_micro, otel_output=args.otel_output,
                     lite_host_checks=args.lite_host_checks, audit_model=args.audit_model,
                     audit_base_url=args.audit_base_url, audit_key_env=args.audit_key_env,
                     audit_reasoning_effort=args.audit_reasoning_effort,
                     audit_api_protocol=args.audit_api_protocol,
                     task_file=args.task_file)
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
