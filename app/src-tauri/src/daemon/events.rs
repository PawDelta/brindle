//! Wait for daemon metadata, pause state, or process exit on macOS.

use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::path::Path;
use std::time::Instant;

#[derive(PartialEq, Debug)]
pub(super) enum Wake {
    Directory,
    Exit,
    Deadline,
}

pub(super) struct Events {
    queue: OwnedFd,
    _home: File,
}

impl Events {
    pub(super) fn new(home: &Path) -> io::Result<Self> {
        let home = File::open(home)?;
        // SAFETY: kqueue returns a new owned descriptor on success.
        let queue = unsafe { libc::kqueue() };
        if queue < 0 { return Err(io::Error::last_os_error()); }
        // SAFETY: queue is newly owned and fcntl changes only its descriptor flags.
        let queue = unsafe { OwnedFd::from_raw_fd(queue) };
        if unsafe { libc::fcntl(queue.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let events = Self { queue, _home: home };
        events.add(events._home.as_raw_fd() as _, libc::EVFILT_VNODE, libc::EV_CLEAR, libc::NOTE_WRITE)?;
        Ok(events)
    }

    /// False if the process has already exited before registration.
    pub(super) fn watch_exit(&self, pid: u32) -> io::Result<bool> {
        match self.add(pid as _, libc::EVFILT_PROC, libc::EV_ONESHOT, libc::NOTE_EXIT) {
            Ok(()) => Ok(true),
            Err(e) if e.raw_os_error() == Some(libc::ESRCH) => Ok(false),
            Err(e) => Err(e),
        }
    }

    fn add(&self, ident: libc::uintptr_t, filter: i16, flags: u16, notes: u32) -> io::Result<()> {
        let mut change: libc::kevent = unsafe { std::mem::zeroed() };
        change.ident = ident;
        change.filter = filter;
        change.flags = libc::EV_ADD | flags;
        change.fflags = notes;
        // SAFETY: the queue is owned and the change lives through the call.
        let count = unsafe { libc::kevent(self.queue.as_raw_fd(), &change, 1, std::ptr::null_mut(), 0, std::ptr::null()) };
        if count < 0 { Err(io::Error::last_os_error()) } else { Ok(()) }
    }

    pub(super) fn wait(&self, deadline: Instant) -> io::Result<Wake> {
        loop {
            let mut event: libc::kevent = unsafe { std::mem::zeroed() };
            let left = deadline.saturating_duration_since(Instant::now());
            let bound = libc::timespec { tv_sec: left.as_secs() as _, tv_nsec: left.subsec_nanos() as _ };
            // SAFETY: the event buffer and bound live through the call, and the queue is owned.
            let count = unsafe { libc::kevent(self.queue.as_raw_fd(), std::ptr::null(), 0, &mut event, 1, &bound) };
            match count {
                0 => return Ok(Wake::Deadline),
                1 if event.flags & libc::EV_ERROR != 0 => return Err(io::Error::from_raw_os_error(event.data as i32)),
                1 if event.filter == libc::EVFILT_PROC => return Ok(Wake::Exit),
                1 => return Ok(Wake::Directory),
                _ => {
                    let err = io::Error::last_os_error();
                    if err.kind() != io::ErrorKind::Interrupted { return Err(err); }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn readiness_publication_wakes_a_bundled_daemon_start() {
        let home = std::env::current_dir().unwrap().join(format!("target/daemon-events-{}", std::process::id()));
        std::fs::create_dir_all(&home).unwrap();
        let info = home.join("daemon.json");
        let staged = home.join(".connection");
        std::fs::write(&info, "reserved").unwrap();
        std::fs::write(&staged, "listening").unwrap();
        let events = Events::new(&home).unwrap();
        assert_eq!(events.wait(Instant::now()).unwrap(), Wake::Deadline);
        std::fs::rename(staged, &info).unwrap();
        assert_eq!(events.wait(Instant::now()).unwrap(), Wake::Directory);
        assert_eq!(events.wait(Instant::now()).unwrap(), Wake::Deadline);
        std::fs::remove_dir_all(home).unwrap();
    }
}
