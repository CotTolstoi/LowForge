import copy
import json
from pathlib import Path
import sys
import unittest

from router.providers import ProviderError,json_object
from router.responses import responses_payload,chat_response,phase_metadata


def message(text,phase=None):
    return {'type':'message','role':'assistant','phase':phase,
            'content':[{'type':'output_text','text':text}]}


def response(*items):
    return {'id':'synthetic','model':'fixture','status':'completed','output':list(items),
            'usage':{'input_tokens':9,'output_tokens':4,'total_tokens':13}}


class ResponsesAdapterTests(unittest.TestCase):
    def test_trace_masks_unknown_metadata_values_and_bounds(self):
        raw=response({'type':'PRIVATE_TYPE','phase':'PRIVATE_PHASE','content':[
            {'type':'PRIVATE_PART'}]*100},*[message('{}','final_answer')]*100)
        trace=phase_metadata(raw)
        self.assertEqual(len(trace),32)
        self.assertEqual(len(trace[0]['parts']),16)
        self.assertNotIn('PRIVATE',json.dumps(trace))

    def test_malformed_provider_shapes_fail_closed_without_parser_crash(self):
        malformed=[{'type':'response.completed','response':['bad']},
            {'status':'completed','output':{},'usage':{}},
            {**response(message('{}')),'usage':['bad']},
            {**response(message('{}')),'incomplete_details':['bad']},
            response({'type':'message','role':'assistant','content':'bad'}),
            response({'type':'message','role':'assistant','content':[None]})]
        for value in malformed:
            with self.subTest(value=value):
                phase_metadata(value)
                with self.assertRaises(ProviderError) as caught:chat_response(value)
                self.assertEqual(caught.exception.kind,'response_format')
                self.assertFalse(caught.exception.retryable)

    def test_mapping_preserves_all_input_and_budgets(self):
        body={'model':'gpt-6-luna','messages':[{'role':'system','content':'Exact contract'},
            {'role':'user','content':'Full source and constraints'}],'max_tokens':32768,
            'reasoning_effort':'low','stream':False,'response_format':{'type':'json_schema',
            'json_schema':{'name':'actions','strict':True,'schema':{'type':'object'}}}}
        before=copy.deepcopy(body);mapped=responses_payload(body)
        self.assertEqual(mapped['input'],body['messages'])
        self.assertEqual(mapped['max_output_tokens'],32768)
        self.assertEqual(mapped['model'],'gpt-6-luna')
        self.assertEqual(mapped['reasoning'],{'effort':'low'})
        self.assertIs(mapped['store'],False)
        self.assertEqual(mapped['text']['format']['schema'],body['response_format']['json_schema']['schema'])
        self.assertEqual(body,before)

    def test_marked_commentary_is_not_combined_with_final_action(self):
        draft='{"summary":"Inspect","actions":[]}'
        final='{"summary":"Finish","actions":[],"finish":true}'
        raw=response(message(draft,'commentary'),message(final,'final_answer'))
        with self.assertRaises(ValueError):json_object(draft+final)
        selected=chat_response(raw)['choices'][0]['message']['content']
        self.assertEqual(selected,final)
        self.assertTrue(json_object(selected)['finish'])

    def test_unphased_single_message_remains_compatible(self):
        value=chat_response(response(message('{"ok":true}')))
        self.assertEqual(json_object(value['choices'][0]['message']['content']),{'ok':True})
        self.assertEqual(value['usage']['prompt_tokens'],9)

    def test_ambiguous_unphased_messages_are_not_guessed(self):
        with self.assertRaises(ProviderError) as caught:
            chat_response(response(message('{"a":1}'),message('{"b":2}')))
        self.assertEqual(caught.exception.kind,'ambiguous_response')
        self.assertFalse(caught.exception.retryable)

    def test_two_final_json_values_are_still_rejected_by_strict_decoder(self):
        selected=chat_response(response(message('{"a":1}','final_answer'),
                                        message('{"b":2}','final_answer')))
        with self.assertRaises(ValueError):json_object(selected['choices'][0]['message']['content'])

    def test_refusal_in_any_phase_is_terminal(self):
        refusal={'type':'message','role':'assistant','phase':'commentary',
                 'content':[{'type':'refusal','refusal':'synthetic refusal'}]}
        with self.assertRaises(ProviderError) as caught:
            chat_response(response(refusal,message('{"ok":true}','final_answer')))
        self.assertEqual(caught.exception.kind,'refusal')
        self.assertFalse(caught.exception.retryable)

    def test_invalid_prompt_is_not_reinterpreted_as_output(self):
        raw={'status':'failed','error':{'code':'invalid_prompt','message':'synthetic rejection'}}
        with self.assertRaises(ProviderError) as caught:chat_response(raw)
        self.assertEqual(caught.exception.kind,'invalid_prompt')
        self.assertFalse(caught.exception.retryable)

    def test_only_commentary_is_not_a_final_answer(self):
        with self.assertRaises(ProviderError):chat_response(response(message('still working','commentary')))

    def test_unexpected_tools_are_not_executed_or_ignored(self):
        with self.assertRaises(ProviderError):chat_response(response({'type':'function_call','name':'unexpected'}))

    def test_unmarked_assistant_history_is_rejected(self):
        with self.assertRaises(ProviderError):responses_payload({'model':'fixture','max_tokens':32,
            'messages':[{'role':'assistant','content':'partial output'}]})

    def test_streaming_is_not_silently_converted(self):
        with self.assertRaises(ProviderError):responses_payload({'model':'fixture','max_tokens':32,
            'stream':True,'messages':[{'role':'user','content':'hello'}]})

    def test_trace_has_shapes_and_hashes_without_output_text(self):
        text='synthetic private content'
        trace=phase_metadata(response(message(text,'final_answer')))
        self.assertEqual(trace[0]['phase'],'final_answer')
        self.assertEqual(trace[0]['parts'][0]['bytes'],len(text))
        self.assertNotIn(text,json.dumps(trace))


if __name__=='__main__':unittest.main()
