# Close the app running from $env:BRINDLE_SETUP_APP in another Windows session
# than this one: run by app/src-tauri/installer-hooks.nsh before a silent or
# passive install or uninstall.
#
# Tauri's installer closes a running app with Windows' Restart Manager, which
# can't shut down a process in another session (RmGetList gives reason
# RmRebootReasonSessionMismatch, RmShutdown error 350). A silent run from ssh,
# a service or a remote-management tool, with the app open on the person's
# desktop, then stopped with exit code 2 and changed nothing (Windows 11,
# scripts/windows/release-proof.json). The app keeps nothing of its own to
# save: its daemon, and every session, run on after it, as when the in-app
# updater closes it.
#
# Each process is ended by the handle it was checked through: its path,
# session and start time are read again just before.
#
# Exit code 0: none is left. 3 (and nothing else): some still run, and their
# sessions are printed, one per line. Any other result, this script failing
# or not running (a policy, a WMI failure), is no verdict: the installer then
# goes on to the template's own check, as it did before this script.

$ErrorActionPreference = "Stop"
trap { exit 1 }
$app = $env:BRINDLE_SETUP_APP
if (-not $app) { exit 0 }
$mine = (Get-Process -Id $PID).SessionId
$left = 0
foreach ($seen in Get-CimInstance Win32_Process -Filter "Name = '$((Split-Path $app -Leaf) -replace "'", "''")'") {
    if ($seen.ExecutablePath -ne $app -or $seen.SessionId -eq $mine) { continue }
    $p = Get-Process -Id $seen.ProcessId -ErrorAction SilentlyContinue
    # The process list keeps a start to the microsecond, the process's handle to a tenth of one.
    if (-not $p -or $p.Path -ne $app -or $p.SessionId -ne $seen.SessionId -or
            [math]::Abs($p.StartTime.ToFileTimeUtc() - $seen.CreationDate.ToFileTimeUtc()) -ge 10) {
        continue    # gone, or the pid is another process's now
    }
    try {
        $p.Kill()
        $null = $p.WaitForExit(15000)
    } catch {
        # Refused (another user's) or already ended: counted below if it still runs.
    }
    $p.Refresh()
    if (-not $p.HasExited) {
        $left++
        Write-Output $seen.SessionId
    }
}
if ($left) { exit 3 }
exit 0
