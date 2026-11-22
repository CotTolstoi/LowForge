param(
    [ValidateSet('LowForge','Pi','OpenCode','Aider','Codex')][string[]]$Tools = @('LowForge','Pi','OpenCode','Aider','Codex'),
    [int]$TimeoutSeconds = 600,
    [switch]$SkipImageBuild
)
$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$compose = Join-Path $PSScriptRoot 'compose.yaml'
$composeArgs = @('compose','-f',$compose)
function New-BenchKey {
    $bytes = New-Object byte[] 32
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generator.GetBytes($bytes) } finally { $generator.Dispose() }
    return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
}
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
if ([string]::IsNullOrWhiteSpace($strata)) {
    $secure = Read-Host 'Strata API key (input is hidden)' -AsSecureString
    $strata = [System.Net.NetworkCredential]::new('', $secure).Password
}
if ([string]::IsNullOrWhiteSpace($strata)) { throw 'A Strata key is required.' }
if ($strataFromEnvironment -and $strataFromEnvironment -cne $strata) {
    Write-Warning 'LOWFORGE_STRATA_KEY differs from the active Strata API key; using the active key without changing either key.'
}

# Point-7 trials use only the Strata model. If no CLIProxyAPI client key is configured,
# give Luna an unguessable invalid key so that route cannot authenticate accidentally.
$cliProxy = $env:LOWFORGE_CLIPROXY_KEY
if ([string]::IsNullOrWhiteSpace($cliProxy)) {
    $cliProxy = New-BenchKey
    Write-Warning 'No CLIProxyAPI client key is configured; Luna access stays unauthorized during these Strata-only trials.'
}
$cliProxyPort = if ($env:LOWFORGE_CLIPROXY_PORT) { $env:LOWFORGE_CLIPROXY_PORT } else { '8317' }
$benchKey = New-BenchKey
$lunaBenchKey = New-BenchKey
$runId = ([DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '-' + [Guid]::NewGuid().ToString('N').Substring(0,8)).ToLowerInvariant()
$composeArgs = @('compose','-p',('lowforge-bench-' + $runId),'-f',$compose)
$workRoot = Join-Path $env:TEMP ('lowforge-container-' + $runId)
$results = Join-Path $project ('benchmarks\results\container-trials-' + $runId)
New-Item -ItemType Directory -Path $workRoot,$results | Out-Null
$env:BENCH_KEY = $benchKey
$env:LUNA_BENCH_KEY = $lunaBenchKey
$env:REAL_KEY = $strata
$env:CLIPROXY_KEY = $cliProxy
$env:CLIPROXY_PORT = $cliProxyPort

function Invoke-Compose([string[]]$Arguments, [switch]$Capture) {
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $output = & docker @composeArgs @Arguments 2>&1; $code = $LASTEXITCODE }
    finally { $ErrorActionPreference = $priorErrorAction }
    if ($Capture) {
        $raw = $output | Out-String
        foreach ($secret in @($benchKey,$lunaBenchKey,$strata,$strataFromEnvironment,$cliProxy)) {
            if ($secret -and $raw.Contains($secret)) { throw 'A credential string appeared in container output; output suppressed.' }
        }
        $safe = (($raw).Replace($benchKey,'[REDACTED]').Replace($lunaBenchKey,'[REDACTED]').Replace($strata,'[REDACTED]').Replace($cliProxy,'[REDACTED]'))
        if ($strataFromEnvironment) { $safe = $safe.Replace($strataFromEnvironment,'[REDACTED]') }
        return @{ Code = $code; Output = $safe }
    }
    if ($code -ne 0) {
        $raw = $output | Out-String
        foreach ($secret in @($benchKey,$lunaBenchKey,$strata,$strataFromEnvironment,$cliProxy)) {
            if ($secret -and $raw.Contains($secret)) { throw 'A credential string appeared in docker compose output; output suppressed.' }
        }
        $safe = $raw.Replace($benchKey,'[REDACTED]').Replace($lunaBenchKey,'[REDACTED]').Replace($strata,'[REDACTED]').Replace($cliProxy,'[REDACTED]')
        if ($strataFromEnvironment) { $safe = $safe.Replace($strataFromEnvironment,'[REDACTED]') }
        $safe | Write-Output
        throw "docker compose failed ($code); see sanitized output above."
    }
    return $null
}

try {
    $frozenProbe = Join-Path $workRoot 'isolation-fixture'
    python (Join-Path $project 'benchmarks\prepare.py') py-bugfix $frozenProbe | Out-Null
    $env:WORK_DIR = $frozenProbe
    if (-not $SkipImageBuild) {
        & (Join-Path $PSScriptRoot 'stage-build-context.ps1') -ProjectRoot $project | Out-Null
        $priorErrorAction = $ErrorActionPreference
        try { $ErrorActionPreference = 'Continue'; $null = & docker build -t lowforge-bench-agent:2026-10-22 (Join-Path $PSScriptRoot 'build-context') 2>&1; $buildCode = $LASTEXITCODE }
        finally { $ErrorActionPreference = $priorErrorAction }
        if ($buildCode -ne 0) { throw 'Agent image build failed; build output suppressed.' }
    }
    & (Join-Path $PSScriptRoot 'audit-image-secrets.ps1') -Secrets @($strata,$strataFromEnvironment,$cliProxy,$benchKey,$lunaBenchKey) | Out-Null
    Invoke-Compose @('up','-d','proxy')
    $preflight = Invoke-Compose @('run','--rm','--no-deps','agent','python','/opt/bench/isolation-smoke.py') -Capture
    if ($preflight.Code -ne 0) {
        $preflight.Output | Write-Output
        throw 'Isolation checks failed. No harness was launched.'
    }
    $preflight.Output | Write-Output

    foreach ($tool in $Tools) {
        $work = Join-Path $workRoot $tool
        python (Join-Path $project 'benchmarks\prepare.py') py-bugfix $work | Out-Null
        $env:WORK_DIR = $work
        $attempt = Invoke-Compose @('run','--rm','--no-deps','agent','python','/opt/bench/agent-runner.py',
            '--tool',$tool,'--timeout',"$TimeoutSeconds") -Capture
        $attempt.Output | Write-Output
        $candidate = Join-Path $work '.container-run-result.json'
        if (Test-Path -LiteralPath $candidate) {
            $content = Get-Content -LiteralPath $candidate -Raw
            foreach ($secret in @($strata,$strataFromEnvironment,$cliProxy,$benchKey,$lunaBenchKey)) {
                if ($content.Contains($secret)) { throw "Secret scan failed for $tool; result not copied." }
            }
            Copy-Item -LiteralPath $candidate -Destination (Join-Path $results ($tool + '.json'))
        }
    }
    $proxyLog = Invoke-Compose @('logs','--no-color','proxy') -Capture
    if ($proxyLog.Code -ne 0) { throw 'Could not verify proxy logs; no results were published.' }
    Write-Output "Trial results: $results"
    Write-Output 'The series stops after these one-task trials; no comparative matrix was started.'
}
finally {
    $priorErrorAction = $ErrorActionPreference
    try { $ErrorActionPreference = 'Continue'; $null = & docker @composeArgs down --remove-orphans 2>&1 }
    finally { $ErrorActionPreference = $priorErrorAction }
    Remove-Item Env:BENCH_KEY,Env:LUNA_BENCH_KEY,Env:REAL_KEY,Env:CLIPROXY_KEY,Env:CLIPROXY_PORT,Env:WORK_DIR -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $workRoot) {
        $resolvedTemp = [System.IO.Path]::GetFullPath($env:TEMP).TrimEnd('\') + '\'
        $resolvedWork = [System.IO.Path]::GetFullPath($workRoot)
        if ($resolvedWork.StartsWith($resolvedTemp,[System.StringComparison]::OrdinalIgnoreCase)) {
            Remove-Item -LiteralPath $resolvedWork -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    $strata = $null; $strataFromEnvironment = $null; $state = $null; $cliProxy = $null; $benchKey = $null; $lunaBenchKey = $null
    [GC]::Collect()
}
