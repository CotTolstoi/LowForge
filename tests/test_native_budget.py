import unittest
from benchmarks.run_extended import native_content_estimate


class CharacterEncoder:
    def encode(self,value,**kwargs):return list(value)


class NativeBudgetTests(unittest.TestCase):
    def test_client_metadata_does_not_consume_model_context(self):
        body={'input':[{'type':'message','role':'user','content':[{'type':'input_text','text':'hello'}]}]}
        expected=native_content_estimate(body,CharacterEncoder())
        body['client_metadata']={'trace':'x'*100000}
        self.assertEqual(native_content_estimate(body,CharacterEncoder()),expected)

    def test_source_escaping_is_not_counted_twice_as_http_json(self):
        source='print("quoted")\n'*100
        body={'input':[{'type':'message','role':'user','content':[{'type':'input_text','text':source}]}]}
        self.assertEqual(native_content_estimate(body,CharacterEncoder()),len(source)+12)
