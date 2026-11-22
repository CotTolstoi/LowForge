"""Run a fixture's trusted acceptance command against an agent workspace."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from router.checks import kill
from router.redaction import redact
from benchmarks.prepare import IGNORED,fixture_digest

ROOT=Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_hash(directory):
    if not directory.is_dir():
        return None
    rows=[]
    for parent,dirs,files in os.walk(directory,followlinks=False):
        dirs[:]=[name for name in dirs if name not in IGNORED
                 and not (Path(parent)/name).is_symlink()]
        for name in sorted(files):
            if name.endswith(('.pyc','.pyo')): continue
            path=Path(parent)/name
            if path.is_symlink(): continue
            rows.append((path.relative_to(directory).as_posix(),digest(path)))
    rows.sort()
    return hashlib.sha256(json.dumps(rows,separators=(',',':')).encode()).hexdigest()


def score(task_id,candidate,timeout=120,python=sys.executable):
    catalog=json.loads((ROOT/'tasks.json').read_text(encoding='utf-8'))
    task=next((row for row in catalog['tasks'] if row['id']==task_id),None)
    if task is None or 'acceptance_command' not in task:
        raise ValueError(f'No executable acceptance command for task: {task_id}')
    fixture=(ROOT/task['fixture']).resolve()
    source=Path(candidate).resolve()
    if not source.is_dir():
        raise ValueError('candidate must be an existing directory')
    for parent,dirs,files in os.walk(source,followlinks=False):
        if any((Path(parent)/name).is_symlink() for name in dirs+files):
            raise ValueError('candidate cannot contain symbolic links')
    expected_tests=tree_hash(fixture/'tests')
    actual_tests=tree_hash(source/'tests')
    tests_unchanged=actual_tests==expected_tests
    command=task['acceptance_command']
    args=[python if token=='{python}' else token for token in shlex.split(command, posix=os.name!='nt')]
    started=time.monotonic()
    temp_root=ROOT.parent/'.test-temp'
    temp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='lowforge-score-',dir=temp_root) as temporary:
        work=Path(temporary)/'candidate'
        shutil.copytree(source,work)
        trusted_tests=fixture/'tests'
        if trusted_tests.exists():
            target=work/'tests'
            if target.exists(): shutil.rmtree(target)
            shutil.copytree(trusted_tests,target)
        process=subprocess.Popen(args,cwd=work,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                 text=True,encoding='utf-8',errors='replace',
                                 start_new_session=os.name!='nt')
        try:
            stdout,stderr=process.communicate(timeout=timeout)
            status='complete' if process.returncode==0 else 'failed'
            passed=process.returncode==0 and tests_unchanged
            exit_code=process.returncode
        except subprocess.TimeoutExpired:
            kill(process);stdout,stderr=process.communicate()
            status='timeout';passed=False;exit_code=None
        output=(stdout+'\n'+stderr)[-12000:]
    elapsed=round(time.monotonic()-started,3)
    output=(output.replace(str(source),'[CANDIDATE]').replace(str(fixture),'[FIXTURE]')
            .replace(str(work),'[TEMP_CANDIDATE]').replace(str(work.parent),'[TEMP]'))
    output=redact(output)
    return {'schema_version':1,'task_id':task_id,'status':status,'passed':passed,
            'exit_code':exit_code,'duration_seconds':elapsed,'timeout_seconds':timeout,
            'fixture_sha256':fixture_digest(fixture),'candidate_sha256':tree_hash(source),
            'tests_unchanged':tests_unchanged,'acceptance_command':command.replace('{python}',Path(python).name),
            'output_tail':output}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task_id');parser.add_argument('candidate',type=Path)
    parser.add_argument('--timeout',type=int,default=120)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args(argv)
    if args.timeout<1: parser.error('--timeout must be positive')
    try:
        result=score(args.task_id,args.candidate,args.timeout)
    except (OSError,ValueError,KeyError,json.JSONDecodeError) as error:
        print(f'Cannot score task: {error}',file=sys.stderr);return 2
    serialized=json.dumps(result,ensure_ascii=False,indent=2)+'\n'
    if args.output: args.output.write_text(serialized,encoding='utf-8')
    print(serialized,end='')
    return 0 if result['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
