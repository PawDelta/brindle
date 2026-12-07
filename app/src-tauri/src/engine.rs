//! The engine brindle.app carries: its own Python with brindle installed, and
//! tmux (app/scripts/build_engine.sh, bundled by tauri.macos.conf.json as
//! `Contents/Resources/engine`), so nobody installs or updates brindle by hand.
//! `bin/brindle` there is a launcher that runs it with that Python and puts
//! the engine's bin (that brindle, its tmux) first on PATH.
//!
//! A release build on macOS starts only that engine's daemon. A dev build
//! (`tauri dev`, cargo test), which has no bundle around it, and the Linux
//! build, which doesn't carry an engine yet, start the brindle found on PATH.
//!
//! `install_cli` links the engine's brindle into a directory on the person's
//! PATH, so `brindle` in a terminal is the app's too.

// Windows finds its engine (beside the app's exe, see `native_engine`) or WSL's
// (see `wsl`) elsewhere: only install_cli and can_install_engine are used there.
#![cfg_attr(windows, allow(dead_code))]

use std::ffi::OsStr;
#[cfg(unix)]
use std::io;
use std::path::{Path, PathBuf};

use serde::Serialize;

/// Where the bundled engine sits in the .app, from `Contents/MacOS`.
const ENGINE_IN_BUNDLE: &str = "../Resources/engine";
/// The launcher, inside the engine.
const LAUNCHER: &str = "bin/brindle";

/// The engine of the app whose executable is `exe`: None only when nothing is
/// where an engine goes (a dev build, a Linux build). One there that can't be
/// read or has no launcher is an error, never taken for no engine.
pub fn bundled_engine_at(exe: &Path) -> Result<Option<PathBuf>, String> {
    let Some(dir) = exe.parent() else { return Ok(None) };
    let engine = dir.join(ENGINE_IN_BUNDLE);
    match std::fs::symlink_metadata(&engine) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("couldn't read this brindle app's engine ({}): {e}", engine.display())),
        Ok(_) => {}
    }
    let engine = engine
        .canonicalize()
        .map_err(|e| format!("couldn't read this brindle app's engine ({}): {e}", engine.display()))?;
    // Its tmux too: the launcher keeps the caller's PATH after the engine's
    // bin, so without it the daemon would quietly run another tmux.
    for part in [LAUNCHER, TMUX] {
        if !engine.join(part).is_file() {
            return Err(format!(
                "this brindle app's engine is incomplete (no {}): download it again from https://getbrindle.io/",
                engine.join(part).display()
            ));
        }
    }
    Ok(Some(engine))
}

/// The engine's tmux, inside the engine.
pub const TMUX: &str = "bin/tmux";

fn app_executable() -> Result<PathBuf, String> {
    std::env::current_exe()
        .and_then(|exe| exe.canonicalize())
        .map_err(|e| format!("couldn't find this brindle app's own executable: {e}"))
}

/// Whether a separate engine install can help this app start. A Windows app
/// carries its engine beside its executable, not where macOS's goes.
pub fn can_install_engine() -> bool {
    let Ok(exe) = app_executable() else { return false };
    #[cfg(windows)]
    if !crate::native_engine::may_install(&exe, crate::native_engine::mode()) {
        return false;
    }
    PATH_FALLBACK && matches!(bundled_engine_at(&exe), Ok(None))
}

/// The engine this app carries, or None (a dev build, a Linux build): only an
/// app that carries none may fall back to a brindle or tmux on PATH. The first
/// time it is found it is released from quarantine (`released`), and an engine
/// that couldn't be is an error: nothing may run it.
pub fn bundled_engine() -> Result<Option<PathBuf>, String> {
    let exe = app_executable()?;
    let Some(engine) = bundled_engine_at(&exe)? else { return Ok(None) };
    #[cfg(target_os = "macos")]
    {
        static DISK_IMAGE_MOUNT: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
        check_launch_location(&exe, || *DISK_IMAGE_MOUNT.get_or_init(|| disk_image_mount(&exe)))?;
    }
    // Contents/MacOS/<exe>: bundled_engine_at found the engine from there.
    let contents = exe.parent().and_then(Path::parent).ok_or("this brindle app has no Contents folder")?;
    released(contents)?;
    Ok(Some(engine))
}

/// Whether this app's own engine (in the app's `contents`) is fit to
/// run, as far as quarantine goes: cleared once per run of the app
/// (`clear_quarantine`), before anything executes it. Only ever this app's
/// own: `bundled_engine` finds `contents` from the app's executable, and
/// nothing else calls this.
///
/// A download (Safari, a browser) marks every file of brindle.app with
/// `com.apple.quarantine`. macOS checks the app itself at its first launch,
/// and the person approved it, or this code wouldn't be running. But the
/// engine's own executables (bin/tmux, python3) are started by path, not by
/// LaunchServices, and macOS judges each quarantined one again when it is
/// exec'd: it killed tmux ("Gatekeeper rejection") and offered to move the
/// whole app to the Trash. An app update carries no quarantine, so only a
/// fresh download hit this. With the mark cleared, the engine runs as part of
/// the app the person already approved.
fn released(contents: &Path) -> Result<(), String> {
    static RELEASED: std::sync::OnceLock<Result<(), String>> = std::sync::OnceLock::new();
    RELEASED
        .get_or_init(|| {
            clear_quarantine(contents).map(drop).map_err(|why| {
                format!(
                    "macOS still marks brindle's engine as downloaded, and brindle couldn't clear that ({why}): \
                     move brindle to Applications again and open it from there"
                )
            })
        })
        .clone()
}

/// The extended attribute macOS marks a download's files with.
#[cfg(target_os = "macos")]
const QUARANTINE: &std::ffi::CStr = c"com.apple.quarantine";

#[cfg(target_os = "macos")]
fn c_path(path: &Path) -> io::Result<std::ffi::CString> {
    use std::os::unix::ffi::OsStrExt;
    std::ffi::CString::new(path.as_os_str().as_bytes()).map_err(|_| io::Error::from(io::ErrorKind::InvalidInput))
}

/// Whether `path` itself (not a symlink's target) is quarantined.
#[cfg(target_os = "macos")]
fn quarantined(path: &Path) -> io::Result<bool> {
    let c = c_path(path)?;
    // SAFETY: both strings are NUL-terminated; a null buffer of size 0 asks only for the value's size.
    if unsafe { libc::getxattr(c.as_ptr(), QUARANTINE.as_ptr(), std::ptr::null_mut(), 0, 0, libc::XATTR_NOFOLLOW) } >= 0 {
        return Ok(true);
    }
    match io::Error::last_os_error() {
        e if e.raw_os_error() == Some(libc::ENOATTR) => Ok(false),
        e => Err(e),
    }
}

/// Take the quarantine mark off `path` itself; none there is fine.
#[cfg(target_os = "macos")]
fn unquarantine(path: &Path) -> io::Result<()> {
    let c = c_path(path)?;
    // SAFETY: both strings are NUL-terminated.
    if unsafe { libc::removexattr(c.as_ptr(), QUARANTINE.as_ptr(), libc::XATTR_NOFOLLOW) } == 0 {
        return Ok(());
    }
    match io::Error::last_os_error() {
        e if e.raw_os_error() == Some(libc::ENOATTR) => Ok(()),
        e => Err(e),
    }
}

#[cfg(target_os = "macos")]
fn io_err(what: &Path, e: io::Error) -> String {
    format!("{}: {e}", what.display())
}

/// `unquarantine` `path` and everything under it but the paths in `last`,
/// never through a symlink.
#[cfg(target_os = "macos")]
fn unquarantine_tree(path: &Path, last: &[PathBuf]) -> Result<(), String> {
    if last.iter().any(|l| l == path) {
        return Ok(());
    }
    unquarantine(path).map_err(|e| io_err(path, e))?;
    let meta = std::fs::symlink_metadata(path).map_err(|e| io_err(path, e))?;
    if meta.is_dir() {
        for entry in std::fs::read_dir(path).map_err(|e| io_err(path, e))? {
            unquarantine_tree(&entry.map_err(|e| io_err(path, e))?.path(), last)?;
        }
    }
    Ok(())
}

/// `rel` in the app's `contents` (canonical) when it is really there: no
/// symlink on the way leads it elsewhere. None when there's nothing there.
#[cfg(target_os = "macos")]
fn inside(contents: &Path, rel: &str) -> Result<Option<PathBuf>, String> {
    let path = contents.join(rel);
    match std::fs::symlink_metadata(&path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(io_err(&path, e)),
        Ok(_) => {}
    }
    match path.canonicalize() {
        Ok(real) if real == path => Ok(Some(path)),
        Ok(real) => Err(format!("{} leads outside the app, to {}", path.display(), real.display())),
        Err(e) => Err(io_err(&path, e)),
    }
}

/// The engine's executables, the files macOS judges when they're exec'd:
/// what's in the engine's `bin` and `python/bin` and the helper's
/// `Contents/MacOS`, in the app's `contents`. Each of those directories must
/// really be in the app (`inside`): one a symlink leads elsewhere is refused.
#[cfg(target_os = "macos")]
fn executables(contents: &Path) -> Result<Vec<PathBuf>, String> {
    let mut found = Vec::new();
    for rel in ["Resources/engine/bin", "Resources/engine/python/bin", "Library/LoginItems/brindle.app/Contents/MacOS"] {
        let Some(dir) = inside(contents, rel)? else { continue };
        let entries = std::fs::read_dir(&dir).map_err(|e| io_err(&dir, e))?;
        for entry in entries {
            found.push(entry.map_err(|e| io_err(&dir, e))?.path());
        }
    }
    Ok(found)
}

/// Take the quarantine mark off the engine (`Resources/engine` in the app's
/// `contents`, a canonical path) and the engine's helper app
/// (`Library/LoginItems/brindle.app`), and off nothing else: the app's own
/// executable and the bundle keep theirs, and an engine, helper or directory
/// of executables that leads outside the app through a symlink is refused,
/// untouched (the walk below them never follows one). Every executable
/// is checked on its own: with none marked there's nothing to do, so a later
/// start costs a lookup per executable. Otherwise everything is cleared, the
/// executables last: one that couldn't be cleared leaves them marked, so the
/// next start tries again. Whether anything was cleared.
pub fn clear_quarantine(contents: &Path) -> Result<bool, String> {
    #[cfg(target_os = "macos")]
    {
        let engine = inside(contents, "Resources/engine")?.ok_or("this brindle app has no engine")?;
        let helper_app = inside(contents, "Library/LoginItems/brindle.app")?;
        let executables = executables(contents)?;
        let mut marked = false;
        for exe in &executables {
            marked |= quarantined(exe).map_err(|e| io_err(exe, e))?;
        }
        if !marked {
            return Ok(false);
        }
        for tree in std::iter::once(&engine).chain(helper_app.as_ref()) {
            unquarantine_tree(tree, &executables)?;
        }
        for exe in &executables {
            unquarantine(exe).map_err(|e| io_err(exe, e))?;
        }
        Ok(true)
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = contents;
        Ok(false)
    }
}

/// The prefix of the command line of a brindle the launcher of `engine` runs:
/// its own Python (`ps` shows the path the launcher exec'd it by).
pub fn python_command(engine: &Path) -> String {
    format!("{}/python/bin/python3 ", engine.display())
}

/// The engine's helper app's executable in the .app (build_engine.sh;
/// scripts/engine/helper), from `Contents`: the engine's Python under an app's
/// name, which macOS shows when the engine or an agent needs its permission.
const HELPER_IN_BUNDLE: &str = "Library/LoginItems/brindle.app/Contents/MacOS/brindle";

/// Where the helper of the app that carries `engine` (its `Contents/Resources/engine`) is.
fn helper_path(engine: &Path) -> Option<PathBuf> {
    Some(engine.parent()?.parent()?.join(HELPER_IN_BUNDLE))
}

/// `engine`'s app's helper, when it has one: an engine outside a bundle has none.
pub fn helper(engine: &Path) -> Option<PathBuf> {
    helper_path(engine).filter(|helper| helper.is_file())
}

/// The prefix of the command line of the brindle the daemon's job runs through
/// `engine`'s helper: the same line as `python_command`'s but for its program.
pub fn helper_command(engine: &Path) -> Option<String> {
    helper_path(engine).map(|helper| format!("{} ", helper.display()))
}

/// Whether `bin` is `engine`'s launcher.
pub fn is_launcher(engine: &Path, bin: &Path) -> bool {
    bin == engine.join(LAUNCHER)
}

/// What `engine`'s launcher (scripts/engine/brindle) ends by running, given
/// `path`: its Python, the arguments ahead of brindle's own, and the PATH. For a
/// process macOS judges by its program from the start (the daemon's launchd job):
/// a script has no Team ID, the engine's signed Python does. The result is the
/// same process the launcher makes (tested), but for its program when the app
/// carries the engine's helper: that runs the same Python in its own process,
/// under the name and usage strings macOS then shows for everything the daemon
/// starts. None: leave it to the launcher.
pub fn launcher_exec(engine: &Path, path: &OsStr) -> Option<(PathBuf, Vec<String>, std::ffi::OsString)> {
    let build = require_build(engine).ok()?;
    let mut dirs = vec![engine.join("bin")];
    let system = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"].map(PathBuf::from);
    for dir in std::env::split_paths(path).chain(system) {
        if dir.is_absolute() && !dirs.contains(&dir) {
            dirs.push(dir);
        }
    }
    let args = ["-I", "-B", "-X", &build_option(&build), "-m", "brindle"].map(String::from).to_vec();
    let program = helper(engine).unwrap_or_else(|| engine.join("python/bin/python3"));
    Some((program, args, std::env::join_paths(dirs).ok()?))
}

/// The file in the engine naming its build (build_engine.sh: its inputs' hash).
const BUILD_FILE: &str = "BUILD";

/// How the launcher names the build on the command line of every brindle it
/// runs (`python3 -X brindle-build=<id>`, which Python keeps in
/// sys._xoptions and otherwise ignores): the process's own record of which
/// engine it is, for as long as it runs.
pub fn build_option(build: &str) -> String {
    format!("brindle-build={build}")
}

/// `engine`'s build id (hex, from its BUILD file), or why an app can't run that engine: incomplete only when
/// it has no BUILD file. One that can't be read now says why (an app out of
/// file descriptors gets "Too many open files"), as does one that names no build.
pub fn require_build(engine: &Path) -> Result<String, String> {
    let file = engine.join(BUILD_FILE);
    let text = match std::fs::read_to_string(&file) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Err(format!(
                "this brindle app's engine is incomplete (no {}): download it again from https://getbrindle.io/",
                file.display()
            ))
        }
        Err(e) => return Err(format!("couldn't read this brindle app's engine build ({}): {e}", file.display())),
    };
    let build = text.trim();
    if build.is_empty() || build.len() > 64 || !build.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(format!(
            "this brindle app's engine names no build ({} holds {build:?}): download it again from https://getbrindle.io/",
            file.display()
        ));
    }
    Ok(build.to_string())
}

/// Why a release build that should carry an engine can't run.
pub const MISSING_ENGINE: &str = "this brindle app is missing its engine (Contents/Resources/engine): \
                                  download it again from https://getbrindle.io/";

/// Whether this build may start a brindle from PATH: only a dev build, or a
/// platform whose bundle doesn't carry an engine yet.
pub const PATH_FALLBACK: bool = cfg!(debug_assertions) || !cfg!(target_os = "macos");

/// The `brindle` to start: the bundled engine's launcher; without one, when
/// `path_fallback` allows it, `on_path`'s ($BRINDLE_BIN, else the first on PATH).
pub fn brindle_to_start(
    engine: Option<&Path>,
    path_fallback: bool,
    on_path: impl FnOnce() -> Option<PathBuf>,
) -> Result<PathBuf, String> {
    if let Some(engine) = engine {
        return Ok(engine.join(LAUNCHER));
    }
    if !path_fallback {
        return Err(MISSING_ENGINE.into());
    }
    on_path().ok_or_else(|| {
        "brindle isn't installed: no `brindle` on PATH, in uv's tool directory, in ~/.local/bin or in Homebrew's bin"
            .into()
    })
}

/// What `install_cli` did.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct CliLink {
    /// The link: `<dir>/brindle`.
    pub path: PathBuf,
    /// What it points at: the bundled engine's launcher.
    pub target: PathBuf,
}

#[cfg(target_os = "macos")]
fn check_launch_location(exe: &Path, disk_image_mount: impl FnOnce() -> bool) -> Result<(), String> {
    if is_app_translocated(exe) || disk_image_mount() {
        return Err("move to applications: move brindle to Applications and open it from there".into());
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn disk_image_mount(exe: &Path) -> bool {
    let Ok(path) = c_path(exe) else { return false };
    let mut fs = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: path is NUL-terminated and a successful statfs initializes fs.
    let fs = unsafe {
        if libc::statfs(path.as_ptr(), fs.as_mut_ptr()) != 0 {
            return false;
        }
        fs.assume_init()
    };
    let device: Vec<u8> = fs.f_mntfromname.iter().map(|&byte| byte as u8).take_while(|&byte| byte != 0).collect();
    if !device.starts_with(b"/dev/") {
        return false;
    }
    let Ok(info) = crate::daemon::macos_command_output("/usr/bin/hdiutil", &["info", "-plist"]) else {
        return false;
    };
    info.status.success() && disk_images_contain_device(&info.stdout, &device)
}

#[cfg(target_os = "macos")]
fn disk_images_contain_device(info: &[u8], device: &[u8]) -> bool {
    #[derive(serde::Deserialize)]
    struct DiskImages {
        images: Vec<DiskImage>,
    }
    #[derive(serde::Deserialize)]
    struct DiskImage {
        #[serde(rename = "system-entities", default)]
        entities: Vec<DiskEntity>,
    }
    #[derive(serde::Deserialize)]
    struct DiskEntity {
        #[serde(rename = "dev-entry")]
        device: Option<String>,
    }

    // Match the backing device, including synthesized APFS volumes. Mount
    // points are user-selectable and external drives can also use /Volumes.
    let Ok(info) = plist::from_bytes::<DiskImages>(info) else { return false };
    info.images
        .into_iter()
        .flat_map(|image| image.entities)
        .any(|entry| entry.device.is_some_and(|name| name.as_bytes() == device))
}

fn is_app_translocated(path: &Path) -> bool {
    path.components().any(|c| c.as_os_str() == OsStr::new("AppTranslocation"))
}

/// Whether the app runs from somewhere a CLI link into it may not outlive.
pub fn runs_from_temporary_place(engine: &Path) -> bool {
    engine.starts_with("/Volumes") || is_app_translocated(engine)
}

/// Link `target` as `dir/brindle`. Already linked there: nothing to do.
/// Something else there (another brindle install, say uv's) is left alone
/// unless `replace`; a directory always is. The new link takes the old one's
/// place in a single rename, so `brindle` is never missing in between.
#[cfg(unix)]
pub fn link_cli(target: &Path, dir: &Path, replace: bool) -> Result<CliLink, String> {
    let err = |what: &Path, e: io::Error| format!("{}: {e}", what.display());
    std::fs::create_dir_all(dir).map_err(|e| err(dir, e))?;
    let path = dir.join("brindle");
    let done = CliLink { path: path.clone(), target: target.to_path_buf() };
    match std::fs::symlink_metadata(&path) {
        Ok(_) if std::fs::read_link(&path).is_ok_and(|t| t == target) => return Ok(done),
        Ok(meta) if meta.is_dir() => {
            return Err(format!("{} is a directory", path.display()));
        }
        Ok(_) if !replace => {
            return Err(format!(
                "{} already exists (another brindle install?): replace it to use the app's",
                path.display()
            ));
        }
        Ok(_) => {}
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(e) => return Err(err(&path, e)),
    }
    let staged = dir.join(format!(".brindle.{}.tmp", std::process::id()));
    let _ = std::fs::remove_file(&staged);
    std::os::unix::fs::symlink(target, &staged).map_err(|e| err(&staged, e))?;
    std::fs::rename(&staged, &path).map_err(|e| {
        let _ = std::fs::remove_file(&staged);
        err(&path, e)
    })?;
    Ok(done)
}

/// Link the bundled brindle into `dir` (default `~/.local/bin`, where uv and
/// pipx put their commands, writable without an administrator), replacing a
/// `brindle` already there only when `replace`.
#[tauri::command]
pub fn install_cli(dir: Option<String>, replace: Option<bool>) -> Result<CliLink, String> {
    let engine = bundled_engine()?.ok_or(
        "this build of the app carries no engine to link (a dev build, or not macOS)",
    )?;
    if runs_from_temporary_place(&engine) {
        return Err("move brindle to Applications and open it from there first: \
                    a link to where it runs now would break"
            .into());
    }
    let dir = dir.map_or_else(|| crate::daemon::home_dir().join(".local/bin"), PathBuf::from);
    if !dir.is_absolute() {
        return Err(format!("{}: not an absolute path", dir.display()));
    }
    #[cfg(unix)]
    return link_cli(&engine.join(LAUNCHER), &dir, replace.unwrap_or(false));
    #[cfg(not(unix))]
    {
        let _ = replace;
        Err("linking brindle onto PATH is for macOS".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A fresh directory under target/, removed first if a run left it.
    fn scratch(name: &str) -> PathBuf {
        let dir = PathBuf::from(format!("target/engine-test/{name}"));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir.canonicalize().unwrap()
    }

    /// `root/brindle.app` with an executable and, when `with_engine`, an engine.
    fn fake_app(root: &Path, with_engine: bool) -> PathBuf {
        let contents = root.join("brindle.app/Contents");
        std::fs::create_dir_all(contents.join("MacOS")).unwrap();
        std::fs::write(contents.join("MacOS/brindle"), "").unwrap();
        if with_engine {
            std::fs::create_dir_all(contents.join("Resources/engine/bin")).unwrap();
            std::fs::write(contents.join("Resources/engine/bin/brindle"), "#!/bin/sh\n").unwrap();
            std::fs::write(contents.join("Resources/engine/bin/tmux"), "").unwrap();
        }
        contents.join("MacOS/brindle")
    }

    #[test]
    fn the_engine_is_found_beside_the_apps_executable() {
        let root = scratch("find");
        let exe = fake_app(&root, true);
        let engine = root.join("brindle.app/Contents/Resources/engine");
        assert_eq!(bundled_engine_at(&exe), Ok(Some(engine.clone())));
        let bare = scratch("find-bare");
        assert_eq!(bundled_engine_at(&fake_app(&bare, false)), Ok(None));
        // A dev build's executable, in target/debug, has none.
        assert_eq!(bundled_engine_at(&bare.join("target/debug/brindle-desktop")), Ok(None));
    }

    #[test]
    fn an_incomplete_engine_is_refused_before_quarantine_or_path_could_stand_in() {
        // Without its launcher or its tmux an engine is broken, not absent: the
        // daemon, the CLI link and a view all refuse it, and none runs PATH's.
        for part in [LAUNCHER, TMUX] {
            let root = scratch(&format!("incomplete-{}", part.replace('/', "-")));
            let exe = fake_app(&root, true);
            std::fs::remove_file(root.join("brindle.app/Contents/Resources/engine").join(part)).unwrap();
            assert!(bundled_engine_at(&exe).is_err(), "{part}");
        }
    }

    /// A download's mark on `path` itself, as Safari sets it (never executed here).
    #[cfg(target_os = "macos")]
    fn mark_downloaded(path: &Path) {
        let value = b"0083;00000000;Safari;";
        let c = c_path(path).unwrap();
        // SAFETY: NUL-terminated strings and a buffer of the length given.
        let set = unsafe {
            libc::setxattr(c.as_ptr(), QUARANTINE.as_ptr(), value.as_ptr().cast(), value.len(), 0, libc::XATTR_NOFOLLOW)
        };
        assert_eq!(set, 0, "{}: {}", path.display(), io::Error::last_os_error());
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn a_downloaded_engine_and_its_helper_are_released_from_quarantine_and_nothing_else() {
        let root = scratch("quarantine");
        let exe = fake_app(&root, true);
        let contents = root.join("brindle.app/Contents");
        let engine = contents.join("Resources/engine");
        std::fs::create_dir_all(engine.join("python/bin")).unwrap();
        std::fs::write(engine.join("python/bin/python3.13"), "").unwrap();
        std::os::unix::fs::symlink("python3.13", engine.join("python/bin/python3")).unwrap();
        let helper = contents.join("Library/LoginItems/brindle.app/Contents/MacOS/brindle");
        std::fs::create_dir_all(helper.parent().unwrap()).unwrap();
        std::fs::write(&helper, "").unwrap();
        let inside = [
            engine.clone(),
            engine.join("bin/brindle"),
            engine.join("bin/tmux"),
            engine.join("python/bin/python3.13"),
            engine.join("python/bin/python3"),
            helper.clone(),
        ];
        for path in inside.iter().chain([&exe, &root.join("brindle.app")]) {
            mark_downloaded(path);
        }
        let marked = |path: &Path| quarantined(path).unwrap();

        assert_eq!(clear_quarantine(&contents), Ok(true));
        for path in &inside {
            assert!(!marked(path), "{} kept its quarantine", path.display());
        }
        // The app's own executable and bundle are left as macOS marked them.
        assert!(marked(&exe));
        assert!(marked(&root.join("brindle.app")));
        assert_eq!(clear_quarantine(&contents), Ok(false));
        // A marked tmux beside a clear launcher is still found and cleared.
        mark_downloaded(&engine.join("bin/tmux"));
        assert_eq!(clear_quarantine(&contents), Ok(true));
        assert!(!marked(&engine.join("bin/tmux")));
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn an_engine_leading_outside_the_app_keeps_its_quarantine_and_is_refused() {
        // The engine itself a link out, or a directory of executables below a real engine.
        for (case, link) in [("root", "Resources/engine"), ("below", "Resources/engine/bin")] {
            let root = scratch(&format!("quarantine-outside-{case}"));
            let contents = root.join("brindle.app/Contents");
            std::fs::create_dir_all(contents.join(link).parent().unwrap()).unwrap();
            let elsewhere = root.join("elsewhere");
            std::fs::create_dir_all(elsewhere.join("bin")).unwrap();
            std::fs::write(elsewhere.join("bin/brindle"), "").unwrap();
            mark_downloaded(&elsewhere.join("bin/brindle"));
            let target = if case == "root" { elsewhere.clone() } else { elsewhere.join("bin") };
            std::os::unix::fs::symlink(&target, contents.join(link)).unwrap();

            assert!(clear_quarantine(&contents).is_err(), "{case}");
            assert!(quarantined(&elsewhere.join("bin/brindle")).unwrap(), "{case}");
        }
    }

    #[test]
    fn the_bundled_engine_is_started_and_path_only_when_allowed() {
        let engine = Path::new("/Applications/brindle.app/Contents/Resources/engine");
        let on_path = || Some(PathBuf::from("/opt/homebrew/bin/brindle"));
        // With an engine, its brindle, even where PATH would do.
        assert_eq!(
            brindle_to_start(Some(engine), true, on_path).unwrap(),
            engine.join("bin/brindle")
        );
        assert_eq!(
            brindle_to_start(Some(engine), false, || panic!("PATH looked up")).unwrap(),
            engine.join("bin/brindle")
        );
        // Without one: PATH's in a dev build, an error in a release.
        assert_eq!(
            brindle_to_start(None, true, on_path).unwrap(),
            PathBuf::from("/opt/homebrew/bin/brindle")
        );
        let err = brindle_to_start(None, false, || panic!("PATH looked up")).unwrap_err();
        assert!(err.contains("missing its engine"), "{err}");
        let err = brindle_to_start(None, true, || None).unwrap_err();
        assert!(err.contains("isn't installed"), "{err}");
    }

    #[test]
    fn a_release_on_macos_never_falls_back_to_path() {
        if cfg!(target_os = "macos") {
            assert_eq!(PATH_FALLBACK, cfg!(debug_assertions));
        } else {
            assert!(PATH_FALLBACK);
        }
    }

    #[test]
    fn a_link_into_the_dmg_or_a_translocated_copy_is_refused() {
        assert!(runs_from_temporary_place(Path::new("/Volumes/brindle/brindle.app/Contents/Resources/engine")));
        assert!(runs_from_temporary_place(Path::new(
            "/private/var/folders/x/T/AppTranslocation/1234/d/brindle.app/Contents/Resources/engine"
        )));
        assert!(!runs_from_temporary_place(Path::new("/Applications/brindle.app/Contents/Resources/engine")));
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn a_bundle_on_a_regular_mounted_volume_can_start() {
        let info = br#"<?xml version="1.0" encoding="UTF-8"?>
            <plist version="1.0"><dict><key>images</key><array><dict>
                <key>system-entities</key><array><dict>
                    <key>dev-entry</key><string>/dev/disk9s1</string>
                </dict></array>
            </dict></array></dict></plist>"#;
        let exe = Path::new("/Volumes/External SSD/Applications/brindle.app/Contents/MacOS/brindle");
        assert!(check_launch_location(exe, || disk_images_contain_device(info, b"/dev/disk10s1")).is_ok());
        let dmg = Path::new("/private/mount/brindle.app/Contents/MacOS/brindle");
        assert!(check_launch_location(dmg, || disk_images_contain_device(info, b"/dev/disk9s1")).is_err());
    }

    /// The launcher build_engine.sh puts in the engine, run through `link` (a
    /// symlink to it, as install_cli makes) with only `env`, in an engine of
    /// `build` (BUILD's text; none when None) whose python3 prints the PATH it
    /// got and its arguments.
    #[cfg(unix)]
    fn run_launcher(name: &str, env: &[(&str, &str)], build: Option<&str>) -> (PathBuf, Vec<String>) {
        use std::os::unix::fs::PermissionsExt;
        let root = scratch(name);
        let engine = root.join("brindle.app/Contents/Resources/engine");
        let exec = |path: &Path, text: &str| {
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, text).unwrap();
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
        };
        exec(&engine.join(LAUNCHER), include_str!("../../scripts/engine/brindle"));
        exec(&engine.join("python/bin/python3"), "#!/bin/sh\necho \"$PATH\"\necho \"$@\"\n");
        if let Some(build) = build {
            std::fs::write(engine.join(BUILD_FILE), build).unwrap();
        }
        let link = root.join("home/.local/bin/brindle");
        link_cli(&engine.join(LAUNCHER), link.parent().unwrap(), false).unwrap();
        let out = std::process::Command::new("/usr/bin/env")
            .arg("-i")
            .args(env.iter().map(|(k, v)| format!("{k}={v}")))
            .arg(&link)
            .args(["daemon", "--idle-exit"])
            .output()
            .unwrap();
        assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
        let lines = String::from_utf8(out.stdout).unwrap().lines().map(str::to_string).collect();
        (engine, lines)
    }

    #[cfg(unix)]
    #[test]
    fn the_launcher_runs_the_engines_python_with_its_bin_first_and_macos_own_dirs() {
        // No PATH at all (env -i): the engine's bin first, then whatever sh
        // makes up less its `.`, and the system's, so /usr/bin/security (the
        // Keychain) and ps are found.
        let (engine, out) = run_launcher("launcher-bare", &[], None);
        let bin = engine.join("bin").display().to_string();
        let dirs: Vec<&str> = out[0].split(':').collect();
        assert_eq!(dirs[0], bin);
        assert!(dirs.iter().all(|d| d.starts_with('/')), "{}", out[0]);
        for system in ["/usr/bin", "/bin", "/usr/sbin", "/sbin"] {
            assert_eq!(dirs.iter().filter(|d| **d == system).count(), 1, "{}", out[0]);
        }
        assert_eq!(out[1], "-I -B -m brindle daemon --idle-exit");

        // The app's PATH (setup::tool_path) without the system dirs: they're added last.
        let (engine, out) = run_launcher("launcher-app", &[("PATH", "/h/.local/bin:/opt/homebrew/bin")], None);
        let bin = engine.join("bin").display().to_string();
        assert_eq!(out[0], format!("{bin}:/h/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"));

        // A terminal's PATH keeps its order; the engine's bin isn't added twice.
        let engine = scratch("launcher-terminal").join("brindle.app/Contents/Resources/engine");
        let path = format!("{}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", engine.join("bin").display());
        let (_, out) = run_launcher("launcher-terminal", &[("PATH", &path)], None);
        assert_eq!(out[0], path);
    }

    #[cfg(unix)]
    #[test]
    fn the_launcher_puts_the_engines_build_on_the_command_line() {
        // The build daemon::reuse tells this engine's daemon by, ahead of brindle's own arguments.
        let (engine, out) = run_launcher("launcher-build", &[], Some("00b2c3\n"));
        assert_eq!(out[1], "-I -B -X brindle-build=00b2c3 -m brindle daemon --idle-exit");
        assert_eq!(require_build(&engine).unwrap(), "00b2c3");
        // A BUILD that isn't hex names no build: none on the line, none for the app.
        let (engine, out) = run_launcher("launcher-badbuild", &[], Some("x; rm -rf /\n"));
        assert_eq!(out[1], "-I -B -m brindle daemon --idle-exit");
        let why = require_build(&engine).unwrap_err();
        assert!(why.contains("names no build") && !why.contains("incomplete"), "{why}");
    }

    /// The daemon's job skips the launcher: what it runs must be what the launcher runs.
    #[cfg(unix)]
    #[test]
    fn the_daemon_starts_the_process_the_launcher_would() {
        let path = "/h/.local/bin:relative:/opt/homebrew/bin:/usr/bin";
        let (engine, out) = run_launcher("launcher-exec", &[("PATH", path)], Some("00b2c3\n"));
        let launcher = engine.join(LAUNCHER);
        let cmd = crate::daemon::start_command(&launcher, OsStr::new(path), Some(&engine));
        assert_eq!(cmd.get_program(), engine.join("python/bin/python3"));
        let args: Vec<_> = cmd.get_args().map(|a| a.to_string_lossy().into_owned()).collect();
        assert_eq!(args.join(" "), out[1]);
        let env = cmd.get_envs().find(|(k, _)| *k == OsStr::new("PATH")).and_then(|(_, v)| v).unwrap();
        assert_eq!(env.to_string_lossy(), out[0]);
        // As daemon::reuse would tell it: this engine's, of this build.
        let command = format!("{} {}", cmd.get_program().to_string_lossy(), args.join(" "));
        assert!(command.starts_with(&python_command(&engine)) && command.contains("-X brindle-build=00b2c3 "), "{command}");

        // Another brindle, or an engine with no build to name: run as they are.
        let other = Path::new("/opt/homebrew/bin/brindle");
        assert_eq!(crate::daemon::start_command(other, OsStr::new(path), Some(&engine)).get_program(), other);
        assert_eq!(crate::daemon::start_command(other, OsStr::new(path), None).get_program(), other);
        let (bare, _) = run_launcher("launcher-exec-nobuild", &[("PATH", path)], None);
        let launcher = bare.join(LAUNCHER);
        assert_eq!(crate::daemon::start_command(&launcher, OsStr::new(path), Some(&bare)).get_program(), launcher);
    }

    #[test]
    fn an_engine_is_incomplete_only_without_its_build_file() {
        let engine = scratch("build-missing");
        let why = require_build(&engine).unwrap_err();
        assert!(why.contains("incomplete") && why.contains(&engine.join(BUILD_FILE).display().to_string()), "{why}");

        // There but unreadable now (an app out of file descriptors reads EMFILE; a
        // directory in its place fails as surely): the real error, not "incomplete".
        let engine = scratch("build-unreadable");
        std::fs::create_dir_all(engine.join(BUILD_FILE)).unwrap();
        let why = require_build(&engine).unwrap_err();
        assert!(!why.contains("incomplete"), "{why}");
        assert!(why.starts_with("couldn't read this brindle app's engine build"), "{why}");
        let io = std::fs::read_to_string(engine.join(BUILD_FILE)).unwrap_err().to_string();
        assert!(why.ends_with(&io), "{why} carries {io:?}");
    }

    #[cfg(unix)]
    #[test]
    fn install_cli_links_the_engines_brindle_and_leaves_another_alone() {
        let root = scratch("link");
        let target = root.join("brindle.app/Contents/Resources/engine/bin/brindle");
        let dir = root.join("home/.local/bin"); // made when missing
        let link = link_cli(&target, &dir, false).unwrap();
        assert_eq!(link, CliLink { path: dir.join("brindle"), target: target.clone() });
        assert_eq!(std::fs::read_link(dir.join("brindle")).unwrap(), target);
        // Again: nothing to do, no replace needed.
        assert_eq!(link_cli(&target, &dir, false).unwrap(), link);

        // Another brindle there (uv's link, a script) stays unless replaced.
        std::fs::remove_file(dir.join("brindle")).unwrap();
        std::fs::write(dir.join("brindle"), "#!/bin/sh\necho uv's\n").unwrap();
        let err = link_cli(&target, &dir, false).unwrap_err();
        assert!(err.contains("already exists"), "{err}");
        assert_eq!(std::fs::read_to_string(dir.join("brindle")).unwrap(), "#!/bin/sh\necho uv's\n");
        link_cli(&target, &dir, true).unwrap();
        assert_eq!(std::fs::read_link(dir.join("brindle")).unwrap(), target);
        // No staged link is left behind.
        let names: Vec<_> = std::fs::read_dir(&dir).unwrap().map(|e| e.unwrap().file_name()).collect();
        assert_eq!(names, ["brindle"]);

        // A directory is never replaced.
        let other = root.join("other");
        std::fs::create_dir_all(other.join("brindle")).unwrap();
        let err = link_cli(&target, &other, true).unwrap_err();
        assert!(err.contains("is a directory"), "{err}");
        std::fs::remove_dir_all(&root).unwrap();
    }
}
