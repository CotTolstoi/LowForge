"""Combine agent-run telemetry and independent acceptance into result-template schema."""
import argparse
import ctypes
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import platform
import sys


def _system_cpu_name():
    name=platform.processor().strip() or platform.machine().strip() or 'unknown'
    logical= os.cpu_count()
    return f'{name} ({logical} logical cores)' if logical else name


def _system_ram_gb():
    """Detect installed physical RAM using only the Python standard library."""
    try:
        if os.name=='nt':
            class MemoryStatus(ctypes.Structure):
                _fields_=[('length',ctypes.c_uint32),('memory_load',ctypes.c_uint32),
                          ('total_phys',ctypes.c_uint64),('avail_phys',ctypes.c_uint64),
                          ('total_page_file',ctypes.c_uint64),('avail_page_file',ctypes.c_uint64),
                          ('total_virtual',ctypes.c_uint64),('avail_virtual',ctypes.c_uint64),
                          ('avail_extended_virtual',ctypes.c_uint64)]
            status=MemoryStatus()
            status.length=ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.total_phys/(1024**3),2)
        elif hasattr(os,'sysconf'):
            pages=os.sysconf('SC_PHYS_PAGES')
            page_size=os.sysconf('SC_PAGE_SIZE')
            if pages>0 and page_size>0:
                return round(pages*page_size/(1024**3),2)
    except (AttributeError,OSError,ValueError):
        pass
    return None


def record(run_path,acceptance_path,output,cpu='',ram_gb=None,network='enabled for configured model inference'):
    run=json.loads(Path(run_path).read_text(encoding='utf-8'))
    acceptance=json.loads(Path(acceptance_path).read_text(encoding='utf-8'))
    if run.get('task_id')!=acceptance.get('task_id'):
        raise ValueError('run and acceptance task IDs do not match')
    if acceptance.get('status') not in ('complete','failed','timeout'):
        raise ValueError('acceptance result has an invalid status')
    hardware_observed_at=datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')
    run_complete=run.get('status')=='complete'
    task={'task_id':run['task_id'],'fixture_sha256':acceptance['fixture_sha256'],
          'status':acceptance['status'] if run_complete else ('timeout' if run.get('status')=='timeout' else 'failed'),
          'passed':bool(acceptance['passed'] and run_complete),
          'run_status':run.get('status'),'acceptance_passed':acceptance['passed'],
          'tests_unchanged':acceptance.get('tests_unchanged'),
          'duration_seconds':run.get('duration_seconds'),'attempts':1,
          'input_tokens':run.get('input_tokens'),'cached_input_tokens':run.get('cached_input_tokens'),
          'output_tokens':run.get('output_tokens'),
          'human_repairs':0,'regressions':None,
          'notes':f"Runner status {run.get('status')}; independent acceptance exit code {acceptance.get('exit_code')}; tests unchanged={acceptance.get('tests_unchanged')}. Configuration hash covers explicit runner flags; full user CLI configuration was not collected.",
          'raw_log':('raw/'+Path(run.get('raw_log','')).name if run.get('raw_log') else '')}
    data={'schema_version':1,'suite':'lowforge-coding-baseline-v1','benchmark_revision':'v1',
          'tool':run['tool'],'tool_version':run['tool_version'],'model':run['model'],
          'model_version':run['model'],'environment':{
              'os':platform.system()+' '+platform.release(),'cpu':cpu or _system_cpu_name(),
              'ram_gb':ram_gb if ram_gb is not None else _system_ram_gb(),'network':network,
              'hardware_metadata_observed_at':hardware_observed_at,
              'runtime_versions':{'python':platform.python_version()}},
          'budget':{'timeout_seconds':run.get('timeout_seconds'),
                    'timeout_scope':run.get('timeout_scope'),
                    'max_input_tokens':run.get('max_input_tokens'),
                    'max_output_tokens':run.get('max_output_tokens'),
                    'max_model_requests':run.get('max_model_requests'),
                    'max_tool_calls':run.get('max_tool_calls'),
                    'max_steps':run.get('max_steps')},
          'configuration_sha256':run['configuration_sha256'],
          'started_at':run.get('started_at') or datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z'),
          'tasks':[task]}
    if 'model_settings' in run:data['model_settings']=run['model_settings']
    Path(output).write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return data


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path);parser.add_argument('acceptance',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--cpu',default='');parser.add_argument('--ram-gb',type=float)
    args=parser.parse_args(argv)
    try:data=record(args.run,args.acceptance,args.output,args.cpu,args.ram_gb)
    except (OSError,KeyError,ValueError,json.JSONDecodeError) as error:
        print(f'Cannot record benchmark result: {error}',file=sys.stderr);return 2
    print(json.dumps({'tool':data['tool'],'task_id':data['tasks'][0]['task_id'],
                      'passed':data['tasks'][0]['passed'],'output':args.output.name},ensure_ascii=False))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
