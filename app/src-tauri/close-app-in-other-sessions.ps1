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
# Paths come from WMI (Win32_Process.ExecutablePath), never from Get-Process:
# the installer is a 32-bit program, so this runs in the x86 PowerShell, where
# Get-Process's .Path is empty for an x64 or ARM64 process (Windows 11 ARM64).
#
# One of the app's name whose path can't be read is never ended. It counts as
# still running when it is in a session this user is signed in to: the app is
# installed for one user, so another user's can't be it.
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
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$left = 0
function Add-Left($session) {
    $script:left++
    Write-Output $session
}
# Whether this user is signed in to a session: a desktop's explorer.exe there is theirs.
function Test-MySession($session) {
    foreach ($shell in Get-CimInstance Win32_Process -Filter "Name = 'explorer.exe' AND SessionId = $session") {
        $owner = Invoke-CimMethod -InputObject $shell -MethodName GetOwnerSid -ErrorAction SilentlyContinue
        if ($owner.Sid -eq $me) { return $true }
    }
    return $false
}
foreach ($seen in Get-CimInstance Win32_Process -Filter "Name = '$((Split-Path $app -Leaf) -replace "'", "''")'") {
    if ($seen.SessionId -eq $mine -or ($seen.ExecutablePath -and $seen.ExecutablePath -ne $app)) { continue }
    $p = Get-Process -Id $seen.ProcessId -ErrorAction SilentlyContinue
    if (-not $p) { continue }    # gone
    if (-not $seen.ExecutablePath) {
        if (Test-MySession $seen.SessionId) { Add-Left $seen.SessionId }
        continue
    }
    # Held from here on, so the pid stays this process's. Refused: it can't be ended.
    if (-not $p.Handle) {
        Add-Left $seen.SessionId
        continue
    }
    $now = Get-CimInstance Win32_Process -Filter "ProcessId = $($seen.ProcessId)"
    # The process list keeps a start to the microsecond, the process's handle to a tenth of one.
    if (-not $now -or $now.SessionId -ne $seen.SessionId -or ($now.ExecutablePath -and $now.ExecutablePath -ne $app) -or
            [math]::Abs($p.StartTime.ToFileTimeUtc() - $seen.CreationDate.ToFileTimeUtc()) -ge 10) {
        continue    # gone, or the pid is another process's now
    }
    if ($now.ExecutablePath) {
        try {
            $p.Kill()
            $null = $p.WaitForExit(15000)
        } catch {
            # Refused (another user's) or already ended: counted below if it still runs.
        }
    }
    $p.Refresh()
    if (-not $p.HasExited) { Add-Left $seen.SessionId }
}
if ($left) { exit 3 }
exit 0
