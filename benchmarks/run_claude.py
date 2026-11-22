"""Run Claude Code with file-only tools against a configured Messages gateway."""
import argparse
from datetime import datetime,timezone
import hashlib,json,os
from pathlib import Path
import subprocess,sys,tempfile,time

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from router.checks import kill
from benchmarks.run_codex import sanitize_output
from benchmarks.safe_environment import environment as safe_environment
ROOT=Path(__file__).resolve().parent
DEFAULT_EXE=ROOT.parent/'.test-temp/claude-code-runtime/node_modules/@anthropic-ai/claude-code-win32-x64/claude.exe'

def permission_config():
    return {'permissions':{'allow':['Read','Glob','Grep','Edit','Write'],
        'deny':['Edit(./tests/**)','Write(./tests/**)','Bash','PowerShell','WebFetch','WebSearch','Agent']},
        'enableAllProjectMcpServers':False}

def run(task_id,workspace,model,base_url,key_env,timeout=None,max_steps=6,executable=DEFAULT_EXE,request_timeout=600):
    folder=Path(workspace).resolve();exe=Path(executable).resolve()
    if not exe.is_file() or not (folder/'task.md').is_file():raise ValueError('CLI or prepared fixture is missing')
    key=os.environ.get(key_env,'')
    if not key:raise ValueError('Gateway credential environment variable is missing')
    for parent,dirs,files in os.walk(folder,followlinks=False):
        if any((Path(parent)/name).is_symlink() for name in dirs+files):raise ValueError('Fixture cannot contain symlinks')
    prompt=(folder/'task.md').read_text(encoding='utf-8')
    prompt+='\n\nImplement only in this workspace. Do not modify tests or use shell commands. The independent host scorer runs acceptance after you finish.'
    config=permission_config()
    metadata={'base_url':base_url,'model':model,'timeout_seconds':timeout,'request_timeout_seconds':request_timeout,
              'timeout_scope':'whole-agent-run' if timeout is not None else 'none',
              'max_steps':max_steps,'tools':['Read','Glob','Grep','Edit','Write'],'permissions':config['permissions'],
              'bare':True,'system_prompt':'short-file-only-benchmark-v1'}
    started_at=datetime.now(timezone.utc).isoformat();started=time.monotonic()
    with tempfile.TemporaryDirectory(prefix='claude-benchmark-',dir=ROOT.parent/'.test-temp') as temporary:
        directory=Path(temporary);settings=directory/'settings.json';settings.write_text(json.dumps(config),encoding='utf-8')
        system=directory/'instructions.txt';system.write_text('You are a coding assistant. Use the file tools to implement the task inside the working directory. Read relevant source before editing. Preserve all tests. Do not delegate or access other directories. Finish with a concise summary.',encoding='utf-8')
        environment=safe_environment(directory,credentials={'ANTHROPIC_API_KEY':key})
        environment.update(ANTHROPIC_BASE_URL=base_url.rstrip('/'),ANTHROPIC_API_KEY=key,
            ANTHROPIC_MODEL=model,ANTHROPIC_DEFAULT_HAIKU_MODEL=model,ANTHROPIC_DEFAULT_SONNET_MODEL=model,
            ANTHROPIC_DEFAULT_OPUS_MODEL=model,CLAUDE_CONFIG_DIR=str(directory/'config'),
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',DISABLE_AUTOUPDATER='1',
            CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS='1',CLAUDE_CODE_SKIP_PROMPT_HISTORY='1',
            CLAUDE_CODE_DISABLE_AUTO_MEMORY='1',API_TIMEOUT_MS=str(request_timeout*1000))
        version=subprocess.run([str(exe),'--version'],capture_output=True,text=True,timeout=15,
                               env=environment).stdout.strip()
        command=[str(exe),'--bare','--print','--output-format','stream-json','--verbose',
                 '--model',model,'--max-turns',str(max_steps),'--permission-mode','dontAsk',
                 '--tools','Read,Glob,Grep,Edit,Write','--allowedTools','Read,Glob,Grep,Edit,Write',
                 '--settings',str(settings),'--system-prompt-file',str(system),'--no-session-persistence']
        process=subprocess.Popen(command,cwd=folder,env=environment,stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace')
        try:
            output,_=process.communicate(prompt,timeout=timeout)
            status='complete' if process.returncode==0 else 'failed'
        except subprocess.TimeoutExpired:
            kill(process);output,_=process.communicate();status='timeout'
    output=sanitize_output(output.replace(key,'[KEY]'),folder)
    result_event={}
    for line in output.splitlines():
        try:event=json.loads(line)
        except ValueError:continue
        if event.get('type')=='result':result_event=event
    if not result_event or result_event.get('is_error'):status='failed' if status!='timeout' else status
    return {'schema_version':1,'tool':'Claude Code','tool_version':version,'task_id':task_id,'model':model,
              'started_at':started_at,'status':status,'exit_code':process.returncode,
            'duration_seconds':round(time.monotonic()-started,3),'timeout_seconds':timeout,
            'request_timeout_seconds':request_timeout,
            'timeout_scope':'whole-agent-run' if timeout is not None else 'none','max_steps':max_steps,
            'configuration_sha256':hashlib.sha256(json.dumps(metadata,sort_keys=True).encode()).hexdigest(),
            'claude_reported_usage':result_event.get('usage'),'output_tail':output[-16000:]}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task_id');parser.add_argument('workspace',type=Path)
    parser.add_argument('--model',required=True);parser.add_argument('--base-url',required=True)
    parser.add_argument('--key-env',required=True);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--raw-log',type=Path,required=True)
    args=parser.parse_args();result=run(args.task_id,args.workspace,args.model,args.base_url,args.key_env)
    args.raw_log.parent.mkdir(parents=True,exist_ok=True)
    args.raw_log.write_text(result.pop('output_tail'),encoding='utf-8')
    result['raw_log']='raw/'+args.raw_log.name
    args.output.write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8');print(json.dumps(result))
    return 0 if result['status']=='complete' else 1

if __name__=='__main__':raise SystemExit(main())
