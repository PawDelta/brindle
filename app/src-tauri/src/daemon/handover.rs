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
    crate::startup::mark("engine_swap_restart_started");
    let reply = restart_reply(info);
    crate::startup::mark("engine_swap_restart_finished");
    match reply {
        Ok(reply) if reply.status == 202 => Ok(Restart::Accepted),
        Ok(reply) if reply.status == 404 => Ok(Restart::Unsupported),
        Ok(reply) if reply.status == 401 => Ok(Restart::Pending),
        Ok(reply) => Err(format!("the previous engine refused the restart request (HTTP {})", reply.status)),
        Err(e) if died(&e) || timed_out(&e) || matches!(e.kind(), io::ErrorKind::ConnectionRefused | io::ErrorKind::NotFound) => Ok(Restart::Pending),
        Err(e) => Err(format!("couldn't request an engine restart: {e}")),
    }
}

fn process_birth(pid: libc::pid_t) -> Option<(u64, u64)> {
    #[cfg(test)]
    if let Some(birth) = tests::process_birth(pid) { return Some(birth); }
    let mut info: libc::proc_bsdinfo = unsafe { std::mem::zeroed() };
    let size = std::mem::size_of_val(&info) as libc::c_int;
    // SAFETY: proc_pidinfo can fill only the supplied buffer.
    let read = unsafe { libc::proc_pidinfo(pid, libc::PROC_PIDTBSDINFO, 0, (&mut info as *mut libc::proc_bsdinfo).cast(), size) };
    (read == size && info.pbi_start_tvsec != 0).then_some((info.pbi_start_tvsec, info.pbi_start_tvusec))
}

unsafe extern "C" {
    fn brindle_owns_tcp_listener(pid: libc::pid_t, port: u16) -> bool;
}

fn owns_tcp_listener(pid: libc::pid_t, port: u16) -> bool {
    #[cfg(test)]
    if let Some(owns) = tests::owns_tcp_listener(pid, port) { return owns; }
    // SAFETY: the native probe accepts these values by copy and only reads process metadata.
    unsafe { brindle_owns_tcp_listener(pid, port) }
}

fn answers_tcp_meta(port: u16, token: &str) -> bool {
    #[cfg(test)]
    if let Some(answers) = tests::answers_tcp_meta(port, token) { return answers; }
    super::answers_meta(port, token)
}

fn legacy_answers(info: &DaemonInfo, pid: libc::pid_t) -> io::Result<bool> {
    if info.socket.is_none() {
        return Ok(info.port.is_some_and(|port| {
            owns_tcp_listener(pid, port) && answers_tcp_meta(port, &info.token) && owns_tcp_listener(pid, port)
        }));
    }
    let mut conn = Conn::open(info)?;
    let Conn::Unix(stream) = &conn else { return Ok(false) };
    let mut peer: libc::pid_t = 0;
    let size = std::mem::size_of_val(&peer) as libc::socklen_t;
    let mut len = size;
    // SAFETY: the connected socket and both sized output pointers are valid.
    let status = unsafe { libc::getsockopt(stream.as_raw_fd(), libc::SOL_LOCAL, libc::LOCAL_PEERPID, (&mut peer as *mut libc::pid_t).cast(), &mut len) };
    if status != 0 || len != size || peer != pid { return Ok(false); }
    conn.set_timeout(Some(CHECK_TIMEOUT))?;
    Ok(send_request(&mut conn, &info.token, "GET", "/v1/meta", None)?.status == 200)
}

fn stop_legacy(home: &Path, engine: &Path, info: &DaemonInfo) -> Result<(), String> {
    let pid = libc::pid_t::try_from(info.pid).ok().filter(|&pid| pid > 0).ok_or("invalid previous engine PID")?;
    let Some(birth) = process_birth(pid) else { return Ok(()) };
    let verified = legacy_answers(info, pid).unwrap_or(false)
        && super::reuse_running(engine, info) == super::Reuse::Replace;
    // Ownership can change during the probe, or the daemon can start its own pause.
    if super::running_in(home).as_ref() != Some(info) || pausing(home, info.pid) || process_birth(pid) != Some(birth) {
        return Ok(());
    }
    if !verified {
        return Err("couldn't verify ownership of the previous engine for shutdown".into());
    }
    #[cfg(test)]
    if tests::signal_legacy(info) { return Ok(()); }
    // SAFETY: the authenticated endpoint, socket ownership, current record and process birth identify this PID.
    if unsafe { libc::kill(pid, libc::SIGTERM) } != 0 {
        let error = io::Error::last_os_error();
        if error.raw_os_error() != Some(libc::ESRCH) {
            return Err(format!("couldn't stop the previous engine: {error}"));
        }
    }
    Ok(())
}

pub(super) fn replace(home: &Path, engine: &Path, previous: DaemonInfo, start: impl FnOnce() -> Result<DaemonInfo, String>) -> Result<DaemonInfo, String> {
    let expected = stamp(engine).ok_or("couldn't identify this app's bundled engine")?;
    let changes = Changes::open(home)?;
    replace_with(home, expected, previous, start, |info| match request_restart(info)? {
        Restart::Unsupported if info.install_stamp.is_none() => {
            stop_legacy(home, engine, info)?;
            Ok(Restart::Accepted)
        }
        restart => Ok(restart),
    }, |deadline| changes.wait(deadline))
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
                crate::startup::mark("engine_swap_old_record_removed");
                crate::startup::mark("engine_swap");
                crate::startup::mark("replacement_start_entered");
                let new = start()?;
                if new.token != previous.token && new.install_stamp == Some(expected) { return Ok(new); }
                return Err("the replacement engine does not match this app's install".into());
            }
            Err(e) => return Err(format!("couldn't read the engine's connection file: {e}")),
            Ok(text) => {
                let current = parse_info(&text)?;
                if current.token != previous.token {
                    if current.install_stamp == Some(expected) {
                        crate::startup::mark("engine_swap_replacement_published");
                        if !pausing(home, current.pid) && Conn::open(&current).is_ok() {
                            crate::startup::mark("engine_swap_replacement_connected");
                            crate::startup::mark("engine_swap");
                            return Ok(current);
                        }
                    }
                } else if pausing(home, current.pid) {
                    if final_check {
                        // The desktop's next discovery continues waiting on this record.
                        // The old engine can still be verifying the replacement after pausing.
                        return Err(format!("{}: the previous daemon (pid {}) is pausing",
                            super::ENGINE_STARTING, current.pid));
                    }
                } else if !asked {
                    match request(&current)? {
                        Restart::Accepted => asked = true,
                        Restart::Pending => {}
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
    const LEGACY_PORT: u16 = 37731;

    struct LegacyEngine {
        command: String,
        record: std::path::PathBuf,
        status: Option<u16>,
        owns_tcp_listener: bool,
        answers_tcp_meta: bool,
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
            let status = engine.status.take().expect("unexpected restart request");
            if status == 202 {
                fs::remove_file(&engine.record).unwrap();
            }
            Some(Ok(Reply { status, body: String::new() }))
        })
    }

    pub(super) fn process_birth(pid: libc::pid_t) -> Option<(u64, u64)> {
        LEGACY.with(|legacy| {
            legacy.borrow().as_ref()?;
            assert_eq!(pid as u32, OLD_PID);
            Some((1, 0))
        })
    }

    pub(super) fn signal_legacy(info: &DaemonInfo) -> bool {
        LEGACY.with(|legacy| {
            let legacy = legacy.borrow();
            let Some(engine) = legacy.as_ref() else { return false };
            let published = fs::read_to_string(&engine.record).unwrap();
            assert_eq!(&parse_info(&published).unwrap(), info);
            fs::remove_file(&engine.record).unwrap();
            true
        })
    }

    pub(super) fn owns_tcp_listener(pid: libc::pid_t, port: u16) -> Option<bool> {
        LEGACY.with(|legacy| {
            let legacy = legacy.borrow();
            let engine = legacy.as_ref()?;
            Some(engine.owns_tcp_listener && (pid as u32, port) == (OLD_PID, LEGACY_PORT))
        })
    }

    pub(super) fn answers_tcp_meta(port: u16, token: &str) -> Option<bool> {
        LEGACY.with(|legacy| {
            let legacy = legacy.borrow();
            let engine = legacy.as_ref()?;
            Some(engine.answers_tcp_meta && (port, token) == (LEGACY_PORT, "old"))
        })
    }

    fn restart_status(status: Option<u16>) -> Option<u16> {
        LEGACY.with(|legacy| std::mem::replace(&mut legacy.borrow_mut().as_mut().unwrap().status, status))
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
            status: None,
            owns_tcp_listener: false,
            answers_tcp_meta: false,
        })));
        let adopt = || ensure_in(&home, Some(&home), false, reuse_running, || panic!("started over a running engine")).unwrap();
        assert_eq!(adopt(), previous);

        // Replacing the package can leave the version and the bundle path identical.
        fs::rename(package.join("__init__.py"), package.join("old.py")).unwrap();
        fs::write(package.join("__init__.py"), "").unwrap();
        let expected = stamp(&home).unwrap();
        let replacement = DaemonInfo { pid: NEW_PID, token: "new".into(), install_stamp: Some(expected), ..previous.clone() };
        restart_status(Some(202));
        let new = ensure_in(&home, Some(&home), false, reuse_running, || {
            assert!(!path.exists(), "started over the previous engine");
            Ok(replacement.clone())
        }).unwrap();
        assert_eq!(new, replacement);
        assert_eq!(restart_status(None), None);

        fs::write(&path, record.to_string()).unwrap();
        restart_status(Some(404));
        assert_eq!(adopt(), previous);
        assert_eq!(restart_status(None), None);
        record.as_object_mut().unwrap().remove("install_stamp");
        fs::write(&path, record.to_string()).unwrap();
        assert_eq!(adopt(), DaemonInfo { install_stamp: None, ..previous.clone() });
        let tcp_record = serde_json::json!({"port": LEGACY_PORT, "pid": OLD_PID, "token": "old"});
        fs::write(&path, tcp_record.to_string()).unwrap();
        LEGACY.with(|legacy| {
            legacy.borrow_mut().as_mut().unwrap().command = format!(
                "{} -X {} -m brindle daemon",
                crate::engine::python_command(&home),
                crate::engine::build_option("00a1"),
            );
        });
        // The legacy engine has no restart route and keeps running until asked to stop.
        let replace_legacy = || ensure_in(&home, Some(&home), false, reuse_running, || {
            assert!(!path.exists(), "started over the unstamped engine");
            Ok(replacement.clone())
        });
        for (owns, authenticates) in [(false, true), (true, false), (true, true)] {
            LEGACY.with(|legacy| {
                let mut legacy = legacy.borrow_mut();
                let engine = legacy.as_mut().unwrap();
                engine.owns_tcp_listener = owns;
                engine.answers_tcp_meta = authenticates;
            });
            restart_status(Some(404));
            let adopted = replace_legacy();
            if owns && authenticates {
                assert_eq!(adopted.unwrap(), replacement);
            } else {
                assert!(adopted.is_err());
                assert!(path.exists());
            }
        }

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
        let pending = replace_with(&home, expected, previous.clone(),
            || panic!("started before the previous engine released its record"),
            |_| panic!("the previous engine is already shutting down"), |_| false);
        assert!(pending.unwrap_err().starts_with(super::super::ENGINE_STARTING));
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
