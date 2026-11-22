"""Build a deterministic source beta from a clean Git checkout; no network."""
import argparse
import hashlib
import json
import re
import subprocess
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args])


def build(output):
    if git('status', '--porcelain', '--untracked-files=all').strip():
        raise RuntimeError('Build requires a clean committed checkout.')
    commit = git('rev-parse', 'HEAD').decode('ascii').strip()
    tracked = git('ls-files', '-z').decode('utf-8').split('\0')
    names = sorted(name for name in tracked if name == 'main.py' or
                   (name.startswith('router/') and name.endswith('.py')) or
                   name.startswith('web/'))
    if not {'main.py', 'router/__init__.py'}.issubset(names):
        raise RuntimeError('Required application files are absent from Git.')
    payload = {}
    for name in names:
        path = ROOT / name
        if path.is_symlink() or any(part.startswith('.') for part in Path(name).parts):
            raise RuntimeError(f'Unsafe package path: {name}')
        # Use committed bytes, independent of checkout line-ending settings.
        payload[name] = git('show', f'{commit}:{name}')
    version = re.search(rb"^VERSION = '([^']+)'$", payload['router/__init__.py'], re.M)
    if not version:
        raise RuntimeError('Cannot read the committed product version.')
    version = version.group(1).decode('ascii')
    payload['START.bat'] = (
        b'@echo off\r\n'
        b'setlocal\r\n'
        b'cd /d "%~dp0"\r\n'
        b'if exist "router\\__pycache__" (\r\n'
        b'  rmdir /s /q "router\\__pycache__"\r\n'
        b'  if exist "router\\__pycache__" (\r\n'
        b'    echo Failed to clear stale Python bytecode cache.\r\n'
        b'    pause\r\n'
        b'    exit /b 1\r\n'
        b'  )\r\n'
        b')\r\n'
        b'python main.py\r\n'
        b'pause\r\n'
    )
    payload['README-BETA.md'] = (
        f'# LowForge {version}\n\nSource build: {commit}\n\n'
        'Requires Python 3.10+ and a configured OpenAI-compatible provider.\n'
        'For updates, stop the old app, extract into a new directory, and copy the old .router-data folder there before first launch.\n'
        'Run START.bat on Windows; it clears stale router bytecode. If you start with python main.py after an in-place overlay, delete router/__pycache__ first.\n'
        'The dashboard is on loopback port 8876. Keep the terminal open.\n'
        'Build/test commands run with your user permissions; use trusted projects.\n'
        'Report failures in English: OS/Python version, build commit, reproduction steps,\n'
        'expected/actual result, stage timings, exit codes and redacted stack traces.\n'
        'Never include credentials, session tokens or private project contents.\n'
    ).encode('utf-8')
    manifest = {'format_version': 1, 'version': version, 'source_commit': commit,
                'package_type': 'source-beta', 'files': {
                    name: hashlib.sha256(data).hexdigest()
                    for name, data in sorted(payload.items())}}
    payload['BUILD-MANIFEST.json'] = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode()
    output.mkdir(parents=True, exist_ok=True)
    target = output / f'LowForge-{version}-{commit[:12]}.zip'
    # Refuse accidental replacement of existing evidence.
    with target.open('xb') as destination:
        with zipfile.ZipFile(destination, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in sorted(payload.items()):
                info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, data)
    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise RuntimeError('Package CRC check failed.')
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix('.zip.sha256').write_text(f'{digest}  {target.name}\n', encoding='ascii')
    print(json.dumps({'path': str(target), 'sha256': digest, 'source_commit': commit,
                      'version': version, 'file_count': len(payload)}))
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    build(parser.parse_args().output.resolve())
