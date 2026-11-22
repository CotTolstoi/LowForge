"""Run Codex on one prepared benchmark fixture with a workspace-write sandbox."""
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from router.checks import kill
from router.redaction import redact
from benchmarks.strata_responses_bridge import Bridge
from benchmarks.safe_environment import environment as safe_environment

ROOT=Path(__file__).resolve().parent


def sanitize_output(output,workspace):
    output=redact(output)
    for path,label in ((Path(workspace),'[WORKSPACE]'),(Path.home(),'[HOME]')):
        raw=str(path)
        path_parts=[part for part in re.split(r'[\\/]+',raw) if part]
        flexible_path=r'[/\\]+'.join(re.escape(part) for part in path_parts)
        output=re.sub(flexible_path,label,output,flags=re.IGNORECASE)
        variants={raw,path.as_posix(),raw.replace('\\','\\\\'),raw.replace('\\','\\\\\\\\'),
                 raw.replace('/','//'),raw.replace('/','\\\\'),raw.replace('/','\\\\\\\\')}
        for variant in sorted(variants,key=len,reverse=True):
            output=re.sub(re.escape(variant),label,output,flags=re.IGNORECASE)
    return output


def provider_overrides(base_url,instructions_file,context_window=65536,api_key_env=''):
    """Return isolated Codex config overrides for a custom Responses provider."""
    if not base_url:
        return []
    if type(context_window) is not int or context_window<1024:
        raise ValueError('context window must be an integer of at least 1024 tokens')
    instructions=Path(instructions_file) if instructions_file else None
    if not instructions or not instructions.is_file():
        raise ValueError('a short model-instructions file is required for the local Codex provider')
    if api_key_env and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',api_key_env):
        raise ValueError('API key environment variable name is invalid')
    return ['-c','model_provider="strata"',
        '-c','model_providers.strata.name="Strata"',
        '-c',f'model_providers.strata.base_url={json.dumps(base_url.rstrip("/"))}',
        '-c','model_providers.strata.wire_api="responses"',
        '-c',f'model_providers.strata.requires_openai_auth={str(bool(api_key_env)).lower()}',
        *(('-c',f'model_providers.strata.env_key={json.dumps(api_key_env)}') if api_key_env else ()),
        '-c',f'model_context_window={context_window}',
        '-c',f'model_instructions_file={json.dumps(instructions.resolve().as_posix())}']


def execution_overrides(profile='',minimal_tools=False,profile_home=None):
    """Build optional Codex execution flags and hash the selected profile safely."""
    args=[]
    metadata={}
    if profile:
        if not re.fullmatch(r'[A-Za-z0-9_-]+',profile):
            raise ValueError('Codex profile name is invalid')
        codex_home=Path(profile_home or os.environ.get('CODEX_HOME',Path.home()/'.codex'))
        profile_path=codex_home/f'{profile}.config.toml'
        if not profile_path.is_file():
            raise ValueError(f'Codex profile was not found: {profile}')
        args.extend(['--profile',profile,'-c','approval_policy="on-request"'])
        metadata={'profile':profile,
                  'approval_policy':'on-request',
                  'profile_sha256':hashlib.sha256(profile_path.read_bytes()).hexdigest()}
    if minimal_tools:
        args.extend(['--disable','apps','--disable','multi_agent'])
    return args,metadata


def execution_command(folder,model,approve_for_me=False):
    """Build a CLI command that keeps the workspace-write boundary explicit."""
    command=['codex','exec','--json','--ephemeral','--skip-git-repo-check']
    if approve_for_me:
        command.append('--approve-for-me')
    else:
        command.extend(['--sandbox','workspace-write'])
    command.extend(['--cd',str(folder),'--model',model])
    return command


def run(task_id,workspace,model,timeout=600,base_url='',instructions_file='',context_window=65536,
        profile='',minimal_tools=False,isolated_home=False,key_env='',approve_for_me=False,
        strata_chat_bridge=False,bridge_max_output_tokens=4096,bridge_max_input_tokens=16000,
        bridge_max_requests=12,bridge_max_tool_calls=12,bridge_max_steps=6):
    catalog=json.loads((ROOT/'tasks.json').read_text(encoding='utf-8'))
    task=next((row for row in catalog['tasks'] if row['id']==task_id),None)
    if task is None or not task.get('task_file'):
        raise ValueError(f'Unknown or unprepared task: {task_id}')
    if key_env and not base_url:
        raise ValueError('--key-env requires --base-url')
    folder=Path(workspace).resolve()
    if not folder.is_dir() or not (folder/'task.md').is_file():
        raise ValueError('workspace must be a prepared fixture directory containing task.md')
    forbidden=(folder/'.git').exists() or any(p.is_symlink() for p in folder.iterdir())
    if forbidden:
        raise ValueError('workspace cannot contain a .git directory or top-level symbolic links')
    prompt=(folder/'task.md').read_text(encoding='utf-8')
    prompt+='\n\nWork only in this workspace. Implement the task, do not edit or remove tests, run the provided acceptance command, and report what changed and the test result.'
    api_key=os.environ.get(key_env,'') if key_env else ''
    if key_env and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',key_env):
        raise ValueError('API key environment variable name is invalid')
    if key_env and not api_key:
        raise ValueError(f'environment variable {key_env} is not set')
    if strata_chat_bridge and (not base_url or not key_env or not api_key):
        raise ValueError('--strata-chat-bridge requires --base-url and an available --key-env')
    if bridge_max_output_tokens<256 or bridge_max_output_tokens>32768:
        raise ValueError('bridge max output tokens must be between 256 and 32768')
    bridge=Bridge(base_url,api_key,timeout,bridge_max_output_tokens,model=model,
                  max_input_tokens=bridge_max_input_tokens,max_requests=bridge_max_requests,
                  max_tool_calls=bridge_max_tool_calls,max_steps=bridge_max_steps) if strata_chat_bridge else None
    codex_base_url=bridge.url if bridge else base_url
    command=execution_command(folder,model,approve_for_me)
    profile_home=Path(os.environ.get('CODEX_HOME',Path.home()/'.codex'))
    execution_args,execution_metadata=execution_overrides(profile,minimal_tools,profile_home)
    if not approve_for_me:
        # The CLI profile may request on-request approvals, but this isolated
        # benchmark is non-interactive and already bounded to workspace-write.
        execution_args.extend(['-c','approval_policy="never"'])
    command.extend(execution_args)
    if codex_base_url:
        command.extend(provider_overrides(codex_base_url,instructions_file,context_window,key_env))
    command.append('-')
    started_at=datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')
    started=time.monotonic()
    temp_root=ROOT.parent/'.test-temp';temp_root.mkdir(exist_ok=True)
    temporary_home=tempfile.TemporaryDirectory(prefix='lowforge-codex-home-',dir=temp_root)
    isolated_path=Path(temporary_home.name)
    if profile:shutil.copyfile(profile_home/f'{profile}.config.toml',isolated_path/f'{profile}.config.toml')
    scoped_credentials={}
    if key_env and api_key:
        scoped_credentials[key_env]=api_key;scoped_credentials['OPENAI_API_KEY']=api_key
    environment=safe_environment(isolated_path,codex_home=isolated_path,credentials=scoped_credentials)
    try:
        version=subprocess.run(['codex','--version'],capture_output=True,text=True,timeout=10,env=environment).stdout.strip()
        process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',
                                 start_new_session=os.name!='nt',env=environment)
        try:
            output,_=process.communicate(prompt,timeout=timeout)
            status='complete' if process.returncode==0 else 'failed'
        except subprocess.TimeoutExpired:
            kill(process);output,_=process.communicate();status='timeout'
    finally:
        if bridge:bridge.close()
        temporary_home.cleanup()
    elapsed=round(time.monotonic()-started,3)
    if api_key:
        output=output.replace(api_key,'[REDACTED]')
    output=sanitize_output(output,folder)
    input_tokens=output_tokens=None
    events=[]
    for line in output.splitlines():
        try: event=json.loads(line)
        except ValueError: continue
        events.append(event)
        usage=event.get('usage') or event.get('info',{}).get('usage') or {}
        if isinstance(usage,dict):
            input_tokens=usage.get('input_tokens',usage.get('prompt_tokens',input_tokens))
            output_tokens=usage.get('output_tokens',usage.get('completion_tokens',output_tokens))
    config={'sandbox':'workspace-write','skip_git_repo_check':True,'ephemeral':True,
            'network':'host-default','timeout_seconds':timeout,'timeout_scope':'whole-agent-run'}
    config.update(execution_metadata)
    config['approval_policy']='automatic-review' if approve_for_me else 'never'
    config['minimal_tools']=minimal_tools
    config['isolated_home']=True
    config['sanitized_child_environment']=True
    if base_url:
        config.update(provider='strata',base_url=base_url.rstrip('/'),
            model_instructions_sha256=hashlib.sha256(Path(instructions_file).read_bytes()).hexdigest(),
            model_context_window=context_window,key_env_configured=bool(key_env))
    if strata_chat_bridge:config.update(protocol_bridge='responses-to-chat-completions',
        bridge_max_input_tokens=bridge_max_input_tokens,bridge_max_output_tokens=bridge_max_output_tokens,
        bridge_max_requests=bridge_max_requests,bridge_max_tool_calls=bridge_max_tool_calls,
        bridge_max_steps=bridge_max_steps)
    config['approve_for_me']=approve_for_me
    config_hash=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()
    codex_reported_tokens={'input_tokens':input_tokens,'output_tokens':output_tokens}
    if bridge:
        input_tokens=bridge.usage['input_tokens']
        output_tokens=bridge.usage['output_tokens']
    result={'schema_version':1,'tool':'Codex','tool_version':version,'task_id':task_id,'model':model,
            'started_at':started_at,'status':status,'exit_code':process.returncode if status!='timeout' else None,
            'duration_seconds':elapsed,'timeout_seconds':timeout,'timeout_scope':'whole-agent-run',
            'configuration_sha256':config_hash,
            'input_tokens':input_tokens if type(input_tokens) is int else None,
            'output_tokens':output_tokens if type(output_tokens) is int else None,
            'command':command[:4]+['[WORKSPACE]','--model',model,'-'],
            'output_tail':output[-12000:]}
    if bridge:
        result['bridge_usage']=dict(bridge.usage)
        result['bridge_usage']['requested_models']=bridge.models_requested
        result['codex_reported_tokens']=codex_reported_tokens
        result.update(max_input_tokens=bridge_max_input_tokens,max_output_tokens=bridge_max_output_tokens,
                      max_model_requests=bridge_max_requests,max_tool_calls=bridge_max_tool_calls,max_steps=bridge_max_steps)
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task_id');parser.add_argument('workspace',type=Path)
    parser.add_argument('--model',required=True);parser.add_argument('--timeout',type=int,default=600)
    parser.add_argument('--base-url',default='',help='custom OpenAI Responses-compatible endpoint')
    parser.add_argument('--instructions-file',type=Path,default=None,help='short isolated instruction file for a local provider')
    parser.add_argument('--context-window',type=int,default=65536,help='provider context window in tokens (default: 65536)')
    parser.add_argument('--profile',default='',help='Codex profile from CODEX_HOME/<name>.config.toml')
    parser.add_argument('--minimal-tools',action='store_true',help='disable apps, multi-agent support and configured Node REPL tools to reduce context')
    parser.add_argument('--isolated-home',action='store_true',help='use a temporary CODEX_HOME containing only the selected profile; requires --profile')
    parser.add_argument('--key-env',default='',help='environment variable holding the provider API key')
    parser.add_argument('--approve-for-me',action='store_true',help='route command approvals through automatic review within workspace-write sandbox')
    parser.add_argument('--strata-chat-bridge',action='store_true',help='translate Codex Responses requests to Strata Chat Completions on a loopback-only bridge')
    parser.add_argument('--bridge-max-output-tokens',type=int,default=4096)
    parser.add_argument('--bridge-max-input-tokens',type=int,default=16000)
    parser.add_argument('--bridge-max-requests',type=int,default=12)
    parser.add_argument('--bridge-max-tool-calls',type=int,default=12)
    parser.add_argument('--bridge-max-steps',type=int,default=6)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--raw-log',type=Path,required=True)
    args=parser.parse_args(argv)
    if args.timeout<1:parser.error('--timeout must be positive')
    try: result=run(args.task_id,args.workspace,args.model,args.timeout,args.base_url,args.instructions_file or '',args.context_window,args.profile,args.minimal_tools,args.isolated_home,args.key_env,args.approve_for_me,args.strata_chat_bridge,args.bridge_max_output_tokens,args.bridge_max_input_tokens,args.bridge_max_requests,args.bridge_max_tool_calls,args.bridge_max_steps)
    except (OSError,ValueError,json.JSONDecodeError) as error:
        print(f'Codex run failed: {error}',file=sys.stderr);return 2
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.raw_log.parent.mkdir(parents=True,exist_ok=True)
    args.raw_log.write_text(result.pop('output_tail'),encoding='utf-8')
    result['raw_log']=args.raw_log.name
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if result['status']=='complete' else 1


if __name__=='__main__':
    raise SystemExit(main())
