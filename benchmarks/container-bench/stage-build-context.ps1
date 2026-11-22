param(
    [string]$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
)
$ErrorActionPreference = 'Stop'
$context = Join-Path $PSScriptRoot 'build-context\src'
$routerTarget = Join-Path $context 'router'
$benchTarget = Join-Path $context 'benchmarks'
if (Test-Path -LiteralPath $context) { Remove-Item -LiteralPath $context -Recurse -Force }
New-Item -ItemType Directory -Path $routerTarget, $benchTarget | Out-Null
Get-ChildItem -LiteralPath (Join-Path $ProjectRoot 'router') -Filter '*.py' -File |
    Copy-Item -Destination $routerTarget
Get-ChildItem -LiteralPath (Join-Path $ProjectRoot 'benchmarks') -Filter '*.py' -File |
    Copy-Item -Destination $benchTarget
Copy-Item -LiteralPath (Join-Path $ProjectRoot 'benchmarks\tasks.json') -Destination $benchTarget
Write-Output 'Staged only router Python source, benchmark Python source, and tasks.json.'
