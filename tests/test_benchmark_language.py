import json
import unittest
from benchmarks.english_context import localize_request


class LanguageTests(unittest.TestCase):
    def test_localizes_host_metadata_and_preserves_ukrainian_goal_and_source(self):
        payload={'goal':'Додайте функцію','observations':{'app.py':'title = "немає"',
            'search/1':'Пошук не знайшов відповідних рядків.'},
            'source_git_status':'Проєкт не є Git-репозиторієм.',
            'feedback':'Action failed: Зміна початкового тесту заборонена: test_names.py. Додайте окремий тест або вимкніть захист у налаштуваннях.',
            'verification':{'fast':{'status':'failed','current':True,
                'label':'Структура і синтаксис',
                'report':'Не знайдено жодного тесту; це не успішна перевірка.'}}}
        request={'messages':[{'role':'system','content':'English instructions'},
            {'role':'user','content':json.dumps(payload,ensure_ascii=False)}]}
        result=localize_request(request)
        content=json.loads(result['messages'][1]['content'])
        self.assertEqual(content['goal'],payload['goal'])
        self.assertEqual(content['observations']['app.py'],payload['observations']['app.py'])
        self.assertEqual(content['source_git_status'],'The project is not a Git repository.')
        self.assertEqual(content['observations']['search/1'],'Search found no matching lines.')
        self.assertEqual(content['verification']['fast']['status'],'failed')
        self.assertTrue(content['verification']['fast']['current'])
        self.assertEqual(content['verification']['fast']['label'],'Structure and syntax')
        self.assertNotIn('Зміна',content['feedback'])
        self.assertEqual(json.loads(request['messages'][1]['content']),payload)

    def test_does_not_translate_normal_chat_or_other_harnesses(self):
        body={'model':'swift-iq2_xs','messages':[{'role':'user','content':'Додайте функцію'}]}
        self.assertEqual(localize_request(body),body)
