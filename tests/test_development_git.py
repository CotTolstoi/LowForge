"""Exercise developer Git commands in disposable repositories, without providers."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


SHELL = shutil.which('pwsh') or shutil.which('powershell')
SCRIPT = Path(__file__).resolve().parents[1] / 'tools/dev/lowforge-dev.ps1'


def scripts_allowed():
    """PowerShell execution policy may forbid .ps1 files; that is a host setting, not a bug."""
    if not SHELL:
        return False
    with tempfile.TemporaryDirectory() as temp:
        probe = Path(temp) / 'probe.ps1'
        probe.write_text('exit 0', encoding='utf-8')
        try:
            return subprocess.run([SHELL, '-NoProfile', '-NonInteractive', '-File', str(probe)],
                                  capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


@unittest.skipUnless(shutil.which('git') and scripts_allowed(),
                     'Git and PowerShell that is allowed to run local .ps1 scripts required')
class DevelopmentGitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'checkout'
        self.root.mkdir()
        self.script = self.root / 'tools/dev/lowforge-dev.ps1'
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(SCRIPT, self.script)
        self.git('init', '-q', '-b', 'v1.4-dev')
        self.git('config', 'user.name', 'Development workflow fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('add', 'tools/dev/lowforge-dev.ps1')
        self.git('commit', '-qm', 'fixture')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def run_script(self, *args):
        return subprocess.run([SHELL, '-NoProfile', '-NonInteractive', '-File',
                               str(self.script), *args], cwd=self.temp.name,
                              capture_output=True, text=True, timeout=30)

    def test_start_from_development_and_check_from_external_directory(self):
        result = self.run_script('start', '-Name', 'example-fix')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git('branch', '--show-current'), 'work/example-fix')
        self.assertEqual(self.run_script('check').returncode, 0)

    def test_dirty_tree_is_preserved(self):
        path = self.root / 'unfinished.txt'
        path.write_text('keep this work', encoding='utf-8')
        self.assertNotEqual(self.run_script('start', '-Name', 'another-task').returncode, 0)
        self.assertEqual(path.read_text(encoding='utf-8'), 'keep this work')
        self.assertEqual(self.git('branch', '--show-current'), 'v1.4-dev')

    def test_release_and_detached_head_are_rejected(self):
        self.git('switch', '-qc', 'release/example')
        self.assertNotEqual(self.run_script('start', '-Name', 'bad-base').returncode, 0)
        self.git('checkout', '--detach', '-q')
        self.assertNotEqual(self.run_script('start', '-Name', 'detached').returncode, 0)

    def test_existing_branch_is_preserved(self):
        self.git('branch', 'work/existing')
        original = self.git('rev-parse', 'work/existing')
        self.assertNotEqual(self.run_script('start', '-Name', 'existing').returncode, 0)
        self.assertEqual(self.git('rev-parse', 'work/existing'), original)

    def test_secret_path_and_staged_whitespace_are_rejected(self):
        self.git('switch', '-qc', 'work/review')
        secret = self.root / 'credentials.json'
        secret.write_text('{}', encoding='utf-8')
        self.assertNotEqual(self.run_script('check').returncode, 0)
        secret.unlink()
        (self.root / 'source.txt').write_text('trailing spaces   \n', encoding='utf-8')
        self.git('add', 'source.txt')
        self.assertNotEqual(self.run_script('check').returncode, 0)


if __name__ == '__main__':
    unittest.main()
