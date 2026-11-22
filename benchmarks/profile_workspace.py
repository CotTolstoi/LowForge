"""Profile LowForge workspace setup, index reuse and search on synthetic repos."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import tempfile
import time
import sys

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from router.workspace import Workspace


def profile_case(parent,name,count):
    project=parent/(name+'-project');project.mkdir()
    source='''import json\n\ndef process_item(value):\n    """Normalize item and produce stable output."""\n    return json.dumps({"value": value}, sort_keys=True)\n\n'''
    for number in range(count):
        (project/f'module_{number:05}.py').write_text(source+f'VALUE_{number} = {number}\n',encoding='utf-8')
    size=sum(path.stat().st_size for path in project.rglob('*') if path.is_file())
    started=time.perf_counter();workspace=Workspace(project,parent/(name+'-run'));copy_seconds=time.perf_counter()-started
    started=time.perf_counter();index=workspace.index();index_seconds=time.perf_counter()-started
    started=time.perf_counter();cached=workspace.index();cached_index_seconds=time.perf_counter()-started
    started=time.perf_counter();matches=workspace.search('process_item',limit=10);search_seconds=time.perf_counter()-started
    if index!=cached or not matches:
        raise RuntimeError('Index/cache/search profile did not return stable results')
    return {'case':name,'files':count,'source_bytes':size,'copy_seconds':round(copy_seconds,4),
            'index_seconds':round(index_seconds,4),'cached_index_seconds':round(cached_index_seconds,4),
            'search_seconds':round(search_seconds,4),'index_chars':len(index),'search_result_chars':len(matches)}


def profile(small_files=24,large_files=1200):
    if type(small_files) is not int or not 1<=small_files<=500:
        raise ValueError('small_files must be 1..500')
    if type(large_files) is not int or not small_files<large_files<=5000:
        raise ValueError('large_files must be greater than small_files and at most 5000')
    temp_root=ROOT/'.test-temp';temp_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='workspace-profile-',dir=temp_root) as temp:
        parent=Path(temp)
        return {'schema_version':1,'generated_at':datetime.now(timezone.utc).isoformat(),
                'environment':{'os':platform.platform(),'python':platform.python_version(),
                               'cpu_count':__import__('os').cpu_count()},
                'method':'synthetic Python files; timings are diagnostic, not a cross-machine score',
                'cases':[profile_case(parent,'small',small_files),profile_case(parent,'large',large_files)]}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--small-files',type=int,default=24)
    parser.add_argument('--large-files',type=int,default=1200)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args(argv)
    result=profile(args.small_files,args.large_files)
    rendered=json.dumps(result,ensure_ascii=False,indent=2)+'\n'
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(rendered,encoding='utf-8')
    print(rendered,end='')


if __name__=='__main__':
    main()
