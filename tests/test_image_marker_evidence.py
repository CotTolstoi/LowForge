import json
import unittest
import io
from unittest.mock import MagicMock, patch
from router.telemetry import image_markers, response_fields
from router.providers import request, ProviderError


class ImageEvidenceTests(unittest.TestCase):
    def test_documented_response_image_policy_is_metadata(self):
        for policy in ('enabled','disabled'):
            body={'object':'response','image':{'context_compression':policy}}
            self.assertFalse(image_markers(body)['image_content_detected'])
            self.assertFalse(image_markers({'type':'response.completed','response':body})['image_content_detected'])

    def test_policy_exception_cannot_hide_image_payloads(self):
        fixtures=[
            {'object':'response','image':{'context_compression':'disabled','url':'secret'}},
            {'object':'response','image':{'context_compression':'data:image/png;base64,secret'}},
            {'object':'response','image':{'context_compression':'unknown'}},
            {'image':{'context_compression':'disabled'}},
            {'object':'response','output':[{'image':{'context_compression':'disabled'}}]},
            {'object':'response','image':{'context_compression':'disabled'},'output':[{'type':'output_image'}]},
        ]
        for body in fixtures:
            with self.subTest(body=body):self.assertTrue(image_markers(body)['image_content_detected'])

    def test_image_guard_and_path(self):
        result=response_fields({'output':[{'content':[{'type':'output_image','image_url':'SECRET'}]}]})
        self.assertTrue(result['image_content_detected'])
        self.assertIn({'path':'$.output[].content[].type','rule':'image_type'},result['image_marker_evidence'])
        self.assertNotIn('SECRET',json.dumps(result))

    def test_unknown_keys_and_values_are_private(self):
        result=response_fields({'metadata':{'private-name':'data:image/png;base64,SECRET'}})
        self.assertEqual(result['image_marker_evidence'],[{'path':'$.metadata.*','rule':'image_data_uri'}])
        self.assertNotIn('SECRET',json.dumps(result))
        self.assertNotIn('private-name',json.dumps(result))

    def test_text_has_no_image(self):
        result=response_fields({'output':[{'type':'message','content':[{'type':'output_text','text':'hello'}]}]})
        self.assertFalse(result['image_content_detected'])
        self.assertEqual(result['image_marker_evidence'],[])

    def test_evidence_is_bounded(self):
        self.assertEqual(len(response_fields({'output':[{'image_url':'x'}]*100})['image_marker_evidence']),32)

    def test_flag_api_is_unchanged(self):
        self.assertEqual(image_markers({'type':'input_image'}),{'image_generation_detected':False,'image_content_detected':True})

    def test_provider_retains_evidence_when_guard_rejects_response(self):
        body={'status':'completed','output':[], 'image':{'size':'synthetic-private-value'}}
        response=io.BytesIO(json.dumps(body).encode())
        response.status=200
        response.headers={'Content-Type':'application/json'}
        opener=MagicMock()
        opener.open.return_value=response
        measured={}
        with patch('router.providers.urllib.request.build_opener',return_value=opener):
            with self.assertRaises(ProviderError) as caught:
                request('http://127.0.0.1:1/v1','/responses',body={'model':'fixture'},telemetry=measured)
        self.assertEqual(caught.exception.kind,'unexpected_image')
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(measured['image_marker_evidence'][0]['path'],'$.image')
        self.assertEqual(measured['image_marker_evidence'][0]['shape'],
                         {'kind':'object','fields':[{'name':'size','kind':'str'}]})
        self.assertNotIn('synthetic-private-value',json.dumps(measured))
