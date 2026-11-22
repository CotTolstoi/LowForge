"""Construct a minimal environment for benchmark agent subprocesses."""
import os
from pathlib import Path
import re


WINDOWS_RUNTIME_KEYS={'PATH','SYSTEMROOT','WINDIR','COMSPEC','PATHEXT','SYSTEMDRIVE'}


def environment(home, *, codex_home=None, credentials=None, extra=None):
    """Drop the parent environment; re-add only runtime paths and scoped run values."""
    home=Path(home).resolve()
    env={name:value for name,value in os.environ.items() if name.upper() in WINDOWS_RUNTIME_KEYS}
    for name, path in {
        'HOME':home,'USERPROFILE':home,'APPDATA':home/'appdata'/'roaming',
        'LOCALAPPDATA':home/'appdata'/'local','TEMP':home/'temp','TMP':home/'temp',
        'XDG_CONFIG_HOME':home/'config','XDG_DATA_HOME':home/'data',
        'XDG_CACHE_HOME':home/'cache','XDG_STATE_HOME':home/'state',
        'CODEX_HOME':Path(codex_home).resolve() if codex_home else home/'codex',
    }.items():
        Path(path).mkdir(parents=True,exist_ok=True)
        env[name]=str(path)
    drive,tail=os.path.splitdrive(str(home))
    if drive:
        env['HOMEDRIVE']=drive;env['HOMEPATH']=tail or os.sep
    env.update(LANG='en_US.UTF-8',LC_ALL='C',LANGUAGE='en',PYTHONIOENCODING='utf-8',
               DOTNET_CLI_UI_LANGUAGE='en',NO_COLOR='1',GIT_TERMINAL_PROMPT='0',
               USERNAME='LowForgeBenchmark')
    for mapping,label in ((credentials or {},'credential'),(extra or {},'environment')):
        for name,value in mapping.items():
            if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',name):
                raise ValueError(f'Invalid {label} variable name')
            if not isinstance(value,str):raise ValueError(f'{label.capitalize()} values must be strings')
            env[name]=value
    return env
