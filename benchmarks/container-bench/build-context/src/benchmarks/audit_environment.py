"""Reproducible provider probes and an index of historical benchmark evidence."""
import argparse
from datetime import datetime, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from benchmarks.run_opencode import DEFAULT_EXE, provider_config
from router.redaction import redact


def load_key(name='LOWFORGE_STRATA_KEY'):
    """Read the named environment variable; never search credential stores."""
    if os.environ.get(name):
        return os.environ[name]
    if os.name == 'nt':
        import winreg
        for hive, path in ((winreg.HKEY_CURRENT_USER, 'Environment'),
                           (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment')):
            try:
                with winreg.OpenKey(hive, path) as handle:
                    value, _ = winreg.QueryValueEx(handle, name)
                if value:
                    os.environ[name] = value
                    return value
            except OSError:
                pass
    return ''


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def probe(base, key, body=None, route='/chat/completions', timeout=180):
    started = time.monotonic()
    headers = {'Content-Type': 'application/json'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    request = urllib.request.Request(base.rstrip('/') + route,
        data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024)
            code = response.status
    except urllib.error.HTTPError as error:
        raw = error.read(8192)
        code = error.code
    except (OSError, ValueError) as error:
        return {'status': None, 'error': str(error).replace(key, '[REDACTED]') if key else str(error),
                'seconds': round(time.monotonic() - started, 4)}
    result = {'status': code, 'seconds': round(time.monotonic() - started, 4),
              'bytes': len(raw)}
    text = raw.decode('utf-8', errors='replace')
    if key:
        text = text.replace(key, '[REDACTED]')
    try:
        result['response'] = json.loads(text)
    except ValueError:
        # Preserve the complete small SSE diagnostic, without recording headers.
        result['response_text'] = text[:20000]
    return result


class CaptureProxy:
    """Diagnostic HTTP relay: no protocol, message or parameter transformations."""
    def __init__(self, base, key, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.rows = []
        self.base, self.key = base.rstrip('/'), key
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                body = json.loads(raw)
                number = len(owner.rows) + 1
                save(owner.folder / f'{number:03}-request.json', body)
                started = time.monotonic()
                row = {'path': self.path, 'request': f'{number:03}-request.json',
                       'authorization_present': bool(self.headers.get('Authorization')),
                       'bytes': len(raw)}
                owner.rows.append(row)
                route = self.path.removeprefix('/v1')
                headers = {'Content-Type': 'application/json'}
                if owner.key:
                    headers['Authorization'] = 'Bearer ' + owner.key
                req = urllib.request.Request(owner.base + route, data=raw, headers=headers)
                try:
                    try:
                        response = urllib.request.urlopen(req, timeout=240)
                    except urllib.error.HTTPError as error:
                        response = error
                    with response:
                        row['status'] = response.code
                        self.send_response(response.code)
                        self.send_header('Content-Type', response.headers.get('Content-Type', 'application/json'))
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        chunks = []
                        first = None
                        while True:
                            chunk = response.read1(65536)
                            if not chunk:
                                break
                            if first is None:
                                first = time.monotonic() - started
                            chunks.append(chunk)
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        reply = b''.join(chunks).decode('utf-8', errors='replace')
                        if owner.key:
                            reply = reply.replace(owner.key, '[REDACTED]')
                        (owner.folder / f'{number:03}-response.txt').write_text(reply, encoding='utf-8')
                        row['first_body_byte_seconds'] = first
                        row['response_bytes'] = sum(map(len, chunks))
                except OSError as error:
                    row['error'] = type(error).__name__
                finally:
                    row['seconds'] = round(time.monotonic() - started, 4)
                    save(owner.folder / 'requests.json', owner.rows)
                    self.close_connection = True

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)


def inventory(output):
    rows = []
    def visit(value, file, pointer='', inherited=None):
        if isinstance(value, dict):
            context={**(inherited or {}),**{key:value[key] for key in
                ('tool','harness','model','tool_version','route_mode') if value.get(key) is not None}}
            if ('task_id' in value or 'task' in value) and any(k in context for k in ('tool', 'harness')):
                rows.append({'file': file, 'pointer': pointer,
                    **{key: value.get(key,context.get(key)) for key in ('tool', 'harness', 'model', 'task_id', 'task',
                       'status', 'duration_seconds', 'route_mode', 'tool_version')}})
            for key, item in value.items():
                if isinstance(item, (list, dict)):
                    visit(item, file, pointer + '/' + str(key), context)
        elif isinstance(value, list):
            for i, item in enumerate(value):
                visit(item, file, pointer + '/' + str(i), inherited)
    files = []
    previous=output/'historical-inventory.json'
    paths=([ROOT/name for name in json.loads(previous.read_text(encoding='utf-8'))['files']]
        if previous.exists() else sorted((ROOT/'benchmarks/results').rglob('*.json')))
    for path in paths:
        if output.resolve() in path.resolve().parents:
            continue
        files.append(path.relative_to(ROOT).as_posix())
        try:
            visit(json.loads(path.read_text(encoding='utf-8-sig')), files[-1])
        except (ValueError, OSError):
            pass
    save(output / 'historical-inventory.json', {'files': files, 'records': rows,
        'note': 'Records can overlap between per-run files and summaries; do not sum without deduplication.'})
    return len(rows)


def opencode_diagnostic(base, key, output):
    home = ROOT / '.test-temp' / ('swift-opencode-' + str(time.time_ns()))
    work = home / 'workspace'
    work.mkdir(parents=True)
    (work / 'sample.py').write_text('def add(a, b):\n    return a - b\n', encoding='utf-8')
    environment = os.environ.copy()
    for name, value in {'HOME': home, 'USERPROFILE': home,
        'XDG_CONFIG_HOME': home/'config', 'XDG_DATA_HOME': home/'data',
        'XDG_CACHE_HOME': home/'cache', 'XDG_STATE_HOME': home/'state'}.items():
        environment[name] = str(value)
    environment.update(LANG='en_US.UTF-8', LC_ALL='C', PYTHONIOENCODING='utf-8')
    proxy = CaptureProxy(base, key, output / 'opencode-capture')
    try:
        config = provider_config('strata/swift-iq2_xs', proxy.url,
            '{env:LOWFORGE_STRATA_KEY}', 20000, 2048, 6)
        path = home / 'opencode.json'
        save(path, config)
        save(output / 'opencode-strata.json', provider_config('strata/swift-iq2_xs', base,
            '{env:LOWFORGE_STRATA_KEY}', 20000, 2048, 6))
        environment['OPENCODE_CONFIG'] = str(path)
        environment['OPENCODE_PERMISSION'] = json.dumps(config['permission'])
        environment.pop('OPENCODE_CONFIG_CONTENT', None)
        command = [str(DEFAULT_EXE), 'run', '--standalone', '--auto', '--format', 'json',
            '--print-logs', '--log-level', 'debug', '--model', 'strata/swift-iq2_xs',
            'Fix add in sample.py so that it returns the sum of its two arguments.']
        start = time.monotonic()
        try:
            process = subprocess.run(command, cwd=work, env=environment, capture_output=True,
                text=True, encoding='utf-8', errors='replace', timeout=180)
            log = process.stdout + '\n' + process.stderr
            status = process.returncode
        except subprocess.TimeoutExpired as error:
            log = str(error.stdout or '') + '\n' + str(error.stderr or '')
            status = 'timeout'
        if key:
            log = log.replace(key, '[REDACTED]')
        (output / 'opencode-verbatim.log').write_text(log, encoding='utf-8')
        version = subprocess.run([str(DEFAULT_EXE), '--version'], env=environment,
            capture_output=True, text=True, timeout=15)
        save(output / 'opencode-diagnostic.json', {'exit_code': status,
            'seconds': round(time.monotonic()-start, 3), 'version': version.stdout.strip(),
            'request_count': len(proxy.rows), 'result_source': (work/'sample.py').read_text(),
            'config_file': str(path), 'log': 'opencode-verbatim.log', 'upstream': base})
    finally:
        proxy.close()
    # Reproduce the first actual OpenCode request with curl, without a key in argv.
    requests = sorted((output / 'opencode-capture').glob('*-request.json'))
    if requests:
        request = requests[0]
        config = 'header = "Content-Type: application/json"\n'
        if key:
            config += 'header = "Authorization: Bearer ' + key + '"\n'
        process = subprocess.run(['curl.exe', '--silent', '--show-error', '--max-time', '180',
            '--config', '-', '--data-binary', '@'+str(request), base+'/chat/completions'],
            input=config, capture_output=True, text=True, encoding='utf-8', timeout=190)
        reply = process.stdout + '\n' + process.stderr
        if key:
            reply = reply.replace(key, '[REDACTED]')
        (output/'curl-replay.txt').write_text(reply, encoding='utf-8')


def context_quality(output, base='http://127.0.0.1:47831/v1'):
    """Separate recall from reasoning-output exhaustion; include a boundary probe."""
    key=load_key();rows=[]
    for size in (8000,16000,24000,32000,33000):
        fact='The unique warehouse access phrase is cobalt-heron-731.'
        filler=' orange'*(size//2)
        content=filler+'\n'+fact+'\n'+filler+'\nWhat is the warehouse access phrase? Reply with the phrase only.'
        body={'model':'swift-iq2_xs','messages':[{'role':'user','content':content}],
              'max_tokens':512,'stream':False,'temperature':0.2}
        row={'target_repeated_words':size,'input_chars':len(content),'output_cap':512,
             **probe(base,key,body,timeout=300)}
        response=row.get('response') or {}
        choice=(response.get('choices') or [{}])[0]
        row['recall_passed']='cobalt-heron-731' in str(choice.get('message',{}).get('content',''))
        row['interpretation']='output_budget_exhausted' if choice.get('finish_reason')=='length' else 'complete_or_error'
        rows.append(row);save(Path(output)/'context-quality.json',rows)
        print('QUALITY',size,row['status'],row['recall_passed'],row['seconds'],flush=True)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--base-url', default='http://127.0.0.1:47831/v1')
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    count = inventory(output)
    print('Historical records:', count, flush=True)
    key = load_key()
    basic = {'model': 'swift-iq2_xs', 'messages': [{'role': 'user', 'content': 'Reply exactly OK.'}],
             'max_tokens': 32, 'stream': False}
    rows = []
    variations = [('baseline', {}, '/chat/completions'), ('stream', {'stream': True}, '/chat/completions'),
        ('max_completion_tokens', {'max_tokens': None, 'max_completion_tokens':32}, '/chat/completions'),
        ('developer', {'messages':[{'role':'developer','content':'Be concise.'},
                                  {'role':'user','content':'Reply exactly OK.'}]}, '/chat/completions'),
        ('system', {'messages':[{'role':'system','content':'Be concise.'},
                               {'role':'user','content':'Reply exactly OK.'}]}, '/chat/completions'),
        ('tools', {'tools':[{'type':'function','function':{'name':'ping','description':'Return a ping.',
            'parameters':{'type':'object','properties':{},'required':[]}}}],
            'tool_choice':'auto','parallel_tool_calls':False}, '/chat/completions'),
        ('wrong_model', {'model':'missing-model-id'}, '/chat/completions'),
        ('duplicate_v1', {}, '/v1/chat/completions'),
        ('responses', {'input':'Reply exactly OK.','max_output_tokens':32}, '/responses')]
    for label, patch, route in variations:
        body = {k:v for k,v in {**basic, **patch}.items() if v is not None}
        if label == 'responses':
            body = {k:v for k,v in body.items() if k not in ('messages','max_tokens')}
        row = {'label':label, 'request':body, **probe(args.base_url,key,body,route)}
        rows.append(row)
        save(output/'protocol-probes.json',rows)
        print(label, row['status'], row['seconds'], flush=True)
    save(output/'endpoints.json', {base:probe(base,key,route='/models') for base in
        ('http://127.0.0.1:47831/v1','http://26.253.183.85:47832/v1')})
    save(output/'no-auth.json',probe(args.base_url,'',basic))
    opencode_diagnostic(args.base_url,key,output)
    # Exact input sizes are reported by the server when usage is available.
    # Word counts are targets, not claims about an unknown model tokenizer.
    contexts = []
    for size in (8000,16000,24000,32000):
        filler = ' orange' * (size//2)
        fact = 'The unique warehouse access phrase is cobalt-heron-731.'
        content = filler + '\n' + fact + '\n' + filler + '\nWhat is the warehouse access phrase? Reply with the phrase only.'
        body = {**basic,'messages':[{'role':'user','content':content}], 'max_tokens':512}
        row = {'target_repeated_words':size,'input_chars':len(content),'fact_position':'middle',
               **probe(args.base_url,key,body,timeout=240)}
        response = row.get('response') or {}
        answer = str(response.get('choices',[{}])[0].get('message',{}).get('content',''))
        row['recall_passed'] = 'cobalt-heron-731' in answer
        contexts.append(row)
        save(output/'context-probes.json',contexts)
        print('context',size,row['status'],row['recall_passed'],row['seconds'],flush=True)
    save(output/'metadata.json',{'date':datetime.now(timezone.utc).isoformat(),
        'key_env':'LOWFORGE_STRATA_KEY','key_available':bool(key),'base_url':args.base_url})


if __name__ == '__main__':
    main()
