"""Three preregistered new tasks; independent checks never copied to candidates."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parent
TASKS={
 'holdout-intervals':('intervals.py',
    'def merge_intervals(intervals):\n    raise NotImplementedError\n',
    'Implement merge_intervals(intervals) in intervals.py. Accept a list of integer (start,end) pairs, excluding bools; require start < end. Return a sorted list of tuple pairs merging overlapping AND touching intervals. Do not mutate the input. Empty input returns []. Invalid intervals raise ValueError. Use only the standard library. Write test_authored.py covering normal and invalid inputs and run it.'),
 'holdout-ttl-cache':('cache.py',
    'class TimedLRU:\n    def __init__(self, capacity, ttl, clock):\n        raise NotImplementedError\n',
    'Implement TimedLRU(capacity, ttl, clock) in cache.py. capacity must be a positive integer excluding bool; ttl a positive finite number excluding bool. Invalid capacity or ttl raises ValueError. Inject clock() returning seconds. put(key,value) stores or replaces a value, renews its TTL and marks it most recently used. get(key) returns its value and touches LRU order without renewing TTL, or None if absent/expired. Expiry occurs at age >= ttl. Remove expired keys before capacity eviction; evict least recently used live key. Only the standard library. Write test_authored.py using a fake clock and run it.'),
 'holdout-csv-ledger':('ledger.py',
    'def totals_by_account(text):\n    raise NotImplementedError\n',
    'Implement totals_by_account(text) in ledger.py for CSV text whose exact headers are account,amount. Strip account whitespace; reject empty account, malformed rows, missing/extra columns, and non-finite or invalid Decimal amounts with ValueError. Negative amounts are valid. Sum exact decimal amounts per account, then round each account total once to integer cents using ROUND_HALF_UP. Support quoted CSV and Unicode accounts. Header-only input returns {}. Standard library only. Write test_authored.py and run it.'),
}
CHECKS={
 'holdout-intervals':[
  ('merge_and_input_unchanged','from intervals import merge_intervals as f\na=[(8,10),(1,4),(4,7),(2,3)]\nassert f(a)==[(1,7),(8,10)]\nassert a==[(8,10),(1,4),(4,7),(2,3)]'),
  ('empty_and_negative','from intervals import merge_intervals as f\nassert f([])==[]\nassert f([(-5,-2),(-3,0),(0,4)])==[(-5,4)]'),
  ('validation','from intervals import merge_intervals as f\nfor a in [[(1,1)],[(4,2)],[(True,3)],[(0,2.5)],[(1,)]]:\n try:f(a)\n except ValueError:pass\n else:raise AssertionError(repr(a))')],
 'holdout-ttl-cache':[
  ('expiry_and_touch','from cache import TimedLRU\nt=[0.0];c=TimedLRU(2,10,lambda:t[0]);c.put("a",1);t[0]=9;assert c.get("a")==1\nt[0]=10;assert c.get("a") is None'),
  ('lru_update_and_expired_first','from cache import TimedLRU\nt=[0.0];c=TimedLRU(2,10,lambda:t[0]);c.put("a",1);c.put("b",2);assert c.get("a")==1;c.put("c",3);assert c.get("b") is None\nt[0]=5;c.put("a",4);t[0]=10;c.put("d",5);assert c.get("a")==4 and c.get("c") is None and c.get("d")==5'),
  ('validation','from cache import TimedLRU\nfor capacity,ttl in [(0,2),(True,2),(2,0),(2,float("inf")),(2,True)]:\n try:TimedLRU(capacity,ttl,lambda:0)\n except ValueError:pass\n else:raise AssertionError((capacity,ttl))')],
 'holdout-csv-ledger':[
  ('quoted_unicode_and_rounding','from ledger import totals_by_account as f\nassert f("account,amount\\n A ,0.005\\nA,0.005\\n\\\"Б,В\\\",-1.235\\n")=={"A":1,"Б,В":-124}\nassert f("account,amount\\n")=={}'),
  ('validation','from ledger import totals_by_account as f\nfor text in ["account,amount\\n,1\\n","account,amount\\na,NaN\\n","account,amount\\na,Infinity\\n","account,amount\\na,wat\\n","account,amount\\na,1,2\\n","account,amount\\na\\n","account,value\\na,1\\n"]:\n try:f(text)\n except ValueError:pass\n else:raise AssertionError(text)')],
}

# Publicly state the authored-test format required by the independent scorer.
# This amendment is recorded before any holdout model run, never after outcomes.
# v1.6.2 amendment: explicitly state ValueError for invalid holdout-ttl-cache capacity/ttl
# (matching holdout-intervals and holdout-csv-ledger); v1.6.2+ results are tracked separately from v1.6.1 screening.
TASKS={task:(name,stub,prompt+' Use unittest.TestCase with at least two discovered test methods in test_authored.py.')
       for task,(name,stub,prompt) in TASKS.items()}


def freeze():
    catalog_path=ROOT/'tasks.json';catalog=json.loads(catalog_path.read_text(encoding='utf-8'))
    digests={}
    for task,(name,stub,prompt) in TASKS.items():
        folder=ROOT/'fixtures'/task;folder.mkdir(exist_ok=True)
        for filename,text in {name:stub,'task.md':prompt+'\n','test_authored.py':'# Write and run independent unit tests here.\n'}.items():
            path=folder/filename
            if path.exists() and path.read_text(encoding='utf-8')!=text:raise RuntimeError('Frozen task changed: '+str(path))
            path.write_text(text,encoding='utf-8')
            digests[f'{task}/{filename}']=hashlib.sha256(path.read_bytes()).hexdigest()
        if not any(t['id']==task for t in catalog['tasks']):
            catalog['tasks'].append({'id':task,'category':'protocol-holdout','stack':'python','weight':1,
                'fixture':'fixtures/'+task,'task_file':'task.md',
                'acceptance_command':'{python} -m unittest discover -p test_authored.py -v',
                'acceptance':['independent hidden behavior and authored tests']})
    catalog_path.write_text(json.dumps(catalog,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    manifest=ROOT/'results/swift-protocol-experiment-20261021/frozen-holdout.json';manifest.parent.mkdir(exist_ok=True)
    value={'fixture_sha256':digests,'checks_sha256':hashlib.sha256(json.dumps(CHECKS,sort_keys=True).encode()).hexdigest(),
           'score_source_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
           'repeats':5,'variants':['strict-text','tolerant-text','json-object','json-schema','native'],
           'primary_outcome':'full independent acceptance pass; cases not independent observations'}
    if manifest.exists() and json.loads(manifest.read_text())!=value:raise RuntimeError('Preregistered manifest changed')
    manifest.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def score(task,workspace,output):
    work=Path(workspace);cases=[]
    checks=list(CHECKS[task])+[('authored_tests','import unittest\ns=unittest.defaultTestLoader.discover(".",pattern="test_authored.py")\nassert s.countTestCases()>=2,"At least two authored tests are required"\nassert unittest.TextTestRunner().run(s).wasSuccessful()')]
    for name,code in checks:
        try:
            p=subprocess.run([sys.executable,'-c',code],cwd=work,capture_output=True,text=True,encoding='utf-8',timeout=30)
            cases.append({'name':name,'passed':p.returncode==0,**({'error':(p.stdout+p.stderr)[-2000:]} if p.returncode else {})})
        except subprocess.TimeoutExpired:
            cases.append({'name':name,'passed':False,'error':'Independent check timed out'})
    return {'passed':all(c['passed'] for c in cases),'acceptance':sum(c['passed'] for c in cases)/len(cases),'cases':cases}


if __name__=='__main__':freeze()
