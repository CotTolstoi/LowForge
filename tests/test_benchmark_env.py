import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.run_extended import environment
from benchmarks.safe_environment import environment as shared_environment


class BenchmarkEnvironmentTests(unittest.TestCase):
    def test_uses_private_runtime_paths_and_drops_host_credentials(self):
        host_env={
            'PATH':os.environ.get('PATH',''),
            'SYSTEMROOT':os.environ.get('SYSTEMROOT','C:\\Windows'),
            'LOWFORGE_STRATA_KEY':'do-not-copy',
            'OPENAI_API_KEY':'do-not-copy',
            'HTTPS_PROXY':'http://proxy.invalid',
            'CODEX_HOME':'C:\\Users\\someone\\.codex',
            'APPDATA':'C:\\Users\\someone\\AppData\\Roaming',
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,host_env,clear=True):
            home=Path(directory)/'agent-home'
            result=environment(home)
            self.assertNotIn('LOWFORGE_STRATA_KEY',result)
            self.assertNotIn('OPENAI_API_KEY',result)
            self.assertNotIn('HTTPS_PROXY',result)
            self.assertEqual(result['CODEX_HOME'],str(home/'codex'))
            self.assertEqual(result['APPDATA'],str(home/'appdata'/'roaming'))
            self.assertEqual(result['TEMP'],str(home/'temp'))
            self.assertEqual(result['TMP'],str(home/'temp'))
            self.assertTrue((home/'codex').is_dir())
            self.assertTrue((home/'temp').is_dir())

    def test_shared_agent_subprocess_environment_is_allowlisted(self):
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{
                'LOWFORGE_STRATA_KEY':'parent-secret','OPENAI_API_KEY':'parent-provider-key',
                'APPDATA':'C:/Users/example/AppData/Roaming','HTTP_PROXY':'http://proxy.invalid'}):
            env=shared_environment(directory,credentials={'OPENAI_API_KEY':'temporary-bridge-key'})
            self.assertEqual(env['OPENAI_API_KEY'],'temporary-bridge-key')
            self.assertNotIn('LOWFORGE_STRATA_KEY',env)
            self.assertNotIn('HTTP_PROXY',env)
            self.assertNotEqual(env['APPDATA'],'C:/Users/example/AppData/Roaming')
            self.assertEqual(Path(env['USERPROFILE']).resolve(),Path(directory).resolve())


if __name__=='__main__':
    unittest.main()
