# Install brindle on native Windows (preview):
#   powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/PawDelta/brindle/main/scripts/install.ps1 | iex"
#
# Installs uv (if missing) and psmux (with winget, or from its release page without), then brindle itself with
# `uv tool install` on an x64 CPython 3.12, puts uv's tool folder on your PATH
# and runs `brindle doctor`. Needs no admin rights. Safe to run again: it
# upgrades brindle in place. The POSIX twin is scripts/install.sh.
# $env:BRINDLE_VERSION = "<version>" pins a released version (https://pypi.org/project/brindle/#history).
# -Source <path> (or $env:BRINDLE_SOURCE) installs a local checkout instead of PyPI.
# Windows PowerShell 5.1 compatible; ASCII only.
param(
    [string]$Source = $env:BRINDLE_SOURCE
)

function Install-Brindle([string]$Source) {
    $ErrorActionPreference = "Stop"
    # x64 even on ARM64 Windows: loro and cryptography have no ARM64 wheels.
    $python = "cpython-3.12-windows-x86_64-none"

    function Say([string]$Text) { Write-Host $Text }
    function Step([string]$Text) { Write-Host "==> " -ForegroundColor Green -NoNewline; Write-Host $Text }
    function Warn([string]$Text) { Write-Host "! " -ForegroundColor Yellow -NoNewline; Write-Host $Text }
    function Have([string]$Name) { [bool](Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue) }

    # 5.1 turns a native command's stderr into errors under "Stop"; callers check $LASTEXITCODE.
    function Invoke-Native([scriptblock]$Command) {
        $ErrorActionPreference = "Continue"
        & $Command
    }

    function Test-InPath([string]$Dir, [string]$PathValue) {
        $wanted = $Dir.TrimEnd('\')
        foreach ($entry in ($PathValue -split ';')) {
            if ([Environment]::ExpandEnvironmentVariables($entry).TrimEnd('\') -eq $wanted) { return $true }
        }
        return $false
    }

    function Add-SessionPath([string]$Dir) {
        if (-not (Test-InPath $Dir $env:Path)) { $env:Path = "$Dir;$env:Path" }
    }

    # What an installer added to the saved PATH, appended to this session's.
    function Update-SessionPath {
        $saved = "$([Environment]::GetEnvironmentVariable('Path', 'Machine'));$([Environment]::GetEnvironmentVariable('Path', 'User'))"
        foreach ($entry in ($saved -split ';')) {
            if ($entry -and -not (Test-InPath $entry $env:Path)) { $env:Path = "$env:Path;$entry" }
        }
    }

    # Writes the user's PATH in the registry, unexpanded, so that %VAR% entries stay as they are.
    function Add-UserPath([string]$Dir) {
        $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
        try {
            $userPath = [string]$key.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
            $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
            if (-not (Test-InPath $Dir "$userPath;$machinePath")) {
                Step "adding $Dir to your PATH"
                $newPath = $Dir
                if ($userPath) { $newPath = "$($userPath.TrimEnd(';'));$Dir" }
                $key.SetValue("Path", $newPath, [Microsoft.Win32.RegistryValueKind]::ExpandString)
                # Writing the registry tells nobody; setting any user variable does.
                [Environment]::SetEnvironmentVariable("BRINDLE_PATH_REFRESH", "1", "User")
                [Environment]::SetEnvironmentVariable("BRINDLE_PATH_REFRESH", $null, "User")
            }
        } finally {
            $key.Close()
        }
    }

    # psmux from its GitHub release, for a machine without winget (a Windows Server, for one).
    # .github/workflows/ci.yml pins the same version and hash; change them together.
    function Install-PsmuxZip {
        $version = "3.4.0"
        $sha256 = "a66b6be7c13c6fa0dc3660a267b9e34eaa91a4eb7f07fbd55a0468018bd0f721"
        $url = "https://github.com/psmux/psmux/releases/download/v$version/psmux-v$version-windows-x64.zip"
        Step "installing psmux $version from $url"
        # Windows PowerShell 5.1 may not offer TLS 1.2 by default, and draws a slow progress bar.
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $zip = Join-Path ([IO.Path]::GetTempPath()) "psmux-$version.zip"
        $progress = $ProgressPreference
        $ProgressPreference = "SilentlyContinue"
        try { Invoke-WebRequest -UseBasicParsing $url -OutFile $zip } finally { $ProgressPreference = $progress }
        $got = (Get-FileHash $zip -Algorithm SHA256).Hash
        if ($got -ne $sha256) {
            Remove-Item $zip -Force -ErrorAction SilentlyContinue
            throw "the psmux download has SHA256 $got, not the expected $sha256; not installing it"
        }
        $dest = Join-Path $env:LOCALAPPDATA "Programs\psmux\$version"
        if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
        Expand-Archive $zip $dest
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        $exe = Get-ChildItem $dest -Recurse -Filter psmux.exe | Select-Object -First 1
        if (-not $exe) { throw "the psmux download has no psmux.exe in it" }
        Add-SessionPath $exe.DirectoryName
        Add-UserPath $exe.DirectoryName
    }

    if ($env:OS -ne "Windows_NT") {
        throw "this installer is for Windows. On macOS, Linux or WSL: curl -fsSL pawdelta.com/brindle/install | sh"
    }

    $spec = "brindle"
    if ($env:BRINDLE_VERSION) { $spec = "brindle==$env:BRINDLE_VERSION" }
    $extra = @()
    if ($Source) {
        if (-not (Test-Path (Join-Path $Source "pyproject.toml"))) {
            throw "no brindle checkout at '$Source' (no pyproject.toml there)"
        }
        $spec = (Resolve-Path $Source).ProviderPath
        # The version number doesn't change with the checkout's code.
        $extra = @("--reinstall-package", "brindle")
    }

    # The PATH the user's terminal has, before this script adds to it:
    # the "open a new terminal" note at the end is about this one.
    $originalPath = $env:Path

    if (-not (Have "uv")) {
        Step "installing uv (Python tool installer, https://docs.astral.sh/uv)"
        # In its own process: uv's installer checks the execution policy and may exit.
        Invoke-Native { powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex" }
        if ($LASTEXITCODE -ne 0) { throw "installing uv failed (exit $LASTEXITCODE); see the output above" }
        Update-SessionPath
        Add-SessionPath (Join-Path $env:USERPROFILE ".local\bin")
        if (-not (Have "uv")) { throw "uv was installed but isn't on PATH. Open a new terminal and run this again." }
    }

    if (-not (Have "psmux")) {
        $install = "winget install --id marlocarlo.psmux -e --source winget"
        if (Have "winget") {
            Step "installing psmux (brindle runs every agent in a psmux window)"
            # The agreements flags: on a machine where winget has never run, it asks, and there is nobody to answer.
            Invoke-Native { winget install --id marlocarlo.psmux -e --source winget --accept-source-agreements --accept-package-agreements }
            $code = $LASTEXITCODE
            Update-SessionPath
            if (-not (Have "psmux")) {
                if ($code -eq 0) { throw "psmux was installed but isn't on PATH yet. Open a new terminal and run this again." }
                Warn "installing psmux with winget failed (exit $code); downloading it from its release page instead"
            }
        }
        if (-not (Have "psmux")) {
            try { Install-PsmuxZip } catch { throw "installing psmux failed: $($_.Exception.Message). Install it yourself, then run this again: $install" }
            if (-not (Have "psmux")) { throw "psmux was installed but isn't on PATH yet. Open a new terminal and run this again." }
        }
    }

    if (-not (Have "git")) {
        Warn "git is missing: brindle works on git repositories. Install it with:"
        Say "    winget install --id Git.Git -e --source winget"
    }

    Step "installing $spec"
    Invoke-Native { uv tool install --upgrade --python $python @extra $spec }
    if ($LASTEXITCODE -ne 0) {
        throw "uv tool install failed (exit $LASTEXITCODE); see the output above. If brindle is running, close it and run this again."
    }

    $binDir = Invoke-Native { uv tool dir --bin }
    if ($LASTEXITCODE -ne 0 -or -not $binDir) { throw "``uv tool dir --bin`` failed (exit $LASTEXITCODE)" }
    $binDir = "$binDir".Trim()
    Add-SessionPath $binDir

    Add-UserPath $binDir

    if (-not (Have "claude")) {
        Warn "Claude Code isn't installed; the supervisor runs on it by default (or pass --supervisor codex / agy):"
        Say "    irm https://claude.ai/install.ps1 | iex"
        Say "  (or: npm install -g @anthropic-ai/claude-code)"
    }

    $brindle = Join-Path $binDir "brindle.exe"
    if (-not (Test-Path $brindle)) { throw "uv reported success but $brindle isn't there" }

    $probe = $env:BRINDLE_PROBE
    $env:BRINDLE_PROBE = "1"
    try {
        $version = ("$(Invoke-Native { & $brindle --version })" -split ' ')[1]
        if ($LASTEXITCODE -ne 0) { throw "brindle was installed but doesn't start (exit $LASTEXITCODE); see the error above" }
        Say ""
        Step "brindle $version is installed. Next:"
        Say "    cd your\repo"
        Say "    brindle init     # detects your setup and test commands"
        Say "    brindle          # opens the supervisor; tell it what to build"
        Say ""
        Step "brindle doctor"
        Invoke-Native { & $brindle doctor }
        # 1 is doctor reporting something missing; anything else is doctor itself failing.
        if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne 1) { throw "``brindle doctor`` failed (exit $LASTEXITCODE)" }
    } finally {
        $env:BRINDLE_PROBE = $probe
    }

    if (-not (Test-InPath $binDir $originalPath)) {
        Say ""
        Warn "$binDir wasn't on this terminal's PATH. If ``brindle`` isn't found here, open a new terminal."
    }
}

try {
    Install-Brindle $Source
} catch {
    $failed = "install failed: $($_.Exception.Message)"
    # Piped into iex, `exit` would close the user's window; an error thrown there
    # doesn't, and `powershell -c` then exits 1.
    if (-not $PSCommandPath) { throw $failed }
    # Run as a file, say so in the exit status.
    Write-Host $failed -ForegroundColor Red
    exit 1
}
if ($PSCommandPath) { exit 0 }
