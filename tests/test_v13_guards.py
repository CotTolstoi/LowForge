import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from router.checks import sandbox_command
from router.engine import allow_final_verification_repair, mark_unverified_completion
from router.verification import Verification, identifiers_from_goal, settings
from router.workspace import Workspace, atomic


def temporary_directory():
    if os.name == 'nt':
        return tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
    return tempfile.TemporaryDirectory()


class AtomicPermissionTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'POSIX umask modes are not Windows ACLs')
    def test_new_file_mode_uses_process_umask(self):
        for mask, expected in ((0o022, 0o644), (0o077, 0o600)):
            with self.subTest(mask=oct(mask)), temporary_directory() as folder:
                code = (
                    'import os,stat,sys; from pathlib import Path; '
                    'from router.workspace import atomic; '
                    f'os.umask({mask}); p=Path(sys.argv[1]); atomic(p,b"data"); '
                    'print(oct(stat.S_IMODE(p.stat().st_mode)))'
                )
                result = subprocess.run([sys.executable, '-c', code, str(Path(folder) / 'new.txt')],
                                        capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1],
                                        check=True)
                self.assertEqual(int(result.stdout.strip(), 8), expected)

    @unittest.skipIf(os.name == 'nt', 'POSIX fchmod is not Windows ACL handling')
    def test_new_file_explicitly_reapplies_kernel_umask_mode(self):
        with temporary_directory() as folder:
            path = Path(folder) / 'created.txt'
            real_fchmod = os.fchmod
            with mock.patch('router.workspace.os.fchmod', wraps=real_fchmod) as fchmod:
                atomic(path, b'data')
            fchmod.assert_called_once()
            self.assertEqual(fchmod.call_args.args[1], stat.S_IMODE(path.stat().st_mode))

    @unittest.skipIf(os.name == 'nt', 'Windows chmod does not preserve full POSIX mode bits')
    def test_replacement_preserves_existing_mode(self):
        with temporary_directory() as folder:
            target = Path(folder) / 'existing.txt'
            target.write_bytes(b'old')
            target.chmod(0o640)
            atomic(target, b'new')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
            self.assertEqual(target.read_bytes(), b'new')

    @unittest.skipUnless(os.name == 'nt', 'Windows ACL check')
    def test_new_file_is_writable_and_replacement_preserves_acl(self):
        if not shutil.which('icacls'):
            self.skipTest('icacls is unavailable')
        with temporary_directory() as folder:
            target=Path(folder)/'acl.txt'
            atomic(target,b'first')
            self.assertTrue(os.access(target,os.W_OK))
            before=subprocess.run(['icacls',str(target)],capture_output=True,text=True,check=True).stdout
            atomic(target,b'second')
            after=subprocess.run(['icacls',str(target)],capture_output=True,text=True,check=True).stdout
            self.assertEqual(before,after)
            self.assertTrue(os.access(target,os.W_OK))

    def test_replace_failure_cleans_temporary_file(self):
        with temporary_directory() as folder:
            target = Path(folder) / 'file.txt'
            with mock.patch('router.workspace.os.replace', side_effect=OSError('forced failure')):
                with self.assertRaises(OSError):
                    atomic(target, b'data')
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_symlink_target_is_rejected(self):
        with temporary_directory() as folder:
            target = Path(folder) / 'link.txt'
            original = Path(folder) / 'original.txt'
            original.write_text('keep', encoding='utf-8')
            try:
                target.symlink_to(original)
            except (OSError, NotImplementedError):
                self.skipTest('symlink creation is unavailable')
            with self.assertRaises(ValueError):
                atomic(target, b'overwrite')
            self.assertEqual(original.read_text(encoding='utf-8'), 'keep')

    def test_external_test_mount_is_read_only_and_remapped(self):
        with temporary_directory() as folder:
            base=Path(folder);root=base/'project';root.mkdir()
            test_file=base/'generated.py';test_file.write_text('pass\n',encoding='utf-8')
            args=sandbox_command(root,['{python}',str(test_file)],'check-image',False,
                                 [{'source':str(test_file),'target':'/verification/test_generated.py','readonly':True}])
            self.assertIn('/verification/test_generated.py',args)
            mounts=[args[i+1] for i,value in enumerate(args[:-1]) if value=='--mount']
            self.assertIn(f'source={root.resolve()},target=/workspace',mounts[0])
            self.assertTrue(any('/verification/test_generated.py,readonly' in value for value in mounts))


class ExplicitIdentifierTests(unittest.TestCase):
    def test_data_fields_are_not_python_symbols_and_existing_tests_are_resolved(self):
        goal = ('Each revision has `id`, `title`, and `created_at`. '
                'The frozen acceptance tests, including `test_history.py`, must pass.')
        self.assertEqual(identifiers_from_goal(goal, ['tests/test_history.py']), [
            {'kind': 'file', 'path': 'tests/test_history.py'},
        ])
        self.assertEqual(identifiers_from_goal(goal, ['a/test_history.py', 'b/test_history.py']), [])

    def test_shortened_paths_and_files_written_at_run_time_are_not_required_in_the_project_root(self):
        files = ['pkg/db/models.py', 'a/utils.py', 'b/utils.py', 'pkg/settings.json']
        goal = ('Fix `models.py` and `db/models.py`, move code to `utils.py`, keep `settings.json`. Add `pkg/new.py` and `tool.py`. '
                'The cache is stored in `cache.json` and `out/report.yaml`.')
        self.assertEqual([item['path'] for item in identifiers_from_goal(goal, files)],
                         ['pkg/db/models.py', 'pkg/settings.json', 'pkg/new.py', 'tool.py'])

    def test_only_inline_marked_tokens_are_required(self):
        goal = ('Rename def incidental() and class ContextOnly. '
                'Keep `public_api` and `src/module.py`.\n'
                '```python\n def example_only(): pass\n```')
        self.assertEqual(identifiers_from_goal(goal), [
            {'kind': 'identifier', 'name': 'public_api'},
            {'kind': 'file', 'path': 'src/module.py'},
        ])

    def test_ast_blocks_only_three_times_then_advises(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'project'
            root.mkdir()
            (root / 'module.py').write_text('def helper(): return 1\n', encoding='utf-8')
            data = {'commands': '{python} -m unittest discover -s tests -v',
                    'required_identifiers': [{'kind': 'function', 'name': 'explicit_api', 'path': 'module.py'}]}
            project = {**data, **settings(data)}

            class StubWorkspace:
                work = root
                before = {}
                def changes(self): return []
                def text(self, name): return (root / name).read_text(encoding='utf-8')

            verifier = Verification(StubWorkspace(), project, threading.Event(), lambda _: None)
            outcomes = [verifier.static(final=True)[0] for _ in range(4)]
            self.assertEqual(outcomes, [False, False, False, True])
            self.assertEqual(verifier.ast_block_attempts, 4)
            self.assertEqual([event['disposition'] for event in verifier.ast_guard_events],
                             ['blocked'] * 3 + ['warning'])
            self.assertTrue(all(event['rule_id'] == 'declared_identifier_present' and
                                event['declared_token'] == 'explicit_api' and
                                event['candidate_path'] == 'module.py' and event['tree_hash']
                                for event in verifier.ast_guard_events))

    def test_present_declared_identifier_is_not_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'module.py').write_text('def explicit_api(): return 1\n',encoding='utf-8')
            data={'commands':'{python} -m unittest discover -s tests -v',
                  'required_identifiers':[{'kind':'function','name':'explicit_api','path':'module.py'}]}
            project={**data,**settings(data)}
            class StubWorkspace:
                work=root
                before={}
                def changes(self):return []
                def text(self,name):return (root/name).read_text(encoding='utf-8')
            verifier=Verification(StubWorkspace(),project,threading.Event(),lambda _:None)
            self.assertTrue(verifier.static(final=True)[0])
            self.assertEqual(verifier.ast_guard_events,[])


class BehaviorGateTests(unittest.TestCase):
    def test_final_verification_allows_two_repairs_then_marks_unverified(self):
        run={}
        self.assertTrue(allow_final_verification_repair(run))
        self.assertEqual(run['verification_repair_attempts'],1)
        self.assertTrue(allow_final_verification_repair(run))
        self.assertEqual(run['verification_repair_attempts'],2)
        self.assertFalse(allow_final_verification_repair(run))
        mark_unverified_completion(run,'candidate retained',['calc.py'],finished=123.0)
        self.assertEqual(run['status'],'done')
        self.assertEqual(run['verification_status'],'unverified')
        self.assertEqual(run['completion_status'],'unverified')
        self.assertEqual(run['changed'],['calc.py'])
        self.assertEqual(run['finished'],123.0)
        self.assertNotIn('publication',run)

    def test_specs_must_cover_explicit_criteria(self):
        with self.assertRaises(ValueError):
            settings({'commands': '{python} -m unittest discover -s tests -v',
                      'criteria': 'public function doubles input',
                      'behavioral_test_specs': [{'id': 'double', 'requirement_ids': ['R2'],
                          'module': 'calc', 'symbol': 'double',
                          'cases': [{'args': [2], 'expected': 4}]}]})

    def test_no_suite_generates_and_runs_external_behavior_tests(self):
        with temporary_directory() as temp:
            base = Path(temp)
            root = base / 'project'; root.mkdir()
            (root / 'calc.py').write_text('def double(value): return value * 2\n', encoding='utf-8')
            folder = base / 'router-data'
            workspace = Workspace(root, folder)
            data = {
                'commands': '{python} -m compileall -q .',
                'check_timeout': 20,
                'criteria': 'double returns twice its input',
                'behavioral_test_specs': [{
                    'id': 'double-basic', 'requirement_ids': ['R1'],
                    'module': 'calc', 'symbol': 'double',
                    'cases': [{'args': [3], 'expected': 6}, {'args': [-2], 'expected': -4}],
                }],
            }
            project = {**data, **settings(data)}
            project['check_timeout'] = 20
            verifier = Verification(workspace, project, threading.Event(), lambda _: None)
            ok, report = verifier.run_all(final=True)
            self.assertTrue(ok, report)
            evidence = verifier.latest['generated_behavior']
            self.assertEqual(evidence['status'], 'passed')
            self.assertEqual(evidence['covered_requirements'], ['R1'])
            command_path = Path(evidence['commands'][0][1])
            self.assertTrue(command_path.is_absolute())
            self.assertFalse(command_path.is_relative_to(workspace.work))

    def test_existing_project_tests_are_required_and_run(self):
        with temporary_directory() as temp:
            base=Path(temp);root=base/'project';(root/'tests').mkdir(parents=True)
            (root/'calc.py').write_text('def double(value): return value * 2\n',encoding='utf-8')
            (root/'tests'/'test_calc.py').write_text(
                'import unittest\nfrom calc import double\n'
                'class CalcTests(unittest.TestCase):\n'
                '    def test_double(self): self.assertEqual(double(4), 8)\n',encoding='utf-8')
            workspace=Workspace(root,base/'router-data')
            data={'commands':'{python} -m unittest discover -s tests -v','check_timeout':20}
            project={**data,**settings(data)}
            verifier=Verification(workspace,project,threading.Event(),lambda _:None)
            ok,report=verifier.run_all(final=True)
            self.assertTrue(ok,report)
            self.assertEqual(verifier.latest['fast']['status'],'passed')
            self.assertTrue(verifier.latest['fast']['test_runner'])

    def test_behavior_test_cannot_verify_a_modified_tree(self):
        with temporary_directory() as temp:
            base=Path(temp);root=base/'project';root.mkdir()
            (root/'calc.py').write_text('def double(value): return value * 2\n',encoding='utf-8')
            workspace=Workspace(root,base/'router-data')
            data={'commands':'{python} -m compileall -q .','check_timeout':10,
                  'criteria':'double works',
                  'behavioral_test_specs':[{'id':'double','requirement_ids':['R1'],
                      'module':'calc','symbol':'double','cases':[{'args':[2],'expected':4}]}]}
            project={**data,**settings(data)}
            def mutating_checker(check_root,commands,timeout,stop,log):
                if 'test_generated_behavior.py' in commands[0][1]:
                    (Path(check_root)/'calc.py').write_text('def double(value): return 0\n',encoding='utf-8')
                return True,'synthetic checker pass'
            verifier=Verification(workspace,project,threading.Event(),lambda _:None,checker=mutating_checker)
            ok,_=verifier.run_all(final=True)
            self.assertFalse(ok)
            self.assertEqual(verifier.latest['generated_behavior']['status'],'failed')

    def test_missing_behavior_spec_is_advisory_and_unverified(self):
        with temporary_directory() as temp:
            base = Path(temp); root = base / 'project'; root.mkdir()
            (root / 'calc.py').write_text('value = 1\n', encoding='utf-8')
            workspace = Workspace(root, base / 'router-data')
            data = {'commands': '{python} -m compileall -q .',
                    'check_timeout': 10, 'criteria': 'behavior works'}
            project = {**data, **settings(data)}
            verifier = Verification(workspace, project, threading.Event(), lambda _: None)
            ok, _ = verifier.run_all(final=True)
            self.assertTrue(ok)
            self.assertEqual(verifier.latest['generated_behavior']['status'], 'blocked')


if __name__ == '__main__':
    unittest.main()
