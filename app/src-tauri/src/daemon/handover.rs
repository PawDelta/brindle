//! Graceful handover from a daemon that started on an earlier app install.

use super::{died, parse_info, pausing, send_request, timed_out, Conn, DaemonInfo, CHECK_TIMEOUT, PAUSE_GRACE};
use block2::RcBlock;
use dispatch2::{dispatch_source_vnode_flags_t, DispatchObject, DispatchRetained, DispatchSource, _dispatch_source_type_vnode};
use std::fs::{self, File};
use std::io;
use std::os::fd::{AsRawFd, IntoRawFd};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::sync::mpsc::{self, Receiver};
use std::time::Instant;

pub(super) type InstallStamp = [i128; 5];

/// The bundled package's identity in the same units and order as upgrade._stamp.
fn stamp(engine: &Path) -> Option<InstallStamp> {
    fs::read_dir(engine.join("python/lib")).ok()?.filter_map(Result::ok).find_map(|entry| {
        if !entry.file_name().to_str()?.starts_with("python3.") { return None; }
        let dir = entry.path().join("site-packages/brindle");
        let file = dir.join("__init__.py").metadata().ok()?;
        let dir = dir.metadata().ok()?;
        Some([
            file.ino().into(), i128::from(file.mtime()) * 1_000_000_000 + i128::from(file.mtime_nsec()), file.size().into(),
            dir.ino().into(), i128::from(dir.ctime()) * 1_000_000_000 + i128::from(dir.ctime_nsec()),
        ])
    })
}

pub(super) fn matches(engine: &Path, info: &DaemonInfo) -> bool {
    info.install_stamp.is_some_and(|actual| stamp(engine) == Some(actual))
}

/// A dispatch vnode source on the directory so atomic renames wake discovery.
pub(super) struct Changes {
    source: DispatchRetained<DispatchSource>,
    changes: Receiver<()>,
}

impl Changes {
    pub(super) fn open(home: &Path) -> Result<Self, String> {
        let file = File::open(home).map_err(|e| format!("{}: {e}", home.display()))?;
        let (changed, changes) = mpsc::sync_channel(1);
        let (registered, armed) = mpsc::sync_channel(1);
        // SAFETY: Dispatch copies these blocks. The cancel handler owns and closes the fd.
        let source = unsafe {
            let source = DispatchSource::new(
                std::ptr::addr_of!(_dispatch_source_type_vnode).cast_mut(), file.as_raw_fd() as _,
                dispatch_source_vnode_flags_t::DISPATCH_VNODE_WRITE.0 as _, None,
            );
            let fd = file.into_raw_fd();
            source.set_cancel_handler_with_block(RcBlock::as_ptr(&RcBlock::new(move || { libc::close(fd); })));
            source.set_event_handler_with_block(RcBlock::as_ptr(&RcBlock::new(move || { let _ = changed.try_send(()); })));
            source.set_registration_handler_with_block(RcBlock::as_ptr(&RcBlock::new(move || { let _ = registered.try_send(()); })));
            source
        };
        let watch = Self { source, changes };
        watch.source.activate();
        armed.recv_timeout(CHECK_TIMEOUT).map_err(|e| format!("couldn't watch the engine's connection file: {e}"))?;
        Ok(watch)
    }

    pub(super) fn wait(&self, deadline: Instant) -> bool {
        self.changes.recv_timeout(deadline.saturating_duration_since(Instant::now())).is_ok()
    }
}

impl Drop for Changes {
    fn drop(&mut self) {
        self.source.cancel();
    }
}

enum Restart {
    Accepted,
    Pending,
    Unsupported,
}

fn restart_reply(info: &DaemonInfo) -> io::Result<super::Reply> {
    #[cfg(test)]
    if let Some(reply) = tests::restart_reply(info) {
        return reply;
    }
    let mut conn = Conn::open(info)?;
    conn.set_timeout(Some(CHECK_TIMEOUT))?;
    send_request(&mut conn, &info.token, "POST", "/v1/engine/restart", None)
}

fn request_restart(info: &DaemonInfo) -> Result<Restart, String> {
    match restart_reply(info) {
        Ok(reply) if reply.status == 202 => Ok(Restart::Accepted),
        Ok(reply) if reply.status == 404 => Ok(Restart::Unsupported),
        Ok(reply) if reply.status == 401 => Ok(Restart::Pending),
        Ok(reply) => Err(format!("the previous engine refused the restart request (HTTP {})", reply.status)),
        Err(e) if died(&e) || timed_out(&e) || matches!(e.kind(), io::ErrorKind::ConnectionRefused | io::ErrorKind::NotFound) => Ok(Restart::Pending),
        Err(e) => Err(format!("couldn't request an engine restart: {e}")),
    }
}

pub(super) fn replace(home: &Path, engine: &Path, previous: DaemonInfo, start: impl FnOnce() -> Result<DaemonInfo, String>) -> Result<DaemonInfo, String> {
    let expected = stamp(engine).ok_or("couldn't identify this app's bundled engine")?;
    let changes = Changes::open(home)?;
    replace_with(home, expected, previous, start, request_restart, |deadline| changes.wait(deadline))
}

fn replace_with(
    home: &Path, expected: InstallStamp, previous: DaemonInfo,
    start: impl FnOnce() -> Result<DaemonInfo, String>,
    request: impl Fn(&DaemonInfo) -> Result<Restart, String>,
    wait: impl Fn(Instant) -> bool,
) -> Result<DaemonInfo, String> {
    super::set_step(home, Some((super::StartStep::Stopping { pid: previous.pid }, Instant::now())));
    crate::startup::mark("engine_swap_started");
    let deadline = Instant::now() + PAUSE_GRACE;
    let mut asked = false;
    let mut final_check = false;
    loop {
        match fs::read_to_string(home.join("daemon.json")) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                // Cleanup removes this record after closing the old sockets and pausing sessions.
                crate::startup::mark("engine_swap");
                let new = start()?;
                if new.token != previous.token && new.install_stamp == Some(expected) { return Ok(new); }
                return Err("the replacement engine does not match this app's install".into());
            }
            Err(e) => return Err(format!("couldn't read the engine's connection file: {e}")),
            Ok(text) => {
                let current = parse_info(&text)?;
                if current.token != previous.token {
                    if current.install_stamp == Some(expected) && !pausing(home, current.pid) && Conn::open(&current).is_ok() {
                        crate::startup::mark("engine_swap");
                        return Ok(current);
                    }
                } else if !asked && !pausing(home, current.pid) {
                    match request(&current)? {
                        Restart::Accepted => asked = true,
                        Restart::Pending => {}
                        // An unstamped engine being replaced must release the home through its install watcher.
                        Restart::Unsupported if previous.install_stamp.is_none() => asked = true,
                        Restart::Unsupported => return Ok(current),
                    }
                }
            }
        }
        if final_check { return Err("the previous engine did not restart on this app's install".into()); }
        final_check = !wait(deadline);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::daemon::{ensure_in, reuse_running, Reply};
    use std::cell::RefCell;

    const OLD_PID: u32 = 101;
    const NEW_PID: u32 = 102;

    struct LegacyEngine {
        command: String,
        record: std::path::PathBuf,
        response: Option<(u16, bool)>,
    }

    thread_local! {
        static LEGACY: RefCell<Option<LegacyEngine>> = const { RefCell::new(None) };
    }

    pub(in crate::daemon) fn command(pid: u32, field: &str) -> Option<String> {
        LEGACY.with(|legacy| {
            let legacy = legacy.borrow();
            let engine = legacy.as_ref()?;
            assert_eq!((pid, field), (OLD_PID, "command="));
            Some(engine.command.clone())
        })
    }

    pub(super) fn restart_reply(info: &DaemonInfo) -> Option<io::Result<Reply>> {
        LEGACY.with(|legacy| {
            let mut legacy = legacy.borrow_mut();
            let engine = legacy.as_mut()?;
            assert_eq!(info.token, "old");
            let (status, exits) = engine.response.take().expect("unexpected restart request");
            if exits {
                fs::remove_file(&engine.record).unwrap();
            }
            Some(Ok(Reply { status, body: String::new() }))
        })
    }

    fn restart_response(response: Option<(u16, bool)>) -> Option<(u16, bool)> {
        LEGACY.with(|legacy| std::mem::replace(&mut legacy.borrow_mut().as_mut().unwrap().response, response))
    }

    #[test]
    fn outdated_engine_is_restarted_before_its_replacement_is_adopted() {
        let home = std::env::current_dir().unwrap().join("target/engine-handover");
        let _ = fs::remove_dir_all(&home);
        let package = home.join("python/lib/python3.13/site-packages/brindle");
        fs::create_dir_all(&package).unwrap();
        fs::write(package.join("__init__.py"), "").unwrap();
        fs::write(home.join("BUILD"), "00b2\n").unwrap();
        let path = home.join("daemon.json");
        let old_stamp = stamp(&home).unwrap();
        let mut record = serde_json::json!({"socket":"/unused.sock", "pid":OLD_PID, "token":"old", "install_stamp":old_stamp});
        let previous = parse_info(&record.to_string()).unwrap();
        fs::write(&path, record.to_string()).unwrap();
        LEGACY.with(|legacy| legacy.replace(Some(LegacyEngine {
            command: format!("{} -X {} -m brindle daemon", crate::engine::python_command(&home), crate::engine::build_option("00b2")),
            record: path.clone(),
            response: None,
        })));
        let adopt = || ensure_in(&home, Some(&home), false, reuse_running, || panic!("started over a running engine")).unwrap();
        assert_eq!(adopt(), previous);

        // Replacing the package can leave the version and the bundle path identical.
        fs::rename(package.join("__init__.py"), package.join("old.py")).unwrap();
        fs::write(package.join("__init__.py"), "").unwrap();
        let expected = stamp(&home).unwrap();
        let replacement = DaemonInfo { pid: NEW_PID, token: "new".into(), install_stamp: Some(expected), ..previous.clone() };
        restart_response(Some((202, true)));
        let new = ensure_in(&home, Some(&home), false, reuse_running, || {
            assert!(!path.exists(), "started over the previous engine");
            Ok(replacement.clone())
        }).unwrap();
        assert_eq!(new, replacement);
        assert_eq!(restart_response(None), None);

        fs::write(&path, record.to_string()).unwrap();
        restart_response(Some((404, false)));
        assert_eq!(adopt(), previous);
        assert_eq!(restart_response(None), None);
        record.as_object_mut().unwrap().remove("install_stamp");
        fs::write(&path, record.to_string()).unwrap();
        assert_eq!(adopt(), DaemonInfo { install_stamp: None, ..previous.clone() });
        LEGACY.with(|legacy| {
            legacy.borrow_mut().as_mut().unwrap().command = format!(
                "{} -X {} -m brindle daemon",
                crate::engine::python_command(&home),
                crate::engine::build_option("00a1"),
            );
        });
        // The legacy engine has no restart route and exits through its install watcher.
        restart_response(Some((404, true)));
        let after_legacy = ensure_in(&home, Some(&home), false, reuse_running, || {
            assert!(!path.exists(), "started over the unstamped engine");
            Ok(replacement.clone())
        }).unwrap();
        assert_eq!(after_legacy, replacement);

        for invalid in [
            DaemonInfo { token: previous.token.clone(), ..new.clone() },
            DaemonInfo { install_stamp: previous.install_stamp, ..new.clone() },
        ] {
            let adopted = replace_with(&home, expected, previous.clone(), || Ok(invalid),
                |_| panic!("the previous engine already released the home"), |_| false);
            assert!(adopted.is_err());
        }
        record["install_stamp"] = serde_json::json!(old_stamp);
        fs::write(&path, record.to_string()).unwrap();
        fs::write(home.join(super::super::PAUSING_FILE), previous.pid.to_string()).unwrap();
        let watch = Changes::open(&home).unwrap();
        let after_pause = replace_with(&home, expected, previous, || Ok(new.clone()),
            |_| panic!("the previous engine is already shutting down"), |deadline| {
                fs::remove_file(&path).unwrap();
                watch.wait(deadline)
            }).unwrap();
        assert_eq!(after_pause, new);
        LEGACY.with(|legacy| legacy.take());
        super::super::set_step(&home, None);
        fs::remove_dir_all(home).unwrap();
    }
}

#[cfg(test)]
pub(super) use tests::command as test_command;
