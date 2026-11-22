"""Verify benchmark working copies are clean, complete, and fixture-identical."""
import argparse
import json
from pathlib import Path
import sys

try:
    from .prepare import MANIFEST, fixture_digest
except ImportError:
    from prepare import MANIFEST, fixture_digest

TOOLS=('LowForge','OpenCode','Codex')
TASKS={task['id']:task for task in MANIFEST['tasks'] if task.get('task_file') and task.get('acceptance_command')}


def verify(path):
    manifest_path=Path(path).resolve()
    try:
        data=json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError,json.JSONDecodeError) as error:
        raise ValueError('Не вдалося прочитати prepared manifest') from error
    rows=data.get('copies')
    if not isinstance(rows,list):raise ValueError('У manifest немає масиву copies')
    pairs=[]
    root=manifest_path.parent
    for row in rows:
        if not isinstance(row,dict) or row.get('tool') not in TOOLS or row.get('task_id') not in TASKS:
            raise ValueError('Невідомий інструмент або benchmark task')
        pair=(row['tool'],row['task_id'])
        if pair in pairs:raise ValueError('Знайдено дубльовану пару tool/task')
        pairs.append(pair)
        raw_folder=Path(row.get('destination',''))
        if raw_folder.is_symlink():raise ValueError(f'Копія є symlink: {row["task_id"]}')
        folder=raw_folder.resolve()
        if not folder.is_relative_to(root) or not folder.is_dir():
            raise ValueError(f'Копія відсутня або виходить за межі сесії: {row["task_id"]}')
        expected=TASKS[row['task_id']]['fixture']
        fixture=(Path(__file__).resolve().parent/expected).resolve()
        if row.get('fixture_sha256')!=fixture_digest(fixture):
            raise ValueError(f'Початковий fixture змінився: {row["task_id"]}')
        if fixture_digest(folder)!=row['fixture_sha256']:
            raise ValueError(f'Benchmark-копія змінена: {row["tool"]}/{row["task_id"]}')
    expected={(tool,task) for tool in TOOLS for task in TASKS}
    if set(pairs)!=expected:
        missing=sorted(f'{tool}/{task}' for tool,task in expected-set(pairs))
        raise ValueError('Неповний набір benchmark-копій: '+', '.join(missing))
    hashes={task:{row['fixture_sha256'] for row in rows if row['task_id']==task} for task in TASKS}
    if any(len(values)!=1 for values in hashes.values()):raise ValueError('Fixture hash різняться між інструментами')
    return {'suite':data.get('suite'),'prepared_at':data.get('prepared_at'),
            'tools':list(TOOLS),'tasks':sorted(TASKS),'copies':len(rows),
            'fixture_sha256':{task:next(iter(values)) for task,values in hashes.items()}}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest',type=Path)
    args=parser.parse_args(argv)
    try:result=verify(args.manifest)
    except (OSError,ValueError) as error:
        print(f'Invalid prepared benchmark: {error}',file=sys.stderr);return 2
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0


if __name__=='__main__':raise SystemExit(main())
