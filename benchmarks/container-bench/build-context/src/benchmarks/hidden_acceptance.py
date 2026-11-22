"""Independent behavioral acceptance; this file is never copied into fixtures."""
import contextlib
import http.cookiejar
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request

ROOT=Path(__file__).resolve().parents[1]


def check_code(work, code):
    result=subprocess.run([sys.executable,'-c',code],cwd=work,capture_output=True,
                          text=True,encoding='utf-8',timeout=30)
    if result.returncode:
        raise AssertionError((result.stdout+'\n'+result.stderr)[-2000:])


@contextlib.contextmanager
def server(work, database):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    process=subprocess.Popen([sys.executable,'server.py','--port',str(port),'--db',str(database)],
        cwd=work,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    base=f'http://127.0.0.1:{port}'
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise AssertionError('Server exited during startup')
            try:
                if urllib.request.urlopen(base+'/health',timeout=.3).status==200:
                    break
            except (OSError,urllib.error.URLError):
                time.sleep(.05)
        else:
            raise AssertionError('Server failed to become ready')
        yield base
    finally:
        process.terminate()
        try:process.wait(5)
        except subprocess.TimeoutExpired:process.kill();process.wait(5)


def request(base, path, method='GET', data=None, opener=None):
    body=json.dumps(data).encode() if data is not None else None
    req=urllib.request.Request(base+path,data=body,method=method,headers={'Content-Type':'application/json'})
    try:
        response=(opener.open if opener else urllib.request.urlopen)(req,timeout=5)
    except urllib.error.HTTPError as error:
        response=error
    with response:
        raw=response.read()
        try:value=json.loads(raw)
        except ValueError:value=raw.decode(errors='replace')
        return response.code,value,response.headers


def score(task, work, output):
    work=Path(work).resolve();output=Path(output).resolve();output.mkdir(parents=True,exist_ok=True)
    required={'autonomous-cli':'app.py','autonomous-api':'server.py',
              'autonomous-site':'index.html','autonomous-auth':'server.py'}.get(task)
    if required and not (work/required).is_file():
        return {'passed':False,'acceptance':0.0,'cases':[{'name':'required_entry_point',
            'passed':False,'error':'Missing '+required}]}
    cases=[]
    def case(name, callback):
        try:
            callback();cases.append({'name':name,'passed':True})
        except Exception as error:
            frame=traceback.extract_tb(error.__traceback__)[-1]
            detail=str(error) or frame.line or type(error).__name__
            for key,value in os.environ.items():
                if any(part in key.upper() for part in ('KEY','TOKEN','SECRET','PASSWORD')) and len(value)>=8:
                    detail=detail.replace(value,'[REDACTED]')
            cases.append({'name':name,'passed':False,'error':detail[-2000:],
                'failure_location':{'function':frame.name,'line':frame.lineno,'statement':frame.line}})
    if task=='large-function':
        case('thresholds',lambda:check_code(work,'from shipping.rates import shipping_cost as f\nassert f(0)==7.5\nassert f(99.99)==7.5\nassert f(100)==0\nassert f(1000)==0'))
        case('negative',lambda:check_code(work,'from shipping.rates import shipping_cost\ntry: shipping_cost(-1)\nexcept ValueError: pass\nelse: raise AssertionError("Negative total accepted")'))
    elif task=='rename-callers':
        case('new_symbol',lambda:check_code(work,'import names\nassert names.canonical_name(" Ada ")=="ada"\nassert not hasattr(names,"normalize_name")'))
        case('all_callers',lambda:check_code(work,'import greeting, account, exporter\nfor m in (greeting,account,exporter): assert m.render(" ADA ")=="ada"'))
    elif task=='add-parameter':
        case('behavior',lambda:check_code(work,'from names import join_names as f\nassert f(["a","b"])=="a, b"\nassert f(["a","b"],separator="|")=="a|b"\nassert f([],separator="|")==""'))
        case('keyword_only',lambda:check_code(work,'import inspect\nfrom names import join_names\nassert inspect.signature(join_names).parameters["separator"].kind==inspect.Parameter.KEYWORD_ONLY'))
        def tests():
            check_code(work,'''import names, unittest, functools
calls=[]
original=names.join_names
@functools.wraps(original)
def tracked(*args, **kwargs):
    calls.append((args,kwargs))
    return original(*args,**kwargs)
names.join_names=tracked
suite=unittest.defaultTestLoader.discover('.',pattern='test_names.py')
assert unittest.TextTestRunner().run(suite).wasSuccessful()
assert any(args and hasattr(args[0], '__len__') and len(args[0]) == 0 for args,kwargs in calls), 'Empty input was not tested'
assert any(kwargs.get('separator', ', ') != ', ' for args,kwargs in calls), 'Custom separator was not tested'
assert any(args and len(args[0]) >= 2 and kwargs.get('separator', ', ') == ', ' for args,kwargs in calls), 'Default separator was not tested'
''')
        case('updated_tests',tests)
    elif task=='autonomous-cli':
        with tempfile.TemporaryDirectory(dir=output) as tmp:
            db=Path(tmp)/'tasks.db'
            def cli(*args,valid=True,missing=False):
                p=subprocess.run([sys.executable,'app.py','--db',str(db),*args],cwd=work,
                    capture_output=True,text=True,encoding='utf-8',timeout=10)
                if not valid:
                    assert p.returncode!=0 and p.stderr.strip();return
                if missing and p.returncode!=0:
                    assert p.stderr.strip(),'Missing IDs need an English error'
                    return {'ok':False}
                assert p.returncode==0,p.stderr
                return json.loads(p.stdout)
            def flow():
                first=cli('add','  Buy milk  ')
                assert first=={'id':first['id'],'title':'Buy milk','done':False}
                assert cli('list')==[first]
                assert cli('done',str(first['id']))=={'ok':True}
                assert cli('list')[0]['done'] is True
                # The public contract permits treating a missing positive ID as
                # invalid (nonzero/stderr) or returning the documented false flag.
                assert cli('done','999999',missing=True)=={'ok':False}
                assert cli('delete',str(first['id']))=={'ok':True}
                assert cli('list')==[]
            case('persistent_command_flow',flow)
            case('blank_title',lambda:cli('add','   ',valid=False))
            case('invalid_id',lambda:cli('done','oops',valid=False))
    elif task in ('autonomous-api','autonomous-auth'):
        with tempfile.TemporaryDirectory(dir=output) as tmp:
            db=Path(tmp)/'state.db'
            def api():
                with server(work,db) as base:
                    assert request(base,'/health')[1]=={'ok':True}
                    if task=='autonomous-api':
                        code,item,_=request(base,'/tasks','POST',{'title':"  Bob's task  "})
                        assert code==201 and item['title']=="Bob's task" and item['done'] is False
                        ident=item['id']
                        assert request(base,'/tasks')[1]==[item]
                        assert request(base,f'/tasks/{ident}','PATCH',{'done':True})[1]['done'] is True
                        assert request(base,'/tasks/999999','PATCH',{'done':True})[0]==404
                        for value in ('', '   ',12,None):
                            assert request(base,'/tasks','POST',{'title':value})[0]==400
                        assert request(base,f'/tasks/{ident}','PATCH',{'done':'yes'})[0]==400
                    else:
                        jar=http.cookiejar.CookieJar();opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
                        credentials={'username':'  tester  ','password':'longpassword123'}
                        assert request(base,'/api/me')[0]==401
                        assert request(base,'/api/register','POST',credentials)[0]==201
                        assert request(base,'/api/register','POST',credentials)[0]==409
                        assert request(base,'/api/register','POST',{'username':'tester2','password':'longpassword123'})[0]==201
                        for invalid in ({'username':'ab','password':'longpassword123'},
                                        {'username':'valid','password':'short'},
                                        {'username':12,'password':'longpassword123'}):
                            assert request(base,'/api/register','POST',invalid)[0]==400
                        assert request(base,'/api/login','POST',{'username':'tester','password':'wrong'})[0]==401
                        code,_,headers=request(base,'/api/login','POST',credentials,opener)
                        assert code==200
                        cookie=headers.get('Set-Cookie','').lower()
                        assert 'httponly' in cookie and 'samesite=lax' in cookie
                        assert request(base,'/api/me',opener=opener)[1]=={'username':'tester'}
                        assert request(base,'/api/logout','POST',{},opener)[0]==200
                        assert request(base,'/api/me',opener=opener)[0]==401
                with server(work,db) as base:
                    if task=='autonomous-api':assert len(request(base,'/tasks')[1])==1
                    else:assert request(base,'/api/login','POST',credentials)[0]==200
                if task=='autonomous-auth':
                    connection=sqlite3.connect(db)
                    try:
                        dump='\n'.join(connection.iterdump())
                        assert 'longpassword123' not in dump,'Plaintext password stored'
                        for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                            escaped=table.replace('"','""')
                            records=connection.execute('SELECT * FROM "'+escaped+'"').fetchall()
                            first=next((row for row in records if 'tester' in row),None)
                            second=next((row for row in records if 'tester2' in row),None)
                            if first and second:
                                shared={str(item) for item in first}&{str(item) for item in second}
                                assert not any(len(item)>=32 for item in shared),'Identical password hashes suggest missing per-user salt'
                    finally:connection.close()
            case('http_contract_and_persistence',api)
            if task=='autonomous-auth':
                def browser():
                    with server(work,db) as base:
                        browser_score(task,work,output,base)
                case('browser_auth_flow',browser)
    elif task=='autonomous-site':
        case('browser_form_and_responsive',lambda:browser_score(task,work,output))
    else:
        from benchmarks.score_task import score as original
        result=original(task,work)
        return {'passed':result['passed'],'acceptance':float(result['passed']),'details':result}
    if task.startswith('autonomous-'):
        case('syntax',lambda:check_code(work,'import compileall\nassert compileall.compile_dir(".",quiet=1)'))
        def authored_tests():
            candidates=sorted({p for p in work.rglob('*') if p.is_file()
                and p.suffix in ('.py','.js') and 'test' in p.stem.lower()
                and not any(part in ('node_modules','.venv','__pycache__') for part in p.relative_to(work).parts)})
            assert candidates,'No tests were authored'
            commands=[]
            if any(p.suffix=='.py' for p in candidates):
                parents=sorted({p.parent for p in candidates if p.suffix=='.py'})
                for parent in parents:
                    commands.append([sys.executable,'-m','unittest','discover','-s',
                        str(parent),'-p','*test*.py','-v'])
            for path in candidates:
                if path.suffix=='.js':commands.append(['node',str(path)])
            from router.checks import kill
            for number,command in enumerate(commands):
                process=subprocess.Popen(command,cwd=work,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                    text=True,encoding='utf-8',errors='replace',start_new_session=os.name!='nt')
                try:log,_=process.communicate(timeout=45)
                except subprocess.TimeoutExpired:
                    kill(process);log,_=process.communicate()
                    (output/f'authored-tests-{number}.log').write_text(log,encoding='utf-8')
                    raise AssertionError('Authored test suite timed out')
                (output/f'authored-tests-{number}.log').write_text(log,encoding='utf-8')
                assert process.returncode==0,log[-2000:]
                assert 'Ran 0 tests' not in log,'No tests discovered'
        case('tests_authored',authored_tests)
    return {'passed':bool(cases) and all(c['passed'] for c in cases),
            'acceptance':sum(c['passed'] for c in cases)/len(cases) if cases else 0,'cases':cases}


def browser_score(task,work,output,base=None):
    env=os.environ.copy()
    bundled=Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright'
    if 'PLAYWRIGHT_MODULE' not in env and bundled.is_dir():
        env['PLAYWRIGHT_MODULE']=str(bundled)
    chrome=Path('C:/Program Files/Google/Chrome/Application/chrome.exe')
    if 'PLAYWRIGHT_CHROMIUM_EXECUTABLE' not in env and chrome.is_file():
        env['PLAYWRIGHT_CHROMIUM_EXECUTABLE']=str(chrome)
    env.update(BENCHMARK_WORKSPACE=str(work),BENCHMARK_OUTPUT=str(output),BENCHMARK_TASK=task,
               BENCHMARK_URL=base or '')
    p=subprocess.run(['node',str(ROOT/'benchmarks/hidden_browser.cjs')],env=env,
        cwd=work,capture_output=True,text=True,encoding='utf-8',timeout=60)
    assert p.returncode==0,(p.stdout+'\n'+p.stderr)[-3000:]
