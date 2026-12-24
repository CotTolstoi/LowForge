import os
import unittest
from unittest import mock

from router import checks


class ChildEnvironmentTests(unittest.TestCase):
    def test_secrets_are_removed_and_normal_variables_kept(self):
        env={'PATH':'p','OPENAI_API_KEY':'a','GITHUB_TOKEN':'b','DB_PASSWORD':'c','MY_SECRET':'d',
             'CUSTOM_PROFILE_VAR':'e','SYSTEMROOT':'r'}
        with mock.patch.dict(os.environ,env,clear=True):
            checks.register_secret_env(['custom_profile_var',''])
            try:
                result=checks.child_environment({'CI':'1'})
            finally:
                checks.EXTRA_SECRET_ENV.discard('CUSTOM_PROFILE_VAR')
        self.assertEqual(result,{'PATH':'p','SYSTEMROOT':'r','CI':'1'})


if __name__=='__main__':
    unittest.main()