param([string[]]$Secrets = @())
$ErrorActionPreference = 'Stop'
$image = 'lowforge-bench-agent:2026-10-22'
$archive = Join-Path $env:TEMP ('lowforge-agent-image-' + [Guid]::NewGuid().ToString('N') + '.tar')

Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.IO;
public static class LowForgeSecretScanner {
    public static bool ContainsAny(string path, string[] secrets) {
        var transitions = new List<int[]>();
        var failures = new List<int>();
        var outputs = new List<bool>();
        transitions.Add(NewRow()); failures.Add(0); outputs.Add(false);
        foreach (var secret in secrets) {
            if (String.IsNullOrEmpty(secret)) continue;
            int state = 0;
            foreach (byte value in System.Text.Encoding.ASCII.GetBytes(secret)) {
                int next = transitions[state][value];
                if (next < 0) {
                    next = transitions.Count;
                    transitions[state][value] = next;
                    transitions.Add(NewRow()); failures.Add(0); outputs.Add(false);
                }
                state = next;
            }
            outputs[state] = true;
        }
        var queue = new Queue<int>();
        for (int c = 0; c < 256; c++) {
            int child = transitions[0][c];
            if (child < 0) transitions[0][c] = 0;
            else { failures[child] = 0; queue.Enqueue(child); }
        }
        while (queue.Count > 0) {
            int state = queue.Dequeue();
            outputs[state] = outputs[state] || outputs[failures[state]];
            for (int c = 0; c < 256; c++) {
                int child = transitions[state][c];
                if (child < 0) transitions[state][c] = transitions[failures[state]][c];
                else {
                    failures[child] = transitions[failures[state]][c];
                    queue.Enqueue(child);
                }
            }
        }
        using (var stream = File.OpenRead(path)) {
            var buffer = new byte[4 * 1024 * 1024]; int state = 0, read;
            while ((read = stream.Read(buffer, 0, buffer.Length)) > 0)
                for (int i = 0; i < read; i++) {
                    state = transitions[state][buffer[i]];
                    if (outputs[state]) return true;
                }
        }
        return false;
    }
    private static int[] NewRow() { var row = new int[256]; for (int i = 0; i < row.Length; i++) row[i] = -1; return row; }
}
'@

try {
    $priorErrorAction = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $inspect = (& docker image inspect $image 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0) { throw 'Could not inspect agent image.' }
        foreach ($secret in $Secrets) {
            if ($secret -and $inspect.Contains($secret)) { throw 'A credential string was found in image metadata.' }
        }
        $null = & docker image save --output $archive $image 2>&1
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the temporary image scan archive.' }
    } finally { $ErrorActionPreference = $priorErrorAction }

    if ([LowForgeSecretScanner]::ContainsAny($archive,$Secrets)) {
        throw 'A credential string was found in the agent image; image scan failed.'
    }
    Write-Output 'PASS exact credential substring scan: agent image metadata and layers'
}
finally {
    if (Test-Path -LiteralPath $archive) {
        $tempRoot = [System.IO.Path]::GetFullPath($env:TEMP).TrimEnd('\') + '\'
        $resolvedArchive = [System.IO.Path]::GetFullPath($archive)
        if ($resolvedArchive.StartsWith($tempRoot,[System.StringComparison]::OrdinalIgnoreCase)) {
            Remove-Item -LiteralPath $resolvedArchive -Force -ErrorAction SilentlyContinue
        }
    }
}
