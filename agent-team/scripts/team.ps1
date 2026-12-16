#!/usr/bin/env pwsh
$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$pyScript = Join-Path $PSScriptRoot "team.py"

function Find-WorkingPython {
    if ($env:AGENT_TEAM_PYTHON -and (Test-Path $env:AGENT_TEAM_PYTHON)) {
        return @($env:AGENT_TEAM_PYTHON)
    }
    $localCandidates = @(
        "$env:USERPROFILE\.local\bin\python3.13.exe",
        "$env:USERPROFILE\.local\bin\python3.12.exe",
        "$env:USERPROFILE\.local\bin\python3.11.exe",
        "$env:USERPROFILE\.local\bin\python3.exe",
        "$env:USERPROFILE\.local\bin\python.exe"
    )
    foreach ($p in $localCandidates) {
        if (Test-Path $p) { return @($p) }
    }
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) { return @($pyLauncher.Source, "-3") }

    foreach ($name in @("python3.13", "python3.12", "python3.11", "python3", "python")) {
        $cmds = Get-Command $name -All -ErrorAction SilentlyContinue
        foreach ($c in $cmds) {
            if ($c.Source -and ($c.Source -notlike "*WindowsApps*")) {
                return @($c.Source)
            }
        }
    }
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if ($uv) { return @($uv.Source, "run", "--no-project", "python") }
    return $null
}

$pyCmd = @(Find-WorkingPython)
if (-not $pyCmd -or $pyCmd.Count -eq 0 -or -not $pyCmd[0]) {
    [Console]::Error.WriteLine("[team] No working Python 3.11+ interpreter found. Set AGENT_TEAM_PYTHON or install Python 3.11+ (3.12+ recommended).")
    exit 1
}

$exe = $pyCmd[0]
$prefix = @()
if ($pyCmd.Count -gt 1) { $prefix = $pyCmd[1..($pyCmd.Count - 1)] }
& $exe @prefix $pyScript @args
exit $LASTEXITCODE
