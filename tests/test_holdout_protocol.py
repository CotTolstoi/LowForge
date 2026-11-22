import tempfile
import unittest
from pathlib import Path

from benchmarks.holdout_protocol_20261021 import TASKS,score


REFERENCES={
 'holdout-intervals':'''def merge_intervals(intervals):
    for pair in intervals:
        if len(pair)!=2 or any(type(v)is not int for v in pair) or pair[0]>=pair[1]:raise ValueError()
    out=[]
    for start,end in sorted(intervals):
        if out and start<=out[-1][1]:out[-1]=(out[-1][0],max(out[-1][1],end))
        else:out.append((start,end))
    return out
''',
 'holdout-ttl-cache':'''from collections import OrderedDict
import math
class TimedLRU:
    def __init__(self,capacity,ttl,clock):
        if type(capacity)is not int or capacity<=0 or type(ttl)not in (int,float) or ttl<=0 or not math.isfinite(ttl):raise ValueError()
        self.capacity,self.ttl,self.clock=capacity,ttl,clock
        self.data=OrderedDict()
    def get(self,key):
        if key not in self.data:return None
        value,expires=self.data[key]
        if self.clock()>=expires:del self.data[key];return None
        self.data.move_to_end(key)
        return value
    def put(self,key,value):
        now=self.clock()
        for old in list(self.data):
            if now>=self.data[old][1]:del self.data[old]
        self.data[key]=(value,now+self.ttl)
        self.data.move_to_end(key)
        while len(self.data)>self.capacity:self.data.popitem(last=False)
''',
 'holdout-csv-ledger':'''import csv,io
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP
def totals_by_account(text):
    reader=csv.DictReader(io.StringIO(text))
    if reader.fieldnames!=['account','amount']:raise ValueError()
    totals={}
    for row in reader:
        if set(row)!=set(reader.fieldnames) or any(v is None for v in row.values()):raise ValueError()
        account=row['account'].strip()
        if not account:raise ValueError()
        try:amount=Decimal(row['amount'])
        except InvalidOperation:raise ValueError()
        if not amount.is_finite():raise ValueError()
        totals[account]=totals.get(account,Decimal(0))+amount
    return {k:int((v*100).quantize(Decimal(1),rounding=ROUND_HALF_UP)) for k,v in totals.items()}
''',
}


class HoldoutOracleTests(unittest.TestCase):
    def test_reference_solutions_pass_independent_checks(self):
        for task,code in REFERENCES.items():
            with self.subTest(task=task),tempfile.TemporaryDirectory() as directory:
                path=Path(directory)
                (path/TASKS[task][0]).write_text(code,encoding='utf-8')
                (path/'test_authored.py').write_text('import unittest\nclass Checks(unittest.TestCase):\n def test_one(self):self.assertEqual(1+1,2)\n def test_two(self):self.assertEqual(2*2,4)\n',encoding='utf-8')
                result=score(task,path,path)
                self.assertTrue(result['passed'],result)

    def test_unimplemented_candidates_fail_and_no_authored_tests_do_not_pass(self):
        for task,(name,stub,prompt) in TASKS.items():
            with self.subTest(task=task),tempfile.TemporaryDirectory() as directory:
                path=Path(directory);(path/name).write_text(stub,encoding='utf-8')
                result=score(task,path,path)
                self.assertFalse(result['passed'])
                self.assertFalse(next(c for c in result['cases'] if c['name']=='authored_tests')['passed'])


if __name__=='__main__':unittest.main()
