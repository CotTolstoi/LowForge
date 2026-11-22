from router.engine import code_prompt
from router.workspace import Workspace
from tests.test_router import Base


class EditRecoveryFeedbackTests(Base):
    def test_zero_and_duplicate_matches_report_count_without_partial_writes(self):
        self.write('app.py','x=1\nx=1\n')
        work=Workspace(self.root,self.base/'work')
        for old,count in (('missing',0),('x=1',2)):
            with self.subTest(count=count),self.assertRaisesRegex(ValueError,f'matches={count}'):
                work.apply([{'type':'write','path':'other.py','content':'changed'},
                            {'type':'edit','path':'app.py','old':old,'new':'x=2'}])
            self.assertEqual(work.text('app.py'),'x=1\nx=1\n')
            self.assertFalse((work.work/'other.py').exists())

    def test_prompt_requests_missing_specification_instead_of_inventing_failed_read(self):
        prompt=code_prompt({})
        self.assertIn('Use read(path) for missing specs/data',prompt)
        self.assertIn('absent observations are not failed reads',prompt)
