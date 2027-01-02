"""Bounded source snapshots and conflict-checked, recoverable publication."""
import ast
import difflib
import fnmatch
import hashlib
import contextlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import secrets
import stat
import subprocess
import time

from .protocol import MAX_ACTIONS
from .repl.source_text import declared_encoding, decode_source, has_python, is_environment, read_source

class EditMatchError(ValueError):
    """An exact edit has zero or multiple matches; the batch is unchanged."""

SKIP = {'.git', '.hg', '.svn', '.lowforge', '.router', '.venv', 'venv', 'node_modules',
        '__pycache__', 'obj', 'dist', 'build', 'target', '.next', '.pytest_cache', '.idea', '.vs',
        'test-results', 'playwright-report', 'blob-report', 'coverage', 'htmlcov', '.nyc_output', '.coverage'}
# These names usually mean generated files, but some projects keep code in such a folder.
_OUTPUT_DIRS = {'obj', 'dist', 'build', 'target', 'coverage', 'venv'}
_CODE_SUFFIXES = ('.py', '.go', '.rs', '.java', '.kt', '.cs', '.rb', '.php', '.ts', '.tsx')
# The files in such folders that do belong to a project, by its root and by the root of its working copy. A run decides
# this once, so that a file it adds or deletes cannot change which files belong to the project.
_CODE_FOLDERS = {}
MAX_FILE = 2 * 1024 * 1024
# Files with these endings that are longer than this are data or bundles, not text that anybody edits.
MAX_DATA_FILE = 512 * 1024
_DATA_SUFFIXES = ('.json', '.html', '.css')
MAX_ASSET = 16 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_FILES = 30_000
MAX_TEXT_CACHE = 4 * 1024 * 1024
LAZY_HASH_THRESHOLD = 300
_SOURCE_SUFFIXES = ('.py', '.cs', '.js', '.ts', '.tsx', '.json', '.html', '.css', '.md', '.cpp', '.rs', '.go')
SPEC_SMOKE_PATH = '.lowforge/spec_smoke_test.py'
ARTIFACT_SUFFIXES={'.dll','.exe','.pdb','.pyc','.class','.jar','.map'}
_BIN_SOURCE_SUFFIXES = {'.mjs', '.js', '.cjs', '.ts', '.tsx', '.jsx', '.py', '.pyw',
                        '.sh', '.bash', '.zsh', '.rb', '.pl', '.php', '.lua', '.go', '.rs'}
_BIN_BINARY_SUFFIXES = ARTIFACT_SUFFIXES | {'.so', '.o', '.a', '.dylib', '.lib', '.pyo'}
_BUILD_BIN_SUBDIRS = {'debug', 'release', 'x86', 'x64', 'anycpu', 'arm64'}
_DOTNET_PROJECT_PATTERNS = ('*.csproj', '*.fsproj', '*.vbproj', '*.sln', '*.slnx')
SECRET_PATTERNS=(
    ('AWS access key',re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ('private key',re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----')),
    ('credential assignment',re.compile(r'''(?i)\b(?:api[_-]?key|client[_-]?secret|access[_-]?token|password|passwd)\b\s*[:=]\s*['"][^'"]{8,}['"]''')),
    ('bearer credential',re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}')),
)
PLACEHOLDERS=('example','sample','changeme','change_me','your_','dummy','placeholder','<', 'xxxx')


def _is_build_bin_dir(bin_dir: Path) -> bool:
    """Return True when bin_dir is a compiled/.NET build directory rather than source scripts."""
    parent = bin_dir.parent
    if (parent / 'obj').is_dir():
        return True
    try:
        if any(any(parent.glob(pattern)) for pattern in _DOTNET_PROJECT_PATTERNS):
            return True
    except OSError:
        pass
    if not bin_dir.is_dir() or linked(bin_dir):
        return False
    file_count = 0
    all_binary = True
    for base, dirs, names in os.walk(bin_dir, followlinks=False):
        dirs[:] = [d for d in dirs if not linked(Path(base) / d)]
        for name in names:
            fp = Path(base) / name
            if linked(fp):
                continue
            file_count += 1
            suffix = fp.suffix.lower()
            if suffix in _BIN_SOURCE_SUFFIXES:
                return False
            if suffix in _BIN_BINARY_SUFFIXES:
                continue
            if suffix == '':
                try:
                    with fp.open('rb') as handle:
                        head = handle.read(512)
                except OSError:
                    all_binary = False
                    continue
                if head.startswith(b'#!') and b'\x00' not in head:
                    return False
                if b'\x00' in head or head.startswith(b'\x7fELF'):
                    continue
            all_binary = False
    return file_count > 0 and all_binary


_COMPILED_SUFFIXES = ('.o', '.obj', '.a', '.lib', '.so', '.dll', '.dylib', '.pyd', '.exe', '.class', '.jar', '.whl')


def _is_code_file(name) -> bool:
    return name.lower().endswith(_CODE_SUFFIXES) and not name.lower().endswith('.d.ts')


def _is_installed_environment(folder, by_edits=False) -> bool:
    """A Python environment that a tool made. `by_edits`: the agent may have written a fixture that only looks like one."""
    if not is_environment(folder) or not has_python(folder):
        return False
    if not by_edits:
        return True
    for name in ('bin/python', 'bin/python3', 'Scripts/python.exe'):  # a link or a program, not a few lines of text
        path = Path(folder) / name
        with contextlib.suppress(OSError):
            if linked(path) or path.stat().st_size > 16384:
                return True
    return False


def _holds_code(folder) -> bool:
    """True when a folder with the name of an output folder has source files of its own."""
    if linked(folder) or is_environment(folder):
        return False
    try:
        with os.scandir(folder) as entries:
            return any(_is_code_file(e.name) and e.is_file(follow_symlinks=False) for e in entries)
    except OSError:
        return False


def _output_parents(name):
    parts = name.split('/')
    return ['/'.join(parts[:i + 1]) for i, part in enumerate(parts[:-1]) if part.casefold() in _OUTPUT_DIRS]


class _CodeFolders:
    """Folders with the name of an output folder that belong to a project, given all of its files."""

    def __init__(self, names=(), only=False, skip_envs=True):
        self.files = {name for name in names if _output_parents(name)}
        self.folders = {folder for name in self.files for folder in _output_parents(name)}
        self.only = only  # nothing else in these folders belongs to the project, for example a build beside a script
        self.inside = {name[:i] for name in self.files for i, char in enumerate(name) if char == '/'}
        self.skip_envs = skip_envs


def _git_files(root, folders, *options):
    """Files under these folders that git knows, or None without git."""
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    paths = ['--', *folders] if len(folders) <= 200 else []
    try:
        listed = subprocess.run(['git', '--literal-pathspecs', '-c', 'core.fsmonitor=false', '-c', 'safe.directory=*', '-C', str(root), 'ls-files', '-z',
                                 *options, *paths], capture_output=True, timeout=20, shell=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode:
        return None
    return {name for name in listed.stdout.decode('utf-8', 'replace').split('\0') if name and _output_parents(name)}


def _files_beside_code(root, folders):
    """The files of every folder that holds source files, as long as the folders above it do too, and small data folders in it."""
    found, queue = set(), list(folders)
    while queue:
        rel = queue.pop()
        if not _holds_code(Path(root) / rel):
            if rel not in folders:
                found |= _data_files(root, rel)
            continue
        with os.scandir(Path(root) / rel) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False) and not entry.name.lower().endswith(_COMPILED_SUFFIXES):
                    found.add(f'{rel}/{entry.name}')
                elif entry.is_dir(follow_symlinks=False) and entry.name not in ('node_modules', '__pycache__'):
                    queue.append(f'{rel}/{entry.name}')
    return found


def _data_files(root, rel, limit=200) -> set:
    """The files of a folder without any source file below it; none when it is large or holds a copy of the code."""
    names = set()
    for base, _folders, found in os.walk(Path(root) / rel):
        if len(names) + len(found) > limit or any(_is_code_file(name) or name.lower().endswith(_COMPILED_SUFFIXES) for name in found):
            return set()
        names.update((Path(base) / name).relative_to(root).as_posix() for name in found)
    return names


def _kept_files(root, folders):
    """Which files in these folders belong to the project: (all of them, only those under version control)."""
    tracked = _git_files(root, folders)
    if tracked is None:
        return {name for name in _files_beside_code(root, folders) if name.isprintable()}, set()  # not a name that is no UTF-8
    environments = {}

    def usable(name):
        for folder in _output_parents(name):
            if folder not in environments:
                path = Path(root) / folder
                environments[folder] = linked(path) or is_environment(path)
            if environments[folder]:
                return False
        return True

    tracked = {name for name in tracked if usable(name)}
    others = _git_files(root, folders, '--others', '--exclude-standard') or set()  # not in git yet, and not ignored
    return tracked | others & _files_beside_code(root, folders), tracked


def _open_project(root, **options):
    """Scan an original project: (entries, oversized assets, skipped files). Decides which output folders belong to it."""
    def scan(code, closed=None):
        skipped = []
        entries, assets = _scan_entries(root, skipped=skipped, closed=closed, code=code, **options)
        return entries, assets, skipped

    closed = []
    plain = scan(_CodeFolders(), closed)
    if closed:
        for names in _kept_files(root, closed):
            if names:
                try:
                    return scan(_CodeFolders(names, only=True))
                except ValueError:  # a build with sources beside it must not make the project too large
                    continue
    return plain


def _is_code_folder(root, rel) -> bool:
    known = _CODE_FOLDERS.get(str(root))
    return _holds_code(Path(root) / rel) if known is None else rel in known.folders


def _is_skipped_part(p: PurePosixPath, root, copy=False) -> bool:
    for idx, part in enumerate(p.parts):
        folded = part.casefold()
        if folded in SKIP and not (folded in _OUTPUT_DIRS and (copy or root is not None and _is_code_folder(
                root, '/'.join(p.parts[:idx + 1])))):
            return True
    return False


def _is_build_bin_path(p: PurePosixPath, root: Path | None = None) -> bool:
    for idx, part in enumerate(p.parts):
        if part.casefold() != 'bin':
            continue
        next_part = p.parts[idx + 1].casefold() if idx + 1 < len(p.parts) else None
        if next_part in _BUILD_BIN_SUBDIRS or p.suffix.lower() in _BIN_BINARY_SUFFIXES:
            return True
        if root is not None and _is_build_bin_dir(Path(root) / Path(*p.parts[:idx + 1])):
            return True
    return False


def private(name, root=None, copy=False):
    p = PurePosixPath(name.replace('\\', '/'))
    if p.suffix.lower() in ('.pyc', '.pyo') or any(part.startswith('pytest-cache-files-') for part in p.parts):
        return True
    return _is_skipped_part(p, root, copy) or _is_build_bin_path(p, root=None if copy else root) or any(
        part.lower().startswith('.env') and part.lower() not in ('.env.example', '.env.sample')
        for part in p.parts) or p.name.lower() in ('id_rsa', 'id_ed25519', 'credentials.json', 'secrets.json') or p.suffix.lower() in ('.pem', '.key', '.pfx')


def linked(path):
    if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
        return True
    try:
        # Path.is_junction is only available in Python 3.12+. Cover 3.10/3.11 too.
        return bool(getattr(path.lstat(), 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
    except (FileNotFoundError, NotADirectoryError):
        return False


def safe(root, name, copy=False):
    """The checked path of a project file. copy: root holds copies of files whose names were accepted before."""
    if not isinstance(name, str) or not name or any(c in name for c in '\\:<>"|?*') or any(ord(c) < 32 for c in name):
        raise ValueError('Некоректний шлях; використовуйте відносні шляхи з /')
    parts = name.split('/')
    if any(part in ('', '.', '..') or part.endswith((' ', '.')) or re.match(r'(?i)^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', part) for part in parts) or private(name, root=root, copy=copy):
        raise ValueError('Заборонений шлях: ' + name)
    root = Path(root).resolve()
    result = root
    for part in parts:
        result /= part
        if linked(result):
            raise ValueError('Посилання та junction заборонені: ' + name)
    if not result.resolve().is_relative_to(root):
        raise ValueError('Шлях виходить за межі проєкту')
    return result


def linked_part(root, name):
    """The first part of a project path that is a link; links are not copied, so a write through one cannot be delivered."""
    if root is None:
        return None
    parts = name.split('/')
    return next((p for p in ('/'.join(parts[:i + 1]) for i in range(len(parts))) if linked(Path(root) / p)), None)


def safe_spec_smoke(root):
    """Narrow allow-list for .lowforge/spec_smoke_test.py; rejects symlinks and all other .lowforge paths."""
    root = Path(root).resolve()
    if linked(root):
        raise ValueError('Workspace root cannot be a symlink or junction')
    lowforge_dir = root / '.lowforge'
    if linked(lowforge_dir):
        raise ValueError('Символічні посилання та junction для .lowforge заборонені')
    if lowforge_dir.exists() and not lowforge_dir.is_dir():
        raise ValueError('.lowforge must be a directory')
    lowforge_dir.mkdir(parents=True, exist_ok=True)
    target = lowforge_dir / 'spec_smoke_test.py'
    if linked(target):
        raise ValueError('Символічні посилання та junction для .lowforge/spec_smoke_test.py заборонені')
    resolved = target.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('Шлях виходить за межі проєкту')
    return target


def _hash_file(path: Path, size: int) -> str:
    if size <= 65536:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


_REPARSE_ATTR = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)
_PRIV_FILE_NAMES = {'id_rsa', 'id_ed25519', 'credentials.json', 'secrets.json'}
_PRIV_FILE_SUFFIXES = {'.pyc', '.pyo', '.pem', '.key', '.pfx'}


def _is_entry_linked(entry: os.DirEntry) -> bool:
    if entry.is_symlink():
        return True
    if os.name == 'nt':
        try:
            st = entry.stat(follow_symlinks=False)
            return bool(getattr(st, 'st_file_attributes', 0) & _REPARSE_ATTR)
        except OSError:
            return False
    return False


def _is_private_dir_name(name: str) -> bool:
    folded = name.casefold()
    if folded in SKIP or name.startswith('pytest-cache-files-'):
        return True
    lower = name.lower()
    return lower.startswith('.env') and lower not in ('.env.example', '.env.sample')


def _is_private_file_name(name: str) -> bool:
    folded = name.casefold()
    if folded in SKIP or name.startswith('pytest-cache-files-'):
        return True
    lower = name.lower()
    if lower in _PRIV_FILE_NAMES:
        return True
    if lower.startswith('.env') and lower not in ('.env.example', '.env.sample'):
        return True
    dot = lower.rfind('.')
    return dot != -1 and lower[dot:] in _PRIV_FILE_SUFFIXES


def _size_limit(name: str) -> int:
    return MAX_DATA_FILE if name.lower().endswith(_DATA_SUFFIXES) else MAX_FILE


def _too_large(name: str, size: int) -> bool:
    return size > _size_limit(name) and name.lower().endswith(_SOURCE_SUFFIXES)


def _scan_entries(root, *, skipped=None, strict_limits=False, closed=None, code=None, links=None, unreadable=None):
    """Single-pass os.scandir traversal returning (entries, oversized_assets).

    entries maps relative POSIX path -> (abs_path_str, size, mtime_ns, ctime_ns, ino).
    oversized_assets lists (rel, abs_path_str) for files skipped from index with size <= MAX_ASSET.
    closed collects the folders that were left out as generated files because of their name.
    links collects the symbolic links, which are never entries themselves.
    """
    root_path = Path(root).resolve()
    code = code or _CODE_FOLDERS.get(str(root_path))
    if code is None:
        entries, oversized_assets, left_out = _open_project(root_path, strict_limits=strict_limits)
        if skipped is not None:
            skipped.extend(left_out)
        return entries, oversized_assets
    root_str = str(root_path)
    total = 0
    entries = {}
    oversized_assets = []
    bin_dir_cache = {}

    def walk_dir(abs_dir: str, rel_prefix: str, in_bin: bool, in_output: bool = False) -> None:
        nonlocal total
        listed = in_output and code.only  # only the files that were accepted
        try:
            with os.scandir(abs_dir) as it:
                raw = list(it)
        except OSError:
            if rel_prefix and unreadable is not None:
                unreadable.append(rel_prefix + '/')
            return
        if rel_prefix:
            names = {entry.name.lower() for entry in raw}
            if names & {'pyvenv.cfg', 'bin', 'scripts', 'conda-meta'}:
                has_lib = False
                for entry in raw:
                    if entry.name.lower() == 'lib':
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                has_lib = True
                                break
                        except OSError:
                            pass
                if has_lib and _is_installed_environment(abs_dir, by_edits=not code.skip_envs):
                    return  # a Python environment, whatever its name: its packages are not files of the project
        dirs = []
        file_items = []
        for entry in raw:
            name = entry.name
            if not name.isascii() and name != name.encode('utf-8', 'replace').decode():
                continue  # the bytes of this name are no UTF-8, so no report or message could hold it
            if _is_entry_linked(entry):
                if links is not None:
                    links.add(f'{rel_prefix}/{name}' if rel_prefix else name)
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if name.casefold() in _OUTPUT_DIRS:
                    rel = f'{rel_prefix}/{name}' if rel_prefix else name
                    if rel not in code.folders:
                        if closed is not None:
                            closed.append(rel)
                        continue
                elif _is_private_dir_name(name) or listed and f'{rel_prefix}/{name}' not in code.inside:
                    continue
                if name.casefold() == 'bin':
                    bin_flag = bin_dir_cache.get(entry.path)
                    if bin_flag is None:
                        bin_flag = _is_build_bin_dir(Path(entry.path))
                        bin_dir_cache[entry.path] = bin_flag
                    if bin_flag:
                        continue
                if in_bin and name.casefold() in _BUILD_BIN_SUBDIRS:
                    continue
                dirs.append(entry)
            else:
                file_items.append(entry)

        file_items.sort(key=lambda e: e.name)
        for entry in file_items:
            name = entry.name
            if _is_private_file_name(name):
                continue
            rel = f'{rel_prefix}/{name}' if rel_prefix else name
            if listed and rel not in code.files:
                continue
            if in_bin:
                dot = name.lower().rfind('.')
                if dot != -1 and name.lower()[dot:] in _BIN_BINARY_SUFFIXES:
                    continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue  # a socket, a pipe, or a device
            if not os.access(entry.path, os.R_OK):
                if unreadable is not None:
                    unreadable.append(rel)
                continue
            size = st.st_size
            if _too_large(name, size):
                if strict_limits:
                    raise ValueError(f'Завеликий вихідний файл (>{_size_limit(name) // 1024} KiB): ' + rel)
                if skipped is not None:
                    skipped.append(rel)
                if size <= MAX_ASSET:
                    oversized_assets.append((rel, entry.path))
                continue
            if size > MAX_ASSET:
                if strict_limits:
                    raise ValueError('Завеликий ресурс (>16 MiB): ' + rel)
                if skipped is not None:
                    skipped.append(rel)
                continue
            total += size
            if total > MAX_TOTAL or len(entries) >= MAX_FILES:
                raise ValueError('Проєкт завеликий; виберіть окрему папку компонента')
            entries[rel] = (entry.path, size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)

        dirs.sort(key=lambda e: e.name)
        for entry in dirs:
            name = entry.name
            rel_dir = f'{rel_prefix}/{name}' if rel_prefix else name
            walk_dir(entry.path, rel_dir, in_bin or name.casefold() == 'bin', in_output or name.casefold() in _OUTPUT_DIRS)

    walk_dir(root_str, '', False)
    return entries, oversized_assets


def file_paths(root, *, skipped=None, strict_limits=False):
    """Return sorted project-relative tracked paths without reading/hashing file bodies."""
    entries, _, left_out = _open_project(root, strict_limits=strict_limits)
    if skipped is not None:
        skipped.extend(left_out)
    return list(entries)


def files(root, *, skipped=None, strict_limits=False):
    entries, _ = _scan_entries(root, skipped=skipped, strict_limits=strict_limits)
    hashes = {}
    for rel, (src_path, size, _mt, _ct, _ino) in entries.items():
        with contextlib.suppress(FileNotFoundError):  # deleted since the scan
            hashes[rel] = _hash_file(Path(src_path), size)
    return hashes


def encode_like(path, text):
    """Encode text for path, keeping the existing file's encoding, BOM and line endings."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        raw = b''
    encoding = declared_encoding(text.encode('utf-8', 'replace'))
    try:
        if not raw.isascii():
            raw.decode('utf-8')
            encoding = 'utf-8'  # whatever the comment says, the file is UTF-8
    except UnicodeError:
        pass
    try:
        exact = decode_source(raw)
    except UnicodeError:
        return text.encode(encoding)
    bom = b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') and not text.startswith('\ufeff') else b''
    if '\r' not in exact:
        return bom + text.encode(encoding)
    parts = re.split(r'(\r\n|\r|\n)', exact)
    old, ends = parts[::2], parts[1::2]
    main = max(('\r\n', '\n', '\r'), key=ends.count)
    new = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    if len(set(ends)) == 1:
        return bom + main.join(new).encode(encoding)
    # Mixed endings: every unchanged line keeps its own terminator.
    chosen = [main] * len(new)
    head = 0
    while head < min(len(old), len(new)) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < min(len(old), len(new)) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    blocks = [(0, 0, head), (len(old) - tail, len(new) - tail, tail)]
    middle = difflib.SequenceMatcher(None, old[head:len(old) - tail], new[head:len(new) - tail])
    blocks += [(head + a, head + b, size) for a, b, size in middle.get_matching_blocks()]
    for a, b, size in blocks:
        for k in range(size):
            if a + k < len(ends):
                chosen[b + k] = ends[a + k]
    return bom + ''.join(line + (chosen[i] if i < len(new) - 1 else '') for i, line in enumerate(new)).encode(encoding)


def _copy_windows_dacl(source, destination):
    """Copy the existing target's DACL onto its replacement before publishing it."""
    if os.name != 'nt':
        return
    import ctypes
    from ctypes import wintypes
    advapi=ctypes.WinDLL('advapi32',use_last_error=True)
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    pointer=ctypes.c_void_p
    get_info=advapi.GetNamedSecurityInfoW
    get_info.argtypes=[wintypes.LPWSTR,wintypes.DWORD,wintypes.DWORD,
                       ctypes.POINTER(pointer),ctypes.POINTER(pointer),
                       ctypes.POINTER(pointer),ctypes.POINTER(pointer),ctypes.POINTER(pointer)]
    get_info.restype=wintypes.DWORD
    set_info=advapi.SetNamedSecurityInfoW
    set_info.argtypes=[wintypes.LPWSTR,wintypes.DWORD,wintypes.DWORD,
                       pointer,pointer,pointer,pointer]
    set_info.restype=wintypes.DWORD
    local_free=kernel.LocalFree
    local_free.argtypes=[pointer]
    local_free.restype=pointer
    dacl=pointer();descriptor=pointer()
    result=get_info(str(source),1,0x00000004,None,None,ctypes.byref(dacl),None,ctypes.byref(descriptor))
    if result:
        raise OSError(result,'Could not read the existing target DACL')
    try:
        result=set_info(str(destination),1,0x00000004,None,None,dacl,None)
        if result:
            raise OSError(result,'Could not preserve the existing target DACL')
    finally:
        if descriptor:local_free(descriptor)


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if linked(path):
        raise ValueError('Заміна symlink або reparse target заборонена')
    existing_mode = None
    try:
        target_stat = path.lstat()
        if not stat.S_ISREG(target_stat.st_mode):
            raise ValueError('Атомарний запис дозволений лише у звичайний файл')
        existing_mode = stat.S_IMODE(target_stat.st_mode)
    except FileNotFoundError:
        pass
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    tmp = None
    fd = None
    for _ in range(20):
        candidate = path.parent / ('.router-' + secrets.token_hex(12))
        try:
            # Unlike mkstemp (0600), os.open applies the process umask to 0666.
            fd = os.open(candidate, flags, 0o666)
            tmp = candidate
            if os.name != 'nt':
                # Re-apply the kernel-computed, umask-filtered mode explicitly.
                # Reading it from the created descriptor avoids changing the
                # process-global umask (which would race with other threads).
                created_mode = stat.S_IMODE(os.fstat(fd).st_mode)
                try:
                    os.fchmod(fd, created_mode)
                except BaseException:
                    os.close(fd)
                    fd = None
                    os.unlink(tmp)
                    tmp = None
                    raise
            break
        except FileExistsError:
            continue
    if fd is None or tmp is None:
        raise FileExistsError('Не вдалося створити унікальний тимчасовий файл')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if existing_mode is not None:
            if os.name == 'nt':
                _copy_windows_dacl(path,tmp)
            else:
                os.chmod(tmp, existing_mode)
        os.replace(tmp, path)
    finally:
        if tmp is not None and os.path.exists(tmp):
            os.unlink(tmp)


def _prune_empty_parents(path: Path, root: Path, needed_cf: set[str]) -> None:
    parent = path.parent
    while parent != root and parent.is_dir() and not linked(parent):
        rel_cf = parent.relative_to(root).as_posix().casefold()
        if rel_cf not in needed_cf and not any(rel_cf.startswith(name + '/') for name in needed_cf):
            break
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


class Workspace:
    def __init__(self, root, folder, language_servers=None, mcp_servers=None):
        self.root = Path(root).resolve()
        self.folder = Path(folder).resolve()
        self.work = self.folder / 'work'
        self.backup = self.folder / 'backup'
        if not self.root.is_dir():
            raise ValueError('Папка проєкту не існує')
        if self.folder.is_relative_to(self.root) or self.root.is_relative_to(self.folder):
            raise ValueError('Папка даних роутера має бути поза проєктом')
        links = set()
        unreadable = []
        entries, oversized_assets, self.oversized_skipped = _open_project(self.root, links=links, unreadable=unreadable)
        self.unreadable_skipped = sorted(set(unreadable))
        if unreadable:
            atomic(self.folder / 'unreadable.json', json.dumps(self.unreadable_skipped, ensure_ascii=False).encode())
        self._remember_code_folders([*entries, *(rel for rel, _ in oversized_assets)])
        self._source_oversized = frozenset(self.oversized_skipped)
        self._index_cache_key=None
        self._index_cache_value=''
        self._index_stat_signatures={}
        self._index_hashes={}
        self._text_cache={}
        self._text_cache_bytes=0
        self._git_cache=None
        self.language_servers=dict(language_servers or {})
        self.mcp_servers=list(mcp_servers or [])
        self._mcp_catalog_cache={}
        self.last_action_metrics=[]
        self.work.mkdir(parents=True)
        work_str = str(self.work)
        created_dirs = {work_str}
        work_stats = {}
        for rel, (src_str, _sz, _mt, _ct, _ino) in list(entries.items()):
            dst_str = os.path.join(work_str, *rel.split('/'))
            parent_str = os.path.dirname(dst_str)
            if parent_str not in created_dirs:
                os.makedirs(parent_str, exist_ok=True)
                created_dirs.add(parent_str)
            try:
                shutil.copy2(src_str, dst_str)
            except FileNotFoundError:  # a temporary file that is already gone
                del entries[rel]
                continue
            wst = os.lstat(dst_str)
            work_stats[rel] = (wst.st_size, wst.st_mtime_ns, wst.st_ctime_ns, wst.st_ino)
        for rel, src_str in oversized_assets:
            dst_str = os.path.join(work_str, *rel.split('/'))
            parent_str = os.path.dirname(dst_str)
            if parent_str not in created_dirs:
                os.makedirs(parent_str, exist_ok=True)
                created_dirs.add(parent_str)
            try:
                shutil.copy2(src_str, dst_str)
            except FileNotFoundError:
                continue
        self._copy_links(links)
        if len(entries) <= LAZY_HASH_THRESHOLD:
            self._lazy_mode = False
            # Of the copies: a file that the user saves while the project is copied must not count as changed by the run.
            self.before = {rel: _hash_file(self.work / rel, work_stats[rel][0]) for rel in entries}
            self._root_stats = {}
            self._work_stats = {}
            self._baseline_hashes = dict(self.before)
            atomic(self.folder / 'snapshot.json', json.dumps(self.before, ensure_ascii=False).encode())
        else:
            self._lazy_mode = True
            self._root_stats = {rel: (sz, mt, ct, ino) for rel, (_src, sz, mt, ct, ino) in entries.items()}
            self._work_stats = work_stats
            self._baseline_hashes = {}
            self.before = {rel: f'stat:{sz}:{mt}' for rel, (sz, mt, _ct, _ino) in self._root_stats.items()}
            atomic(self.folder / 'snapshot.json', json.dumps({
                '__lowforge_lazy_snapshot_v1__': True,
                'root_stats': {k: list(v) for k, v in self._root_stats.items()},
                'work_stats': {k: list(v) for k, v in self._work_stats.items()},
                'before': self.before,
            }, ensure_ascii=False).encode())

    def _copy_links(self, links):
        """Keep links between files of the project: its code and tests may be loaded through them.

        They stay links, so they always show the current files, and they are not part of the index or of a change.
        A link that leads out of the working copy, or to something that was left out of it, is not kept.
        """
        made = []
        for rel in sorted(links):
            place = self.work / rel
            try:
                target = os.readlink(self.root / rel)
                if private(rel, root=self.root) or os.path.isabs(target):
                    continue
                place.parent.mkdir(parents=True, exist_ok=True)
                place.symlink_to(target, target_is_directory=(self.root / rel).is_dir())
                made.append(place)
            except (OSError, NotImplementedError):  # Windows allows links only with a special permission
                continue
        work = self.work.resolve()
        while bad := [place for place in made if not self._leads_into(work, place)]:  # a link may lead to another link
            for place in bad:
                place.unlink()
            made = [place for place in made if place not in bad]

    @staticmethod
    def _leads_into(folder, link):
        try:
            return link.resolve(strict=True).is_relative_to(folder)
        except (OSError, RuntimeError):  # it leads nowhere, or in a circle
            return False

    def _remember_code_folders(self, names, edited=None):
        """Only these files of output folders belong to the project, and in the working copy also those that an edit adds.

        A check may build into such a folder or clean it: only what an edit writes or deletes there is part of the change.
        `edited` tells for each such file whether the edit left it there; None: unknown, after an interruption."""
        self._output_files = [name for name in names if _output_parents(name)], dict(edited or {})
        _CODE_FOLDERS[str(self.root)] = _CodeFolders(self._output_files[0], only=True, skip_envs=True)
        _CODE_FOLDERS[str(self.work)] = _CodeFolders([*self._output_files[0], *self._output_files[1]], only=True, skip_envs=False)
        if any(self._output_files):
            atomic(self.folder / 'output_files.json', json.dumps(self._output_files, ensure_ascii=False).encode())

    def _recall_code_folders(self, names):
        """The same after an interruption. The saved list also has the files that are too large to be in the index."""
        try:
            saved, edited = json.loads((self.folder / 'output_files.json').read_text(encoding='utf-8'))
            edited = dict(edited)
        except (OSError, ValueError, TypeError):
            saved, edited = [], dict.fromkeys(self._names_in_steps())
        self._remember_code_folders([*dict.fromkeys([*names, *saved])], edited)

    def _names_in_steps(self):
        """Files of output folders that the recorded steps edited."""
        names = {}
        for manifest in (self.folder / 'checkpoints').glob('step-*/manifest.json'):
            with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                names |= dict.fromkeys(json.loads(manifest.read_text(encoding='utf-8'))['paths'])
        return [name for name in names if _output_parents(name)]

    def accept(self, name):
        """An edit writes or deletes this file."""
        for folder in PurePosixPath(name).parents:
            path = self.root / folder
            if folder.name and path.is_dir() and any((path / lib).is_dir() for lib in ('lib', 'Lib')) and _is_installed_environment(path):
                raise ValueError(f'{name} is inside the Python environment {folder}/, which does not belong to the project files')
        project, edited = self._output_files
        if not _output_parents(name) or name in edited:
            return
        if name not in project and (self.root / name).exists():
            raise ValueError(f'{name} is generated or ignored by git and does not belong to the project files')
        self._remember_code_folders(project, {**edited, name: None})

    def edited(self, name):
        """The edit of this file is done: keep a copy, because a check may change a file in an output folder afterwards."""
        project, edited = self._output_files
        if name not in edited:
            return
        source, copy = safe(self.work, name), safe(self.folder / 'edited', name, copy=True)
        if source.is_file():
            atomic(copy, source.read_bytes())
        else:
            copy.unlink(missing_ok=True)
        self._remember_code_folders(project, {**edited, name: source.is_file()})

    def delivered(self, name):
        """The file to publish under this name; it does not exist when the change deletes it. For a file in an output folder
        that is what the edit left there, whatever a check did to it afterwards."""
        there = self._output_files[1].get(name)
        copy = safe(self.folder / 'edited', name, copy=True) if there is not None else None
        return safe(self.work, name) if copy is None or there and not copy.is_file() else copy

    def text(self, name):
        p = safe(self.work, name)
        stat=p.stat()
        if stat.st_size > MAX_FILE:
            raise ValueError('Файл завеликий: ' + name)
        signature=(stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)
        cached=self._text_cache.get(name)
        if cached and cached[0]==signature:
            self._text_cache.pop(name);self._text_cache[name]=cached
            return cached[1]
        if cached:self._text_cache_bytes-=self._text_cache.pop(name)[2]
        value=read_source(p)
        if stat.st_size<=MAX_TEXT_CACHE:
            while self._text_cache_bytes+stat.st_size>MAX_TEXT_CACHE:
                oldest=next(iter(self._text_cache));self._text_cache_bytes-=self._text_cache.pop(oldest)[2]
            self._text_cache[name]=(signature,value,stat.st_size)
            self._text_cache_bytes+=stat.st_size
        return value

    def search(self, query, paths=None, limit=20):
        """Rank bounded text matches across the current working copy."""
        if not isinstance(query, str) or not query.strip() or len(query) > 400:
            raise ValueError('search.query має містити від 1 до 400 символів')
        if type(limit) is not int or not 1<=limit<=50:
            raise ValueError('search.limit має бути цілим числом від 1 до 50')
        if paths is not None and (not isinstance(paths, list) or len(paths) > 20 or
                                  any(not isinstance(p, str) or len(p) > 200 for p in paths)):
            raise ValueError('search.paths має містити до 20 шаблонів файлів')
        phrase=query.strip().casefold()
        terms = list(dict.fromkeys(re.findall(r'[\wА-Яа-яІіЇїЄєҐґ]{2,}', phrase)))
        if not terms:
            terms = [query.casefold()]
        matches = []
        for name in self._index_snapshot():
            if paths and not any(fnmatch.fnmatchcase(name.casefold(), pattern.replace('\\', '/').casefold())
                                 for pattern in paths):
                continue
            try:
                content = self.text(name)
            except (ValueError, OSError, UnicodeError):
                continue
            lines = content.splitlines()
            found = []
            score = (12 if phrase in name.casefold() else 0) + 2*sum(term in name.casefold() for term in terms)
            for number, line in enumerate(lines, 1):
                folded = line.casefold()
                hits = sum(folded.count(term) for term in terms)
                if hits:
                    score += hits + (5 if phrase in folded else 0)
                    if re.match(r'\s*(?:async\s+)?(?:def|class|function|export|const|let|var)\b',line):score+=2
                    found.append(f'{number}: {line[:320]}')
            if found:
                matches.append((score, name, found[:4]))
        matches.sort(key=lambda row: (-row[0], row[1].casefold()))
        if not matches:
            return 'Пошук не знайшов відповідних рядків.'
        return '\n'.join(f'[{name}] score={score}\n' + '\n'.join(lines)
                         for score, name, lines in matches[:limit])

    def symbols(self, query, paths=None, limit=100):
        """Locate exact identifier definitions and references in Python and JS/TS files."""
        if not isinstance(query,str) or not re.fullmatch(r'[A-Za-z_$][\w$]{0,99}',query):
            raise ValueError('symbols.query має бути назвою одного символу')
        if paths is not None and (not isinstance(paths,list) or len(paths)>20 or
                                  any(not isinstance(p,str) or len(p)>200 for p in paths)):
            raise ValueError('symbols.paths має містити до 20 шаблонів файлів')
        result=[]
        js_pattern=re.compile(r'(?<![\w$])'+re.escape(query)+r'(?![\w$])')
        for name in self._index_snapshot():
            suffix=Path(name).suffix.lower()
            if suffix not in ('.py','.pyw','.js','.mjs','.cjs','.ts','.tsx','.jsx'):
                continue
            if paths and not any(fnmatch.fnmatchcase(name.casefold(),p.replace('\\','/').casefold()) for p in paths):
                continue
            try:text=self.text(name)
            except (ValueError,OSError,UnicodeError):continue
            if suffix in ('.py','.pyw'):
                try:tree=ast.parse(text,filename=name)
                except SyntaxError as error:
                    result.append(f'{name}:{error.lineno}: Python syntax error; references unavailable')
                    continue
                source_lines=text.splitlines()
                for node in ast.walk(tree):
                    identifier=None
                    if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):identifier=node.name
                    elif isinstance(node,ast.Name):identifier=node.id
                    elif isinstance(node,ast.Attribute):identifier=node.attr
                    elif isinstance(node,ast.arg):identifier=node.arg
                    elif isinstance(node,ast.alias):identifier=node.asname or node.name.split('.')[0]
                    if identifier==query:
                        line=source_lines[node.lineno-1] if node.lineno<=len(source_lines) else ''
                        kind='definition' if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)) else 'reference'
                        result.append(f'{name}:{node.lineno}:{getattr(node,"col_offset",0)+1} {kind}: {line.strip()[:240]}')
                        if len(result)>=limit:return '\n'.join(result)
            else:
                for number,line in enumerate(text.splitlines(),1):
                    if js_pattern.search(line):
                        result.append(f'{name}:{number} reference: {line.strip()[:240]}')
                        if len(result)>=limit:return '\n'.join(result)
        return '\n'.join(result) if result else 'Символ не знайдено.'

    def mcp_catalog(self,max_chars=12000):
        max_chars=max(500,min(int(max_chars),50000))
        if max_chars not in self._mcp_catalog_cache:
            from .mcp import catalog
            self._mcp_catalog_cache[max_chars]=catalog(self.mcp_servers,self.work,max_chars)
        return self._mcp_catalog_cache[max_chars]

    def _index_snapshot(self):
        """Reuse content hashes when an isolated file's size and timestamps are unchanged."""
        result={};signatures={};total=0;skipped=[]
        for base,dirs,names in os.walk(self.work,followlinks=False):
            dirs[:]=sorted(d for d in dirs if not private((Path(base)/d).relative_to(self.work).as_posix(), root=self.work)
                           and not linked(Path(base)/d))
            for name in sorted(names):
                path=Path(base)/name;relative=path.relative_to(self.work).as_posix()
                if private(relative, root=self.work) or linked(path):continue
                stat=path.stat();size=stat.st_size
                if _too_large(name, size):
                    skipped.append(relative)
                    continue
                if size>MAX_ASSET:
                    skipped.append(relative)
                    continue
                total+=size
                if total>MAX_TOTAL or len(result)>=MAX_FILES:raise ValueError('Проєкт завеликий; виберіть окрему папку компонента')
                signature=(size,stat.st_mtime_ns,stat.st_ctime_ns)
                if self._index_stat_signatures.get(relative)==signature:
                    digest=self._index_hashes[relative]
                else:
                    digest=_hash_file(path,size)
                result[relative]=digest;signatures[relative]=signature
        self._index_stat_signatures=signatures;self._index_hashes=result
        self.oversized_skipped=skipped
        return result

    def index(self, max_chars=12000, snapshot=None):
        """Build a bounded symbol/import map to help the model navigate unfamiliar code."""
        snapshot=snapshot if snapshot is not None else self._index_snapshot()
        cache_key=(tuple(sorted(snapshot.items())),max_chars)
        if self._index_cache_key==cache_key:
            return self._index_cache_value
        rows=[]
        accumulated=0
        source_suffixes={'.py','.pyw','.js','.mjs','.cjs','.ts','.tsx','.jsx','.html','.sql'}
        for name in snapshot:
            suffix=Path(name).suffix.lower()
            basename=Path(name).name.lower()
            api_spec=basename in ('openapi.json','swagger.json','api-schema.json','openapi.yaml','openapi.yml','swagger.yaml','swagger.yml')
            package_config=basename=='package.json'
            schema_file=suffix=='.json' and (basename.endswith('.schema.json') or basename in ('schema.json','tsconfig.json'))
            config_file=(suffix in ('.json','.yaml','.yml','.toml') and
                         (basename in ('pyproject.toml','pytest.ini','tox.ini','setup.cfg','cargo.toml','composer.json',
                                       'docker-compose.yml','docker-compose.yaml','vite.config.json','tsconfig.json') or
                          basename.endswith(('.config.json','.config.yaml','.config.yml'))))
            docs_file=suffix=='.md' and (basename.startswith('readme') or name.casefold().startswith('docs/'))
            test_file=(any(part.casefold() in ('test','tests','__tests__') for part in Path(name).parts) or
                       basename.startswith('test_') or '.test.' in basename or '.spec.' in basename)
            if suffix not in source_suffixes and not api_spec and not package_config and not schema_file and not config_file and not docs_file:
                continue
            try:
                text=self.text(name)
            except (ValueError,OSError,UnicodeError):
                continue
            symbols=[]
            if Path(name).suffix.lower() in ('.py','.pyw'):
                try:
                    tree=ast.parse(text,filename=name)
                except SyntaxError as error:
                    rows.append(f'{name}: Python syntax error at line {error.lineno}')
                    continue
                for node in tree.body:
                    if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                        symbols.append(f'{node.name}@{node.lineno}')
                    elif isinstance(node,(ast.Import,ast.ImportFrom)):
                        module=(node.module or '') if isinstance(node,ast.ImportFrom) else ','.join(a.name for a in node.names)
                        if module:symbols.append('import '+module[:100])
                for node in ast.walk(tree):
                    if isinstance(node,ast.Constant) and isinstance(node.value,str) and node.value.startswith('/api/'):
                        symbols.append('route '+node.value[:120])
                    if test_file and isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)) and (node.name.startswith('test') or node.name.startswith('Test')):
                        symbols.append('test '+node.name[:100]+'@'+str(node.lineno))
            elif suffix=='.html':
                ids=list(dict.fromkeys(re.findall(r'\bid\s*=\s*[\'\"]([^\'\"]+)',text,re.I)))
                tabs=list(dict.fromkeys(re.findall(r'\bdata-tab\s*=\s*[\'\"]([^\'\"]+)',text,re.I)))
                symbols.extend('id #'+value for value in ids[:24])
                symbols.extend('tab '+value for value in tabs[:12])
            elif api_spec or package_config or schema_file or config_file:
                if suffix in ('.yaml','.yml'):
                    symbols.extend('API '+route[:120] for route in re.findall(r'(?m)^\s{2}(/[^:\s]+):\s*$',text)[:40])
                else:
                    try:document=json.loads(text)
                    except (ValueError,TypeError):document={}
                    if isinstance(document,dict):
                        if 'paths' in document and isinstance(document['paths'],dict):
                            for route,item in document['paths'].items():
                                if isinstance(item,dict):
                                    methods=[key.upper() for key in item if key.lower() in ('get','post','put','patch','delete')]
                                    symbols.extend(f'API {method} {route[:100]}' for method in methods[:8])
                        components=document.get('components',{})
                        schemas=components.get('schemas',{}) if isinstance(components,dict) else {}
                        if isinstance(schemas,dict):symbols.extend('schema '+str(key)[:80] for key in list(schemas)[:30])
                        for key in ('$defs','definitions'):
                            definitions=document.get(key,{})
                            if isinstance(definitions,dict):symbols.extend('schema '+str(name)[:80] for name in list(definitions)[:30])
                        if schema_file and isinstance(document.get('title'),str):symbols.append('schema title '+document['title'][:100])
                        scripts=document.get('scripts',{})
                        if isinstance(scripts,dict):symbols.extend('script '+str(key)[:80] for key in list(scripts)[:24])
                        if config_file:
                            symbols.extend('config key '+str(key)[:80] for key in list(document)[:30])
                if suffix in ('.toml','.yaml','.yml') or basename in ('pytest.ini','tox.ini','setup.cfg'):
                    symbols.extend('config section '+value[:80] for value in re.findall(r'(?m)^\s*\[([^\]]+)\]\s*$',text)[:30])
                    if suffix in ('.yaml','.yml'):
                        symbols.extend('config key '+value[:80] for value in re.findall(r'(?m)^([A-Za-z_][\w.-]*):',text)[:30])
            elif docs_file:
                symbols.extend('heading '+value[:120] for value in re.findall(r'(?m)^#{1,4}\s+(.+?)\s*#*\s*$',text)[:30])
                if not symbols:
                    first=next((line.strip() for line in text.splitlines() if line.strip()),'')
                    if first:symbols.append('document '+first[:120])
            elif suffix=='.sql':
                symbols.extend('db table '+value[:100] for value in re.findall(r'(?is)\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["`\[]?([\w.]+)',text)[:40])
                symbols.extend('db index '+value[:100] for value in re.findall(r'(?is)\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?["`\[]?([\w.]+)',text)[:40])
            else:
                patterns=(r'^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([\w$]+)',
                          r'^\s*(?:export\s+)?class\s+([\w$]+)',
                          r'^\s*(?:export\s+)?(?:const|let|var)\s+([\w$]+)\s*=',
                          r'^\s*import\s+(?:.+?\s+from\s+)?[\'\"]([^\'\"]+)')
                for number,line in enumerate(text.splitlines(),1):
                    for pattern in patterns:
                        match=re.search(pattern,line)
                        if match:
                            label='import '+match.group(1) if pattern==patterns[-1] else match.group(1)
                            if suffix in ('.jsx','.tsx') and pattern in (patterns[0],patterns[2]) and label[:1].isupper():
                                label='component '+label
                            symbols.append(f'{label[:100]}@{number}')
                            break
                    if test_file:
                        test_match=re.search(r'\b(?:describe|it|test)\s*\(\s*[\'\"]([^\'\"]+)',line)
                        if test_match:symbols.append('test '+test_match.group(1)[:100]+'@'+str(number))
            if symbols:
                row=name+': '+', '.join(symbols[:40])
                rows.append(row)
                accumulated+=len(row)+1
                if accumulated>max_chars+1000:
                    break
        result='\n'.join(rows) if rows else 'Індекс символів не знайшов оголошень у підтримуваних мовах.'
        if len(result)>max_chars:
            result=result[:max_chars]+'\n[індекс обрізано; використайте search для точного пошуку]'
        self._index_cache_key=cache_key
        self._index_cache_value=result
        return result

    def git_context(self, max_chars=5000):
        """Read-only status summaries for the user's source tree; never expose diff contents."""
        if isinstance(self._git_cache,dict) and max_chars in self._git_cache:
            return self._git_cache[max_chars]
        if self._git_cache is None:self._git_cache={}
        if not shutil.which('git'):
            result='Git недоступний у PATH.'
            self._git_cache[max_chars]=result
            return result
        sections=[]
        commands=(('status',['status','--short','--branch','--untracked-files=no','--','.']),
                  ('зміни',['diff','--stat','--no-ext-diff','--no-textconv','--','.']),
                  ('підготовлені зміни',['diff','--cached','--stat','--no-ext-diff','--no-textconv','--','.']))
        for label,args in commands:
            try:
                result=subprocess.run(['git','-c','core.fsmonitor=false','-C',str(self.root),*args],capture_output=True,text=True,
                                      encoding='utf-8',errors='replace',timeout=4,shell=False)
            except (OSError,subprocess.SubprocessError):
                result='Не вдалося безпечно прочитати Git-стан (таймаут або помилка запуску).'
                self._git_cache[max_chars]=result
                return result
            if result.returncode:
                if label=='status' and ('not a git repository' in result.stderr.lower() or 'not a git repository' in result.stdout.lower()):
                    summary='Проєкт не є Git-репозиторієм.'
                    self._git_cache[max_chars]=summary
                    return summary
                summary='Git-діагностика недоступна: '+result.stderr[:300]
                self._git_cache[max_chars]=summary
                return summary
            sections.append(label+':\n'+(result.stdout.strip() or 'немає'))
        result='\n\n'.join(sections)
        result=result[:max_chars]+('\n[діагностику обрізано]' if len(result)>max_chars else '')
        self._git_cache[max_chars]=result
        return result

    def apply(self, actions):
        if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_ACTIONS:
            raise ValueError(f'actions: від 1 до {MAX_ACTIONS} дій')
        action_fields={
            'read':({'type','path','start_line','end_line'},{'type','path'}),
            'search':({'type','query','paths'},{'type','query'}),
            'symbols':({'type','query','paths'},{'type','query'}),
            'lsp':({'type','path','operation','line','character','query'},{'type','path','operation','line','character','query'}),
            'mcp':({'type','server','tool','arguments'},{'type','server','tool','arguments'}),
            'write':({'type','path','content'},{'type','path','content'}),
            'write_chunk':({'type','path','content','offset_bytes'},{'type','path','content','offset_bytes'}),
            'edit':({'type','path','old','new'},{'type','path','old','new'}),
            'delete':({'type','path'},{'type','path'})}
        # Validate all actions before the first mutation.
        pending = {}
        action_metrics=[]
        self.last_action_metrics=action_metrics
        pending_action={}
        reads = {}
        searches = []
        symbol_searches=[]
        lsp_requests=[]
        mcp_requests=[]
        def current(name):
            if name in pending:
                if pending[name] is None:
                    raise ValueError('Файл уже видалено попередньою дією: ' + name)
                return pending[name]
            return self.text(name)

        for action_index,action in enumerate(actions):
            action_started=time.monotonic()
            if not isinstance(action, dict):
                raise ValueError('Кожна дія має бути об’єктом')
            kind, name = action.get('type'), action.get('path')
            metric={'name':kind if isinstance(kind,str) else 'invalid','path':name if isinstance(name,str) else None,
                    'result_chars':0}
            action_metrics.append(metric)
            self.last_action_metrics=action_metrics[-100:]
            if not isinstance(kind,str) or kind not in action_fields:
                raise ValueError('Невідомий тип дії: '+str(kind)[:80])
            allowed,required=action_fields[kind]
            if set(action)-allowed or required-set(action):
                raise ValueError(f'{kind}: невідомі або відсутні поля дії')
            if kind == 'search':
                searches.append((action_index,action.get('query'), action.get('paths')))
                metric['seconds']=round(time.monotonic()-action_started,4)
                continue
            if kind == 'symbols':
                symbol_searches.append((action_index,action.get('query'),action.get('paths')))
                metric['seconds']=round(time.monotonic()-action_started,4)
                continue
            if kind == 'lsp':
                lsp_requests.append((action_index,action))
                metric['seconds']=round(time.monotonic()-action_started,4)
                continue
            if kind == 'mcp':
                mcp_requests.append((action_index,action))
                metric['seconds']=round(time.monotonic()-action_started,4)
                continue
            path = safe(self.work, name)
            if kind == 'read':
                content = current(name)
                source_lines = content.splitlines(keepends=True)
                metric['requested_start_line'] = action.get('start_line')
                metric['requested_end_line'] = action.get('end_line')
                actual_start, actual_end = 1, len(source_lines)
                if 'start_line' in action or 'end_line' in action:
                    start, end = action.get('start_line'), action.get('end_line')
                    start = 1 if start is None else start
                    end = len(source_lines) if end is None else end
                    if type(start) is not int or type(end) is not int or start < 1 or end < start:
                        raise ValueError('Некоректний діапазон рядків')
                    actual_start, actual_end = start, min(end, len(source_lines))
                    content = f'[LINES {start}-{end}]\n' + ''.join(source_lines[start-1:end])
                metric['returned_line_ranges'] = [[actual_start, actual_end]] if actual_end >= actual_start else []
                # Preserve every requested slice of one file in this action batch.
                # Returning only the last slice traps the model in repeated reads.
                if name in reads and reads[name] != content:
                    reads[name] += '\n\n' + content
                else:
                    reads[name] = content
                metric['result_chars']=len(content)
                metric['seconds']=round(time.monotonic()-action_started,4)
                continue
            if kind in ('write','write_chunk','edit','delete') and name in getattr(self,'oversized_skipped',()):
                raise ValueError('Файл перевищує ліміт розміру і пропущений з індексу (oversized_skipped): '+name)
            if kind in ('write','write_chunk'):
                content = action.get('content')
                if not isinstance(content, str):
                    raise ValueError(kind+' потребує рядка content')
                if kind=='write_chunk':
                    offset=action.get('offset_bytes')
                    if type(offset) is not int or offset<0:
                        raise ValueError('write_chunk.offset_bytes має бути невід’ємним цілим числом')
                    existing=current(name) if offset else ''
                    current_bytes=existing.encode('utf-8')
                    if len(current_bytes)!=offset:
                        raise ValueError(f'write_chunk.offset_bytes не збігається з поточним розміром {len(current_bytes)} байтів')
                    content=existing+content
            elif kind == 'edit':
                old, new = action.get('old'), action.get('new')
                content = current(name)
                if not isinstance(old, str) or not old or not isinstance(new, str):
                    raise ValueError('edit requires a nonempty string old and a string new: ' + name)
                matches=content.count(old)
                if matches != 1:
                    raise EditMatchError(f'edit.old must occur exactly once: {name}; matches={matches}; '
                                     'no changes from this action batch were applied. Use the current observation '
                                     'or read the file, then submit an exact unique old string with a changed new value. '
                                     'Do not repeat the rejected edit or guess whitespace/escaping.')
                content = content.replace(old, new, 1)
            elif kind == 'delete':
                if (name in pending and pending[name] is None) or (name not in pending and not path.is_file()):
                    raise ValueError('Файл для видалення не існує: ' + name)
                content = None
            else:
                raise ValueError('Невідомий тип дії: ' + str(kind))
            if content is not None and len(content.encode('utf-8')) > _size_limit(name):
                raise ValueError('Завеликий вміст файла: ' + name)
            pending[name] = content
            pending_action[name]=action_index
            metric['seconds']=round(time.monotonic()-action_started,4)
        if mcp_requests and len(actions)!=1:
            raise ValueError('MCP-виклик має бути окремим кроком; перевірте результат перед наступною дією')
        if (searches or symbol_searches or lsp_requests) and pending:
            raise ValueError('Виконуйте пошук, символи й LSP окремим кроком до редагування файлів')
        if searches:
            for index, (action_index,query, paths) in enumerate(searches, 1):
                started=time.monotonic();value=self.search(query, paths)
                reads[f'search/{index}']=value
                action_metrics[action_index]['seconds']=round(action_metrics[action_index].get('seconds',0)+time.monotonic()-started,4)
                action_metrics[action_index]['result_chars']=len(value)
        for index,(action_index,query,paths) in enumerate(symbol_searches,1):
            started=time.monotonic();value=self.symbols(query,paths)
            reads[f'symbols/{index}']=value
            action_metrics[action_index]['seconds']=round(action_metrics[action_index].get('seconds',0)+time.monotonic()-started,4)
            action_metrics[action_index]['result_chars']=len(value)
        for index,(action_index,action) in enumerate(lsp_requests,1):
            started=time.monotonic()
            name=action.get('path')
            source_path=safe(self.work,name)
            suffix=source_path.suffix.lower()
            language=('python' if suffix=='.py' else 'typescript' if suffix in ('.ts','.tsx','.js','.jsx') else None)
            command=self.language_servers.get(language)
            if language is None or not command:
                value='LSP is not configured for this file type; configure it in project settings.'
                reads[f'lsp/{index}']=value
                action_metrics[action_index]['seconds']=round(time.monotonic()-started,4)
                action_metrics[action_index]['result_chars']=len(value)
                continue
            from .lsp import query as lsp_query
            try:
                reads[f'lsp/{index}']=lsp_query(command,self.work,name,action.get('operation'),language,
                    line=action.get('line'),character=action.get('character'),query=action.get('query',''))
            except (ValueError,TimeoutError,OSError,subprocess.SubprocessError) as error:
                reads[f'lsp/{index}']='LSP unavailable: '+str(error)[:1000]
            action_metrics[action_index]['seconds']=round(time.monotonic()-started,4)
            action_metrics[action_index]['result_chars']=len(reads[f'lsp/{index}'])
        for index,(action_index,action) in enumerate(mcp_requests,1):
            started=time.monotonic()
            from .mcp import call as mcp_call
            try:
                arguments=action.get('arguments','{}')
                if isinstance(arguments,str):arguments=json.loads(arguments)
                if not isinstance(arguments,dict):raise ValueError('MCP arguments мають бути JSON-об’єктом')
                reads[f'mcp/{index}']=mcp_call(self.mcp_servers,self.work,action.get('server'),
                    action.get('tool'),arguments)
            except (ValueError,TimeoutError,OSError) as error:
                reads[f'mcp/{index}']='MCP call failed: '+str(error)[:1000]
            action_metrics[action_index]['seconds']=round(time.monotonic()-started,4)
            action_metrics[action_index]['result_chars']=len(reads[f'mcp/{index}'])
        # Encode everything first: a character that a file cannot store must not leave half of the batch applied.
        encoded={name: encode_like(safe(self.work, name), content) for name, content in pending.items() if content is not None}
        for name, content in pending.items():
            path = safe(self.work, name)
            if content is not None and path.is_dir() and any(pending.get(item.relative_to(self.work).as_posix(), '') is not None
                                                             for item in path.rglob('*') if not item.is_dir()):
                raise ValueError('На місці файла є непорожня папка, нічого не змінено: ' + name)
        for name in pending:
            self.accept(name)
        needed_work_cf = {name.casefold() for name, content in pending.items() if content is not None}
        ordered = [item for item in pending.items() if item[1] is None] + [item for item in pending.items() if item[1] is not None]
        for name, content in ordered:
            started=time.monotonic()
            path = safe(self.work, name)
            if content is None:
                if path.exists():
                    path.unlink()
                    _prune_empty_parents(path, self.work, needed_work_cf)
            else:
                atomic(path, encoded[name])
            self.edited(name)
            action_index=pending_action.get(name)
            if action_index is not None:
                action_metrics[action_index]['seconds']=round(action_metrics[action_index].get('seconds',0)+time.monotonic()-started,4)
        for metric in action_metrics:
            metric['estimated_result_tokens']=(metric.get('result_chars',0)+3)//4
        self.last_action_metrics=action_metrics[-100:]
        return reads, list(pending)

    def refresh_work_stats(self, keep=()):
        """Sync baseline work stats after initial permission adjustments (e.g. chmod on ext4), except for the files in keep."""
        if not getattr(self, '_lazy_mode', False):
            return
        work_entries, _ = _scan_entries(self.work)
        kept = {rel: self._work_stats[rel] for rel in keep if rel in self._work_stats}
        self._work_stats = {
            rel: (sz, mt, ct, ino)
            for rel, (_p, sz, mt, ct, ino) in work_entries.items()
            if rel in self._root_stats
        } | kept

    def _get_baseline_hash(self, rel: str):
        if rel in self._baseline_hashes:
            return self._baseline_hashes[rel]
        if rel not in self.before:
            return None
        if not getattr(self, '_lazy_mode', False):
            return self.before.get(rel)
        src = self.root / rel
        if not src.is_file() or linked(src):
            return None
        st = src.stat()
        digest = _hash_file(src, st.st_size)
        # Cache only while the project file is still the one that was snapshotted; otherwise
        # publish() would take the user's concurrent edit for the baseline and overwrite it.
        if (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino) == self._root_stats.get(rel):
            self._baseline_hashes[rel] = digest
        return digest

    def file_changed(self, rel: str) -> bool:
        """Return True when rel in work differs in presence or content from baseline."""
        if not getattr(self, '_lazy_mode', False):
            target = self.work / rel
            cur = _hash_file(target, target.stat().st_size) if target.is_file() and not linked(target) else None
            return cur != self.before.get(rel)
        target = self.work / rel
        exists = target.is_file() and not linked(target)
        in_before = rel in self.before
        if exists != in_before:
            return True
        if not exists:
            return False
        st = target.lstat()
        sig = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
        if sig == self._work_stats.get(rel):
            return False
        return _hash_file(target, st.st_size) != self._get_baseline_hash(rel)

    def snapshot(self):
        """Return current work snapshot using stat-verified tokens for untouched files in lazy mode."""
        if not getattr(self, '_lazy_mode', False):
            return files(self.work)
        work_entries, _ = _scan_entries(self.work)
        result = {}
        for rel, (path_str, sz, mt, ct, ino) in work_entries.items():
            if (sz, mt, ct, ino) == self._work_stats.get(rel) and rel in self.before:
                result[rel] = self.before[rel]
            else:
                digest = _hash_file(Path(path_str), sz)
                if rel in self.before and digest == self._get_baseline_hash(rel):
                    result[rel] = self.before[rel]
                else:
                    result[rel] = digest
        return result

    def checkpoint(self, step=0, feedback=''):
        """Persist a compact manifest for inspection and explicit run resume."""
        snapshot = self.snapshot()
        atomic(self.folder / 'checkpoint.json', json.dumps({
            'version': 1, 'root': str(self.root), 'step': int(step),
            'snapshot': self.before, 'current': snapshot,
            'changed': sorted(n for n in self.before.keys() | snapshot.keys()
                              if self.before.get(n) != snapshot.get(n)),
            'feedback': str(feedback)[:4000]
        }, ensure_ascii=False).encode())

    def capture_step(self, actions, step):
        """Save pre-change copies for files a single model step may mutate."""
        names=list(dict.fromkeys(a.get('path') for a in actions
                                 if isinstance(a,dict) and a.get('type') in ('write','write_chunk','edit','edit_lines','delete')))
        if not names:
            return False
        folder=self.folder/'checkpoints'/f'step-{int(step):04d}'
        paths,existed=[],[]
        if folder.exists():
            # A step can edit several times; keep the copies from before its first edit.
            try:
                manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
                paths,existed=list(manifest['paths']),list(manifest['existed'])
            except (OSError,ValueError,TypeError,KeyError):
                shutil.rmtree(folder)
        folder.mkdir(parents=True,exist_ok=True)
        names=[name for name in names if name not in paths]
        for name in names:
            source=self.delivered(name)
            if source.is_file():
                st=source.stat()
                if (st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_ino)==self._work_stats.get(name):
                    self._baseline_hashes[name]=_hash_file(source,st.st_size)  # still the original content
                target=safe(folder,name,copy=True)
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(source,target)
                existed.append(name)
        atomic(folder/'manifest.json',json.dumps({'step':int(step),'paths':paths+names,'existed':existed},ensure_ascii=False).encode())
        return True

    def rollback_last(self):
        root=self.folder/'checkpoints'
        steps=sorted(root.glob('step-[0-9][0-9][0-9][0-9]')) if root.exists() else []
        if not steps:
            raise ValueError('Немає збереженого кроку для відкату')
        step=int(steps[-1].name[-4:])
        self.rollback_to_step(step)
        return step

    def rollback_to_step(self, step):
        """Restore the working copy to immediately before step, removing that step and later checkpoints."""
        if type(step) is not int or step<1:
            raise ValueError('Номер кроку має бути додатним цілим числом')
        root=self.folder/'checkpoints'
        folders=sorted(root.glob('step-[0-9][0-9][0-9][0-9]')) if root.exists() else []
        selected=[folder for folder in folders if int(folder.name[-4:])>=step]
        if not selected or not any(int(folder.name[-4:])==step for folder in selected):
            raise ValueError('Для вибраного кроку немає контрольної точки')
        restore={}
        for folder in reversed(selected):
            try:
                manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
            except (OSError,ValueError,TypeError) as error:
                raise ValueError('Не вдалося прочитати контрольну точку '+folder.name) from error
            number=int(folder.name[-4:])
            if manifest.get('step')!=number or not isinstance(manifest.get('paths'),list):
                raise ValueError('Пошкоджений маніфест контрольної точки '+folder.name)
            existed=set(manifest.get('existed',[]))
            for name in manifest['paths']:
                target=safe(self.work,name)
                if name in existed:
                    source=safe(folder,name,copy=True)
                    if not source.is_file():
                        raise ValueError('У контрольній точці відсутня копія '+name)
                    restore[name]=source.read_bytes()
                else:
                    restore[name]=None
        previous={}
        for name in restore:
            path=safe(self.work,name)
            if path.is_dir() and any(restore.get(item.relative_to(self.work).as_posix(),b'') is not None
                                     for item in path.rglob('*') if not item.is_dir()):
                raise ValueError('Не можна відновити файл поверх каталогу: '+name)
            previous[name]=path.read_bytes() if path.is_file() else None
        applied=[]
        try:
            needed={name.casefold() for name,data in restore.items() if data is not None}
            # As in publish(): files that go make room for a file or a folder of the same name.
            for name,data in sorted(restore.items(),key=lambda item:item[1] is not None):
                path=safe(self.work,name)
                if data is None:
                    if path.is_file():
                        path.unlink()
                        _prune_empty_parents(path,self.work,needed)
                else:
                    path.parent.mkdir(parents=True,exist_ok=True)
                    atomic(path,data)
                applied.append(name)
        except Exception:
            for name in reversed(applied):
                path=safe(self.work,name);data=previous[name]
                if data is None:
                    if path.is_file():
                        path.unlink()
                        _prune_empty_parents(path,self.work,{old.casefold() for old,was in previous.items() if was is not None})
                else:
                    path.parent.mkdir(parents=True,exist_ok=True)
                    atomic(path,data)
            raise
        for folder in selected:shutil.rmtree(folder)
        project,edited=self._output_files
        still=set(self._names_in_steps())
        self._remember_code_folders(project,{name:there for name,there in edited.items() if name not in restore or name in still})
        for name in restore:self.edited(name)
        self.checkpoint(step-1,f'Відновлено стан перед кроком {step}; наступний запуск має повторити його.')
        return [int(folder.name[-4:]) for folder in selected]

    @classmethod
    def resume(cls, root, folder, language_servers=None, mcp_servers=None):
        """Open a saved work copy only when its original project is unchanged."""
        self = cls.__new__(cls)
        self.root, self.folder = Path(root).resolve(), Path(folder).resolve()
        self.work, self.backup = self.folder / 'work', self.folder / 'backup'
        self._index_cache_key=None
        self._index_cache_value=''
        self._index_stat_signatures={}
        self._index_hashes={}
        self._text_cache={}
        self._text_cache_bytes=0
        self._git_cache=None
        self.language_servers=dict(language_servers or {})
        self.mcp_servers=list(mcp_servers or [])
        self._mcp_catalog_cache={}
        self.oversized_skipped=[]
        skipped=self.folder / 'unreadable.json'
        self.unreadable_skipped=json.loads(skipped.read_text(encoding='utf-8')) if skipped.is_file() else []
        self._lazy_mode=False
        self._root_stats={}
        self._work_stats={}
        self._baseline_hashes={}
        if not self.root.is_dir() or not self.work.is_dir():
            raise ValueError('Немає збереженої робочої копії для продовження')
        try:
            saved = json.loads((self.folder / 'snapshot.json').read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError) as error:
            raise ValueError('Не вдалося прочитати знімок перерваної задачі') from error
        if isinstance(saved, dict) and saved.get('__lowforge_lazy_snapshot_v1__'):
            self._lazy_mode = True
            self.before = dict(saved.get('before') or {})
            self._root_stats = {k: tuple(v) for k, v in (saved.get('root_stats') or {}).items()}
            self._work_stats = {k: tuple(v) for k, v in (saved.get('work_stats') or {}).items()}
            self._recall_code_folders(self.before)
            root_entries, _ = _scan_entries(self.root, skipped=self.oversized_skipped)
            if set(root_entries) != set(self._root_stats):
                raise ValueError('Вихідний проєкт змінився після переривання; продовження заблоковане для захисту файлів')
            for rel, (_p, sz, mt, ct, ino) in root_entries.items():
                if (sz, mt, ct, ino) != self._root_stats[rel]:
                    raise ValueError('Вихідний проєкт змінився після переривання; продовження заблоковане для захисту файлів')
        else:
            self.before = saved
            self._baseline_hashes = dict(self.before) if isinstance(self.before, dict) else {}
            self._recall_code_folders(self._baseline_hashes)
            if not isinstance(self.before, dict) or files(self.root, skipped=self.oversized_skipped) != self.before:
                raise ValueError('Вихідний проєкт змінився після переривання; продовження заблоковане для захисту файлів')
        self._source_oversized = frozenset(self.oversized_skipped)
        self.checkpoint()
        return self

    def changes(self):
        changed = {name for name in self._differences() if not _output_parents(name)}
        for name in self._output_files[1]:
            path = self.delivered(name)
            if path.is_file():
                same = name in self.before and _hash_file(path, path.stat().st_size) == self._get_baseline_hash(name)
            else:
                same = name not in self._output_files[0]
            if not same:
                changed.add(name)
        return sorted(changed)

    def _differences(self):
        if not getattr(self, '_lazy_mode', False):
            large = []
            after = files(self.work, skipped=large)
            return sorted({n for n in self.before.keys() | after.keys() if self.before.get(n) != after.get(n)}
                          | set(large) - self._source_oversized)
        large = []
        work_entries, _ = _scan_entries(self.work, skipped=large)
        # A new file over the size limit is not indexed, but the change may need it.
        changed = [n for n in large if n not in self._source_oversized and n not in self._work_stats]
        for rel in self._work_stats.keys() - work_entries.keys():
            changed.append(rel)
        for rel, (path_str, sz, mt, ct, ino) in work_entries.items():
            if rel not in self._work_stats:
                changed.append(rel)
            elif (sz, mt, ct, ino) != self._work_stats[rel]:
                if _hash_file(Path(path_str), sz) != self._get_baseline_hash(rel):
                    changed.append(rel)
        return sorted(changed)

    def publication_warnings(self):
        """Return bounded, value-free warnings about candidate files before publication."""
        changed=self.changes()
        def content(path):return path.read_bytes() if path.is_file() else None
        left=[name for name in self._differences() if name not in changed or content(self.delivered(name))!=content(safe(self.work,name))]
        warnings=[f'Не перенесено те, що перевірка змінила в папці збірки: {name}' for name in left[:10]]
        warnings.extend(f'Unreadable project file skipped: {name}' for name in getattr(self, 'unreadable_skipped', ())[:20])
        for name in changed:
            path=self.delivered(name)
            if not path.is_file():continue
            size=path.stat().st_size
            if size>1024*1024:
                warnings.append(f'Великий файл: {name} ({size//1024} KiB)')
            if path.suffix.lower() in ARTIFACT_SUFFIXES:
                warnings.append(f'Можливий build-артефакт: {name}')
            if size>MAX_FILE:continue
            try:lines=read_source(path).splitlines()
            except (OSError,UnicodeError):continue
            for number,line in enumerate(lines,1):
                folded=line.casefold()
                if any(pattern.search(line) for _,pattern in SECRET_PATTERNS):
                    if any(marker in folded for marker in PLACEHOLDERS):continue
                    labels=[label for label,pattern in SECRET_PATTERNS if pattern.search(line)]
                    warnings.append(f'Можливий секрет ({", ".join(labels)}): {name}:{number}')
                    if len(warnings)>=100:return warnings
        return warnings

    def syntax(self):
        errors = []
        for name in self.changes():
            path = safe(self.work, name)
            if path.is_file() and path.suffix == '.py':
                try:
                    ast.parse(self.text(name), filename=name)
                except SyntaxError as error:
                    errors.append(str(error))
        return '\n'.join(errors)

    def _source_drift(self):
        """Project files that were added, removed or edited since the run started."""
        if not getattr(self, '_lazy_mode', False):
            current = files(self.root)
            return {n for n in self.before.keys() | current.keys() if self.before.get(n) != current.get(n)}
        root_entries, _ = _scan_entries(self.root)
        drift = set(root_entries) ^ set(self._root_stats)
        for rel, (path_str, sz, mt, ct, ino) in root_entries.items():
            if rel in drift or (sz, mt, ct, ino) == self._root_stats[rel]:
                continue
            cached = self._baseline_hashes.get(rel)
            if cached is None and rel in self._work_stats:
                # The untouched working copy still holds the baseline content.
                copy = self.work / rel
                st = copy.lstat() if copy.is_file() and not linked(copy) else None
                if st and (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino) == self._work_stats[rel]:
                    cached = _hash_file(copy, st.st_size)
            try:
                same = cached is not None and _hash_file(Path(path_str), sz) == cached
            except FileNotFoundError:
                same = False
            if not same:
                drift.add(rel)
        return drift

    def publish(self):
        changed = self.changes()
        # Deleted files go first, because a new one may need their place: a folder, or the same name in other letter case.
        removed = [name for name in changed if not self.delivered(name).is_file()]
        drift = self._source_drift()
        conflicts = sorted(drift.intersection(changed))
        if conflicts:
            raise ValueError('Конфлікт: під час виконання змінилися ті самі файли проєкту: ' + ', '.join(conflicts[:10]) +
                             '. Робочу копію збережено.')
        # Other files that changed are left alone, but the checks ran without them, so the caller reports the change as unverified.
        self.source_drift = sorted(drift)
        removed_cf = {old.casefold() for old in removed}
        needed_cf = {name.casefold() for name in changed if name not in removed}
        for name in changed:
            path = safe(self.root, name)
            replaced_dir = path.is_dir() and all(
                item.relative_to(self.root).as_posix().casefold() in removed_cf
                for item in path.rglob('*') if not item.is_dir())
            if path.exists() and name not in self.before and not replaced_dir and not any(
                    name.casefold() == old.casefold() and path.samefile(safe(self.root, old)) for old in removed):
                raise ValueError('Конфлікт із наявним файлом: ' + name)
        self.backup.mkdir(parents=True, exist_ok=True)
        journal = {'state': 'prepared', 'root': str(self.root), 'changed': changed,
                   'existed': [n for n in changed if n in self.before and safe(self.root, n).exists()]}
        for name in journal['existed']:
            dest = safe(self.backup, name, copy=True)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(safe(self.root, name), dest)
        atomic(self.folder / 'publication.json', json.dumps(journal, ensure_ascii=False).encode())
        applied = []
        created_dirs = set()
        try:
            for name in removed + [name for name in changed if name not in removed]:
                dest, source = safe(self.root, name), self.delivered(name)
                applied.append(name)
                if source.is_file():
                    parent = dest.parent
                    while parent != self.root and not parent.exists():
                        created_dirs.add(parent)
                        parent = parent.parent
                    atomic(dest, source.read_bytes())
                elif dest.exists():
                    dest.unlink()
                    _prune_empty_parents(dest, self.root, needed_cf)
        except Exception:
            for name in reversed(applied):
                dest = safe(self.root, name)
                if name in journal['existed']:
                    atomic(dest, safe(self.backup, name, copy=True).read_bytes())
                else:
                    if dest.is_file():
                        dest.unlink()
                    parent = dest.parent  # also when the file was never written: an old file may need the place of its folder
                    while parent in created_dirs and parent.is_dir() and not linked(parent):
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent
            journal['state'] = 'rolled_back'
            atomic(self.folder / 'publication.json', json.dumps(journal).encode())
            raise
        journal['state'] = 'committed'
        atomic(self.folder / 'publication.json', json.dumps(journal).encode())
        for name in changed:  # the diff and the commit of the user compare the project with the working copy
            with contextlib.suppress(OSError, ValueError):  # the change is delivered already; a check may have put a folder there
                source, target = self.delivered(name), safe(self.work, name)
                if source != target and source.is_file():
                    atomic(target, source.read_bytes())
                elif source != target:
                    target.unlink(missing_ok=True)
        return changed
