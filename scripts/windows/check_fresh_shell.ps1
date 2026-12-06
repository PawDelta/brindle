# Run in a NEW PowerShell process after scripts\install.ps1 (see .github/workflows/install-windows.yml).
# A new terminal gets its PATH from what the installer saved, not from the PATH the installer set
# for itself, so rebuild PATH from the saved Machine and User values and check brindle and psmux there.
# With -Doctor, also run `brindle doctor` and fail on any failed check except a missing or signed-out
# agent CLI or GitHub sign-in (a fresh machine has no Claude Code, no Codex and no sign-ins).
# Windows PowerShell 5.1 compatible; ASCII only.
param([switch]$Doctor)
$ErrorActionPreference = "Stop"

$saved = "$([Environment]::GetEnvironmentVariable('Path', 'Machine'));$([Environment]::GetEnvironmentVariable('Path', 'User'))"
$env:Path = [Environment]::ExpandEnvironmentVariables($saved)

foreach ($name in "brindle", "psmux") {
    $found = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue
    if (-not $found) { throw "$name is not on the PATH a new terminal gets" }
    Write-Host "${name}: $($found.Source)"
}

brindle --version
if ($LASTEXITCODE -ne 0) { throw "brindle --version exited $LASTEXITCODE" }
psmux -V
if ($LASTEXITCODE -ne 0) { throw "psmux -V exited $LASTEXITCODE" }

if ($Doctor) {
    # doctor marks a failed check with a cross; read its output as UTF-8 so the mark survives the pipe.
    $env:PYTHONUTF8 = "1"
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $ErrorActionPreference = "Continue"   # 5.1 turns a native command's stderr into errors under "Stop"
    $lines = @(brindle doctor 2>&1 | ForEach-Object { "$_" })
    $code = $LASTEXITCODE
    $lines | ForEach-Object { Write-Host $_ }
    Write-Host "doctor exit: $code"
    if ($code -ne 0 -and $code -ne 1) { throw "brindle doctor itself failed (exit $code)" }

    # A line is "<mark> <check name>  <detail>". Judge by the check name, not the wording of the detail.
    $cross = [string][char]0x2717
    $allowed = "claude", "codex", "agy", "opencode", "GitHub"
    $failed = @($lines | Where-Object { $_.StartsWith($cross) } | ForEach-Object { ($_.Substring(1).Trim() -split '\s+')[0] })
    # Exit 1 means some check failed; if none was recognised above, the output isn't being read right.
    if ($code -eq 1 -and $failed.Count -eq 0) { throw "brindle doctor exited 1 but no failed check was found in its output" }
    $bad = @($failed | Where-Object { $allowed -notcontains $_ })
    if ($bad.Count -gt 0) { throw "brindle doctor reports failed checks besides the agent CLIs: $($bad -join ', ')" }
    if ($failed.Count -gt 0) { Write-Host "doctor failed only for: $($failed -join ', ') (expected on a machine with no agent CLI signed in)" }
}
