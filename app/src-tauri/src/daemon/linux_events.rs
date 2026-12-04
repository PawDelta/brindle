//! Observe daemon publications and process exit without periodic probes on Linux.

use super::ProofWake;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::path::Path;
use std::time::Instant;

pub(super) struct Events {
    directory: OwnedFd,
    process: Option<OwnedFd>,
}

impl Events {
    pub(super) fn new(home: &Path, pid: u32) -> io::Result<Option<Self>> {
        let path = std::ffi::CString::new(home.as_os_str().as_bytes())?;
        // SAFETY: these calls register a watch for a valid path on our own descriptor.
        let fd = unsafe { libc::inotify_init1(libc::IN_CLOEXEC | libc::IN_NONBLOCK) };
        if fd < 0 { return Err(io::Error::last_os_error()); }
        let directory = unsafe { OwnedFd::from_raw_fd(fd) };
        let changes = libc::IN_MOVED_TO | libc::IN_DELETE | libc::IN_CLOSE_WRITE;
        if unsafe { libc::inotify_add_watch(directory.as_raw_fd(), path.as_ptr(), changes) } < 0 {
            return Err(io::Error::last_os_error());
        }

        // SAFETY: pidfd_open takes a PID and zero flags and returns an owned descriptor.
        let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid as libc::pid_t, 0) };
        let process = if fd >= 0 {
            Some(unsafe { OwnedFd::from_raw_fd(fd as _) })
        } else if io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH) {
            return Ok(None);
        } else {
            // Older kernels and sandboxes can still report directory changes.
            None
        };
        Ok(Some(Self { directory, process }))
    }

    pub(super) fn wait(&self, deadline: Instant) -> io::Result<ProofWake> {
        let mut fds = [
            libc::pollfd { fd: self.directory.as_raw_fd(), events: libc::POLLIN, revents: 0 },
            libc::pollfd { fd: self.process.as_ref().map_or(-1, AsRawFd::as_raw_fd), events: libc::POLLIN, revents: 0 },
        ];
        loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            let millis = remaining.as_millis().min(i32::MAX as u128) as i32;
            // SAFETY: fds is a writable array of two descriptors or -1.
            let ready = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as _, millis) };
            if ready == 0 { return Ok(ProofWake::Deadline); }
            if ready > 0 {
                if fds[1].revents != 0 { return Ok(ProofWake::Exited); }
                let mut queued = [0u8; 4096];
                // SAFETY: the watch is nonblocking and the buffer is writable.
                if unsafe { libc::read(self.directory.as_raw_fd(), queued.as_mut_ptr().cast(), queued.len()) } >= 0 {
                    return Ok(ProofWake::Changed);
                }
            }
            let err = io::Error::last_os_error();
            if err.kind() != io::ErrorKind::Interrupted { return Err(err); }
        }
    }
}
