"""Run LowForge's complete Python test coverage grouped by user-facing function."""
import sys
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))

from test_functional_smoke import FunctionalSmokeTests
from test_lsp import LspTests
from test_mcp import McpTests
from test_benchmarks import BenchmarkTests
from test_router import CheckTests, EndToEndTests, GitIsolationTests, ProviderTests, ServerTests, WorkspaceTests
from test_verification import LoopVerificationTests, VerificationTests


GROUPS=(
    ('Workspace, search, symbols, Git and rollback',(WorkspaceTests,)),
    ('Git branch and worktree isolation',(GitIsolationTests,)),
    ('LSP protocol and workspace actions',(LspTests,)),
    ('MCP protocol, tool permissions and workspace actions',(McpTests,)),
    ('Benchmark data integrity and comparability',(BenchmarkTests,)),
    ('Model profiles, routing, protocol and metrics',(ProviderTests,)),
    ('Command checks and Docker isolation',(CheckTests,)),
    ('Staged verification and acceptance criteria',(VerificationTests,LoopVerificationTests)),
    ('Agent workflow, planning, review and recovery',(EndToEndTests,)),
    ('Authenticated local HTTP API',(ServerTests,)),
    ('Storage, database backup, model probe and UI smoke',(FunctionalSmokeTests,)),
)


def main():
    total=unittest.TestResult()
    failed_groups=[]
    for label,classes in GROUPS:
        suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(cls) for cls in classes)
        print(f'\n=== {label} ===',flush=True)
        result=unittest.TextTestRunner(verbosity=2).run(suite)
        total.testsRun+=result.testsRun
        total.failures.extend(result.failures);total.errors.extend(result.errors)
        total.skipped.extend(result.skipped);total.expectedFailures.extend(result.expectedFailures)
        total.unexpectedSuccesses.extend(result.unexpectedSuccesses)
        if not result.wasSuccessful():failed_groups.append(label)
        print(f'FUNCTION GROUP: {label} · {result.testsRun} tests · {len(result.failures)+len(result.errors)} failures · {len(result.skipped)} skipped',flush=True)
    print(f'\nALL FUNCTION GROUPS: {total.testsRun} tests · {len(total.failures)+len(total.errors)} failures · {len(total.skipped)} skipped',flush=True)
    if failed_groups:
        print('Failed groups: '+', '.join(failed_groups),flush=True)
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
