$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$compose = Join-Path $PSScriptRoot 'compose.yaml'
$runId = [Guid]::NewGuid().ToString('N')
$composeArgs = @('compose','-p',('lowforge-isolation-' + $runId),'-f',$compose)
$strataFromEnvironment = $env:LOWFORGE_STRATA_KEY
$strata = $null
$strataHome = if ($env:STRATA_HOME) { $env:STRATA_HOME } else { Join-Path $env:USERPROFILE '.strata' }
$strataState = Join-Path $strataHome 'data\state.json'
if (Test-Path -LiteralPath $strataState) {
    try {
        $state = Get-Content -LiteralPath $strataState -Raw | ConvertFrom-Json
        $strata = [string]$state.serving.apiKey
    } catch { throw 'Could not read active Strata authorization state; value suppressed.' }
}
if ([string]::IsNullOrWhiteSpace($strata)) { $strata = $strataFromEnvironment }
if ([string]::IsNullOrWhiteSpace($strata)) { throw 'No active Strata API key was found in state or LOWFORGE_STRATA_KEY.' }
if ($strataFromEnvironment -and $strataFromEnvironment -cne $strata) {
    Write-Warning 'LOWFORGE_STRATA_KEY differs from the active Strata API key; using the active key without changing either key.'
}
function New-BenchKey {
    $bytes = New-Object byte[] 32
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generator.GetBytes($bytes) } finally { $generator.Dispose() }
    return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
}
$benchKey = New-BenchKey
$lunaBenchKey = New-BenchKey
$env:BENCH_KEY = $benchKey
$env:LUNA_BENCH_KEY = $lunaBenchKey
$env:REAL_KEY = $strata
$env:CLIPROXY_KEY = 'unused-for-strata-isolation-check'
$env:CLIPROXY_PORT = if ($env:LOWFORGE_CLIPROXY_PORT) { $env:LOWFORGE_CLIPROXY_PORT } else { '8317' }
$workRoot = Join-Path $env:TEMP ('lowforge-isolation-' + $runId)
$work = Join-Path $workRoot 'fixture'
New-Item -ItemType Directory -Path $workRoot | Out-Null
try {
    python (Join-Path $project 'benchmarks\prepare.py') py-bugfix $work | Out-Null
    $env:WORK_DIR = $work
    & (Join-Path $PSScriptRoot 'audit-image-secrets.ps1') -Secrets @($strata,$strataFromEnvironment,$benchKey,$lunaBenchKey) | Write-Output
    $priorErrorAction = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $null = & docker @composeArgs up -d proxy 2>&1
        $upCode = $LASTEXITCODE
        if ($upCode -ne 0) { throw 'Proxy startup failed; no agent was launched.' }
        $out = & docker @composeArgs run --rm --no-deps agent python /opt/bench/isolation-smoke.py 2>&1
        $code = $LASTEXITCODE
    } finally { $ErrorActionPreference = $priorErrorAction }
    $rawText = $out | Out-String
    foreach ($secret in @($benchKey,$lunaBenchKey,$strata,$strataFromEnvironment)) {
        if ($rawText.Contains($secret)) { throw 'A credential string appeared in agent test output; output suppressed.' }
    }
    $text = $rawText.Replace($benchKey,'[REDACTED]').Replace($lunaBenchKey,'[REDACTED]').Replace($strata,'[REDACTED]')
    if ($strataFromEnvironment) { $text = $text.Replace($strataFromEnvironment,'[REDACTED]') }
    $text | Write-Output
    $priorErrorAction = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $proxyLogs = & docker @composeArgs logs --no-color proxy 2>&1 | Out-String
    } finally { $ErrorActionPreference = $priorErrorAction }
    foreach ($secret in @($benchKey,$lunaBenchKey,$strata,$strataFromEnvironment)) {
        if ($proxyLogs.Contains($secret)) { throw 'A credential string appeared in proxy logs; output suppressed.' }
    }
    Write-Output 'PASS exact credential substring scan: agent output and proxy logs'
    if ($code -ne 0) { throw 'Isolation checks failed; no harness was launched.' }
}
finally {
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $null = & docker @composeArgs down --remove-orphans 2>&1 }
    finally { $ErrorActionPreference = $priorErrorAction }
    Remove-Item Env:BENCH_KEY,Env:LUNA_BENCH_KEY,Env:REAL_KEY,Env:CLIPROXY_KEY,Env:CLIPROXY_PORT,Env:WORK_DIR -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $workRoot -Recurse -Force -ErrorAction SilentlyContinue
    $strata = $null; $strataFromEnvironment = $null; $state = $null; $benchKey = $null; $lunaBenchKey = $null
    [GC]::Collect()
}
