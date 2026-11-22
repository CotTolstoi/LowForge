import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import patch
from tests.test_router import Base,completion
from router.engine import Engine
from router.providers import Router
from benchmarks.run_lowforge import run


class BenchmarkProtocolMetadataTests(Base):
    def test_export_matches_wire_route_profile_and_sandbox_and_hashes_protocol(self):
        self.write('task.md','Set value to 1 without changing tests.\n')
        self.write('tests/test_value.py','import unittest,app\nclass Values(unittest.TestCase):\n'
                   '    def test_value(self):self.assertEqual(app.value,1)\n')
        hashes=[]
        for protocol in ('chat_completions','responses'):
            with self.subTest(protocol=protocol):
                self.write('app.py','value = 0\n')
                observed=[];sandboxes=[]
                answer={'summary':'Set value','actions':[{'type':'edit','path':'app.py','old':'value = 0','new':'value = 1'}],
                        'verify':True,'finish':True}
                def transport(base,route,key,body,timeout):
                    observed.append(base.rstrip('/')+route)
                    if route=='/responses':
                        return {'object':'response','status':'completed','output':[
                            {'type':'message','role':'assistant','phase':'final_answer',
                             'content':[{'type':'output_text','text':json.dumps(answer)}]}]}
                    return completion(answer)
                def checker(root,commands,timeout,stop,log,**kwargs):
                    sandboxes.append(kwargs.get('sandbox'))
                    return True,'Ran 1 test\nOK\n'
                def factory(store,**kwargs):
                    return Engine(store,lambda models,stop,log,keys:Router(models,stop,log,transport),checker=checker,**kwargs)
                real_run=subprocess.run;real_which=shutil.which
                def process(args,*positional,**kwargs):
                    if args[0]=='fixture-docker':return SimpleNamespace(returncode=0,stdout='fixture-version',stderr='')
                    return real_run(args,*positional,**kwargs)
                with patch('benchmarks.run_lowforge.Engine',factory), \
                        patch('router.verification.run_checks',checker), \
                        patch('router.engine.shutil.which',side_effect=lambda cmd,*a,**kw:'fixture-docker' if cmd=='docker' else real_which(cmd,*a,**kw)), \
                        patch('router.engine.subprocess.run',side_effect=process):
                    result=run('py-bugfix',self.root,'http://127.0.0.1:1','fixture',
                        max_calls=1,max_steps=1,planner=False,fast_path=True,sandbox_image='fixture-scorer',
                        model_options={'api_protocol':protocol,'stream':False})
                hashes.append(result['configuration_sha256'])
                self.assertEqual(result['status'],'complete',result.get('output_tail'))
                self.assertEqual(len(observed),1)
                self.assertEqual(result['endpoint'],observed[0])
                self.assertEqual(result.get('api_protocol'),protocol)
                self.assertEqual(result.get('command_sandbox'),'docker')
                self.assertEqual(result.get('sandbox_image'),'fixture-scorer')
                self.assertIs(result.get('sandbox_network'),False)
                self.assertTrue(any(s and s.get('backend')=='docker' for s in sandboxes))
        self.assertEqual(len(hashes),2)
        self.assertNotEqual(hashes[0],hashes[1])
