[CmdletBinding()]
param([string]$Image = 'lowforge-bench-agent:2026-10-22')
$ErrorActionPreference = 'Stop'
$checkout = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
$imageId = & docker image inspect $Image --format '{{.Id}}'
if ($LASTEXITCODE -ne 0) { throw 'Required local image is unavailable; no pull attempted.' }
$imageId = "$imageId".Trim()
if ($imageId -notmatch '^sha256:[a-f0-9]{64}$') { throw 'Invalid local image ID.' }
Write-Output "Offline regression image: $imageId"
$driver = @'
import shutil, os, subprocess, sys
shutil.copytree('/src', '/tmp/checkout', ignore=shutil.ignore_patterns('.git', '__pycache__', '.test-temp', 'results'))
os.chdir('/tmp/checkout')
os.environ['PYTHONPATH'] = '/tmp/checkout'
sys.exit(subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_*.py', '-v']))
'@
$dockerArgs = @('run', '--rm', '--init', '--pull', 'never', '--network', 'none',
    '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
    '--pids-limit', '256', '--memory', '2g', '--cpus', '2', '--user', '1000:1000',
    '--tmpfs', '/tmp:rw,nosuid,exec,size=1g',
    '--mount', "type=bind,source=$checkout,target=/src,readonly", '--workdir', '/tmp',
    '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', 'HOME=/tmp', '--entrypoint', 'python',
    $imageId, '-c', $driver)
& docker @dockerArgs
exit $LASTEXITCODE
