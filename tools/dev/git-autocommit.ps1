[CmdletBinding()]
param(
    [string]$RepoPath = "",
    [int]$PollSeconds = 3,
    [int]$DebounceSeconds = 5,
    [switch]$Once,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($RepoPath)) {
    $RepoPath = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
} else {
    $RepoPath = (Resolve-Path $RepoPath).Path
}

$repoName = Split-Path -Leaf $RepoPath

function Write-Log {
    param([string]$Message, [string]$Level = "INFO")
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Write-Host "[$ts] [$repoName] [$Level] $Message"
}

function Get-GitDir {
    $raw = (& git -C $RepoPath rev-parse --git-dir 2>$null)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($raw)) {
        throw "Not a valid git repository: $RepoPath"
    }
    $gitDir = ($raw | Select-Object -First 1).Trim()
    if (-not [System.IO.Path]::IsPathRooted($gitDir)) {
        $gitDir = Join-Path $RepoPath $gitDir
    }
    return $gitDir
}

function Test-GitBusy {
    param([string]$GitDir)
    $markers = @(
        "index.lock",
        "MERGE_HEAD",
        "REBASE_HEAD",
        "CHERRY_PICK_HEAD",
        "rebase-merge",
        "rebase-apply"
    )
    foreach ($m in $markers) {
        if (Test-Path (Join-Path $GitDir $m)) {
            return $true
        }
    }
    return $false
}

function Test-BlockedSecretPath {
    param([string]$RelPath)
    $norm = $RelPath.Replace('\', '/')
    $leaf = Split-Path -Leaf $norm
    if ($leaf -match '^\.env(\..+)?$' -and $leaf -notin @('.env.example', '.env.sample')) {
        return $true
    }
    if ($leaf -match '\.(pem|key|pfx)$') {
        return $true
    }
    if ($leaf -in @('credentials.json', 'secrets.json')) {
        return $true
    }
    return $false
}

function Get-WorkingTreeSignature {
    $statusLines = @(& git -C $RepoPath status --porcelain=v1 -uall 2>$null)
    if ($LASTEXITCODE -ne 0 -or $statusLines.Count -eq 0) {
        return $null
    }
    $parts = New-Object System.Collections.Generic.List[string]
    foreach ($line in $statusLines) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $pathPart = $line.Substring(3).Trim().Trim('"')
        if ($pathPart -like "* -> *") {
            $pathPart = ($pathPart -split " -> ")[-1].Trim('"')
        }
        $fullPath = Join-Path $RepoPath $pathPart
        $stamp = "deleted"
        if (Test-Path -LiteralPath $fullPath) {
            try {
                $item = Get-Item -LiteralPath $fullPath -Force
                $stamp = "$($item.Length):$($item.LastWriteTimeUtc.Ticks)"
            } catch {
                $stamp = "unreadable"
            }
        }
        $parts.Add("$line|$stamp")
    }
    if ($parts.Count -eq 0) { return $null }
    return ($parts -join "`n")
}

function Build-CommitMessage {
    param([string[]]$Files)
    $count = $Files.Count
    if ($count -eq 1) {
        return "auto: update $($Files[0])"
    }
    if ($count -le 3) {
        return "auto: update $($Files -join ', ')"
    }
    $preview = ($Files | Select-Object -First 3) -join ', '
    return "auto: update $count files ($preview, ...)"
}

function Invoke-AutoCommit {
    param([string]$GitDir)
    if (Test-GitBusy -GitDir $GitDir) {
        Write-Log "Git is busy (lock/merge/rebase in progress); skipping." "WARN"
        return
    }

    if ($DryRun) {
        $preview = @(& git -C $RepoPath status --short)
        Write-Log "[DRY-RUN] Would commit $($preview.Count) change(s): $($preview -join '; ')" "INFO"
        return
    }

    & git -C $RepoPath add -A
    if ($LASTEXITCODE -ne 0) {
        Write-Log "git add -A failed." "ERROR"
        return
    }

    $staged = @(& git -C $RepoPath diff --cached --name-only) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
    if ($staged.Count -eq 0) {
        return
    }

    $blocked = @($staged | Where-Object { Test-BlockedSecretPath $_ })
    foreach ($b in $blocked) {
        Write-Log "Blocked sensitive file from auto-commit: $b" "WARN"
        & git -C $RepoPath reset HEAD -- $b | Out-Null
    }

    $finalStaged = @(& git -C $RepoPath diff --cached --name-only) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
    if ($finalStaged.Count -eq 0) {
        Write-Log "Nothing left to commit after filtering blocked files." "WARN"
        return
    }

    $msg = Build-CommitMessage -Files $finalStaged
    $out = & git -C $RepoPath commit -m $msg 2>&1
    if ($LASTEXITCODE -eq 0) {
        $sha = (& git -C $RepoPath rev-parse --short HEAD).Trim()
        $branch = (& git -C $RepoPath rev-parse --abbrev-ref HEAD).Trim()
        Write-Log "Committed $sha on [$branch] - $msg" "OK"
    } else {
        Write-Log "git commit failed: $($out -join ' ')" "ERROR"
    }
}

$gitDir = Get-GitDir
$branch = (& git -C $RepoPath rev-parse --abbrev-ref HEAD).Trim()
Write-Log "Watching $RepoPath (branch: $branch, poll: ${PollSeconds}s, debounce: ${DebounceSeconds}s)"

if ($Once) {
    $sig = Get-WorkingTreeSignature
    if ($null -ne $sig) {
        Invoke-AutoCommit -GitDir $gitDir
    } else {
        Write-Log "Working tree is clean."
    }
    exit 0
}

$lastSig = $null
$lastChangeAt = $null

while ($true) {
    try {
        $sig = Get-WorkingTreeSignature
        if ($null -eq $sig) {
            $lastSig = $null
            $lastChangeAt = $null
        } elseif ($sig -ne $lastSig) {
            $lastSig = $sig
            $lastChangeAt = Get-Date
        } elseif ($null -ne $lastChangeAt) {
            $elapsed = ((Get-Date) - $lastChangeAt).TotalSeconds
            if ($elapsed -ge $DebounceSeconds) {
                Invoke-AutoCommit -GitDir $gitDir
                $lastSig = $null
                $lastChangeAt = $null
            }
        }
    } catch {
        Write-Log "Watcher error: $($_.Exception.Message)" "ERROR"
    }
    Start-Sleep -Seconds $PollSeconds
}
