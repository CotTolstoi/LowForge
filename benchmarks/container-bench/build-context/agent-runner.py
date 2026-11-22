#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path('/opt/lowforge')
sys.path.insert(0, str(ROOT))
PROXY_BASE_URL = 'http://proxy:8080/v1'
REQUEST_TIMEOUT_SECONDS = 240
WALL_TIMEOUT_SECONDS = 600
MAX_INPUT_TOKENS = 16000
MAX_OUTPUT_TOKENS = 4096
MAX_MODEL_REQUESTS = 12
MAX_AGENT_STEPS = 6
MAX_TOOL_CALLS = 12
REASONING_EFFORT = 'low'
ARTIFACT_TEXT_LIMIT = 256_000

def save_artifact(name, value, limit=ARTIFACT_TEXT_LIMIT):
    from router.redaction import redact
    text = str(value or '')
    encoded = text.encode('utf-8', errors='replace')
    if len(encoded) > limit:
        text = '[TRUNCATED; original_bytes=%d]\n' % len(encoded) + encoded[-limit:].decode('utf-8', errors='replace')
    text = redact(text)
    key = os.environ.get('BENCH_KEY', '')
    if key:
        text = text.replace(key, '[REDACTED]')
    root = Path(os.environ.get('ARTIFACT_DIR', '/artifacts'))
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text, encoding='utf-8')

def checked_internal_proxy_url(value):
    from urllib.parse import urlsplit
    parsed = urlsplit(value)
    if (parsed.scheme, parsed.hostname, parsed.port, parsed.path) != ('http', 'proxy', 8080, '/v1'):
        raise ValueError('insecure HTTP is permitted only for the internal proxy service')
    return value

def execute(tool, timeout):
    import benchmarks.run_opencode as run_opencode
    from benchmarks.strata_responses_bridge import Bridge
    from router.redaction import redact

    key = os.environ['BENCH_KEY']
    model = os.environ.get('MODEL', 'swift-iq2_xs')
    work = Path('/work').resolve()
    prompt = (work / 'task.md').read_text(encoding='utf-8')
    home = Path('/tmp/home')
    env = dict(os.environ)
    env['LOWFORGE_MATRIX_KEY'] = key
    env['OPENAI_API_KEY'] = key
    started = time.monotonic()
    bridge = None
    stdout = ''
    stderr = ''
    process_exit_code = None
    if tool == 'LowForge':
        from benchmarks.run_lowforge import run
        # This explicit exception is bound to the isolated Docker service name/port.
        proxy_url = checked_internal_proxy_url(PROXY_BASE_URL)
        result = run('py-bugfix', work, proxy_url, model,
                     timeout=REQUEST_TIMEOUT_SECONDS, max_calls=MAX_MODEL_REQUESTS, max_steps=MAX_AGENT_STEPS,
                     key_env='LOWFORGE_MATRIX_KEY', max_input_tokens=MAX_INPUT_TOKENS,
                     max_output_tokens=MAX_OUTPUT_TOKENS, run_timeout=min(timeout, WALL_TIMEOUT_SECONDS),
                     resource_profile='low', planner=False, model_options={'reasoning_effort': REASONING_EFFORT},
                     allow_insecure_http=True, bridge_max_requests=MAX_MODEL_REQUESTS,
                     bridge_max_tool_calls=MAX_TOOL_CALLS, output_tail_limit=300000)
        stdout = json.dumps(result, ensure_ascii=False)
        status = result.get('status', 'unknown')
        process_exit_code = result.get('exit_code')
        version = 'LowForge 1.2.0'
    elif tool == 'Pi':
        pi_home = home / '.pi' / 'agent'
        pi_home.mkdir(parents=True, exist_ok=True)
        (pi_home / 'models.json').write_text(json.dumps({'providers': {'matrix': {
            'baseUrl': checked_internal_proxy_url(PROXY_BASE_URL), 'api': 'openai-completions',
            'apiKey': '$LOWFORGE_MATRIX_KEY', 'models': [{'id': model, 'name': model,
            'reasoning': False, 'input': ['text'], 'contextWindow': 16000,
            'maxTokens': 4096, 'cost': {'input': 0, 'output': 0,
            'cacheRead': 0, 'cacheWrite': 0}}]}}}), encoding='utf-8')
        env['PI_CODING_AGENT_DIR'] = str(pi_home)
        command = ['pi', '--provider', 'matrix', '--model', model, '--print', '--mode', 'json',
                   '--no-session', '--no-mcp', '--exclude-tools', 'ask_question', '--thinking', REASONING_EFFORT, prompt]
        status, stdout, stderr, version, process_exit_code = run_cli(command, env, work, min(timeout, WALL_TIMEOUT_SECONDS))
    elif tool == 'OpenCode':
        proxy_url = checked_internal_proxy_url(PROXY_BASE_URL)
        config = run_opencode.provider_config('matrix/' + model, proxy_url,
                                               '{env:LOWFORGE_MATRIX_KEY}', MAX_INPUT_TOKENS, MAX_OUTPUT_TOKENS, MAX_AGENT_STEPS,
                                               allow_insecure_http=True)
        config['provider']['matrix']['models'][model]['settings'] = {'reasoningEffort': REASONING_EFFORT}
        config_path = home / 'opencode.json'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        env['OPENCODE_CONFIG'] = str(config_path)
        env['OPENCODE_PERMISSION'] = json.dumps(config['permission'])
        command = ['opencode', 'run', '--standalone', '--auto', '--format', 'json',
                   '--model', 'matrix/' + model, prompt]
        status, stdout, stderr, version, process_exit_code = run_cli(command, env, work, min(timeout, WALL_TIMEOUT_SECONDS))
    elif tool == 'Aider':
        proxy_url = checked_internal_proxy_url(PROXY_BASE_URL)
        metadata_path = home / 'aider.model.metadata.json'
        settings_path = home / 'aider.model.settings.yml'
        metadata_path.write_text(json.dumps({'openai/' + model: {
            'max_tokens': MAX_INPUT_TOKENS, 'max_input_tokens': MAX_INPUT_TOKENS,
            'max_output_tokens': MAX_OUTPUT_TOKENS, 'input_cost_per_token': 0,
            'output_cost_per_token': 0, 'litellm_provider': 'openai', 'mode': 'chat'}}), encoding='utf-8')
        settings_path.write_text('- name: openai/' + model + '\n  accepts_settings:\n    - reasoning_effort\n  extra_params:\n    max_tokens: ' + str(MAX_OUTPUT_TOKENS) + '\n', encoding='utf-8')
        env.update(OPENAI_API_BASE=proxy_url, AIDER_GUI='0',
                   AIDER_ANALYTICS='false', AIDER_CHECK_UPDATE='false')
        message = home / 'task.txt'
        message.write_text(prompt, encoding='utf-8')
        command = ['aider', '--model', 'openai/' + model, '--reasoning-effort', REASONING_EFFORT,
                   '--model-metadata-file', str(metadata_path),
                   '--model-settings-file', str(settings_path),
                   '--max-chat-history-tokens', str(MAX_INPUT_TOKENS), '--openai-api-base',
                   proxy_url, '--yes-always', '--no-git', '--no-auto-commits',
                   '--no-check-update', '--no-show-model-warnings', '--no-show-release-notes',
                   '--no-browser', '--no-stream', '--edit-format', 'whole', '--map-tokens', '0',
                   '--message-file', str(message)]
        command += [p.relative_to(work).as_posix() for p in sorted(work.rglob('*'))
                    if p.is_file() and p.suffix in ('.py', '.js', '.html', '.css', '.cs')
                    and 'tests' not in p.parts]
        status, stdout, stderr, version, process_exit_code = run_cli(command, env, work, min(timeout, WALL_TIMEOUT_SECONDS))
    elif tool == 'Codex':
        from benchmarks.strata_responses_bridge import Bridge
        proxy_url = checked_internal_proxy_url(PROXY_BASE_URL)
        bridge = Bridge(proxy_url, key, timeout=REQUEST_TIMEOUT_SECONDS, max_output_tokens=MAX_OUTPUT_TOKENS,
                       model=model, max_input_tokens=MAX_INPUT_TOKENS, max_requests=MAX_MODEL_REQUESTS,
                       max_tool_calls=MAX_TOOL_CALLS, max_steps=MAX_AGENT_STEPS, upstream_stream=True)
        instructions = home / 'model-instructions.txt'
        instructions.write_text('Follow the task and edit only the current workspace.\n', encoding='utf-8')
        env['CODEX_HOME'] = str(home / 'codex')
        command = ['codex', 'exec', '--json', '--ephemeral', '--skip-git-repo-check',
                   '--dangerously-bypass-approvals-and-sandbox', '--cd', str(work), '--model', model,
                   '-c', 'approval_policy="never"', '-c', 'model_provider="bench"',
                   '-c', 'model_providers.bench.name="Bench proxy"',
                   '-c', f'model_providers.bench.base_url="{bridge.url}"',
                   '-c', 'model_providers.bench.env_key="LOWFORGE_MATRIX_KEY"',
                   '-c', 'model_providers.bench.wire_api="responses"',
                   '-c', 'model_reasoning_effort="low"',
                   '-c', f'model_instructions_file="{instructions}"',
                   '-c', 'model_providers.bench.request_max_retries=0',
                   '-c', 'model_providers.bench.stream_max_retries=0',
                   '--disable', 'apps', '--disable', 'multi_agent', '-']
        status, stdout, stderr, version, process_exit_code = run_cli(command, env, work, min(timeout, WALL_TIMEOUT_SECONDS), stdin=prompt)
    else:
        raise ValueError('Unknown harness')
    if bridge:
        stdout += '\n' + json.dumps({'bridge_usage': bridge.usage}, ensure_ascii=False)
        bridge.close()
    stdout = redact(stdout).replace(key, '[REDACTED]')
    stderr = redact(stderr).replace(key, '[REDACTED]')
    test_output = ''
    test_code = None
    if (work / 'tests').is_dir():
        try:
            tests = subprocess.run([sys.executable, '-m', 'pytest', '-q', 'tests'], cwd=work,
                                   env=env, capture_output=True, text=True, timeout=120)
            test_code = tests.returncode
            test_output = (tests.stdout + tests.stderr)[-6000:]
        except subprocess.TimeoutExpired as exc:
            test_code = 124
            test_output = (str(exc.stdout or '') + str(exc.stderr or ''))[-6000:] + '\npytest timeout'
    test_output = redact(test_output).replace(key, '[REDACTED]')
    result = {'tool': tool, 'version': version, 'model': model, 'task_id': 'py-bugfix',
              'status': status, 'duration_seconds': round(time.monotonic() - started, 3),
              'process_exit_code': process_exit_code,
              'acceptance_status': ('passed' if test_code == 0 else 'failed' if test_code is not None else 'not-run'),
              'pytest_exit_code': test_code, 'pytest_output_tail': test_output,
              'stdout_tail': stdout[-12000:], 'stderr_tail': stderr[-12000:]}
    (work / '.container-run-result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                                     encoding='utf-8')
    save_artifact('harness.stdout.log', stdout)
    save_artifact('harness.stderr.log', stderr)
    if tool == 'LowForge':
        save_artifact('lowforge-telemetry.json', json.dumps(json.loads(stdout), ensure_ascii=False, indent=2), 950_000)
    if test_code is not None:
        save_artifact('public-tests.log', test_output)
    save_artifact('container-result.json', json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps({k: result[k] for k in ('tool', 'version', 'model', 'status', 'duration_seconds',
                                             'acceptance_status', 'pytest_exit_code')}),
          flush=True)
    return 0 if status == 'complete' else 2

def run_cli(command, env, cwd, timeout, stdin=None):
    version = subprocess.run([command[0], '--version'], env=env, cwd=cwd,
                             capture_output=True, text=True, timeout=15).stdout.strip()[:200]
    proc = subprocess.Popen(command, env=env, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding='utf-8', errors='replace', start_new_session=True)
    try:
        output, error = proc.communicate(stdin, timeout=timeout)
        return ('complete' if proc.returncode == 0 else 'failed', output, error, version, proc.returncode)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        output, error = proc.communicate()
        return 'timeout', output, error, version, 124

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--tool', required=True, choices=['LowForge', 'Pi', 'OpenCode', 'Aider', 'Codex'])
    parser.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    raise SystemExit(execute(args.tool, args.timeout))
