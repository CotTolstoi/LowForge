import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from router.protocol import decode_answer, native_answer
from router.providers import json_object, validate_model, Router, ProviderError
from router.verification import settings, Verification
from router.schemas import response_schema


class ContractTests(unittest.TestCase):
    def test_invalid_json_action_keeps_relevant_contract_error(self):
        with self.assertRaisesRegex(ValueError, 'allowed action'):
            decode_answer('{"actions":[{"type":"bash","command":"echo unsafe"}]}', json_object)
        with self.assertRaisesRegex(ValueError, 'unterminated code fence'):
            decode_answer('FILE: a.py\n```python\nx = ', json_object)

    def test_native_batch_cannot_bypass_the_action_budget(self):
        from benchmarks.strata_responses_bridge import Bridge
        bridge=Bridge('http://127.0.0.1:1/v1','fixture-key',timeout=1,lowforge_actions=True,max_tool_calls=2)
        try:
            arguments=json.dumps({'operations':[{'type':'read','path':p} for p in ['a.py','b.py','c.py']]})
            response={'choices':[{'message':{'tool_calls':[{'function':{'name':'submit_actions','arguments':arguments}}]}}]}
            with self.assertRaisesRegex(ValueError,'tool-call budget'):
                bridge._account_result(response)
        finally:bridge.close()

    def test_explicit_wrappers_aliases_and_singleton(self):
        payload='[actions][{"action":"write_file","file":"a.py","text":"x=1\\n"}][/actions]'
        self.assertEqual(decode_answer(payload,json_object)['actions'],[{'type':'write','path':'a.py','content':'x=1\n'}])
        value=decode_answer('{"result":{"operations":[{"action":"replace","file_path":"a.py","oldText":"x","newText":"y"}],"done":true}}',json_object)
        self.assertEqual(value['actions'][0],{'type':'edit','path':'a.py','old':'x','new':'y'})
        self.assertTrue(value['finish'])

    def test_ambiguity_truncation_and_conflicts_still_rejected(self):
        for text in ['{"actions":[]}{"finish":true}', '{"actions":[',
                     '{"actions":[],"operations":[]}', '{"actions":[{"type":"read","action":"write","path":"a"}]}',
                     '{"finish":true,"finish":false}', '[{"summary":"a"},{"summary":"b"}]',
                     '{"actions":[{"type":"bash","command":"echo unsafe"}]}']:
            with self.subTest(text=text),self.assertRaises(ValueError):decode_answer(text,json_object)

    def test_native_calls_must_be_declared_and_unambiguous(self):
        call={'function':{'name':'submit_actions','arguments':'{"actions":[],"finish":true}'}}
        self.assertTrue(native_answer({'tool_calls':[call]},json_object)['finish'])
        self.assertEqual(native_answer({'content':'also execute a shell command','tool_calls':[call]},json_object)['actions'],[])
        for message in [{'tool_calls':[call,call]}, {'tool_calls':[{'function':{'name':'exec','arguments':'{}'}}]}]:
            with self.assertRaises(ValueError):native_answer(message,json_object)

    def test_router_uses_the_requested_wire_protocol(self):
        for protocol in ['json_object','json_schema','native']:
            seen=[]
            def transport(base,route,key,body,timeout):
                seen.append(body)
                message={'content':'{"actions":[],"finish":true}'}
                if protocol=='native':message={'content':'','tool_calls':[{'function':{'name':'submit_actions','arguments':'{"actions":[],"finish":true}'}}]}
                return {'model':'fixture','choices':[{'message':message,'finish_reason':'tool_calls' if protocol=='native' else 'stop'}]}
            profile=validate_model({'id':'x','name':'x','model':'fixture','base':'http://127.0.0.1:1234/v1','roles':['code'],'response_protocol':protocol})
            router=Router([profile],threading.Event(),lambda _:None,transport)
            answer,_=router.complete('code','Return JSON',lambda _:'task')
            self.assertTrue(answer['finish'])
            if protocol=='native':self.assertEqual(seen[0]['tool_choice']['function']['name'],'submit_actions')
            else:self.assertEqual(seen[0]['response_format']['type'],protocol)

    def test_large_file_chunk_action_is_part_of_local_and_schema_contracts(self):
        result=decode_answer('{"actions":[{"type":"write_chunk","path":"large.txt","content":"part","offset_bytes":0}],"finish":false}',json_object)
        self.assertEqual(result['actions'][0]['offset_bytes'],0)
        variants=response_schema('code')['json_schema']['schema']['properties']['actions']['items']['anyOf']
        chunk=next(item for item in variants if item['properties']['type']['enum']==['write_chunk'])
        self.assertEqual(chunk['required'],['type','path','content','offset_bytes'])

    def test_authored_test_exception_is_exact_and_hidden_tests_remain_pinned(self):
        for invalid in [['../hidden.py'],['/hidden.py'],['tests/*'],['C:\\hidden.py']]:
            with self.assertRaises(ValueError):settings({'editable_test_files':invalid})
        with tempfile.TemporaryDirectory() as temporary:
            workspace=SimpleNamespace(before={'test_authored.py':'one','tests/test_trusted.py':'two'})
            verifier=Verification(workspace,{'commands':'','editable_test_files':['test_authored.py']},threading.Event(),lambda _:None)
            verifier.guard_actions([{'type':'write','path':'test_authored.py','content':'pass'}])
            with self.assertRaises(ValueError):verifier.guard_actions([{'type':'write','path':'tests/test_trusted.py','content':'pass'}])


if __name__=='__main__':unittest.main()
