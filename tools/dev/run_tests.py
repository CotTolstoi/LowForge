"""Run every tests/test_*.py of the current folder in a pytest process of its own, several at a time.

Other arguments go to every pytest process. Tests of different files do not see each other here,
so run the suite in one process as well before a release.
"""
import argparse
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree

FILE_TIMEOUT = 600
VALUE_FLAGS = {'-k', '-m', '-c', '-o', '-p', '-W', '-r', '-n', '--tb', '--maxfail', '--rootdir',
               '--basetemp', '--confcutdir', '--ignore', '--deselect', '--override-ini', '--junitxml'}
DESELECTED_PLUGIN = """from pathlib import Path


def pytest_deselected(items):
    if items:
        Path(__file__).with_name('deselected').write_text('', encoding='utf-8')
"""


def _find_test_path(args):
    skip_value = False
    after_sep = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        if not after_sep and arg == '--':
            after_sep = True
            continue
        if not after_sep and arg in VALUE_FLAGS:
            skip_value = True
            continue
        if not after_sep and arg.startswith('-'):
            continue
        target = arg.split('::', 1)[0]
        if target.endswith('.py') or Path(target).exists():
            return arg
    return None


def run_file(path, args, timeout=FILE_TIMEOUT):
    """Return the counts of passed, skipped and failed tests, what went wrong, and the output."""
    with tempfile.TemporaryDirectory(prefix='lf', ignore_cleanup_errors=True) as temp:
        report, log = Path(temp, 'report.xml'), Path(temp, 'log')
        marker = Path(temp, 'deselected')
        Path(temp, 'lf_deselected.py').write_text(DESELECTED_PLUGIN, encoding='utf-8')
        pythonpath = os.pathsep.join(filter(None, (os.environ.get('PYTHONPATH', ''), temp)))
        env = {**os.environ, 'TMPDIR': temp, 'TEMP': temp, 'TMP': temp, 'PYTHONPATH': pythonpath}
        # A file, not a pipe: a process that a test left behind would keep a pipe open.
        with log.open('wb') as output:
            try:
                code = subprocess.run([sys.executable, '-m', 'pytest', str(path), *args,
                                       '-p', 'lf_deselected', f'--junitxml={report}'],
                                      stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                      env=env, timeout=timeout).returncode
            except subprocess.TimeoutExpired:
                return (0, 0, 0), f'timed out after {timeout} s', log.read_text(errors='replace')
        text = log.read_text(errors='replace')
        try:
            cases = list(ElementTree.parse(report).iter('testcase'))
        except (OSError, ElementTree.ParseError):
            return (0, 0, 0), f'pytest did not finish, exit code {code}', text
        deselected = marker.is_file()
    failed = sum(case.find('failure') is not None or case.find('error') is not None for case in cases)
    skipped = sum(case.find('skipped') is not None for case in cases)
    counts = len(cases) - failed - skipped, skipped, failed
    if failed or code not in (0, 5):
        return counts, f'exit code {code}', text
    # Exit code 5 also stands for a skipped module and for a file whose tests were all deselected.
    if not cases and not deselected:
        return counts, 'no tests ran', text
    return counts, '', text


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     usage='%(prog)s [-j N] [pytest arguments]', allow_abbrev=False)
    parser.add_argument('-j', type=int, default=max(1, (os.cpu_count() or 1) // 2), dest='jobs', metavar='N',
                        help='pytest processes at the same time (default: half of the processors)')
    options, args = parser.parse_known_args()
    if options.jobs < 1:
        parser.error('-j must be at least 1')
    if bad_path := _find_test_path(args):
        parser.error(f'do not pass test path {bad_path!r}; run_tests.py runs every tests/test_*.py')
    sys.stdout.reconfigure(errors='replace')
    # Big files take longest, mostly. Started first, they do not hold up the end.
    files = sorted(Path('tests').glob('test_*.py'), key=lambda path: path.stat().st_size, reverse=True)
    total, broken = [0, 0, 0], 0
    with ThreadPoolExecutor(options.jobs) as pool:
        for path, (counts, problem, text) in zip(files, pool.map(lambda path: run_file(path, args), files)):
            total = [before + count for before, count in zip(total, counts)]
            if problem:
                broken += 1
                print(f'===== {path}: {problem} =====\n{text}', flush=True)
    print('{} passed, {} skipped, {} failed'.format(*total))
    if broken:
        print(f'{broken} of {len(files)} files did not pass')
    elif not any(total):
        print('no tests ran')
    return 0 if any(total) and not broken else 1


if __name__ == '__main__':
    raise SystemExit(main())
