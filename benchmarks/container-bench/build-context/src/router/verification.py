"""Host-owned staged checks and evidence tied to the exact source snapshot."""
import ast
import fnmatch
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import posixpath
import re
import time
from urllib.parse import urlsplit, unquote

from .checks import parse_commands, run_checks, excerpt
from .redaction import redact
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
    return result


def lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def criteria(project):
    return {f'R{i}':text for i,text in enumerate(lines(project.get('criteria','')),1)}


def identifiers_from_goal(goal):
    """Extract only code-formatted names and explicit source filenames."""
    result=[];seen=set()
    def add(item):
        key=(item['kind'],item.get('path'),item.get('name'))
        if key not in seen:seen.add(key);result.append(item)
    suffixes=r'(?:pyw?|pyi|js|jsx|mjs|cjs|ts|tsx|html|css|json|ya?ml|go|rs|cs|java|c|cc|cpp|h|hpp|sql)'
    for match in re.finditer(r'(?<![\w.-])(?:[\w.-]+/)*[\w.-]+\.'+suffixes+r'\b',goal):
        add({'kind':'file','path':match.group(0)})
    for match in re.finditer(r'`([^`\n]{1,200})`',goal):
        token=match.group(1).strip()
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',token):continue
        context=goal[max(0,match.start()-45):match.start()].casefold()
        kind=('parameter' if re.search(r'\b(?:parameter|argument)\s*$',context) else
              'function' if re.search(r'\b(?:function|method)\s*$',context) else
              'class' if re.search(r'\bclass\s*$',context) else 'identifier')
        add({'kind':kind,'name':token})
    for match in re.finditer(r'\bdef\s+([A-Za-z_]\w*)\s*\(',goal):
        add({'kind':'identifier','name':match.group(1)})
    for match in re.finditer(r'\bclass\s+([A-Za-z_]\w*)\b',goal):
        add({'kind':'identifier','name':match.group(1)})
    return result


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
    return any(p.lower() in ('test','tests','__tests__') for p in parts) or base.startswith('test_') or base.endswith('_test.py') or '.test.' in base or '.spec.' in base or base=='tests.js'


def is_test_runner(command):
    """Recognize explicit test runners; compilation/build commands do not qualify."""
    if not isinstance(command,(list,tuple)) or not command:return False
    exe=Path(str(command[0])).stem.casefold()
    args=[str(value).casefold() for value in command[1:]]
    if exe.startswith('python') or exe in ('{python}','py','pytest'):
        return exe=='pytest' or ('-m' in args and any(args[i+1:i+2] and args[i+1] in ('pytest','unittest') for i,x in enumerate(args[:-1]) if x=='-m'))
    if exe in ('npm','pnpm','yarn'):return 'test' in args
    if exe in ('cargo','go'):return 'test' in args
    if exe=='dotnet':return 'test' in args
    if exe in ('node','nodejs'):return '--test' in args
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


class Verification:
    def __init__(self, workspace, project, stop, log, checker=run_checks, record=None):
        self.workspace,self.project,self.stop,self.log,self.checker=workspace,project,stop,log,checker
        self.record=record or (lambda item:None)
        self.commands=stages(project)
        self.latest={};self.cache={};self.counter=0
        self.metrics={'runs':0,'seconds':0.0,'failures':0}
        editable={p.casefold() for p in project.get('editable_test_files',[])}
        self.pinned={n:h for n,h in workspace.before.items() if project.get('protect_tests',True)
                     and is_test(n) and n.casefold() not in editable}

    def check(self, root, commands):
        if self.checker is run_checks:
            sandbox = None
            if self.project.get('command_sandbox') == 'docker':
                sandbox = {'backend':'docker','image':self.project['sandbox_image'],
                           'network':self.project.get('sandbox_network',False)}
            ok,report=self.checker(root,commands,self.project['check_timeout'],self.stop,self.log,sandbox=sandbox)
        else:
            ok,report=self.checker(root,commands,self.project['check_timeout'],self.stop,self.log)
        return ok,redact(report)

    def guard_actions(self, actions):
        if not isinstance(actions,list):raise ValueError('actions має бути масивом')
        for action in actions:
            if isinstance(action,dict) and action.get('type')!='read' and str(action.get('path','')).casefold() in {n.casefold() for n in self.pinned}:
                raise ValueError('Зміна початкового тесту заборонена: '+action['path']+'. Додайте окремий тест або вимкніть захист у налаштуваннях.')

    def guard_tests(self):
        current=files(self.workspace.work)
        if any(current.get(n)!=h for n,h in self.pinned.items()):
            raise ValueError('Початкові тести змінені під час перевірки. Перенесення заблоковано.')

    def static(self, final=False):
        problems=[];root=self.workspace.work
        names=files(root) if final else self.workspace.changes()
        scripts=[]
        for name in names:
            path=safe(root,name)
            if not path.is_file():continue
            suffix=path.suffix.lower()
            if suffix in ('.py','.pyw','.json'):
                try:
                    text=self.workspace.text(name)
                    if suffix=='.json':json.loads(text)
                    else:ast.parse(text,filename=name)
                except (ValueError,SyntaxError,UnicodeError) as error:problems.append(name+': '+str(error))
            if suffix in ('.js','.mjs','.cjs'):scripts.append(['node','--check',name])
            if suffix=='.html':
                parser=Assets();parser.feed(self.workspace.text(name))
                for value in parser.paths:
                    url=urlsplit(value)
                    if url.scheme or url.netloc or any(c in value for c in '{}$'):continue
                    relative=posixpath.normpath((Path(name).parent/ unquote(url.path)).as_posix()) if not value.startswith('/') else unquote(url.path).lstrip('/')
                    try:exists=safe(root,relative).is_file()
                    except ValueError:exists=False
                    if not exists:problems.append(name+': відсутній ресурс '+value)
        if final:
            available=set(names)
            for requirement in self.project.get('required_identifiers',[]):
                path=requirement.get('path');kind=requirement['kind']
                if kind=='file':
                    try:present=safe(root,path).is_file()
                    except ValueError:present=False
                    if not present:problems.append(f'{path}: required file is missing')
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
                if not found:problems.append(f'{path}: required {kind} identifier {name!r} is missing')
        if problems:return False,'Структурні помилки:\n'+'\n'.join(problems)
        if scripts:
            return self.check(root,scripts)
        return True,'Синтаксис і локальні ресурси: OK'

    def required(self):
        names=files(self.workspace.work)
        missing=[]
        for pattern in lines(self.project.get('required_files','')):
            matches=[n for n in names if fnmatch.fnmatchcase(n.casefold(),pattern.replace('\\','/').casefold())]
            if not matches or not any(safe(self.workspace.work,n).stat().st_size for n in matches):missing.append(pattern)
        return missing

    def run(self, name, final=False, force=False):
        commands=self.commands[name];self.guard_tests()
        snapshot=files(self.workspace.work);signature=fingerprint(snapshot)
        if not final and not force and (name,signature) in self.cache:
            self.latest[name]=self.cache[(name,signature)]
            return self.latest[name]
        missing=prerequisites(self.workspace.work,commands)
        if missing:
            ok=False;status='failed' if final else 'pending'
            report='Очікуються файли/каталоги для перевірки: '+', '.join(missing)
        else:
            ok,report=self.check(self.workspace.work,commands)
            self.guard_tests()
            if files(self.workspace.work)!=snapshot:
                ok=False;report+='\nПеревірка змінила файли проєкту. Потрібна нова перевірка стабільного знімка; результати попереднього не підтверджують нові файли.'
            status='passed' if ok else 'failed'
        item={'name':name,'label':STAGE_LABELS.get(name,'Повна регресія'),'ok':ok,'status':status,
              'signature':signature,'at':time.time(),'final':final,'commands':commands,'report':report}
        if ok:self.cache[(name,signature)]=item
        self.remember(item)
        return item

    def remember(self, item):
        self.latest[item['name']]=item
        self.counter+=1
        filename=f'check-{self.counter:04d}.json'
        atomic(self.workspace.folder/'checks'/filename,json.dumps(item,ensure_ascii=False).encode())
        self.record({k:v for k,v in item.items() if k!='report'}|{'report_file':filename})
        self.log(item['label']+': '+item['status']+(' · '+item['report'][:500] if item['status']=='pending' else ''))

    def run_all(self, final=False, selection=None, force=False):
        started=time.monotonic()
        try:
            result=self._run_all(final,selection,force)
            if not result[0]:self.metrics['failures']+=1
            return result
        finally:
            self.metrics['runs']+=1
            self.metrics['seconds']=round(self.metrics['seconds']+time.monotonic()-started,3)

    def _run_all(self, final=False, selection=None, force=False):
        missing=self.required() if final else []
        snapshot=files(self.workspace.work)
        if missing:static_ok,static_report=False,'Не створені обов’язкові файли: '+', '.join(missing)
        else:static_ok,static_report=self.static(final)
        self.guard_tests()
        if files(self.workspace.work)!=snapshot:
            static_ok=False;static_report+='\nСтатична перевірка змінила файли проєкту.'
        self.remember({'name':'static','label':'Структура і синтаксис','ok':static_ok,
                       'status':'passed' if static_ok else 'failed','signature':fingerprint(snapshot),
                       'at':time.time(),'final':final,'commands':[],'report':static_report})
        if not static_ok:return False,static_report
        names=list(self.commands) if selection is None else selection
        results=[self.run(name,final,force) for name in names]
        gate=[]
        if final and self.project.get('require_authored_tests'):
            current=files(self.workspace.work)
            authored=self.project.get('authored_test_files',[])
            changed=[name for name in authored if self.workspace.before.get(name)!=current.get(name) and name in current]
            if not changed:gate.append('Жоден обов’язковий authored test файл не був створений або змінений.')
            test_results=[item for item in results if any(is_test_runner(command) for command in item['commands'])]
            signature=fingerprint(current)
            passing=[item for item in test_results if item['ok'] and item['signature']==signature]
            if not passing:gate.append('Не знайдено успішного запуску test runner на поточному fingerprint файлів.')
        success=all(r['ok'] for r in results) and not gate
        if gate:static_report+='\nAuthored tests gate FAILED:\n'+'\n'.join(gate)
        return success,'\n\n'.join([static_report]+[r['label']+' ['+r['status']+']\n'+r['report'] for r in results])[-60000:]

    def evidence(self):
        signature=fingerprint(files(self.workspace.work))
        return {name:{k:v for k,v in item.items() if k not in ('commands','report')}|
                {'current':item['signature']==signature,'report':excerpt(item['report'],1800)} for name,item in self.latest.items()}
