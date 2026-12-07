//! The engine run natively on Windows, with no WSL. `brindle daemon` listens
//! on loopback TCP alone there (brindle/daemon/peer.py, TCP_ONLY) and writes
//! its port and its start's token to `%USERPROFILE%\.brindle\daemon.json`,
//! whose ACL lets this user alone read it (brindle/private_file.py). The app
//! reads that file, starts the daemon when none runs, and then talks to it as
//! it does everywhere else (`daemon`); a pane's view comes over its WebSocket
//! (`pty_bridge`), as it does from WSL.
//!
//! Which of the two a Windows app uses is `choose`'s: what $BRINDLE_ENGINE
//! says ("native" or "wsl"), else WSL when $BRINDLE_WSL_DISTRO names a distribution, else a native brindle when there
//! is one (the engine the app carries, or `brindle` on PATH), else WSL when it
//! has a distribution, as before there was a native engine.
//!
//! A daemon that died leaves daemon.json, and any local process may take its
//! pid or its port. So the one it names counts as running only while the
//! process with its pid began when it says (lifecycle._is_daemon): the token
//! is sent to nothing else.
//!
//! What decides is compiled everywhere, so its tests run on any OS; what asks
//! Windows is Windows-only.
#![cfg_attr(not(windows), allow(dead_code))]

use std::ffi::{OsStr, OsString};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{mpsc, Mutex};
use std::time::{Duration, Instant};

use serde::Deserialize;

use crate::daemon::{
    daemon_process, lacks_daemon, log_tail, parse_info, pausing, read_info_text, set_step, too_old, DaemonInfo, StartStep, CHECK_TIMEOUT,
    ENGINE_STARTING, START_LOG,
};

/// Where a Windows app finds its daemon.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Mode {
    Native,
    Wsl,
}

/// The mode, given $BRINDLE_ENGINE (anything but "native" and "wsl" is as if
/// unset), $BRINDLE_WSL_DISTRO, whether a native brindle is here, and whether
/// WSL has a distribution (asked only when it matters: it runs wsl.exe).
pub fn choose(
    engine: Option<&str>,
    wsl_distro: Option<&str>,
    native: bool,
    has_distribution: impl FnOnce() -> bool,
) -> Mode {
    match engine.map(|engine| engine.trim().to_ascii_lowercase()).as_deref() {
        Some("native") => return Mode::Native,
        Some("wsl") => return Mode::Wsl,
        _ => {}
    }
    if wsl_distro.is_some_and(|name| !name.trim().is_empty()) {
        return Mode::Wsl;
    }
    if !native && has_distribution() {
        return Mode::Wsl;
    }
    Mode::Native
}

/// The native brindle to start.
#[derive(Clone, Debug, PartialEq)]
pub enum Program {
    /// The engine the app carries: the directory `engine` beside its executable.
    Bundled(PathBuf),
    /// $BRINDLE_BIN, else the first `brindle.exe` on PATH.
    Installed(PathBuf),
}

pub const NOT_INSTALLED: &str = "brindle isn't installed: no `brindle` on PATH, in uv's tool directory or in \
                                 %USERPROFILE%\\.local\\bin";

/// The bundled engine's Python, inside the engine.
fn python(engine: &Path) -> PathBuf {
    engine.join("python").join("python.exe")
}

/// The engine carried by the app whose executable is `exe`, when there is one:
/// the installer puts an app's resources beside its executable.
pub fn bundled_engine_at(exe: &Path) -> Option<PathBuf> {
    let engine = exe.parent()?.join("engine");
    python(&engine).is_file().then_some(engine)
}

/// The brindle the app at `exe` starts: the engine it carries, else
/// `named` ($BRINDLE_BIN), else the first on `path`. The app's own executable
/// is a `brindle.exe` too, and never the one.
pub fn find(exe: &Path, named: Option<&OsStr>, path: &OsStr) -> Option<Program> {
    if let Some(engine) = bundled_engine_at(exe) {
        return Some(Program::Bundled(engine));
    }
    if let Some(named) = named.filter(|named| !named.is_empty()) {
        return Some(Program::Installed(named.into()));
    }
    std::env::split_paths(path)
        .filter(|dir| dir.is_absolute())
        .map(|dir| dir.join("brindle.exe"))
        .find(|bin| bin.is_file() && bin.canonicalize().ok() != exe.canonicalize().ok())
        .map(Program::Installed)
}

/// `program daemon --idle-exit` with `path` for its PATH. It listens on TCP
/// with no flag: Windows has nothing else. The bundled engine's is run as the
/// macOS launcher runs its own (scripts/engine/brindle), its bin first on PATH.
pub fn start_command(program: &Program, path: &OsStr) -> Result<Command, String> {
    let engine = match program {
        Program::Installed(bin) => return Ok(daemon_process(bin, &[], path)),
        Program::Bundled(engine) => engine,
    };
    let build = crate::engine::build_option(&crate::engine::require_build(engine)?);
    let dirs = std::iter::once(engine.join("bin")).chain(std::env::split_paths(path));
    let path = std::env::join_paths(dirs).map_err(|e| format!("PATH: {e}"))?;
    let before = ["-I", "-B", "-X", &build, "-m", "brindle"].map(String::from);
    Ok(daemon_process(&python(engine), &before, &path))
}

/// The files a command `name` may be on Windows, in the order looked for: npm
/// puts a shell script `claude` beside its `claude.cmd`, which Windows can't run.
pub fn command_files(name: &Path) -> Vec<PathBuf> {
    if name.extension().is_some() {
        return vec![name.to_path_buf()];
    }
    ["exe", "cmd", "bat"].iter().map(|ext| name.with_extension(ext)).collect()
}

/// When the process with a pid began, in Windows' ticks; None when none has it.
type BeganOf<'a> = &'a dyn Fn(u32) -> Option<u64>;

/// The daemon daemon.json in brindle's home `home` names, if it still runs (see above).
pub fn running_in(home: &Path, began_of: BeganOf) -> Option<DaemonInfo> {
    #[derive(Deserialize)]
    struct Began {
        began: u64,
    }
    let text = read_info_text(&home.join("daemon.json")).ok()?;
    let info = parse_info(&text).ok().filter(|info| info.port.is_some())?;
    let Began { began } = serde_json::from_str(&text).ok()?;
    (began_of(info.pid)? == began).then_some(DaemonInfo { socket: None, ..info })
}

/// Where `info`'s daemon listens: loopback, whatever `localhost` resolves to.
pub fn address(info: &DaemonInfo) -> Option<SocketAddr> {
    Some((Ipv4Addr::LOCALHOST, info.port?).into())
}

/// Whether `info`'s port takes connections: daemon.json is written a moment before it does.
fn listens(info: &DaemonInfo) -> bool {
    address(info).is_some_and(|at| TcpStream::connect_timeout(&at, CHECK_TIMEOUT).is_ok())
}

/// Whether the daemon found before is still the one that runs in `home`.
pub fn still_running_in(home: &Path, info: &DaemonInfo, began_of: BeganOf) -> bool {
    running_in(home, began_of).is_some_and(|now| now.port == info.port && now.token == info.token)
}

/// A daemon this app started that didn't listen yet when last looked at. Its
/// end is told on `exited`, by the thread that waits for it. `pid` may be a
/// launcher's (uv's brindle.exe), not the daemon's own.
pub struct Starting {
    pid: u32,
    since: Instant,
    exited: mpsc::Receiver<String>,
}

impl Starting {
    /// Start `cmd`, its stderr in `log`, begun afresh.
    fn spawn(mut cmd: Command, log: &Path) -> Result<Starting, String> {
        let file = std::fs::File::create(log).map_err(|e| format!("{}: {e}", log.display()))?;
        hide_console(&mut cmd);
        let mut child = cmd
            .stderr(file)
            .spawn()
            .map_err(|e| format!("couldn't start {} daemon: {e}", Path::new(cmd.get_program()).display()))?;
        let (ended, exited) = mpsc::channel();
        let pid = child.id();
        std::thread::spawn(move || {
            let _ = ended.send(child.wait().map_or_else(|e| e.to_string(), |status| status.to_string()));
        });
        Ok(Starting { pid, since: Instant::now(), exited })
    }
}

/// How often a start looks for the daemon's port.
const LOOK: Duration = Duration::from_millis(100);

/// The daemon running in `home`, started by `start` first if none runs. One
/// that doesn't listen within `patience` stays in `pending` and is waited on
/// by the next call, never started again: that isn't a failure (ENGINE_STARTING).
pub fn ensure_in(
    home: &Path,
    pending: &Mutex<Option<Starting>>,
    began_of: BeganOf,
    start: impl FnOnce() -> Result<Starting, String>,
    patience: Duration,
) -> Result<DaemonInfo, String> {
    // A daemon pausing on its way out still listens, and can't serve this app: the webview asks again.
    let usable = |info: DaemonInfo| {
        if pausing(home, info.pid) {
            return Err(format!("{ENGINE_STARTING}: the previous daemon (pid {}) is pausing", info.pid));
        }
        Ok(info)
    };
    let mut pending = pending.lock().map_err(|e| e.to_string())?;
    let starting = match pending.take() {
        Some(starting) => starting,
        None => match running_in(home, began_of) {
            Some(info) => return usable(info),
            None => start()?,
        },
    };
    set_step(home, Some((StartStep::Starting { pid: starting.pid }, starting.since)));
    let waiting = Instant::now();
    loop {
        if let Some(info) = running_in(home, began_of).filter(listens) {
            return usable(info);
        }
        match starting.exited.recv_timeout(LOOK) {
            Err(mpsc::RecvTimeoutError::Timeout) if waiting.elapsed() <= patience => {}
            Err(mpsc::RecvTimeoutError::Timeout) => {
                let why = format!(
                    "{ENGINE_STARTING}: `brindle daemon` (pid {}) has been starting for {}s",
                    starting.pid,
                    starting.since.elapsed().as_secs()
                );
                *pending = Some(starting);
                return Err(why);
            }
            ended => {
                // One started by someone else in the meantime makes this one exit: that one is used.
                if let Some(info) = running_in(home, began_of) {
                    return usable(info);
                }
                let tail = log_tail(&home.join(START_LOG));
                if lacks_daemon(&tail) {
                    return Err(too_old(None));
                }
                let status = ended.unwrap_or_else(|e| e.to_string());
                return Err(format!("`brindle daemon` exited ({status}): {tail}"));
            }
        }
    }
}

/// No console window for a command the app runs: it has none to share. Its own
/// hidden one is what the daemon's children share in turn. Not a new process
/// group: that would have every pane under the daemon ignore Ctrl+C.
pub fn hide_console(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(not(windows))]
    let _ = cmd;
}

/// Whether the first run may install brindle for the app at `exe` in `mode`:
/// never natively for an app that carries its engine, which `find` always
/// prefers (a second brindle beside it would never run, and can't fix it).
/// In WSL the install is the distribution's own.
pub fn may_install(exe: &Path, mode: Mode) -> bool {
    mode == Mode::Wsl || bundled_engine_at(exe).is_none()
}

/// The first run's install without WSL: uv, psmux (which runs the agents'
/// panes) and brindle, as `setup::INSTALL_SCRIPT` installs them elsewhere.
/// Never for an app that carries its engine (`may_install`).
/// A psmux already here is kept, whatever its version.
/// x64 Python on ARM64 too: loro and cryptography have no ARM64 wheels.
pub const INSTALL_SCRIPT: &str = r#"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Have($name) { [bool](Get-Command $name -ErrorAction SilentlyContinue) }
function Run($what, [scriptblock]$command) {
  Write-Output "==> $what"
  $global:LASTEXITCODE = 0
  try { & $command 2>&1 | ForEach-Object { "$_" } } catch { Write-Output "$_"; exit 1 }
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
if (-not (Have uv)) {
  Run 'installing uv (Python tool installer, https://docs.astral.sh/uv)' {
    Invoke-Expression (Invoke-RestMethod https://astral.sh/uv/install.ps1 -ErrorAction Stop)
  }
  $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
}
if (-not (Have psmux)) {
  Run 'installing psmux' {
    winget install --exact --id marlocarlo.psmux --version 3.4.0 --source winget --accept-source-agreements --accept-package-agreements --disable-interactivity
  }
}
$spec = 'brindle'
if ($env:BRINDLE_VERSION) { $spec = "brindle==$env:BRINDLE_VERSION" }
if ($env:BRINDLE_SOURCE) { $spec = $env:BRINDLE_SOURCE }
Run "installing $spec" { uv tool install --upgrade --python cpython-3.12-windows-x86_64-none $spec }
Write-Output '==> brindle is installed.'
"#;

/// `INSTALL_SCRIPT`, with `path` for its PATH.
pub fn install_command(path: &OsStr) -> Command {
    let mut cmd = Command::new("powershell.exe");
    cmd.args(["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", INSTALL_SCRIPT])
        .env("PATH", path);
    hide_console(&mut cmd);
    cmd
}

/// `path` with the directory winget links commands into (psmux) added last: an
/// app that installed psmux itself still has the PATH from before.
pub fn with_winget_links(path: OsString, local_app_data: Option<&OsStr>) -> Result<OsString, String> {
    let Some(base) = local_app_data.filter(|base| !base.is_empty()) else { return Ok(path) };
    let links = Path::new(base).join("Microsoft").join("WinGet").join("Links");
    let mut dirs: Vec<PathBuf> = std::env::split_paths(&path).collect();
    if !dirs.contains(&links) {
        dirs.push(links);
    }
    std::env::join_paths(dirs).map_err(|e| format!("PATH: {e}"))
}

#[cfg(windows)]
mod run {
    use std::sync::OnceLock;

    use windows::Win32::Foundation::{CloseHandle, FILETIME, STILL_ACTIVE};
    use windows::Win32::System::Threading::{
        GetExitCodeProcess, GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };

    use super::*;
    use crate::daemon::{brindle_home, START_TIMEOUT};

    /// The mode a daemon was found in: it stands for as long as the app runs,
    /// so its requests, its panes and its attachments all go to one engine.
    static SETTLED: OnceLock<Mode> = OnceLock::new();

    /// The start under way, if any.
    static PENDING: Mutex<Option<Starting>> = Mutex::new(None);

    fn found(path: &OsStr) -> Option<Program> {
        find(&std::env::current_exe().ok()?, std::env::var_os("BRINDLE_BIN").as_deref(), path)
    }

    /// Where the app's daemon is. Until one was found, looked at afresh: the
    /// first run may have just installed it.
    pub fn mode() -> Mode {
        SETTLED.get().copied().unwrap_or_else(|| {
            let native = crate::setup::tool_path().ok().and_then(|path| found(&path)).is_some();
            let var = |name| std::env::var(name).ok();
            let (engine, distro) = (var("BRINDLE_ENGINE"), var("BRINDLE_WSL_DISTRO"));
            choose(engine.as_deref(), distro.as_deref(), native, crate::wsl::has_distribution)
        })
    }

    /// As pidctl.windows_began: None for a process that has exited, its record
    /// kept by someone's open handle.
    fn began(pid: u32) -> Option<u64> {
        let mut code = 0;
        let mut times = [FILETIME::default(); 4];
        let [created, exited, kernel, user] = &mut times;
        // SAFETY: the handle is this function's own and closed once; the calls fill what they are given.
        let asked = unsafe {
            let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
            let asked = GetExitCodeProcess(process, &mut code)
                .and_then(|()| GetProcessTimes(process, created, exited, kernel, user));
            let _ = CloseHandle(process);
            asked
        };
        asked.ok()?;
        (code == STILL_ACTIVE.0 as u32)
            .then(|| u64::from(times[0].dwHighDateTime) << 32 | u64::from(times[0].dwLowDateTime))
    }

    fn start(home: &Path) -> Result<Starting, String> {
        let path = crate::setup::tool_path()?;
        let cmd = start_command(&found(&path).ok_or(NOT_INSTALLED)?, &path)?;
        std::fs::create_dir_all(home).map_err(|e| format!("{}: {e}", home.display()))?;
        Starting::spawn(cmd, &home.join(START_LOG))
    }

    fn ensure_native() -> Result<DaemonInfo, String> {
        let home = brindle_home();
        let got = ensure_in(&home, &PENDING, &began, || start(&home), START_TIMEOUT);
        // A daemon still starting is waited on again: its step stands till then.
        if !matches!(&got, Err(why) if why.starts_with(ENGINE_STARTING)) {
            set_step(&home, None);
        }
        got
    }

    /// The daemon of this app's mode, started first if none runs.
    pub fn ensure() -> Result<DaemonInfo, String> {
        let mode = mode();
        let info = match mode {
            Mode::Native => ensure_native(),
            Mode::Wsl => crate::wsl::ensure(),
        }?;
        let _ = SETTLED.set(mode);
        Ok(info)
    }

    /// Whether the daemon found last still runs, asked before its token is sent again.
    pub fn still_running(info: &DaemonInfo) -> bool {
        match mode() {
            Mode::Native => still_running_in(&brindle_home(), info, &began),
            Mode::Wsl => crate::wsl::still_named(info),
        }
    }
}

#[cfg(windows)]
pub use run::{ensure, mode, still_running};

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    /// A fresh directory under target/, with an absolute path no test shares.
    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::current_dir().unwrap().join("target").join("native-engine-test").join(name);
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn touch(file: &Path) {
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, "").unwrap();
    }

    /// daemon.json as a Windows daemon writes it (lifecycle.prepare).
    fn write_info(home: &Path, port: u16, token: &str, pid: u32, began: u64) {
        let text = format!(
            r#"{{"socket": null, "port": {port}, "token": "{token}", "version": "0.9.0", "pid": {pid}, "began": {began}}}"#
        );
        std::fs::write(home.join("daemon.json"), text).unwrap();
    }

    /// A start whose end the test tells.
    fn fake_start() -> (Starting, mpsc::Sender<String>) {
        let (ended, exited) = mpsc::channel();
        (Starting { pid: 7, since: Instant::now(), exited }, ended)
    }

    #[test]
    fn native_engine_mode_on_windows() {
        let unasked = || -> bool { panic!("WSL asked for its distributions") };
        // WSL configured: it wins over a native brindle, as it was before there was one.
        assert_eq!(choose(None, Some("Ubuntu"), true, unasked), Mode::Wsl);
        assert_eq!(choose(None, Some("Ubuntu"), false, unasked), Mode::Wsl);
        // Not configured (unset or blank): a native brindle is used, whatever WSL has.
        assert_eq!(choose(None, None, true, unasked), Mode::Native);
        assert_eq!(choose(None, Some(" "), true, unasked), Mode::Native);
        // No native brindle: the WSL the app used before, else a native first run.
        assert_eq!(choose(None, None, false, || true), Mode::Wsl);
        assert_eq!(choose(None, None, false, || false), Mode::Native);
        // $BRINDLE_ENGINE is over all of that; one it doesn't know is as if unset.
        assert_eq!(choose(Some("native"), Some("Ubuntu"), false, unasked), Mode::Native);
        assert_eq!(choose(Some("wsl"), None, true, unasked), Mode::Wsl);
        assert_eq!(choose(Some("other"), None, false, || true), Mode::Wsl);
    }

    #[test]
    fn native_engine_start_command() {
        let root = scratch("start");
        let exe = root.join("app").join("brindle.exe");
        touch(&exe);
        let bin = root.join("tools").join("brindle.exe");
        touch(&bin);
        // The app's own directory is first on PATH: its brindle.exe is the app, not the engine.
        let path = std::env::join_paths([root.join("app"), root.join("tools")]).unwrap();
        assert_eq!(find(&exe, None, &path), Some(Program::Installed(bin.clone())));
        assert_eq!(find(&exe, Some(OsStr::new("")), &path), Some(Program::Installed(bin.clone())));
        assert_eq!(find(&exe, Some(OsStr::new("mine.exe")), &path), Some(Program::Installed("mine.exe".into())));
        assert_eq!(find(&exe, None, OsStr::new("")), None);

        let cmd = start_command(&Program::Installed(bin.clone()), &path).unwrap();
        assert_eq!(cmd.get_program(), bin);
        assert_eq!(cmd.get_args().collect::<Vec<_>>(), ["daemon", "--idle-exit"]);

        // With an engine beside the app, that engine's, its bin first on PATH; never one with no build.
        let engine = root.join("app").join("engine");
        touch(&python(&engine));
        let bundled = find(&exe, Some(OsStr::new("mine.exe")), &path).unwrap();
        assert_eq!(bundled, Program::Bundled(engine.clone()));
        assert!(start_command(&bundled, &path).unwrap_err().contains("incomplete"));
        std::fs::write(engine.join("BUILD"), "00b2c3\n").unwrap();
        let cmd = start_command(&bundled, &path).unwrap();
        assert_eq!(cmd.get_program(), python(&engine));
        assert_eq!(
            cmd.get_args().collect::<Vec<_>>(),
            ["-I", "-B", "-X", "brindle-build=00b2c3", "-m", "brindle", "daemon", "--idle-exit"]
        );
        let env = cmd.get_envs().find(|(k, _)| *k == "PATH").and_then(|(_, v)| v).unwrap();
        assert_eq!(std::env::split_paths(env).next(), Some(engine.join("bin")));
    }

    #[test]
    fn native_engine_first_run_never_installs_beside_a_bundled_engine() {
        let root = scratch("may-install");
        let exe = root.join("brindle.exe");
        touch(&exe);
        assert!(may_install(&exe, Mode::Native));
        touch(&python(&root.join("engine")));
        assert!(!may_install(&exe, Mode::Native));
        assert!(may_install(&exe, Mode::Wsl));
    }

    /// The app as the release job's smoke test installed it (app-release.yml,
    /// `windows`): it finds the engine it carries, can start its daemon, and
    /// offers no install.
    #[test]
    #[ignore = "needs an installed app: BRINDLE_INSTALLED_EXE (app-release.yml runs it)"]
    fn native_engine_installed_app_finds_its_bundled_engine() {
        let exe = PathBuf::from(std::env::var_os("BRINDLE_INSTALLED_EXE").expect("BRINDLE_INSTALLED_EXE"));
        let engine = exe.parent().unwrap().join("engine");
        let program = find(&exe, None, OsStr::new("")).expect("no brindle found for the installed app");
        assert_eq!(program, Program::Bundled(engine.clone()));
        let cmd = start_command(&program, OsStr::new("")).unwrap();
        assert_eq!(cmd.get_program(), python(&engine));
        assert!(!may_install(&exe, Mode::Native));
    }

    #[test]
    fn native_engine_tools_are_files_windows_can_run() {
        let files = command_files(Path::new("claude"));
        assert_eq!(files, ["claude.exe", "claude.cmd", "claude.bat"].map(PathBuf::from));
        assert_eq!(command_files(Path::new("my.cmd")), [PathBuf::from("my.cmd")]);
    }

    #[test]
    fn native_engine_reads_the_token_file_and_connects_to_loopback() {
        let home = scratch("token-file");
        let began = |pid: u32| (pid == 42).then_some(134_000_000_000_000_000);
        assert_eq!(running_in(&home, &began), None);
        write_info(&home, 47321, "tok", 42, 134_000_000_000_000_000);
        let info = running_in(&home, &began).unwrap();
        assert_eq!((info.token.as_str(), info.pid, info.socket.is_none()), ("tok", 42, true));
        assert_eq!(address(&info), Some("127.0.0.1:47321".parse().unwrap()));
        assert!(still_running_in(&home, &info, &began));
        // Its pid is another process's now, or no one's: nothing is sent to its port.
        assert_eq!(running_in(&home, &|_| Some(134_000_000_000_000_001)), None);
        assert!(!still_running_in(&home, &info, &|_| None));
        // A daemon restarted since has another token.
        write_info(&home, 47321, "next", 42, 134_000_000_000_000_000);
        assert!(!still_running_in(&home, &info, &began));
        // With no `began` (a daemon.json from WSL or an old brindle) it can't be told: not trusted.
        std::fs::write(home.join("daemon.json"), r#"{"socket": null, "port": 1, "token": "t", "pid": 42}"#).unwrap();
        assert_eq!(running_in(&home, &began), None);
    }

    #[test]
    fn native_engine_waits_on_one_start_until_the_daemon_listens() {
        let home = scratch("ensure");
        let pending = Mutex::new(None);
        let began = |pid: u32| (pid == 42).then_some(5);
        let never = || -> Result<Starting, String> { panic!("a second daemon was started") };

        // Not listening yet: still starting, not failed, and the next call waits on the same one.
        let (starting, _ended) = fake_start();
        let got = ensure_in(&home, &pending, &began, || Ok(starting), Duration::ZERO);
        assert!(got.unwrap_err().starts_with(ENGINE_STARTING));
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        write_info(&home, listener.local_addr().unwrap().port(), "tok", 42, 5);
        assert_eq!(ensure_in(&home, &pending, &began, never, Duration::ZERO).unwrap().token, "tok");
        assert!(pending.lock().unwrap().is_none());
        // It runs: found, not started. Pausing on its way out, it is waited on instead.
        assert!(ensure_in(&home, &pending, &began, never, Duration::ZERO).is_ok());
        std::fs::write(home.join("daemon-pausing"), "42").unwrap();
        assert!(ensure_in(&home, &pending, &began, never, Duration::ZERO).unwrap_err().starts_with(ENGINE_STARTING));

        // One that exits has failed, with what it said; the next call starts another.
        std::fs::remove_file(home.join("daemon.json")).unwrap();
        std::fs::write(home.join(START_LOG), "no psmux\n").unwrap();
        let (starting, ended) = fake_start();
        ended.send("exit code: 1".into()).unwrap();
        let why = ensure_in(&home, &pending, &began, || Ok(starting), Duration::ZERO).unwrap_err();
        assert!(why.contains("exit code: 1") && why.contains("no psmux"), "{why}");
        assert!(pending.lock().unwrap().is_none());
        set_step(&home, None);
    }
}
