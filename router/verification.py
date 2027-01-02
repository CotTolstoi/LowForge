"""Host-owned staged checks and evidence tied to the exact source snapshot."""
import ast
import configparser
import fnmatch
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import posixpath
import re
import shlex
import tempfile
import time
import tomllib
from urllib.parse import urlsplit, unquote

from .checks import detect, parse_commands, run_checks, excerpt, failure_feedback
from .redaction import redact
from .providers import Cancelled
from .workspace import atomic, files, safe

TEXT_FIELDS=('fast_commands','integration_commands','e2e_commands','acceptance_commands','required_files','criteria')
STAGE_LABELS={'fast':'Основні','integration':'Інтеграція','e2e':'Наскрізні / UI','acceptance':'Незалежні критерії'}


def settings(data):
    result={}
    editable=data.get('editable_test_files',[])
    if not isinstance(editable,list) or len(editable)>100:
        raise ValueError('editable_test_files must be a list of at most 100 exact relative paths')
    for path in editable:
        if (not isinstance(path,str) or not path or path.startswith(('/', '\\')) or ':' in path
                or '..' in path.replace('\\','/').split('/') or any(c in path for c in '*?[')):
            raise ValueError('editable_test_files requires exact project-relative paths, no traversal or globs')
    result['editable_test_files']=[p.replace('\\','/') for p in editable]
    authored=data.get('authored_test_files',[])
    if not isinstance(authored,list) or len(authored)>100:
        raise ValueError('authored_test_files must be a list of at most 100 exact relative paths')
    for path in authored:
        if (not isinstance(path,str) or not path or path.startswith(('/', '\\')) or ':' in path
                or '..' in path.replace('\\','/').split('/') or any(c in path for c in '*?[')
                or not is_test(path)):
            raise ValueError('authored_test_files requires exact test-file paths')
    result['authored_test_files']=[p.replace('\\','/') for p in authored]
    require_authored=data.get('require_authored_tests',False)
    if type(require_authored) is not bool:raise ValueError('require_authored_tests must be boolean')
    if require_authored and (not authored or not set(result['authored_test_files']).issubset(result['editable_test_files'])):
        raise ValueError('require_authored_tests needs authored_test_files explicitly included in editable_test_files')
    result['require_authored_tests']=require_authored
    identifiers=data.get('required_identifiers',[])
    if not isinstance(identifiers,list) or len(identifiers)>200:
        raise ValueError('required_identifiers must be a list of at most 200 exact identifiers')
    normalized=[]
    for item in identifiers:
        if not isinstance(item,dict) or set(item)-{'kind','name','path'} or item.get('kind') not in ('file','function','class','parameter','identifier'):
            raise ValueError('required_identifiers entries need kind=file/function/class/parameter/identifier')
        kind=item['kind'];path=item.get('path');name=item.get('name')
        if kind=='file':
            if not isinstance(path,str) or not path or path.startswith(('/', '\\')) or ':' in path or '..' in path.replace('\\','/').split('/') or any(c in path for c in '*?['):
                raise ValueError('required file paths must be exact project-relative paths')
            if name is not None:raise ValueError('file identifiers use path only')
            normalized.append({'kind':kind,'path':path.replace('\\','/')})
        else:
            if not isinstance(name,str) or not name.isidentifier():raise ValueError(f'{kind} identifiers need an exact language identifier')
            if path is not None and (not isinstance(path,str) or not path or path.startswith(('/', '\\')) or ':' in path or '..' in path.replace('\\','/').split('/') or any(c in path for c in '*?[')):
                raise ValueError('required identifier paths must be exact project-relative paths')
            normalized.append({'kind':kind,**({'path':path.replace('\\','/')} if path else {}),'name':name})
    result['required_identifiers']=normalized
    for key in TEXT_FIELDS:
        value=data.get(key,'')
        if not isinstance(value,str) or len(value)>30000:
            raise ValueError('Некоректне поле перевірок: '+key)
        result[key]=value
        if key.endswith('_commands'):parse_commands(value)
    for key in ('auto_verify','protect_tests'):
        value=data.get(key,True)
        if type(value) is not bool:raise ValueError(key+' має бути перемикачем')
        result[key]=value
    profile=data.get('verification_profile','standard')
    if profile not in ('standard','client'):raise ValueError('Невідомий профіль перевірок')
    result['verification_profile']=profile
    for pattern in lines(result['required_files']):
        if pattern.startswith(('/', '\\')) or ':' in pattern or '..' in pattern.replace('\\','/').split('/'):
            raise ValueError('Потрібен відносний шаблон required_files: '+pattern)
    if len(lines(result['required_files']))>100 or len(lines(result['criteria']))>30:
        raise ValueError('Не більше 100 шаблонів файлів і 30 критеріїв')
    criterion_ids={f'R{i}' for i,_ in enumerate(lines(result['criteria']),1)}
    specs=data.get('behavioral_test_specs',[])
    if not isinstance(specs,list) or len(specs)>30:
        raise ValueError('behavioral_test_specs must be a list of at most 30 declarative test specs')
    normalized_specs=[];spec_ids=set()
    for spec in specs:
        if not isinstance(spec,dict) or set(spec)!={'id','requirement_ids','module','symbol','cases'}:
            raise ValueError('behavioral test spec needs exactly id, requirement_ids, module, symbol and cases')
        ident=spec['id'];module=spec['module'];symbol=spec['symbol'];reqs=spec['requirement_ids'];cases=spec['cases']
        if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}',ident) or ident in spec_ids:
            raise ValueError('behavioral test ids must be unique simple identifiers')
        if (not isinstance(module,str) or not re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*',module)
                or not isinstance(symbol,str) or not symbol.isidentifier()):
            raise ValueError('behavioral tests require an exact Python module and symbol')
        if (not isinstance(reqs,list) or not reqs or any(not isinstance(r,str) or r not in criterion_ids for r in reqs)):
            raise ValueError('behavioral test requirement_ids must reference declared criteria R1..Rn')
        if not isinstance(cases,list) or not 1<=len(cases)<=50:
            raise ValueError('behavioral test cases must contain 1 to 50 cases')
        normalized_cases=[]
        for case in cases:
            if not isinstance(case,dict) or not set(case).issubset({'args','kwargs','expected','raises'}):
                raise ValueError('behavioral test cases accept only args, kwargs, expected or raises')
            if ('expected' in case)==('raises' in case):
                raise ValueError('each behavioral case needs exactly one of expected or raises')
            args=case.get('args',[]);kwargs=case.get('kwargs',{})
            if not isinstance(args,list) or not isinstance(kwargs,dict) or any(not isinstance(k,str) for k in kwargs):
                raise ValueError('behavioral test args must be a list and kwargs a string-keyed object')
            if 'raises' in case and case['raises'] not in ('ValueError','TypeError','KeyError','IndexError','OSError','RuntimeError'):
                raise ValueError('behavioral test raises must name an allowed built-in exception')
            try:json.dumps({'args':args,'kwargs':kwargs,'expected':case.get('expected')},ensure_ascii=False,allow_nan=False)
            except (TypeError,ValueError) as error:raise ValueError('behavioral test cases must contain finite JSON values') from error
            normalized_cases.append({'args':args,'kwargs':kwargs,**({'raises':case['raises']} if 'raises' in case else {'expected':case['expected']})})
        spec_ids.add(ident)
        normalized_specs.append({'id':ident,'requirement_ids':list(dict.fromkeys(reqs)),
                                 'module':module,'symbol':symbol,'cases':normalized_cases})
    result['behavioral_test_specs']=normalized_specs
    return result


def lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def criteria(project):
    return {f'R{i}':text for i,text in enumerate(lines(project.get('criteria','')),1)}


def stages(project):
    result={'fast':parse_commands(project.get('fast_commands') or project['commands'])}
    for name in ('integration','e2e','acceptance'):
        commands=parse_commands(project.get(name+'_commands',''))
        if commands:result[name]=commands
    # Legacy verification commands remain mandatory even when fast commands differ.
    legacy=parse_commands(project['commands'])
    if legacy!=result['fast']:result['regression']=legacy
    return result


def preflight(project):
    if project.get('verification_profile')=='client':
        missing=[k for k in ('integration_commands','e2e_commands','criteria','required_files') if not project.get(k,'').strip()]
        if missing:
            raise ValueError('Профіль складного клієнта потребує: '+', '.join(missing))
        if not project.get('review'):raise ValueError('Профіль складного клієнта потребує AI-рев’ю за критеріями')


def fingerprint(snapshot):
    return hashlib.sha256(json.dumps(snapshot,sort_keys=True).encode()).hexdigest()


def is_test(name):
    parts=Path(name).parts
    base=Path(name).name.lower()
    return any(p.lower() in ('test','tests','__tests__') for p in parts) or base.startswith('test_') or base.endswith('_test.py') or '.test.' in base or '.spec.' in base or base in ('tests.js','tests.py') or \
        base.endswith(('_test.go','_spec.rb','_test.rb')) or bool(re.search(r'[a-z0-9_]Tests?\.(?:cs|java|kt)$',Path(name).name))


_TEST_CONTENT_RE=re.compile(r'(?m)^\s*(?:(?:async\s+)?def\s+test|class\s+Test\w*\s*\(|(?:import|from)\s+(?:unittest|pytest|nose|hypothesis)\b)')


def is_library_module(workspace, name):
    """A module that is only named like a test, such as `pkg/base_test.py` of a test framework or `pkg/test/client.py`.

    It held no tests before the run, and ordinary project code imports it. Inside a folder named like tests that
    folder must be a part of an importable package, and ordinary code must import the folder itself.
    """
    path=Path(name);root=getattr(workspace,'root',None)
    if root is None or path.suffix!='.py' or not is_test(name) or path.name=='conftest.py':return False
    def original(item):
        try:
            return safe(root,item).read_text(encoding='utf-8-sig')
        except (OSError,UnicodeError,ValueError):
            return None
    text=original(name)
    if not text:return False
    folder=next((i for i,part in enumerate(path.parts[:-1]) if is_test(f'{part}/x.py')),None)
    if folder is None:
        if _TEST_CONTENT_RE.search(text):return False
        stem=re.escape(path.stem)
        imports=rf'^\s*(?:from|import)\b[^\n#]*\b{stem}\b|^\s*from\s+\S+\s+import\s*\([^)]*\b{stem}\b'
    else:
        package=path.parts[:folder]
        if (not package or is_test(path.name) or re.search(r'(?m)^\s*(?:async\s+)?def\s+test_',text)
                or any('/'.join((*part,'__init__.py')) not in workspace.before for part in (package,path.parts[:folder+1]))):
            return False
        parent,own=re.escape(package[-1]),re.escape(path.parts[folder])
        imports=rf'^\s*(?:from|import)\s+(?:[\w.]+\.)?{parent}\.{own}\b|^\s*from\s+(?:[\w.]+\.)?{parent}\s+import\s+[^\n#]*\b{own}\b'
    imports=re.compile('(?m)'+imports)
    others=[n for n in workspace.before if n.endswith('.py') and not is_test(n) and Path(n).name!='conftest.py']
    others.sort(key=lambda n:(Path(n).parent!=path.parent,Path(n).parts[0]!=path.parts[0],n))
    return any(imports.search(original(n) or '') for n in others[:3000])


_TEST_SETUP_FILE_RE=re.compile(r'conftest\.py|\.?pytest\.(?:ini|toml)|(?:jest|vitest)\.config\.\w+|\.mocharc\.\w+')
_TEST_SETUP_PARTS=('pyproject.toml','setup.cfg','tox.ini','package.json')
_PYTEST_SECTION_RE=re.compile(r'\[(?:tool[.:])?pytest\b')
# Settings that leave tests out or rewrite their outcome. Fixtures, markers and import paths do neither, and
# `testpaths` or `python_files` usually only spell out the existing layout, so those are just reported.
_HIDES_TESTS_RE={
    '.py':re.compile(r'\bpytest_(?:collection_modifyitems|ignore_collect|collect_file|deselected|pyfunc_call|sessionfinish|'
                     r'report_teststatus|runtest_(?:protocol|call|makereport))\b|\bcollect_ignore(?:_glob)?\b|'
                     r'\bpytest\.(?:skip|xfail|exit)\b|\bfrom\s+pytest\s+import\b.*\b(?:skip|xfail|exit)\b|'
                     r'\bconfig\.option\.(?:keyword|markexpr|deselect|ignore|ignore_glob|collectonly)\b|\bmark\.(?:skip|skipif|xfail)\b'),
    'js':re.compile(r'\b(?:testPathIgnorePatterns|testNamePattern|passWithNoTests|exclude|grep)\b'),
    # Only what was appended to an existing test command: a filter, or something that ignores its result.
    'script':re.compile(r'(?<![\w-])(?:-[tgkm]\b|--(?:testPathIgnorePatterns|testNamePattern|passWithNoTests|exclude|'
                        r'f?grep|ignore|deselect)\b)|\|\||;|(?<!&)&(?!&)'),
}


def _pytest_filters(name, text):
    """Pytest settings that leave tests out: options in `addopts`, and names that fit fewer tests than the usual ones."""
    try:
        if name.endswith('.toml'):
            data=tomllib.loads(text)
            section=(data.get('tool') or {}).get('pytest') or data.get('pytest') or {}
            section=section.get('ini_options') or section
        else:
            parser=configparser.ConfigParser(interpolation=None,strict=False)
            parser.read_string(text)
            section=next((dict(parser[key]) for key in ('pytest','tool:pytest') if key in parser),{})
        options=section.get('addopts') or ''
        options=shlex.split(options) if isinstance(options,str) else [str(item) for item in options]
    except (ValueError,TypeError,AttributeError,configparser.Error):
        return set()
    found=set()
    usual={'python_functions':{'test','test*','test_','test_*'},'python_classes':{'Test','Test*'},'python_files':{'test_*.py','test*.py','*.py'}}
    for key,names in usual.items():
        value=section.get(key) or ''
        words=value.split() if isinstance(value,str) else [str(item) for item in value]
        if words and not names.intersection(words):found.add((key,' '.join(words)))
    for option,value in zip(options,options[1:]+['']):
        match=re.match(r'(-[kmo]|--(?:override-ini|ignore(?:-glob)?|deselect|collect-only|co)(?![\w-]))=?(.*)',option,re.S)
        if match:
            value=match[2] or (value if match[1] not in ('--collect-only','--co') else '')
            if match[1] not in ('-o','--override-ini') or re.match('python_|norecursedirs|addopts',value):found.add((match[1],value))
    return found


def _script_hides_tests(old, new):
    """Whether a changed package.json test script may run fewer tests than before."""
    old,new=({key:value for key,_,value in (line[7:].partition('=') for line in lines if line.startswith('script '))}
             for lines in (old,new))
    for key,command in old.items():
        before,found,after=new.get(key,'').partition(command)
        if not found or _HIDES_TESTS_RE['script'].search(before+' '+after):return True
    return any(_HIDES_TESTS_RE['script'].search(value) for key,value in new.items() if key not in old)


def _test_setup_lines(name, text):
    """Lines of a test configuration file that decide which tests run and how."""
    base=Path(name).name
    if _TEST_SETUP_FILE_RE.fullmatch(base):
        lines=text.splitlines()
    elif base!='package.json':
        lines=[];inside=False
        for line in text.splitlines():
            if line.startswith('['):inside=bool(_PYTEST_SECTION_RE.match(line))
            if inside:lines.append(line)
    else:
        try:
            data=json.loads(text or '{}')
            lines=[f'script {key}={value}' for key,value in (data.get('scripts') or {}).items()
                   if key in ('pretest','test','posttest') and 'no test specified' not in str(value)]
            lines+=json.dumps({key:data[key] for key in ('jest','mocha','vitest') if key in data},indent=1).splitlines()
        except (ValueError,AttributeError):
            lines=[]
    return {line.strip() for line in lines if line.strip() and not line.strip().startswith(('#',';','//'))}


def changed_tests_evidence(workspace, changed):
    """Name what a change did to the project's own tests, so that a passing run can be judged.

    `tests_may_be_hidden` lists test settings that can now skip or filter tests which existed before the change.
    """
    def read(root, name):
        try:
            return safe(root,name).read_text(encoding='utf-8-sig')
        except (OSError,UnicodeError,ValueError):
            return ''
    setup=[];hidden=[]
    for name in changed:
        if not (_TEST_SETUP_FILE_RE.fullmatch(Path(name).name) or Path(name).name in _TEST_SETUP_PARTS):continue
        old_text,new_text=read(workspace.root,name) if name in workspace.before else '',read(workspace.work,name)
        old,new=_test_setup_lines(name,old_text),_test_setup_lines(name,new_text)
        if old==new:continue
        setup.append(name)
        if name.endswith(('.ini','.toml','.cfg')):
            hides=bool(_pytest_filters(name,new_text)-_pytest_filters(name,old_text))
        else:
            pattern=_HIDES_TESTS_RE['.py' if name.endswith('.py') else 'js']
            hides=any(pattern.search(line) for line in new-old if not line.startswith('script ')) or \
                _script_hides_tests(old,new)
        if hides:hidden.append(name)
    if not any(is_test(name) for name in workspace.before):hidden=[]  # There was nothing to hide.
    tests=[name for name in changed if name in workspace.before and is_test(name) and name not in setup
           and not is_library_module(workspace,name)]
    facts={'existing_tests_changed':tests,'test_setup_changed':setup,'tests_may_be_hidden':hidden}
    return {key:names[:20] for key,names in facts.items() if names}


_JSON_COMMENT_RE=re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/',re.S)
_JSON_LAST_COMMA_RE=re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])')


def _check_json(text, original):
    """Raise ValueError for broken JSON. A file that already held comments or a last comma, such as tsconfig.json, may keep them."""
    try:
        json.loads(text)
    except ValueError:
        try:
            json.loads(original)
        except ValueError:
            for pattern in (_JSON_COMMENT_RE,_JSON_LAST_COMMA_RE):text=pattern.sub(lambda match:match[1] or '',text)
            json.loads(text)
        else:
            raise


def _workspace_snapshot(workspace):
    snap_fn=getattr(workspace,'snapshot',None)
    return snap_fn() if callable(snap_fn) else files(workspace.work)


def _scope_large_compileall_commands(commands, snapshot, changed_files):
    """Scope `python -m compileall` on large repos (>200 files) to changed .py files only."""
    if len(snapshot)<=200:
        return commands, False
    scoped=[]
    changed_any=False
    value_flags={'-x','-j','-d','-i','-r','-o','-s','-p','--invalidation-mode'}
    for cmd in commands:
        if not isinstance(cmd,(list,tuple)) or len(cmd)<3:
            scoped.append(cmd)
            continue
        exe=Path(str(cmd[0])).stem.casefold()
        if not (exe.startswith('python') or exe in ('{python}','py')):
            scoped.append(cmd)
            continue
        lower_args=[str(a).casefold() for a in cmd[1:]]
        compileall_idx=None
        for i,tok in enumerate(lower_args):
            if tok=='-c':
                break
            if tok=='-m' and i+1<len(lower_args) and lower_args[i+1]=='compileall':
                compileall_idx=i+2
                break
        if compileall_idx is None:
            scoped.append(cmd)
            continue
        targets=[]
        skip_next=False
        for raw_arg in cmd[1+compileall_idx:]:
            arg=str(raw_arg)
            if skip_next:
                skip_next=False
                continue
            if arg in value_flags:
                skip_next=True
                continue
            if arg.startswith('-'):
                continue
            norm=arg.replace('\\','/').lstrip('./').rstrip('/') or '.'
            targets.append(norm)
        if not targets:
            targets=['.']
        changed_py=[
            p for p in changed_files
            if p.endswith('.py') and p in snapshot and (
                '.' in targets or any(p==t or p.startswith(t+'/') for t in targets)
            )
        ]
        if changed_py:
            scoped.append([cmd[0],'-m','compileall','-q',*changed_py])
        else:
            scoped.append([cmd[0],'-c','pass'])
        changed_any=True
    return scoped, changed_any


def is_test_runner(command):
    """Recognize explicit test runners; compilation/build commands do not qualify."""
    if not isinstance(command,(list,tuple)) or not command:return False
    exe=Path(str(command[0])).stem.casefold()
    args=[str(value).casefold() for value in command[1:]]
    if exe.startswith('python') or exe in ('{python}','py','pytest'):
        if exe=='pytest':return True
        c_idx=args.index('-c') if '-c' in args else len(args)
        head=args[:c_idx]
        if any(i+1<len(head) and head[i+1] in ('pytest','unittest') for i,x in enumerate(head) if x=='-m'):
            return True
        if '-m' not in head and any(Path(x).name=='runtests.py' for x in head if not x.startswith('-')):
            return True
        return False
    if exe in ('npm','pnpm','yarn','bun','deno'):return 'test' in args
    if exe in ('jest','vitest','mocha','ava','tap'):return True
    if exe in ('npx','bunx'):return any(a in ('jest','vitest','mocha','ava','tap') for a in args)
    if exe in ('cargo','go'):return 'test' in args
    if exe=='dotnet':return 'test' in args
    if exe in ('node','nodejs'):
        if '--test' in args:return True
        if any(flag in args for flag in ('--check','-c','--eval','-e','--print','-p','--version','-v')):return False
        return any(not str(raw).startswith('-') and is_test(str(raw)) for raw in command[1:])
    return False


def prerequisites(root, commands):
    """Known entry points only; missing bootstrap files defer an intermediate check."""
    missing=[];root=Path(root)
    for command in commands:
        exe=Path(command[0]).stem.lower()
        paths=[]
        if exe in ('node','nodejs') and len(command)>1 and not command[1].startswith('-'):paths.append(command[1])
        if command[0]=='{python}' or exe.startswith('python'):
            if len(command)>1 and not command[1].startswith('-'):paths.append(command[1])
            if 'discover' in command and '-s' in command:
                index=command.index('-s')+1
                if index<len(command):paths.append(command[index])
            if '-m' in command:
                index=command.index('-m')+1
                if index<len(command) and command[index]=='pytest':
                    paths.extend(a for a in command[index+1:] if not a.startswith('-') and (a.endswith('.py') or a in ('test','tests')))
        if exe in ('npm','npm.cmd','pnpm','yarn'):paths.append('package.json')
        for value in paths:
            path=Path(value)
            if not path.is_absolute():path=root/path
            if not path.exists():missing.append(value)
    return list(dict.fromkeys(missing))


class Assets(HTMLParser):
    def __init__(self):super().__init__();self.paths=[]
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='script' and attrs.get('src'):self.paths.append(attrs['src'])
        if tag=='link' and 'stylesheet' in attrs.get('rel','').split() and attrs.get('href'):self.paths.append(attrs['href'])


_EDITABLE_NEGATION_RE = re.compile(
    r"\b(?:do not|don't|never|must not|without)\s+(?:\w+\s+){0,2}"
    r'(?:modify|change|update|edit|adjust|rename|write|author|populate)\b[^.;\n]*'
    r'(?:\btests?\b|\btest_[A-Za-z0-9_./-]+\b|[A-Za-z0-9_./-]+_test\.py)|'
    r'не\s+(?:змін|оновл|редаг)',
    re.I,
)
_EDITABLE_VERB_RE = re.compile(r'\b(?:update|modify|adjust|change|rename|edit)\b|онов\w*|змін\w*|редаг\w*', re.I)
_EDITABLE_TEST_WORD_RE = re.compile(r'\btests?\b|тест\w*', re.I)
# The verb has to govern the tests: "update the existing tests", not "update the parser; the existing tests must pass".
_CHANGE_TESTS = (
    r'(?:\b(?:update|modify|adjust|change|rename|edit)\b|(?:онов|змін|редаг)\w*)'
    r'(?>[\s`,]+(?:the|all|any|our|these|those|both|and|or|in|of|from|inside|unit|existing|project|current|old|outdated|'
    r'cases?|files?|assertions?|expectations?|[\w./-]*tests?[\w./-]*|у|в|із|з|та|і|й|усі|всі|ці|наявн\w*|стар\w*|файл\w*|тест\w*)(?![\w./-]))*'
    r'[\s`,]+')
_EDITABLE_EXISTING_TESTS_RE = re.compile(_CHANGE_TESTS + r'(?:(?:existing|project|current)\s+tests\b|наявн\w*\s+тест\w*)', re.I)
_EDITABLE_WRITE_VERB_RE = re.compile(r'\b(?:write|author|populate)\b', re.I)
# Goals are often pasted issues. Their templates talk about tests in general, in checklists and hidden comments.
_TEMPLATE_CHECKBOX_RE = re.compile(r'\s*(?:[-*+]|\d+[.)])\s+\[[ xX]\]')
_HTML_COMMENT_RE = re.compile(r'<!--.*?(?:-->|\Z)', re.S)


def task_editable_tests(goal, paths):
    """Grant existing-test edits only from an explicit directive in the host goal."""
    test_paths = [(p, p.replace('\\', '/'), p.replace('\\', '/').casefold()) for p in paths if is_test(p)]
    if not test_paths:
        return []
    result = set()
    for line in _HTML_COMMENT_RE.sub('', str(goal)).splitlines():
        if _EDITABLE_NEGATION_RE.search(line):
            continue
        line_norm = line.replace('\\', '/')
        line_cf = line_norm.casefold()
        if _EDITABLE_VERB_RE.search(line) and _EDITABLE_TEST_WORD_RE.search(line):
            named_tests = {
                p for p, p_norm, p_cf in test_paths
                if p_cf in line_cf and re.search(rf'{_CHANGE_TESTS}{re.escape(p_norm)}(?![A-Za-z0-9_/-]|\.\w)', line_norm, re.I)
            }
            if named_tests:
                result.update(named_tests)
            elif _EDITABLE_EXISTING_TESTS_RE.search(line) and not _TEMPLATE_CHECKBOX_RE.match(line):
                result.update(p for p, _, _ in test_paths)
        if _EDITABLE_WRITE_VERB_RE.search(line):
            for p, p_norm, p_cf in test_paths:
                if p_cf not in line_cf:
                    continue
                if re.search(rf'\b(?:write|author|populate)\b(?:\s+\w+){{0,4}}\s+`?{re.escape(p_norm)}`?(?![A-Za-z0-9_./-])', line_norm, re.I):
                    result.add(p)
    return sorted(result)


_CHANGE_WORD_RE = re.compile(
    r'\b(?:update|modify|adjust|adapt|change|rename|edit|rewrite|fix|repair|correct|replace|make|remove|delete)\b|'
    r'(?:онов|змін|редаг|виправ|полагод|перепи[сш]|адапт|підправ|заміни|прибер|видал|зроб)\w*', re.I)
_ANY_TEST_RE = re.compile(r'\btests?\b|\btest_\w+|\w+_test\b|\bтест\w*', re.I)
_DIRECT_CHANGE_TEST_RE = re.compile(
    _CHANGE_TESTS + r'(?:(?:existing|project|current|old)\s+)?(?:tests?\b|тест\w*)', re.I)
# "Тести, які перевіряють старе значення, онови": the verb comes last.
_TESTS_THEN_CHANGE_RE = re.compile(
    r'^\W*(?:(?:the|all|any|our|these|existing|усі|всі|ці|наявні|старі)\s+){0,3}(?:tests?\b|тест\w*).*'
    r'(?:[,–—-]\s*|\b(?:треба|потрібно|слід)\s+)(?:update|modify|adjust|change|edit|(?:онов|змін|редаг)\w*)\W*$', re.I)
_KEEP_TESTS_PASSING_RE = re.compile(
    r'(?:\b(?:so(?:\s+that)?|to|make\s+sure|ensur(?:e|ing)|must|should|without)\b|щоб|аби)[^;\n]*'
    r'(?:\b(?:pass(?:es|ing)?|green|keep\s+(?:passing|working)|still\s+(?:pass|work)|break(?:s|ing)?)\b|про(?:ход|йд)\w*|лама\w*)'
    r'|\b(?:existing|project|current|all)\s+tests?\s+(?:must|should)\s+(?:pass|stay\s+green|keep\s+working)'
    r'|\b(?:must|should)\s+not\s+break\b', re.I)
_LEAVE_TESTS_RE = re.compile(
    r"\b(?:do not|don['’]t|never|must not|mustn['’]t|should not|shouldn['’]t|without|cannot|can['’]t|не)\s+(?:\w+\s+){0,2}"
    r'(?:updat|modif|adjust|adapt|chang|renam|edit|rewrit|touch|remov|delet|fix|'
    r'онов|змін|міня|редаг|чіпа|торка|перепис|видал|прибир|виправ)\w*', re.I)


def change_requests_for_tests(goal):
    """Sentences of the task that may ask for a change of existing tests, as {sentence: it says so directly}.

    A list of words cannot decide that, so these sentences unlock nothing by themselves: the model has to quote one.
    Quoted text, code blocks and templates are left out, because they are often pasted from somewhere else.
    """
    text = re.sub(r'(?ms)^\s*(```|~~~).*?(?:^\s*\1|\Z)', '\n\n', _HTML_COMMENT_RE.sub('', str(goal)))
    lines = []
    for line in text.splitlines():
        if _TEMPLATE_CHECKBOX_RE.match(line) or re.match(r'\s*>| {4}|\t', line):
            line = ''
        elif re.match(r'\s*(?:[-*+]|\d+[.)]|#+)\s', line):
            lines.append('')
        lines.append(line)
    found = {}
    for paragraph in re.split(r'\n\s*\n', '\n'.join(lines)):
        previous = ''
        for sentence in re.split(r'(?<=[.!?;])\s+', ' '.join(paragraph.split())):
            here = bool(_ANY_TEST_RE.search(sentence))
            if here and _LEAVE_TESTS_RE.search(sentence):
                return {}
            pass_only = here and bool(_KEEP_TESTS_PASSING_RE.search(sentence)) and not _DIRECT_CHANGE_TEST_RE.search(sentence)
            if _CHANGE_WORD_RE.search(sentence) and (here or _ANY_TEST_RE.search(previous)) and not pass_only:
                # The verb has to govern the tests: "update app.py to match tests/test_b.py" does not ask for another test.
                found[sentence] = here and bool(_DIRECT_CHANGE_TEST_RE.search(sentence) or _TESTS_THEN_CHANGE_RE.search(sentence))
            previous = sentence
    return found


def quoted_request(requests, text):
    """The sentence of the task that text repeats word for word, or None. Five words in a row are enough."""
    said = ' ' + ' '.join(re.findall(r'\w+', str(text or '').casefold())) + ' '
    for sentence in requests:
        words = re.findall(r'\w+', sentence.casefold())
        size = min(5, len(words))
        if words and any(f" {' '.join(words[i:i + size])} " in said for i in range(len(words) - size + 1)):
            return sentence
    return None


_UNFINISHED_RE = re.compile(
    r"\b(?:remains?|is|are|has been|have been)(?: (?:still|yet|currently|largely))* "
    r"(?:incomplete|unfinished|unimplemented|not(?: (?:yet|fully|currently|entirely))* (?:complete|completed|finished|implemented))\b"
    r"|\b(?:isn't|aren't|(?:has|have)(?: not|n't)(?: yet)? been)(?: (?:yet|fully))* (?:complete|completed|finished|implemented)\b"
    r"|\b(?:did|have|has|could)(?: not|n't)(?: (?:yet|fully))* implement(?:ed)?\b"
    r"|\bI (?:did|have|could)(?: not|n't)(?: (?:yet|fully))* (?:finish|complete)(?:ed)?\b"
    r"|\bleft\b[^.!?\n]{0,80}\bas (?:a )?TODO\b", re.I)
# Words that make the clause about what the program does, or about the checks, and not about the work.
_NOT_THE_WORK_RE = re.compile(
    r"\b(?:if|when|whenever|while|until|unless|that|which|whose|whether|where|raises?|tests?|suites?|checks?|verification|"
    r"no|nothing|none|never|neither|previously|formerly|originally)\b", re.I)
_CLAUSE_BREAK_RE = re.compile(r'[,;:]|\b(?:but|however|note\s+that|while|and)\b', re.I)
_PRIOR_STATE_RE = re.compile(r'^\s*(?:previously|formerly|originally)\b', re.I)


def admitted_gap(summary):
    """The first sentence of a finish summary in which the agent itself says that the work is not complete, or ''."""
    text = re.sub(r'`[^`\n]*`|"[^"\n]*"|(?<!\w)\'[^\'\n]*\'(?!\w)', 'x', str(summary or '').replace('\u2019', "'"))
    for sentence in re.split(r'(?<=[.!?])\s+|\n+', re.sub(r'[*_]{2,}|(?<!\w)[*_]|[*_](?!\w)', '', text)):
        found = _UNFINISHED_RE.search(sentence)
        if not found:
            continue
        before = sentence[:found.start()]
        clause = _CLAUSE_BREAK_RE.split(before)[-1]
        if _PRIOR_STATE_RE.match(before) and not re.search(r'\b(?:but|however|while|yet)\b', before, re.I):
            continue
        if not _NOT_THE_WORK_RE.search(clause):
            return sentence.strip()[:300]
    return ''


class ProtectedTest(ValueError):
    """The edit may be sent again, with the sentence of the task that asks for it."""
    retryable = True


class Verification:
    def __init__(self, workspace, project, stop, log, checker=run_checks, record=None, final_verifier=None):
        self.workspace,self.project,self.stop,self.log,self.checker=workspace,project,stop,log,checker
        self.record=record or (lambda item:None)
        self.final_verifier = final_verifier
        self.commands=stages(project)
        self.latest={};self.cache={};self.counter=0
        self.ast_block_attempts=0;self.ast_guard_events=[];self.last_ast_guard_events=[]
        self.metrics={'runs':0,'seconds':0.0,'failures':0}
        goal_text=project.get('goal','')
        cached=project.get('_task_editable_tests_cache')
        goal_sha=hashlib.sha256(str(goal_text).encode('utf-8')).hexdigest()
        if (isinstance(cached,dict) and cached.get('goal_sha256')==goal_sha
                and cached.get('paths_count')==len(workspace.before)
                and isinstance(cached.get('declared'),(list,tuple))):
            declared=list(cached['declared'])
        else:
            declared=task_editable_tests(goal_text,workspace.before)
        project['editable_test_files']=sorted(set(project.get('editable_test_files',[]))|set(declared))
        self.task_editable_tests=declared
        editable={p.casefold() for p in project.get('editable_test_files',[])}
        self.pinned={n:h for n,h in workspace.before.items() if project.get('protect_tests',True)
                     and is_test(n) and n.casefold() not in editable}
        self.test_requests=change_requests_for_tests(goal_text) if self.pinned else {}
        self.quoted=None  # the sentence of the task that the model quoted
        self.unlocked={}  # existing tests that were changed because of it

    def check(self, root, commands):
        if self.checker is run_checks:
            sandbox = None
            if self.project.get('command_sandbox') == 'docker':
                sandbox = {'backend':'docker','image':self.project['sandbox_image'],
                           'network':self.project.get('sandbox_network',False),
                           'repl_strict':self.project.get('repl_strict',False),
                           'extra_mounts':getattr(self,'_extra_mounts',[]),
                           'project':self.workspace.root}
            ok,report=self.checker(root,commands,self.project['check_timeout'],self.stop,self.log,sandbox=sandbox)
        else:
            ok,report=self.checker(root,commands,self.project['check_timeout'],self.stop,self.log)
        return ok,redact(report)

    def unlock(self, tests):
        """Existing tests that a resumed run has changed already."""
        for name,sentence in (tests or {}).items():
            if self.pinned.pop(name,None) is not None:
                self.unlocked[name]=sentence;self.quoted=self.quoted or sentence

    def _unlock_requested(self, action):
        if not self.quoted or action.get('type')=='delete':return False
        name=next(n for n in self.pinned if n.casefold()==str(action['path']).casefold())
        del self.pinned[name]
        self.unlocked[name]=self.quoted
        self.log(f'Наявний тест {name} змінюється, бо цього просить завдання: {self.quoted[:300]}')
        return True

    def guard_actions(self, actions, summary=''):
        if not isinstance(actions,list):raise ValueError('actions має бути масивом')
        self.quoted=self.quoted or quoted_request(self.test_requests,summary)
        allowed = ', '.join(self.project.get('editable_test_files') or []) or 'none'
        for action in actions:
            if isinstance(action,dict) and action.get('type')!='read' and str(action.get('path','')).casefold() in {n.casefold() for n in self.pinned}:
                if self._unpin_library_module(str(action['path'])) or self._unlock_requested(action):continue
                if self.test_requests and action.get('type')!='delete':
                    raise ProtectedTest(
                        f"{action['path']} existed before the run and is protected. Only if the task itself asks to change "
                        "existing tests, send the edit again and copy the sentence of the task that asks for it word for word "
                        "into `summary`. Otherwise leave this file alone.")
                raise ValueError(
                    f"Зміна початкового тесту заборонена: {action['path']}. "
                    f"Не повторюйте редагування захищеного тесту; перевірте нову поведінку через py_repl assert "
                    f"і проженіть сумісні тести через lf.test.run(targets=[...], k='...'). "
                    f"(Protected test file policy blocked editing '{action['path']}'; "
                    f"editable_test_files=[{allowed}]. Do not retry editing this file.)"
                )

    def _unpin_library_module(self, path):
        name=next((n for n in self.pinned if n.casefold()==path.casefold()),None)
        if name is None or not is_library_module(self.workspace,name):return False
        del self.pinned[name]
        return True

    def guard_tests(self):
        current=_workspace_snapshot(self.workspace)
        file_changed_fn=getattr(self.workspace,'file_changed',None)
        lazy_mode=bool(getattr(self.workspace,'_lazy_mode',False))
        for n,h in list(self.pinned.items()):
            if current.get(n)!=h:
                if lazy_mode and callable(file_changed_fn) and not file_changed_fn(n):
                    continue
                if self._unpin_library_module(n):continue
                raise ValueError('Початкові тести змінені під час перевірки. Перенесення заблоковано.')

    def static(self, final=False):
        problems=[];ast_findings=[];ast_warnings=[];root=self.workspace.work
        self.last_ast_guard_events=[]
        full_names=_workspace_snapshot(self.workspace) if final else None
        changed_set=set(self.workspace.changes())
        if final:
            names=[n for n in full_names if n in changed_set] if len(full_names)>200 else full_names
        else:
            names=self.workspace.changes()
        scripts=[]
        for name in names:
            try:path=safe(root,name)
            except ValueError:
                if name in changed_set:raise
                continue  # the project already had this unusual name, for example aux.py
            if not path.is_file():continue
            suffix=path.suffix.lower()
            if suffix in ('.py','.pyw','.json'):
                try:
                    text=self.workspace.text(name)
                    if suffix=='.json':
                        source=safe(self.workspace.root,name)
                        _check_json(text,source.read_text(encoding='utf-8-sig',errors='replace') if source.is_file() else '{}')
                    else:ast.parse(text,filename=name)
                except UnicodeError as error:
                    if name in changed_set:problems.append(name+': '+str(error))  # else it was like that before the run
                except (ValueError,SyntaxError) as error:
                    # An untouched file was like that before the run, for example a tsconfig.json with comments.
                    if name in changed_set:problems.append(name+': '+str(error))
            # Like above, an untouched script was like that before the run, for example a template.
            if suffix in ('.js','.mjs','.cjs') and name in changed_set:scripts.append(['node','--check',name])
            if suffix=='.html':
                parser=Assets();parser.feed(path.read_text(encoding='utf-8',errors='replace'))  # in any encoding: only the links matter
                original=Assets();source=Path(self.workspace.root)/name
                if name in self.workspace.before and source.is_file():original.feed(source.read_text(encoding='utf-8',errors='replace'))
                for value in parser.paths:
                    url=urlsplit(value)
                    if url.scheme or url.netloc or any(c in value for c in '{}$'):continue
                    relative=posixpath.normpath((Path(name).parent/ unquote(url.path)).as_posix()) if not value.startswith('/') else unquote(url.path).lstrip('/')
                    try:exists=safe(root,relative).is_file()
                    except ValueError:exists=False
                    # The server decides which folder "/static/a.js" means. Accept a file it could mean, and a link that never matched one,
                    # for example to a bundle that is built later.
                    if not exists and (
                            value in original.paths and relative not in self.workspace.before
                            or value.startswith('/') and any(n.endswith('/'+relative) for n in _workspace_snapshot(self.workspace))):continue
                    if not exists:problems.append(name+': відсутній ресурс '+value)
        if final:
            available=set(full_names if full_names is not None else names)
            for requirement in self.project.get('required_identifiers',[]):
                path=requirement.get('path');kind=requirement['kind']
                if kind=='file':
                    try:present=safe(root,path).is_file()
                    except ValueError:present=False
                    if not present:ast_findings.append((requirement,path,[path],f'{path}: required file is missing'))
                    continue
                name=requirement['name']
                targets=[path] if path else [candidate for candidate in available if Path(candidate).suffix.lower() in ('.py','.pyw')]
                found=False
                for source in targets:
                    try:
                        if source not in available:raise FileNotFoundError(source)
                        tree=ast.parse(self.workspace.text(source),filename=source)
                    except (ValueError,OSError,UnicodeError,SyntaxError) as error:
                        problems.append(f'{source}: cannot validate required {kind} {name}: {error}')
                        continue
                    nodes=ast.walk(tree)
                    if kind=='function':found=any(isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name==name for node in nodes)
                    elif kind=='class':found=any(isinstance(node,ast.ClassDef) and node.name==name for node in nodes)
                    elif kind=='parameter':found=any(isinstance(node,ast.arg) and node.arg==name for node in nodes)
                    else:found=any((isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)) and node.name==name) or
                        (isinstance(node,(ast.Name,ast.arg)) and getattr(node,'id',getattr(node,'arg',None))==name) or
                        (isinstance(node,ast.Attribute) and node.attr==name) for node in nodes)
                    if found:break
                if not found:
                    candidate=path or 'project-python-files'
                    ast_findings.append((requirement,candidate,targets,
                                         f'{candidate}: required {kind} identifier {name!r} is missing'))
        if ast_findings:
            self.ast_block_attempts+=1
            disposition='blocked' if self.ast_block_attempts<=3 else 'warning'
            tree_hash=fingerprint(_workspace_snapshot(self.workspace))
            for requirement,candidate,targets,message in ast_findings:
                token=requirement.get('name') or requirement.get('path')
                event={'rule_id':('required_file_present' if requirement['kind']=='file'
                                  else 'declared_identifier_present'),'declared_token':token,
                       'candidate_path':candidate,'tree_hash':tree_hash,
                       'searched_paths':targets[:100],
                       'attempt':self.ast_block_attempts,'disposition':disposition}
                self.ast_guard_events.append(event)
                self.last_ast_guard_events.append(event)
                if disposition=='blocked':problems.append(message)
                else:ast_warnings.append(message)
        warning_report=('AST-захист вичерпав ліміт блокувань; попередження (не блокують завершення):\n' +
                        '\n'.join(ast_warnings)) if ast_warnings else ''
        if problems:return False,'Структурні помилки:\n'+'\n'.join(problems)
        if scripts:
            ok,report=self.check(root,scripts)
            return ok,report+('\n'+warning_report if warning_report else '')
        return True,'Синтаксис і локальні ресурси: OK'+('\n'+warning_report if warning_report else '')

    def required(self):
        names=_workspace_snapshot(self.workspace)
        missing=[]
        for pattern in lines(self.project.get('required_files','')):
            matches=[n for n in names if fnmatch.fnmatchcase(n.casefold(),pattern.replace('\\','/').casefold())]
            if not matches or not any(safe(self.workspace.work,n).stat().st_size for n in matches):missing.append(pattern)
        return missing

    def run(self, name, final=False, force=False, commands=None):
        commands=self.commands[name] if commands is None else commands
        self.guard_tests()
        snapshot=_workspace_snapshot(self.workspace);signature=fingerprint(snapshot)
        if not final and not force and (name,signature) in self.cache:
            self.latest[name]=self.cache[(name,signature)]
            return self.latest[name]
        effective_commands, _scoped_compileall = _scope_large_compileall_commands(
            commands, snapshot, self.workspace.changes()
        )
        missing=prerequisites(self.workspace.work,effective_commands)
        if missing:
            ok=False;status='failed' if final else 'pending'
            report='Очікуються файли/каталоги для перевірки: '+', '.join(missing)
        else:
            ok,report=self.check(self.workspace.work,effective_commands)
            self.guard_tests()
            if _workspace_snapshot(self.workspace)!=snapshot:
                ok=False;report+='\nПеревірка змінила файли проєкту. Потрібна нова перевірка стабільного знімка; результати попереднього не підтверджують нові файли.'
            status='passed' if ok else 'failed'
        item={'name':name,'label':STAGE_LABELS.get(name,'Повна регресія'),'ok':ok,'status':status,
              'signature':signature,'at':time.time(),'final':final,'commands':commands,'report':report,
              'test_runner':any(is_test_runner(command) for command in commands)}
        if ok:self.cache[(name,signature)]=item
        self.remember(item)
        return item

    def run_generated_behavior_tests(self):
        """Generate a tiny unittest module outside candidate files from declarative task cases."""
        specs=self.project.get('behavioral_test_specs',[])
        criterion_ids={f'R{i}' for i,_ in enumerate(lines(self.project.get('criteria','')),1)}
        covered={rid for spec in specs for rid in spec['requirement_ids']}
        missing=sorted(criterion_ids-covered)
        snapshot=_workspace_snapshot(self.workspace);signature=fingerprint(snapshot)
        if not specs or not criterion_ids or missing:
            report=('No existing project tests were found and generated behavioral tests are unavailable or incomplete.'+
                    ((' Uncovered criteria: '+', '.join(missing)+'.') if missing else ''))
            item={'name':'generated_behavior','label':'Згенеровані поведінкові тести','ok':False,
                  'status':'blocked','signature':signature,'at':time.time(),'final':True,
                  'commands':[],'report':report,'test_runner':True,
                  'generation':'declarative_task_specs','covered_requirements':sorted(covered)}
            self.remember(item)
            return item
        payload=json.dumps(specs,ensure_ascii=False,separators=(',',':'),allow_nan=False)
        source=("import builtins, importlib, json, os, sys, unittest\n"
                "sys.path.insert(0, os.getcwd())\n"
                "SPECS=json.loads("+repr(payload)+")\n"
                "class GeneratedBehaviorTests(unittest.TestCase):\n"
                "    def test_declared_behavior_cases(self):\n"
                "        for spec in SPECS:\n"
                "            function=getattr(importlib.import_module(spec['module']),spec['symbol'])\n"
                "            for index, case in enumerate(spec['cases']):\n"
                "                with self.subTest(spec=spec['id'],case=index):\n"
                "                    if 'raises' in case:\n"
                "                        error=getattr(builtins,case['raises'])\n"
                "                        with self.assertRaises(error): function(*case['args'],**case['kwargs'])\n"
                "                    else:\n"
                "                        self.assertEqual(function(*case['args'],**case['kwargs']),case['expected'])\n"
                "if __name__=='__main__': unittest.main(verbosity=2)\n")
        with tempfile.TemporaryDirectory(prefix='lowforge-behavior-',dir=self.workspace.folder) as temp_dir:
            test_path=Path(temp_dir)/'test_generated_behavior.py'
            test_path.write_text(source,encoding='utf-8')
            self._extra_mounts=[{'source':str(test_path.resolve()),
                                 'target':'/verification/test_generated_behavior.py','readonly':True}]
            try:
                commands=[['{python}',str(test_path.resolve())]]
                missing_files=prerequisites(self.workspace.work,commands)
                if missing_files:
                    ok=False;report='Generated test file disappeared: '+', '.join(missing_files)
                else:
                    ok,report=self.check(self.workspace.work,commands)
            finally:
                self._extra_mounts=[]
        self.guard_tests()
        if _workspace_snapshot(self.workspace)!=snapshot:
            ok=False;report+='\nGenerated tests modified candidate workspace; behavioral verification rejected.'
        item={'name':'generated_behavior','label':'Згенеровані поведінкові тести','ok':ok,
              'status':'passed' if ok else 'failed','signature':signature,'at':time.time(),
              'final':True,'commands':commands,
              'report':report,'test_runner':True,'generation':'declarative_task_specs',
              'covered_requirements':sorted(covered),'test_source_sha256':hashlib.sha256(source.encode()).hexdigest()}
        self.remember(item)
        return item

    def remember(self, item):
        self.latest[item['name']]=item
        self.counter+=1
        filename=f'check-{self.counter:04d}.json'
        atomic(self.workspace.folder/'checks'/filename,json.dumps(item,ensure_ascii=False).encode())
        self.record({k:v for k,v in item.items() if k!='report'}|{'report_file':filename})
        self.log(item['label']+': '+item['status']+(' · '+item['report'][:500] if item['status'] in ('pending', 'failed') else ''))

    def run_all(self, final=False, selection=None, force=False, *, repl_test_digest=None, repl_guard_passed=False):
        started=time.monotonic()
        try:
            result=self._run_all(final,selection,force,repl_test_digest=repl_test_digest,repl_guard_passed=repl_guard_passed)
            if not result[0]:self.metrics['failures']+=1
            return result
        finally:
            self.metrics['runs']+=1
            self.metrics['seconds']=round(self.metrics['seconds']+time.monotonic()-started,3)

    def run_host_final(self):
        """Run a trusted host-supplied check, never a model-supplied command.

        The callback owns its process timeout/cancellation and must return
        (bool, report). It supplements, rather than replaces, project tests.
        """
        snapshot = _workspace_snapshot(self.workspace)
        try:
            if self.stop.is_set():
                raise Cancelled()
            value = self.final_verifier(self.workspace.work, self.project['check_timeout'], self.stop)
            if self.stop.is_set():
                raise Cancelled()
            if (not isinstance(value, tuple) or len(value) != 2
                    or type(value[0]) is not bool or not isinstance(value[1], str)):
                raise ValueError('Host final verifier must return (bool, str)')
            ok, report = value
        except Cancelled:
            raise
        except Exception as error:
            ok, report = False, 'Host final verification error: ' + redact(str(error))
        self.guard_tests()
        if _workspace_snapshot(self.workspace) != snapshot:
            ok = False
            report += '\nHost final verifier changed candidate files; verification rejected.'
        item = {'name':'host_final', 'label':'Host final verification', 'ok':ok,
                'status':'passed' if ok else 'failed', 'signature':fingerprint(snapshot),
                'at':time.time(), 'final':True, 'commands':[], 'test_runner':False,
                'report':redact(failure_feedback(report, 12000))}
        self.remember(item)
        return item

    def _run_all(self, final=False, selection=None, force=False, *, repl_test_digest=None, repl_guard_passed=False):
        missing=self.required() if final else []
        snapshot=_workspace_snapshot(self.workspace)
        if missing:static_ok,static_report=False,'Не створені обов’язкові файли: '+', '.join(missing)
        else:static_ok,static_report=self.static(final)
        self.guard_tests()
        if _workspace_snapshot(self.workspace)!=snapshot:
            static_ok=False;static_report+='\nСтатична перевірка змінила файли проєкту.'
        self.remember({'name':'static','label':'Структура і синтаксис','ok':static_ok,
                       'status':'passed' if static_ok else 'failed','signature':fingerprint(snapshot),
                       'at':time.time(),'final':final,'commands':[],'report':static_report,
                       'ast_guard_events':list(self.last_ast_guard_events),
                       'ast_block_attempts':self.ast_block_attempts})
        if not static_ok:return False,static_report
        names=list(self.commands) if selection is None else selection
        existing_tests=any(is_test(name) for name in snapshot)
        configured_test_runner=any(is_test_runner(command)
                                   for group in self.commands.values() for command in group)
        has_repl_verified_tests=bool(
            repl_test_digest is not None
            and getattr(repl_test_digest,'passed',0)>0
            and not getattr(repl_test_digest,'failed',0)
            and not getattr(repl_test_digest,'errors',0)
        )
        large_explicit_non_runner=bool(len(snapshot)>200 and not configured_test_runner and repl_guard_passed and self.commands.get('fast'))
        results=[]
        if final and not existing_tests:
            # Test commands with no test files are not evidence; skip them and use the
            # isolated host-generated cases below, while still running build/lint checks.
            for name in names:
                # Rust keeps unit tests inside source files, so `cargo test` may have tests that is_test() cannot see.
                remaining=[command for command in self.commands[name]
                           if not is_test_runner(command) or Path(str(command[0])).stem.casefold()=='cargo']
                if remaining:
                    item=self.run(name,final,force,commands=remaining)
                    if not re.search(r'\b[1-9]\d* passed',item['report']):item['test_runner']=False  # zero tests ran
                    results.append(item)
                else:
                    item={'name':name,'label':STAGE_LABELS.get(name,'Повна регресія'),
                          'ok':True,'status':'not_applicable','signature':fingerprint(snapshot),
                          'at':time.time(),'final':True,'commands':[],'report':
                          'Configured test runner skipped because the project contains no tests; '
                          'isolated generated behavior cases are the required evidence.',
                          'test_runner':False}
                    self.remember(item);results.append(item)
            results.append(self.run_generated_behavior_tests())
        else:
            results=[self.run(name,final,force) for name in names]
            if final and existing_tests and not configured_test_runner:
                if has_repl_verified_tests:
                    item={'name':'repl_verified_tests','label':'REPL verified tests',
                          'ok':True,'status':'passed','signature':fingerprint(snapshot),
                          'at':time.time(),'final':True,'commands':[],
                          'report':(f"REPL verified tests on current snapshot (scope={repl_test_digest.scope}, "
                                    f"passed={repl_test_digest.passed}, skipped={repl_test_digest.skipped})."),
                          'test_runner':True}
                    self.remember(item);results.append(item)
                elif not large_explicit_non_runner:
                    detected=parse_commands(detect(self.workspace.work))
                    discovered=[command for command in detected if is_test_runner(command)]
                    if discovered:
                        results.append(self.run('discovered_existing_tests',True,True,commands=discovered))
        gate=[]
        if final:
            current_signature=fingerprint(_workspace_snapshot(self.workspace))
            passing_tests=[item for item in results if item.get('test_runner') and item.get('ok')
                           and item.get('signature')==current_signature]
            if existing_tests and not passing_tests and not large_explicit_non_runner:
                gate.append('Наявні проєктні тести не пройшли на поточному знімку; статус verified заборонено.')
            # Generated cases are advisory when the task has no complete declarative
            # specification. A genuine generated-test failure remains a hard failure.
            # Missing specs must not consume model repair turns or block publication.
        if final and self.project.get('require_authored_tests'):
            current=_workspace_snapshot(self.workspace)
            authored=self.project.get('authored_test_files',[])
            changed=[name for name in authored if self.workspace.before.get(name)!=current.get(name) and name in current]
            if not changed:gate.append('Жоден обов’язковий authored test файл не був створений або змінений.')
            test_results=[item for item in results if any(is_test_runner(command) for command in item['commands'])]
            signature=fingerprint(current)
            passing=[item for item in test_results if item['ok'] and item['signature']==signature]
            if not passing:gate.append('Не знайдено успішного запуску test runner на поточному fingerprint файлів.')
        hard_results=[r for r in results if not (
            r.get('name')=='generated_behavior' and r.get('status')=='blocked')]
        success=all(r['ok'] for r in hard_results) and not gate
        if final and success and self.final_verifier is not None:
            item = self.run_host_final()
            results.append(item)
            success = item['ok']
        if gate:static_report+='\nAuthored tests gate FAILED:\n'+'\n'.join(gate)
        return success,'\n\n'.join([static_report]+[r['label']+' ['+r['status']+']\n'+r['report'] for r in results])[-60000:]

    def current_failure_diagnostics(self, snapshot):
        """Retain actionable failures while the checked source is unchanged."""
        signature = fingerprint(snapshot)
        reports = [
            item['label'] + ':\n' + item['report']
            for item in self.latest.values()
            if item['status'] == 'failed' and item['signature'] == signature
        ]
        if not reports:
            return ''
        report = '\n\n'.join(reports)
        diagnostics = failure_feedback(report, 2400)
        locations = re.finditer(
            r'(?m)^\s*File "(?P<python>[^"\n]+)", line (?P<py_line>\d+)\b'
            r'|^(?P<script>[^\r\n]+\.(?:js|mjs|cjs)):(?P<js_line>\d+)(?::\d+)?\s*$',
            report,
        )
        excerpts = {}
        root = self.workspace.work.resolve()

        def add_excerpt(name, line, source, radius=2):
            if (name, line) in excerpts or not 1 <= line <= len(source):
                return
            start, end = max(1, line - radius), min(len(source), line + radius)
            numbered = [
                f'{number}: {excerpt(source[number - 1], 200 if number != line else 600)}'
                for number in range(start, end + 1)
            ]
            excerpts[name, line] = redact(f'{name}:{line}\n' + '\n'.join(numbered))

        for location in locations:
            raw_path = (location['python'] or location['script']).replace('\\', '/')
            if raw_path.startswith('/workspace/'):
                name = raw_path.removeprefix('/workspace/')
            else:
                path = Path(raw_path)
                if path.is_absolute():
                    if not path.is_relative_to(root):
                        continue
                    path = path.relative_to(root)
                name = path.as_posix()
            if name not in snapshot or is_test(name):
                continue
            line = int(location['py_line'] or location['js_line'])
            if (name, line) in excerpts:
                continue
            try:
                source = self.workspace.text(name).splitlines()
            except (OSError, ValueError):
                continue
            add_excerpt(name, line, source)
            if len(excerpts) == 2:
                break
        if len(excerpts) < 2:
            routes = list(dict.fromkeys(re.findall(r'(?<![\w/])/api/[\w./-]+', report)))[:3]
            candidates = sorted(
                (name for name in snapshot if not is_test(name)
                 and Path(name).suffix in ('.py', '.js', '.mjs', '.ts')),
                key=lambda name: (Path(name).suffix != '.py', name.count('/'), name),
            )
            for name in candidates[:24] if routes else []:
                try:
                    source = self.workspace.text(name).splitlines()
                except (OSError, ValueError):
                    continue
                for line, text in enumerate(source, 1):
                    if any(f'"{route}"' in text or f"'{route}'" in text for route in routes):
                        add_excerpt(name, line, source, radius=4)
                        if len(excerpts) == 2:
                            break
                if len(excerpts) == 2:
                    break
        if excerpts:
            diagnostics += '\n\nSource near reported locations:\n' + '\n\n'.join(excerpts.values())
        return diagnostics

    def evidence(self):
        signature=fingerprint(_workspace_snapshot(self.workspace))
        return {name:{k:v for k,v in item.items() if k not in ('commands','report')}|
                {'current':item['signature']==signature,'report':excerpt(item['report'],1800)} for name,item in self.latest.items()}
