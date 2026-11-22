$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$compose = Join-Path $PSScriptRoot 'compose.yaml'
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
function New-ProbeKey {
    $bytes = New-Object byte[] 32
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generator.GetBytes($bytes) } finally { $generator.Dispose() }
    return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
}
$benchKey = New-ProbeKey
$lunaBenchKey = New-ProbeKey
$disabledLunaKey = New-ProbeKey
$runId = [Guid]::NewGuid().ToString('N')
$composeArgs = @('compose','--profile','diagnostics','-p',('lowforge-sse-' + $runId),'-f',$compose)
$workRoot = Join-Path $env:TEMP ('lowforge-sse-' + $runId)
New-Item -ItemType Directory -Path $workRoot | Out-Null
$probeOverride = Join-Path $workRoot 'compose-sse-override.yaml'
$probeScript = (Join-Path $PSScriptRoot 'sse-probe-corrected.py').Replace('\','/')
Set-Content -LiteralPath $probeOverride -Encoding utf8 -Value @(
    'services:',
    '  sse-probe:',
    '    entrypoint: ["/opt/agent-python/bin/python", "/opt/bench/sse-probe-corrected.py"]',
    '    environment:',
    '      SSE_DIRECT_URL: "http://host.docker.internal:47831/v1/chat/completions"',
    '    volumes:',
    "      - type: bind`n        source: '$probeScript'`n        target: /opt/bench/sse-probe-corrected.py`n        read_only: true"
)
$composeArgs += @('-f', $probeOverride)
$env:BENCH_KEY = $benchKey
$env:LUNA_BENCH_KEY = $lunaBenchKey
$env:REAL_KEY = $strata
$env:CLIPROXY_KEY = $disabledLunaKey
$env:CLIPROXY_PORT = if ($env:LOWFORGE_CLIPROXY_PORT) { $env:LOWFORGE_CLIPROXY_PORT } else { '8317' }
$env:WORK_DIR = $workRoot
$env:SSE_REPEATS = '3'
$env:SSE_TARGET_WORDS = '1050'
$env:SSE_MIN_COMPLETION_TOKENS = '1000'
try {
    & (Join-Path $PSScriptRoot 'stage-build-context.ps1') -ProjectRoot $project | Out-Null
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $null = & docker build -t lowforge-bench-agent:2026-10-22 (Join-Path $PSScriptRoot 'build-context') 2>&1; $buildCode = $LASTEXITCODE }
    finally { $ErrorActionPreference = $priorErrorAction }
    if ($buildCode -ne 0) { throw 'Agent image rebuild for the streaming probe failed; output suppressed.' }
    & (Join-Path $PSScriptRoot 'audit-image-secrets.ps1') -Secrets @($strata,$strataFromEnvironment,$benchKey,$lunaBenchKey,$disabledLunaKey) | Write-Output
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $null = & docker @composeArgs up -d proxy 2>&1; $upCode = $LASTEXITCODE }
    finally { $ErrorActionPreference = $priorErrorAction }
    if ($upCode -ne 0) { throw 'Proxy startup failed; streaming probe did not run.' }
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $probeOutput = & docker @composeArgs run --rm --no-deps sse-probe 2>&1; $probeCode = $LASTEXITCODE }
    finally { $ErrorActionPreference = $priorErrorAction }
    $raw = $probeOutput | Out-String
    foreach ($secret in @($strata,$strataFromEnvironment,$benchKey,$lunaBenchKey,$disabledLunaKey)) {
        if ($secret -and $raw.Contains($secret)) { throw 'A credential string appeared in streaming probe output; output suppressed.' }
    }
    $jsonLine = @($probeOutput | ForEach-Object { [string]$_ } | Where-Object { $_ -match '^\{"model"' } | Select-Object -Last 1)
    if (-not $jsonLine) {
        $errorLine = @($probeOutput | ForEach-Object { [string]$_ } | Where-Object { $_ -match '^\{"error"' } | Select-Object -Last 1)
        if ($errorLine) {
            $errorRecord = $errorLine[0] | ConvertFrom-Json
            Write-Output ('SSE probe diagnostic: ' + [string]$errorRecord.error)
        }
        throw 'Streaming probe returned no metrics record; see the sanitized diagnostic above.'
    }
    $null = $jsonLine[0] | ConvertFrom-Json
    $outputPath = Join-Path $project 'benchmarks\results\lowforge-container-setup-20261022\sse-stream-measurement.json'
    Set-Content -LiteralPath $outputPath -Value $jsonLine[0] -Encoding utf8
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $logs = & docker @composeArgs logs --no-color proxy 2>&1 | Out-String }
    finally { $ErrorActionPreference = $priorErrorAction }
    foreach ($secret in @($strata,$strataFromEnvironment,$benchKey,$lunaBenchKey,$disabledLunaKey)) {
        if ($secret -and $logs.Contains($secret)) { throw 'A credential string appeared in proxy logs; output suppressed.' }
    }
    Write-Output 'PASS exact credential substring scan: streaming probe output and proxy logs'
    Write-Output "SSE metrics: $outputPath"
    $jsonLine[0] | Write-Output
    if ($probeCode -ne 0) { throw 'At least one long SSE stream was incomplete or below the measured-token threshold.' }
}
finally {
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $null = & docker @composeArgs down --remove-orphans 2>&1 }
    finally { $ErrorActionPreference = $priorErrorAction }
    Remove-Item Env:BENCH_KEY,Env:LUNA_BENCH_KEY,Env:REAL_KEY,Env:CLIPROXY_KEY,Env:CLIPROXY_PORT,Env:WORK_DIR,Env:SSE_REPEATS,Env:SSE_TARGET_WORDS,Env:SSE_MIN_COMPLETION_TOKENS -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $workRoot) {
        $resolvedTemp = [System.IO.Path]::GetFullPath($env:TEMP).TrimEnd('\') + '\'
        $resolvedWork = [System.IO.Path]::GetFullPath($workRoot)
        if ($resolvedWork.StartsWith($resolvedTemp,[System.StringComparison]::OrdinalIgnoreCase)) {
            Remove-Item -LiteralPath $resolvedWork -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    $strata = $null; $strataFromEnvironment = $null; $state = $null
    $benchKey = $null; $lunaBenchKey = $null; $disabledLunaKey = $null
    [GC]::Collect()
}
