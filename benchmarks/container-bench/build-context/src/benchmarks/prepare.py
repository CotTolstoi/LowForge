"""Create a pristine, non-overwriting copy of one benchmark fixture."""
import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path

ROOT=Path(__file__).resolve().parent
MANIFEST=json.loads((ROOT/'tasks.json').read_text(encoding='utf-8'))
IGNORED={'__pycache__','.git','node_modules','bin','obj','.pytest_cache'}


def fixture_digest(folder):
    digest=hashlib.sha256()
    for path in sorted(folder.rglob('*')):
        if any(part in IGNORED or part.endswith('.pyc') for part in path.relative_to(folder).parts):continue
        if path.is_symlink():raise ValueError(f'Fixture contains a symlink: {path.name}')
        if not path.is_file():continue
        name=path.relative_to(folder).as_posix().encode('utf-8')
        content=path.read_bytes()
        digest.update(len(name).to_bytes(4,'big'));digest.update(name)
        digest.update(len(content).to_bytes(8,'big'));digest.update(content)
    return digest.hexdigest()


def prepare(task_id,destination):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}',task_id):
        raise ValueError('Некоректний task_id')
    task=next((item for item in MANIFEST['tasks'] if item.get('id')==task_id),None)
    if not task:raise ValueError('Невідома benchmark-задача')
    fixture=(ROOT/task['fixture']).resolve()
    if not fixture.is_relative_to(ROOT.resolve()) or not fixture.is_dir():
        raise ValueError('Fixture відсутній або виходить за межі benchmarks')
    if not task.get('task_file') or not task.get('acceptance_command'):
        raise ValueError('Для задачі ще немає task_file або acceptance_command')
    output=Path(destination).resolve()
    if output.exists():raise FileExistsError(f'Каталог вже існує: {output}')
    digest=fixture_digest(fixture)
    try:shutil.copytree(fixture,output,ignore=shutil.ignore_patterns(*IGNORED,'*.pyc'))
    except Exception:
        if output.exists():shutil.rmtree(output)
        raise
    if fixture_digest(output)!=digest:
        shutil.rmtree(output)
        raise ValueError('Копія fixture не збігається з джерелом')
    return {'task_id':task_id,'destination':str(output),'fixture_sha256':digest,
            'task_file':task['task_file'],'acceptance_command':task['acceptance_command']}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task_id')
    parser.add_argument('destination',type=Path)
    args=parser.parse_args(argv)
    print(json.dumps(prepare(args.task_id,args.destination),ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
