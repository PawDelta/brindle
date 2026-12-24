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
//! The engine the app carries is in a folder of its build, `engine\<BUILD>`,
//! which `engine\BUILD` names (scripts/build_engine_windows.py): an update
//! writes the new build's folder beside the old one, whose daemon and psmux
//! servers still run (Windows won't overwrite a running file). The new app
//! tells the old build's daemon by where its program is (`judge`) and has it
//! stop, which pauses its sessions, then starts its own build's, which
//! resumes them (`ensure_in`), as macOS moves to a new build's daemon. An old
//! build's folder is removed once nothing runs from it (`sweep`).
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

/// The file in the engines folder naming the build the app carries.
const POINTER: &str = "BUILD";

/// Whether `name` is a build's (its BUILD's text: hex, as `engine::require_build` checks it).
fn is_build_name(name: &OsStr) -> bool {
    name.to_str().is_some_and(|name| !name.is_empty() && name.len() <= 64 && name.bytes().all(|b| b.is_ascii_hexdigit()))
}

/// The engine carried by the app whose executable is `exe`, when there is one:
/// the installer puts an app's resources beside its executable, its engine in
/// `engine\<BUILD>` with `engine\BUILD` naming that build. An older build's
/// folder beside it, or the flat `engine\python` of an app from before, is
/// never this app's.
pub fn bundled_engine_at(exe: &Path) -> Option<PathBuf> {
    let engines = exe.parent()?.join("engine");
    let build = std::fs::read_to_string(engines.join(POINTER)).ok()?;
    let build = OsStr::new(build.trim());
    let engine = engines.join(build);
    (is_build_name(build) && python(&engine).is_file()).then_some(engine)
}

/// Whether `path` is `dir` or inside it, as Windows compares paths (ignoring
/// ASCII case): for a process's program, which Windows may spell otherwise.
fn within(path: &Path, dir: &Path) -> bool {
    let mut parts = path.components();
    dir.components().all(|d| parts.next().is_some_and(|p| p.as_os_str().eq_ignore_ascii_case(d.as_os_str())))
}

/// Whose a running daemon is, to an app whose engine is `own`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Running {
    /// This app's engine's: used.
    Own,
    /// Another build's of this app's engines folder (from before an update):
    /// asked to stop, and this build's started in its place.
    OtherBuild,
    /// Another install's, or one whose program can't be told: used, as before
    /// there were builds; nothing is stopped that can't be told to be this app's.
    Other,
}

/// Whose the daemon running `image` (its program, None when it can't be
/// read) is, to an app whose engine is `own` (`engine\<BUILD>`).
pub fn judge(own: &Path, image: Option<&Path>) -> Running {
    let Some(image) = image else { return Running::Other };
    if within(image, own) {
        return Running::Own;
    }
    match own.parent() {
        Some(engines) if within(image, engines) => Running::OtherBuild,
        _ => Running::Other,
    }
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

/// What a Windows daemon's daemon.json says besides `DaemonInfo`: when its
/// process began, and whether its port has listened (lifecycle's
/// Server.startup writes the file again saying so; one still starting hasn't).
#[derive(Deserialize)]
struct Recorded {
    began: u64,
    #[serde(default)]
    listening: bool,
}

/// The daemon daemon.json in brindle's home `home` names, and what else it
/// says, if it still runs (see above).
fn recorded_in(home: &Path, began_of: BeganOf) -> Option<(DaemonInfo, Recorded)> {
    let text = read_info_text(&home.join("daemon.json")).ok()?;
    let info = parse_info(&text).ok().filter(|info| info.port.is_some())?;
    let recorded: Recorded = serde_json::from_str(&text).ok()?;
    (began_of(info.pid)? == recorded.began).then_some((DaemonInfo { socket: None, ..info }, recorded))
}

/// The daemon daemon.json in brindle's home `home` names, if it still runs (see above).
pub fn running_in(home: &Path, began_of: BeganOf) -> Option<DaemonInfo> {
    recorded_in(home, began_of).map(|(info, _)| info)
}

/// Whether `info`'s daemon, still the one that runs in `home`, has stopped
/// serving: it said its port listened, its port refuses connections now
/// (`refuses`), it isn't renewing the sign-in (`saving`), and it isn't pausing
/// on its way out (it closes its listener to pause its sessions). Pausing is read after the refusal: a daemon says
/// so before it closes its listener, so one that began its pause meanwhile is seen. On Windows asyncio closed a daemon's listener
/// for good when an accept failed, and the daemon ran on: its port refused
/// every app ("the brindle daemon is unreachable") until the person ended it.
/// A daemon slow to answer still takes connections: it never refuses.
fn stopped_listening(home: &Path, info: &DaemonInfo, began_of: BeganOf, refuses: &dyn Fn(&DaemonInfo) -> bool) -> bool {
    recorded_in(home, began_of).is_some_and(|(now, recorded)| {
        recorded.listening && now.port == info.port && now.token == info.token
    }) && refuses(info)
        && !pausing(home, info.pid)
        && !crate::daemon::saving(home, info.pid)
}

/// Whether `info`'s port refuses a connection now: nothing listens there. Not
/// an answer that is late, nor any other failure: those can't be told apart
/// from a daemon at work.
fn refuses(info: &DaemonInfo) -> bool {
    address(info).is_some_and(|at| {
        TcpStream::connect_timeout(&at, CHECK_TIMEOUT).is_err_and(|e| e.kind() == std::io::ErrorKind::ConnectionRefused)
    })
}

/// Ends the daemon process `pid` that began at `began` (Windows' ticks, as
/// its daemon.json says), only while `still` holds when asked right before
/// the end: Ok(false) when it no longer does, or `pid` is another process now.
type End<'a> = &'a dyn Fn(u32, u64, &dyn Fn() -> bool) -> Result<bool, String>;

/// How `ensure_in` tells a daemon that stopped serving, and ends it.
pub struct Stale<'a> {
    /// Whether its port refuses connections now (`refuses`).
    pub refuses: &'a dyn Fn(&DaemonInfo) -> bool,
    pub end: End<'a>,
}

/// End `info`'s daemon, which runs and has stopped serving
/// (`stopped_listening`), so this build's can start in its place. All of it
/// is asked again right before it is ended (`end`): still the daemon that
/// runs in `home`, still not listening; and the process ended is the one
/// whose start time was checked (on Windows, through one handle).
fn end_stopped(home: &Path, info: &DaemonInfo, began_of: BeganOf, stale: &Stale) -> Result<(), String> {
    let Some((_, recorded)) = recorded_in(home, began_of).filter(|(now, _)| now.token == info.token) else {
        return Err(format!("{ENGINE_STARTING}: the previous daemon (pid {}) has changed", info.pid));
    };
    let still = || stopped_listening(home, info, began_of, stale.refuses);
    match (stale.end)(info.pid, recorded.began, &still) {
        Ok(true) => Ok(()),
        Ok(false) => Err(format!("{ENGINE_STARTING}: the previous daemon (pid {}) has changed", info.pid)),
        Err(why) => Err(format!("couldn't end the brindle daemon (pid {}) that no longer listens: {why}", info.pid)),
    }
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

/// What an older build's daemon answered when asked to stop.
#[derive(Clone, Debug, PartialEq)]
pub enum Stop {
    /// It stops, pausing its sessions on the way out.
    Sent,
    /// It can't be asked (one from before `/v1/engine/stop`): it is used as it is.
    Refused,
    /// The request didn't get through; asked again next time.
    Failed(String),
}

/// The stop asked of an older build's daemon, by its token.
struct Asked {
    token: String,
    refused: bool,
    since: Instant,
}

/// What `ensure_in` keeps between calls: the start under way, and the older
/// build's daemon asked to stop, so neither is done twice.
#[derive(Default)]
pub struct Pending {
    starting: Option<Starting>,
    asked: Option<Asked>,
}

impl Pending {
    pub const fn new() -> Pending {
        Pending { starting: None, asked: None }
    }
}

/// The daemon `info`, unless it is pausing on its way out: it still listens,
/// and can't serve this app (the webview asks again).
fn usable(home: &Path, info: DaemonInfo) -> Result<DaemonInfo, String> {
    if pausing(home, info.pid) {
        return Err(format!("{ENGINE_STARTING}: the previous daemon (pid {}) is pausing", info.pid));
    }
    Ok(info)
}

/// The daemon running in `home`, started by `start` first if none runs. One
/// that doesn't listen within `patience` stays in `pending` and is waited on
/// by the next call, never started again: that isn't a failure (ENGINE_STARTING).
/// One `judge` finds an older build's is asked to stop (`stop`, once), and
/// this build's started once it has gone (`replace`). One that runs and has
/// stopped serving, whoever's build it is, can't be asked anything: it is
/// ended (`stale`, `end_stopped`) and this build's started in its place.
#[allow(clippy::too_many_arguments)]
pub fn ensure_in(
    home: &Path,
    pending: &Mutex<Pending>,
    began_of: BeganOf,
    judge: impl FnOnce(&DaemonInfo) -> Running,
    stop: impl FnOnce(&DaemonInfo) -> Stop,
    stale: &Stale,
    start: impl FnOnce() -> Result<Starting, String>,
    patience: Duration,
) -> Result<DaemonInfo, String> {
    let mut pending = pending.lock().map_err(|e| e.to_string())?;
    let starting = match pending.starting.take() {
        Some(starting) => starting,
        None => match running_in(home, began_of) {
            Some(info) if stopped_listening(home, &info, began_of, stale.refuses) => {
                end_stopped(home, &info, began_of, stale)?;
                pending.asked = None;
                start()?
            }
            Some(info) if judge(&info) == Running::OtherBuild => {
                return replace(home, &mut pending, info, began_of, stop)
            }
            Some(info) => return usable(home, info),
            None => {
                pending.asked = None;
                start()?
            }
        },
    };
    set_step(home, Some((StartStep::Starting { pid: starting.pid }, starting.since)));
    let waiting = Instant::now();
    loop {
        if let Some(info) = running_in(home, began_of).filter(listens) {
            return usable(home, info);
        }
        match starting.exited.recv_timeout(LOOK) {
            Err(mpsc::RecvTimeoutError::Timeout) if waiting.elapsed() <= patience => {}
            Err(mpsc::RecvTimeoutError::Timeout) => {
                let why = format!(
                    "{ENGINE_STARTING}: `brindle daemon` (pid {}) has been starting for {}s",
                    starting.pid,
                    starting.since.elapsed().as_secs()
                );
                pending.starting = Some(starting);
                return Err(why);
            }
            ended => {
                // One started by someone else in the meantime makes this one exit: that one is used.
                if let Some(info) = running_in(home, began_of) {
                    return usable(home, info);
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

/// `info`'s daemon is an older build's of this app (from before an update):
/// ask it to stop, once (a second call while it goes asks nothing again). It
/// pauses its sessions on its way out (lifecycle.pause_for_exit), and leaves
/// their psmux servers running; until it has gone the answer is
/// ENGINE_STARTING (the webview asks again), and the call that finds it gone
/// starts this build's daemon, which resumes them. One that refuses the
/// request (from before `/v1/engine/stop`) is used as it is.
fn replace(
    home: &Path,
    pending: &mut Pending,
    info: DaemonInfo,
    began_of: BeganOf,
    stop: impl FnOnce(&DaemonInfo) -> Stop,
) -> Result<DaemonInfo, String> {
    let asked = pending.asked.as_ref().filter(|asked| asked.token == info.token);
    let since = match asked {
        Some(asked) if asked.refused => return usable(home, info),
        Some(asked) => asked.since,
        // Already on its way out: nothing to ask.
        None if pausing(home, info.pid) => Instant::now(),
        None => {
            // Read again right before asking: only the daemon that runs now is told to stop.
            if !still_running_in(home, &info, began_of) {
                return Err(format!("{ENGINE_STARTING}: the previous daemon (pid {}) has changed", info.pid));
            }
            let refused = match stop(&info) {
                Stop::Sent => false,
                Stop::Refused => true,
                Stop::Failed(why) => {
                    return Err(format!(
                        "{ENGINE_STARTING}: couldn't ask the previous build's daemon (pid {}) to stop: {why}",
                        info.pid
                    ))
                }
            };
            let since = Instant::now();
            pending.asked = Some(Asked { token: info.token.clone(), refused, since });
            if refused {
                return usable(home, info);
            }
            since
        }
    };
    set_step(home, Some((StartStep::Stopping { pid: info.pid }, since)));
    Err(format!("{ENGINE_STARTING}: the previous build's daemon (pid {}) is pausing its sessions", info.pid))
}

/// What the sweep may remove of an app from before builds had folders: its flat engine's parts.
const FLAT_DIRS: [&str; 3] = ["python", "bin", "licenses"];
const FLAT_FILES: [&str; 1] = [".stamp"];
/// What a candidate is renamed to before it is removed (`sweep`): a removal cut short is finished later.
const SWEEPING: &str = ".sweep-";

/// Whether `meta` is of a plain file or directory: no symlink, and on
/// Windows no junction or other reparse point, which would lead the sweep
/// out of the engines folder.
fn plain(meta: &std::fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
        if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return false;
        }
    }
    !meta.file_type().is_symlink()
}

/// What in `engines` (an app's engines folder) the sweep may remove for an
/// app of build `own`: each other build's folder, the flat engine's parts and
/// a removal cut short, each a plain file or directory right in `engines`.
/// Nothing else there, nor anything a link leads to, is ever touched.
fn sweep_candidates(engines: &Path, own: &OsStr) -> Vec<PathBuf> {
    let Ok(entries) = std::fs::read_dir(engines) else { return Vec::new() };
    let mut found: Vec<PathBuf> = entries
        .filter_map(|entry| entry.ok().map(|entry| entry.path()))
        .filter(|path| {
            let (Some(name), Ok(meta)) = (path.file_name(), std::fs::symlink_metadata(path)) else { return false };
            let text = name.to_string_lossy();
            plain(&meta)
                && if meta.is_dir() {
                    (is_build_name(name) && !name.eq_ignore_ascii_case(own))
                        || FLAT_DIRS.contains(&text.as_ref())
                        || text.starts_with(SWEEPING)
                } else {
                    FLAT_FILES.contains(&text.as_ref()) || text.starts_with(SWEEPING)
                }
        })
        .collect();
    found.sort();
    found
}

/// Remove the older builds' engines beside `own` (this app's `engine\<BUILD>`)
/// that nothing runs from, and return what it removed. `images`: the
/// program of every running process it can read, or None when they can't
/// be listed. Each candidate (`sweep_candidates`) is kept while any program
/// is inside it, and all are kept when the list can't be had (unknown is
/// left). The list is read again right before each one is acted on, then the
/// candidate is renamed out of the way (`rename`), which Windows refuses
/// while anything in it is in use, and only a renamed one is removed
/// (`remove`): nothing can start from it any more, so a removal cut short
/// breaks nothing running, and the next sweep finishes it.
pub fn sweep(
    own: &Path,
    images: impl Fn() -> Option<Vec<PathBuf>>,
    rename: impl Fn(&Path, &Path) -> std::io::Result<()>,
    remove: impl Fn(&Path) -> std::io::Result<()>,
) -> Vec<PathBuf> {
    let (Some(engines), Some(own_name)) = (own.parent(), own.file_name()) else { return Vec::new() };
    let candidates = sweep_candidates(engines, own_name);
    let used = |images: &[PathBuf], path: &Path| images.iter().any(|image| within(image, path));
    let Some(first) = (!candidates.is_empty()).then(&images).flatten() else { return Vec::new() };
    let mut removed = Vec::new();
    for path in candidates.into_iter().filter(|path| !used(&first, path)) {
        let Some(now) = images() else { break };
        if used(&now, &path) {
            continue;
        }
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        let doomed = if name.starts_with(SWEEPING) {
            path.clone()
        } else {
            let to = engines.join(format!("{SWEEPING}{name}-{}", std::process::id()));
            if rename(&path, &to).is_err() {
                continue;
            }
            to
        };
        if remove(&doomed).is_ok() {
            removed.push(path);
        }
    }
    removed
}

/// Remove `path`, never through a link: a directory with all in it, or a file.
pub fn remove_plain(path: &Path) -> std::io::Result<()> {
    let meta = std::fs::symlink_metadata(path)?;
    if meta.is_dir() && plain(&meta) {
        std::fs::remove_dir_all(path)
    } else {
        std::fs::remove_file(path)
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
    use std::os::windows::ffi::OsStringExt;
    use std::sync::{Once, OnceLock};

    use windows::core::{HRESULT, PWSTR};
    use windows::Win32::Foundation::{CloseHandle, ERROR_NO_MORE_FILES, FILETIME, STILL_ACTIVE};
    use windows::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
    };
    use windows::Win32::System::Threading::{
        GetExitCodeProcess, GetProcessTimes, OpenProcess, QueryFullProcessImageNameW, TerminateProcess,
        WaitForSingleObject, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
        PROCESS_TERMINATE,
    };

    use super::*;
    use crate::daemon::{brindle_home, START_TIMEOUT};

    /// The mode a daemon was found in: it stands for as long as the app runs,
    /// so its requests, its panes and its attachments all go to one engine.
    static SETTLED: OnceLock<Mode> = OnceLock::new();

    /// The start under way and the older build's daemon asked to stop, if any.
    static PENDING: Mutex<Pending> = Mutex::new(Pending::new());

    /// The older builds' engines are swept once per run of the app.
    static SWEPT: Once = Once::new();

    /// The program the process `pid` runs, when it can be read.
    fn image_of(pid: u32) -> Option<PathBuf> {
        let mut name = vec![0u16; 32768];
        let mut len = name.len() as u32;
        // SAFETY: the handle is this function's own and closed once; the call fills the buffer it is given, up to `len`.
        unsafe {
            let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid).ok()?;
            let asked = QueryFullProcessImageNameW(process, PROCESS_NAME_WIN32, PWSTR(name.as_mut_ptr()), &mut len);
            let _ = CloseHandle(process);
            asked.ok()?;
        }
        Some(PathBuf::from(OsString::from_wide(&name[..len as usize])))
    }

    /// The programs of the running processes that can be read (one of another
    /// user's, or a protected one, is left out: the sweep's rename stands in
    /// for those), or None when the processes can't all be listed.
    fn images() -> Option<Vec<PathBuf>> {
        let mut pids = Vec::new();
        // SAFETY: the snapshot handle is this function's own and closed once; each call fills the entry it is given.
        let complete = unsafe {
            let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0).ok()?;
            let mut entry = PROCESSENTRY32W { dwSize: std::mem::size_of::<PROCESSENTRY32W>() as u32, ..Default::default() };
            let mut next = Process32FirstW(snapshot, &mut entry);
            let complete = loop {
                match next {
                    Ok(()) => pids.push(entry.th32ProcessID),
                    Err(e) => break e.code() == HRESULT::from_win32(ERROR_NO_MORE_FILES.0),
                }
                next = Process32NextW(snapshot, &mut entry);
            };
            let _ = CloseHandle(snapshot);
            complete
        };
        complete.then(|| pids.into_iter().filter_map(image_of).collect())
    }

    /// Ask the daemon `info` to stop as `brindle daemon stop` does on Windows.
    fn ask_to_stop(info: &DaemonInfo) -> Stop {
        match crate::daemon::post_status(info, "/v1/engine/stop") {
            Ok(202) => Stop::Sent,
            Ok(404) => Stop::Refused,
            Ok(status) => Stop::Failed(format!("HTTP {status}")),
            Err(e) => Stop::Failed(e.to_string()),
        }
    }

    /// This app's own engine, when it carries one.
    fn own_engine() -> Option<PathBuf> {
        bundled_engine_at(&std::env::current_exe().ok()?)
    }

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

    /// How long an ended daemon has to be gone, in milliseconds.
    const END_WAIT_MS: u32 = 2_000;

    /// End the daemon process `pid` (an `End`): one handle reads that it still
    /// runs and began at `began`, then `still` is asked, then it is ended
    /// through that handle and waited on. A pid that came round again is
    /// another process's and is left alone (Ok(false)).
    fn end_daemon(pid: u32, began: u64, still: &dyn Fn() -> bool) -> Result<bool, String> {
        let access = PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE | PROCESS_SYNCHRONIZE;
        // SAFETY: the handle is this function's own and closed once; the calls fill what they are given.
        unsafe {
            let process = OpenProcess(access, false, pid).map_err(|e| e.to_string())?;
            let ended = (|| -> Result<bool, String> {
                let mut code = 0;
                let mut times = [FILETIME::default(); 4];
                let [created, exited, kernel, user] = &mut times;
                GetExitCodeProcess(process, &mut code).map_err(|e| e.to_string())?;
                GetProcessTimes(process, created, exited, kernel, user).map_err(|e| e.to_string())?;
                let began_now = u64::from(times[0].dwHighDateTime) << 32 | u64::from(times[0].dwLowDateTime);
                if code != STILL_ACTIVE.0 as u32 || began_now != began || !still() {
                    return Ok(false);
                }
                TerminateProcess(process, 1).map_err(|e| e.to_string())?;
                let _ = WaitForSingleObject(process, END_WAIT_MS);
                Ok(true)
            })();
            let _ = CloseHandle(process);
            ended
        }
    }

    fn start(home: &Path) -> Result<Starting, String> {
        let path = crate::setup::tool_path()?;
        let cmd = start_command(&found(&path).ok_or(NOT_INSTALLED)?, &path)?;
        std::fs::create_dir_all(home).map_err(|e| format!("{}: {e}", home.display()))?;
        Starting::spawn(cmd, &home.join(START_LOG))
    }

    fn ensure_native() -> Result<DaemonInfo, String> {
        let home = brindle_home();
        let own = own_engine();
        // Only a daemon running from this app's own engines folder is ever asked to stop.
        let judged = |info: &DaemonInfo| own.as_deref().map_or(Running::Other, |own| judge(own, image_of(info.pid).as_deref()));
        let stale = Stale { refuses: &refuses, end: &end_daemon };
        let got = ensure_in(&home, &PENDING, &began, judged, ask_to_stop, &stale, || start(&home), START_TIMEOUT);
        // A daemon still starting is waited on again: its step stands till then.
        if !matches!(&got, Err(why) if why.starts_with(ENGINE_STARTING)) {
            set_step(&home, None);
        }
        if let (Ok(_), Some(own)) = (&got, own) {
            SWEPT.call_once(|| {
                std::thread::spawn(move || sweep(&own, images, |from, to| std::fs::rename(from, to), remove_plain));
            });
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

    /// The engine of build `build` in the engines folder `engines`, as the
    /// installer lays it out (python.exe; no BUILD inside), and the pointer
    /// naming it when `current`.
    fn install_build(engines: &Path, build: &str, current: bool) -> PathBuf {
        let engine = engines.join(build);
        touch(&python(&engine));
        if current {
            std::fs::write(engines.join(POINTER), format!("{build}\n")).unwrap();
        }
        engine
    }

    /// daemon.json as a Windows daemon writes it (lifecycle.prepare).
    fn write_info(home: &Path, port: u16, token: &str, pid: u32, began: u64) {
        let text = format!(
            r#"{{"socket": null, "port": {port}, "token": "{token}", "version": "0.9.0", "pid": {pid}, "began": {began}}}"#
        );
        std::fs::write(home.join("daemon.json"), text).unwrap();
    }

    /// daemon.json as a Windows daemon writes it again once its port listens (lifecycle's Server.startup).
    fn write_listening(home: &Path, port: u16, token: &str, pid: u32, began: u64) {
        let text = format!(
            r#"{{"socket": null, "port": {port}, "token": "{token}", "version": "0.9.0", "pid": {pid}, "began": {began}, "listening": true}}"#
        );
        std::fs::write(home.join("daemon.json"), text).unwrap();
    }

    fn never_end(_: u32, _: u64, _: &dyn Fn() -> bool) -> Result<bool, String> {
        panic!("a daemon was ended")
    }

    /// The daemons these tests find listen, or never said they did: none is ended.
    const NEVER_ENDED: Stale<'static> = Stale { refuses: &refuses, end: &never_end };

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
        let engine = install_build(&root.join("app").join("engine"), "00b2c3", true);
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
        install_build(&root.join("engine"), "0a1b", true);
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
        let engines = exe.parent().unwrap().join("engine");
        let engine = engines.join(std::fs::read_to_string(engines.join(POINTER)).unwrap().trim());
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
        let pending = Mutex::new(Pending::new());
        let began = |pid: u32| (pid == 42).then_some(5);
        let never = || -> Result<Starting, String> { panic!("a second daemon was started") };
        let ensure = |start: &dyn Fn() -> Result<Starting, String>| {
            ensure_in(&home, &pending, &began, |_| Running::Own, |_| panic!("asked to stop"), &NEVER_ENDED, start, Duration::ZERO)
        };

        // Not listening yet: still starting, not failed, and the next call waits on the same one.
        let (starting, _ended) = fake_start();
        let starting = std::cell::Cell::new(Some(starting));
        let got = ensure(&|| Ok(starting.take().unwrap()));
        assert!(got.unwrap_err().starts_with(ENGINE_STARTING));
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        write_info(&home, listener.local_addr().unwrap().port(), "tok", 42, 5);
        assert_eq!(ensure(&never).unwrap().token, "tok");
        assert!(pending.lock().unwrap().starting.is_none());
        // It runs: found, not started. Pausing on its way out, it is waited on instead.
        assert!(ensure(&never).is_ok());
        std::fs::write(home.join("daemon-pausing"), "42").unwrap();
        assert!(ensure(&never).unwrap_err().starts_with(ENGINE_STARTING));

        // One that exits has failed, with what it said; the next call starts another.
        std::fs::remove_file(home.join("daemon.json")).unwrap();
        std::fs::write(home.join(START_LOG), "no psmux\n").unwrap();
        let (starting, ended) = fake_start();
        ended.send("exit code: 1".into()).unwrap();
        let starting = std::cell::Cell::new(Some(starting));
        let why = ensure(&|| Ok(starting.take().unwrap())).unwrap_err();
        assert!(why.contains("exit code: 1") && why.contains("no psmux"), "{why}");
        assert!(pending.lock().unwrap().starting.is_none());
        set_step(&home, None);
    }

    #[test]
    fn native_engine_update_while_running_the_app_runs_its_own_builds_engine() {
        let root = scratch("own-build");
        let exe = root.join("brindle.exe");
        touch(&exe);
        let engines = root.join("engine");
        // The previous version's folder and an app from before builds had folders, left by the update.
        install_build(&engines, "00aa", false);
        touch(&python(&engines));
        assert_eq!(bundled_engine_at(&exe), None, "no pointer: no engine of this app's");
        let own = install_build(&engines, "00bb", true);
        assert_eq!(bundled_engine_at(&exe), Some(own));
        // A pointer that names no build, or a build that isn't there, is no engine.
        for pointer in ["../00aa", "", "00cc"] {
            std::fs::write(engines.join(POINTER), pointer).unwrap();
            assert_eq!(bundled_engine_at(&exe), None, "{pointer:?}");
        }
    }

    #[test]
    fn native_engine_update_while_running_tells_its_own_daemon_from_an_older_builds() {
        let engines = Path::new("C:/Users/me/AppData/Local/brindle/engine");
        let own = engines.join("00bb");
        let table = [
            (Some(own.join("python/python.exe")), Running::Own),
            // Windows may spell the path in another case.
            (Some(PathBuf::from("c:/users/ME/AppData/Local/brindle/ENGINE/00BB/python/python.exe")), Running::Own),
            (Some(engines.join("00aa/python/python.exe")), Running::OtherBuild),
            (Some(engines.join("python/python.exe")), Running::OtherBuild),
            (Some(engines.join("00bbc/python/python.exe")), Running::OtherBuild),
            (Some(PathBuf::from("C:/Users/me/.local/bin/brindle.exe")), Running::Other),
            (None, Running::Other),
        ];
        for (image, want) in table {
            assert_eq!(judge(&own, image.as_deref()), want, "{image:?}");
        }
    }

    #[test]
    fn native_engine_update_while_running_an_older_builds_daemon_is_asked_to_stop_once_then_replaced() {
        let home = scratch("replace");
        let pending = Mutex::new(Pending::new());
        let began = |pid: u32| match pid {
            42 => Some(5),
            43 => Some(6),
            _ => None,
        };
        let judge = |info: &DaemonInfo| if info.pid == 42 { Running::OtherBuild } else { Running::Own };
        let never = || -> Result<Starting, String> { panic!("started while the old daemon runs") };
        let ask_again = |_: &DaemonInfo| -> Stop { panic!("asked to stop again") };
        let old = TcpListener::bind("127.0.0.1:0").unwrap();
        write_info(&home, old.local_addr().unwrap().port(), "old", 42, 5);

        // daemon.json changes between finding the old daemon and asking it: nothing is asked.
        let changed = |info: &DaemonInfo| {
            write_info(&home, old.local_addr().unwrap().port(), "restarted", 42, 5);
            judge(info)
        };
        let why = ensure_in(&home, &pending, &began, changed, ask_again, &NEVER_ENDED, never, Duration::ZERO).unwrap_err();
        assert!(why.starts_with(ENGINE_STARTING), "{why}");

        // Asked once; while it runs, and then while it pauses its sessions, not again and nothing started.
        let asked = std::cell::Cell::new(0);
        let stop = |info: &DaemonInfo| {
            assert_eq!(info.token, "restarted");
            asked.set(asked.get() + 1);
            Stop::Sent
        };
        assert!(ensure_in(&home, &pending, &began, judge, stop, &NEVER_ENDED, never, Duration::ZERO).is_err());
        assert_eq!(asked.get(), 1);
        assert!(ensure_in(&home, &pending, &began, judge, ask_again, &NEVER_ENDED, never, Duration::ZERO).is_err());
        std::fs::write(home.join("daemon-pausing"), "42").unwrap();
        let why = ensure_in(&home, &pending, &began, judge, ask_again, &NEVER_ENDED, never, Duration::ZERO).unwrap_err();
        assert!(why.starts_with(ENGINE_STARTING), "{why}");

        // Gone: this build's daemon is started, and used once it listens.
        std::fs::remove_file(home.join("daemon.json")).unwrap();
        std::fs::remove_file(home.join("daemon-pausing")).unwrap();
        let (starting, _ended) = fake_start();
        assert!(ensure_in(&home, &pending, &began, judge, ask_again, &NEVER_ENDED, || Ok(starting), Duration::ZERO).is_err());
        let new = TcpListener::bind("127.0.0.1:0").unwrap();
        write_info(&home, new.local_addr().unwrap().port(), "new", 43, 6);
        let info = ensure_in(&home, &pending, &began, judge, ask_again, &NEVER_ENDED, never, Duration::ZERO).unwrap();
        assert_eq!(info.token, "new");

        // One that can't be asked (from before /v1/engine/stop) is used as it is, and not asked again.
        write_info(&home, old.local_addr().unwrap().port(), "older", 42, 5);
        let refuse = |_: &DaemonInfo| Stop::Refused;
        assert_eq!(ensure_in(&home, &pending, &began, judge, refuse, &NEVER_ENDED, never, Duration::ZERO).unwrap().token, "older");
        assert_eq!(ensure_in(&home, &pending, &began, judge, ask_again, &NEVER_ENDED, never, Duration::ZERO).unwrap().token, "older");
        set_step(&home, None);
    }

    /// A daemon whose process runs and whose record says its port listened,
    /// though nothing listens there now (asyncio closed its listener after a
    /// failed accept and it ran on): the app ends it and starts its own, not
    /// "the brindle daemon is unreachable" forever. Nothing is ended that
    /// never said it listened, is pausing, or changed between the look and the end.
    #[test]
    fn native_engine_an_unreachable_daemon_is_replaced() {
        let ended = std::cell::Cell::new(false);
        let began = |pid: u32| match pid {
            42 if !ended.get() => Some(5),
            43 => Some(6),
            _ => None,
        };
        let own = |_: &DaemonInfo| Running::Own;
        let ask = |_: &DaemonInfo| -> Stop { panic!("asked to stop") };
        let never = || -> Result<Starting, String> { panic!("started while the old daemon runs") };
        // The port it listened on. Whether it refuses is the test's to say: a real
        // port freed for that can be taken by another test meanwhile and answer.
        let port = 9;

        for case in ["refuses", "starting", "pausing", "listens", "restarted"] {
            let home = scratch(&format!("stopped-listening-{case}"));
            let pending = Mutex::new(Pending::new());
            let listening = std::cell::Cell::new(false); // it listened there; closed now, every connection is refused
            let refuses_now = |_: &DaemonInfo| !listening.get();
            if case == "starting" {
                write_info(&home, port, "stuck", 42, 5);
            } else {
                write_listening(&home, port, "stuck", 42, 5);
            }
            if case == "pausing" {
                std::fs::write(home.join("daemon-pausing"), "42").unwrap();
            }
            let asked = std::cell::Cell::new(None);
            let end = |pid: u32, from: u64, still: &dyn Fn() -> bool| -> Result<bool, String> {
                asked.set(Some((pid, from)));
                match case {
                    "listens" => listening.set(true),
                    "restarted" => write_listening(&home, port, "restarted", 42, 5),
                    _ => {}
                }
                let go = still();
                ended.set(go);
                Ok(go)
            };
            let stale = Stale { refuses: &refuses_now, end: &end };
            let (starting, _ended) = fake_start();
            let starting = std::cell::Cell::new(Some(starting));
            let start = || Ok(starting.take().unwrap());
            let got = ensure_in(&home, &pending, &began, own, ask, &stale, start, Duration::ZERO);

            match case {
                "refuses" => {
                    // Ended through the start time its record gave, and this build's started (still starting).
                    assert_eq!(asked.get(), Some((42, 5)));
                    assert!(got.unwrap_err().starts_with(ENGINE_STARTING));
                    assert!(pending.lock().unwrap().starting.is_some());
                    let new = TcpListener::bind("127.0.0.1:0").unwrap();
                    write_listening(&home, new.local_addr().unwrap().port(), "new", 43, 6);
                    let info = ensure_in(&home, &pending, &began, own, ask, &NEVER_ENDED, never, Duration::ZERO).unwrap();
                    assert_eq!(info.token, "new");
                }
                "starting" => {
                    assert_eq!(got.unwrap().token, "stuck", "one still starting is used as before");
                    assert_eq!(asked.get(), None);
                }
                "pausing" => {
                    assert!(got.unwrap_err().starts_with(ENGINE_STARTING));
                    assert_eq!(asked.get(), None);
                }
                _ => {
                    // Looked at, then found changed right before the end: nothing ended, nothing started.
                    assert!(asked.get().is_some(), "{case}");
                    assert!(got.unwrap_err().starts_with(ENGINE_STARTING), "{case}");
                    assert!(starting.take().is_some(), "{case}: started");
                }
            }
            if case != "refuses" {
                assert!(!ended.get(), "{case}: ended");
            }
            ended.set(false);
            set_step(&home, None);
        }
    }

    /// An engines folder after a few updates: this app's build, an older one,
    /// one whose psmux server still runs, the flat engine of an app from
    /// before, a removal cut short, the pointer and something else.
    fn updated_engines(name: &str) -> (PathBuf, PathBuf) {
        let engines = scratch(name).join("engine");
        let own = install_build(&engines, "00cc", true);
        install_build(&engines, "00aa", false);
        touch(&engines.join("00bb").join("bin").join("psmux.exe"));
        touch(&python(&engines));
        touch(&engines.join("bin").join("psmux.exe"));
        touch(&engines.join("licenses").join("python.txt"));
        touch(&engines.join(".stamp"));
        touch(&engines.join(".sweep-0099-7").join("python").join("python.dll"));
        touch(&engines.join("notes").join("keep.txt"));
        (engines, own)
    }

    fn names(dir: &Path) -> Vec<String> {
        let mut names: Vec<String> =
            std::fs::read_dir(dir).unwrap().map(|e| e.unwrap().file_name().to_string_lossy().into_owned()).collect();
        names.sort();
        names
    }

    #[test]
    fn native_engine_update_while_running_old_builds_are_swept_once_nothing_runs_from_them() {
        let (engines, own) = updated_engines("sweep");
        let running = vec![python(&own), engines.join("00BB").join("bin").join("psmux.exe")];
        let removed = sweep(&own, || Some(running.clone()), |a, b| std::fs::rename(a, b), remove_plain);
        assert_eq!(removed.len(), 6, "{removed:?}");
        assert_eq!(names(&engines), ["00bb", "00cc", "BUILD", "notes"]);

        // The processes can't be listed: unknown, all kept.
        let (engines, own) = updated_engines("sweep-unknown");
        let before = names(&engines);
        assert!(sweep(&own, || None, |_, _| panic!("renamed"), |_| panic!("removed")).is_empty());
        assert_eq!(names(&engines), before);

        // A process starts in 00aa after the first look, or 00aa can't be renamed (in use): it stays.
        let (engines, own) = updated_engines("sweep-recheck");
        let looks = std::cell::Cell::new(0);
        let late = || {
            looks.set(looks.get() + 1);
            Some(if looks.get() == 1 { vec![] } else { vec![python(&engines.join("00aa"))] })
        };
        let removed = sweep(&own, late, |a, b| std::fs::rename(a, b), remove_plain);
        assert!(engines.join("00aa").is_dir() && !removed.contains(&engines.join("00aa")));
        let (engines, own) = updated_engines("sweep-in-use");
        let in_use = |from: &Path, to: &Path| {
            if from.ends_with("00bb") {
                return Err(std::io::Error::from(std::io::ErrorKind::PermissionDenied));
            }
            std::fs::rename(from, to)
        };
        let removed = sweep(&own, || Some(vec![]), in_use, remove_plain);
        assert!(engines.join("00bb").is_dir() && !removed.contains(&engines.join("00bb")));
    }

    /// A link in the engines folder named like a build leads elsewhere: neither it nor what it leads to is touched.
    #[cfg(unix)]
    #[test]
    fn native_engine_update_while_running_the_sweep_never_follows_a_link_out_of_its_folder() {
        let (engines, own) = updated_engines("sweep-link");
        let elsewhere = engines.parent().unwrap().join("elsewhere");
        touch(&elsewhere.join("precious.txt"));
        std::os::unix::fs::symlink(&elsewhere, engines.join("00dd")).unwrap();
        std::os::unix::fs::symlink(elsewhere.join("precious.txt"), engines.join(".sweep-link")).unwrap();
        sweep(&own, || Some(vec![]), |a, b| std::fs::rename(a, b), remove_plain);
        assert!(elsewhere.join("precious.txt").is_file());
        assert!(names(&engines).contains(&"00dd".to_string()) && names(&engines).contains(&".sweep-link".to_string()));
    }
}
