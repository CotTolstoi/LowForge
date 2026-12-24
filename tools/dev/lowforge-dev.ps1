[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('status', 'start', 'check')]
    [string]$Action = 'status',

    [string]$Name,

    [switch]$RunTests
)

$ErrorActionPreference = 'Stop'

function Invoke-Git {
    param([Parameter(Mandatory = $true)][string[]]$GitArgs)
    $previousErrorAction = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & git @GitArgs 2>&1 | ForEach-Object { $_.ToString() }
    }
    finally {
        $ErrorActionPreference = $previousErrorAction
    }
    if ($LASTEXITCODE -ne 0) {
        throw "git $($GitArgs -join ' ') failed: $($output -join [Environment]::NewLine)"
    }
    return $output
}

try {
    $checkout = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
    $repoRoot = (Invoke-Git -GitArgs @('-C', $checkout, 'rev-parse', '--show-toplevel') | Select-Object -First 1).Trim()
    Push-Location $repoRoot
    try {
        $branch = (Invoke-Git -GitArgs @('branch', '--show-current') | Select-Object -First 1).Trim()
        $head = (Invoke-Git -GitArgs @('rev-parse', '--short=12', 'HEAD') | Select-Object -First 1).Trim()

        switch ($Action) {
            'status' {
                Write-Output "Repository: $repoRoot"
                Write-Output "Branch:     $branch"
                Write-Output "HEAD:       $head"
                & git status --short --branch
                if ($LASTEXITCODE -ne 0) { throw 'git status failed.' }
            }

            'start' {
                if ([string]::IsNullOrWhiteSpace($Name) -or $Name -notmatch '^[a-z0-9]+(?:-[a-z0-9]+)*$') {
                    throw 'Provide -Name in lowercase kebab-case, for example: -Name fix-stream-timeout.'
                }
                if ($branch -notin @('develop', 'development') -and $branch -notmatch '^v\d+(?:\.\d+)*-dev$') {
                    throw "Start requires a development branch (for example v1.4-dev); current branch is '$branch'."
                }
                $status = @(Invoke-Git -GitArgs @('status', '--porcelain=v1', '--untracked-files=all'))
                if ($status.Count -gt 0) {
                    throw 'Working tree is not clean. Review or save current changes before starting another task.'
                }
                $newBranch = "work/$Name"
                & git show-ref --verify --quiet "refs/heads/$newBranch"
                if ($LASTEXITCODE -eq 0) { throw "Branch '$newBranch' already exists." }
                if ($LASTEXITCODE -gt 1) { throw 'Could not check whether the target branch exists.' }
                Invoke-Git -GitArgs @('switch', '-c', $newBranch) | Out-Null
                Write-Output "Created $newBranch from $branch at $head. No files were changed by this command."
            }

            'check' {
                if ($branch -notmatch '^work/[a-z0-9]+(?:-[a-z0-9]+)*$') {
                    throw "Checks require a task branch named work/<slug>; current branch is '$branch'."
                }

                $statusLines = @(Invoke-Git -GitArgs @('status', '--porcelain=v1', '--untracked-files=all'))
                $sensitiveNames = @()
                foreach ($line in $statusLines) {
                    if ($line.Length -lt 4) { continue }
                    $path = $line.Substring(3).Trim().Trim('"')
                    if ($path -match '(?i)(^|[\\/])\.env(?:\.|$)|(^|[\\/])(secrets?|credentials?)(?:\.[^\\/]+)?$|\.(pem|pfx|key)$|(^|[\\/])id_(rsa|ed25519)$') {
                        $sensitiveNames += $path
                    }
                }
                if ($sensitiveNames.Count -gt 0) {
                    throw "Review blocked: secret-like file paths are present in Git status:`n - $($sensitiveNames -join "`n - ")"
                }

                Invoke-Git -GitArgs @('diff', '--check') | Out-Null
                Invoke-Git -GitArgs @('diff', '--cached', '--check') | Out-Null
                Write-Output "Whitespace checks passed. Branch: $branch; base HEAD: $head."
                Write-Output 'Review the full diff and verify that no credentials, generated results, or frozen benchmark inputs are included before committing.'

                if ($RunTests) {
                    Write-Output 'Running focused offline regression tests: v1.3 guards, paired-series helpers, and v1.4.'
                    & python -m unittest tests.test_v13_guards tests.test_paired_series tests.test_v14 -v
                    if ($LASTEXITCODE -ne 0) { throw "Focused regression tests failed (exit $LASTEXITCODE)." }
                }
            }
        }
    }
    finally {
        Pop-Location
    }
}
catch {
    [Console]::Error.WriteLine("LowForge development Git check: $($_.Exception.Message)")
    exit 1
}
