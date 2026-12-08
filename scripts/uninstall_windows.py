#!/usr/bin/env python3
r"""uninstall_windows.py: what brindle's Windows uninstaller does before it
removes the app. app/src-tauri/installer-hooks.nsh (Tauri's NSIS installer
hooks, bundle.windows.nsis.installerHooks in tauri.windows.conf.json) runs it
from NSIS_HOOK_PREUNINSTALL, once the app has closed, with the engine's own
Python, from where the installer put it ($INSTDIR\uninstall_windows.py), never
on an update (the hook checks $UpdateMode). Tauri's template deletes only the
files the last installer listed, so without it an older build's
engine\<BUILD>\ folder (which an update leaves while its daemon still runs,
build_engine_windows.py), a .sweep-* removal cut short, and every file a
running daemon or psmux server holds open would stay.

In order:

1. This install's daemon is asked to stop (POST /v1/engine/stop with the token
   from daemon.json, as the app's native_engine does), which pauses its
   sessions on the way out, and is given PAUSE_PATIENCE seconds to go. It is
   this install's only when the process daemon.json names is the one that
   wrote it (began when daemon.json says) and its program is in this install's
   engine folder: another install's daemon, or one whose program can't be
   read, is never asked.
2. Every other process whose program is in this install's engine folder (the
   psmux servers, a daemon that didn't go) is ended. Its program is read again
   through the handle that ends it, right before: a pid that came round to
   another program meanwhile, another install's processes, and ones that can't
   be opened or read are left alone.
3. The engine folder is removed, all but the Python running this (the hook
   removes the rest once this has exited), never through a link.
4. Only with --delete-data (the uninstaller's "delete app data" box, ticked):
   what brindle keeps in the person's profile, DATA (brindle.config's
   ~/.brindle, credentials included, and provider_homes' ~/.config/brindle on
   Windows). The default paths only: never where a variable such as
   BRINDLE_HOME points, which could be anywhere. The template removes the
   app's own %APPDATA% and %LOCALAPPDATA% folders itself.

Usage (Windows):
  python.exe -I -B uninstall_windows.py --install <INSTDIR> --profile <PROFILE> [--delete-data]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

# Seconds the daemon is given to pause its sessions and exit (lifecycle.PAUSE_GRACE's 20, and some).
PAUSE_PATIENCE = 30.0
# Seconds an ended process is given to be gone, so its files can be removed.
END_PATIENCE = 5.0
# Seconds the stop request may take to be answered (lifecycle.STOP_ASK_LIMIT).
ASK_PATIENCE = 5.0
# What brindle keeps in the person's profile on Windows, from the profile.
DATA = (".brindle", ".config/brindle")
HOST = "127.0.0.1"
ACCEPTED = 202


class Process(Protocol):
    """A process held open: what is read of it and done to it is of that one process."""

    def image(self) -> str | None: ...
    def began(self) -> int | None: ...
    def end(self) -> bool: ...
    def wait(self, seconds: float) -> bool: ...
    def close(self) -> None: ...


class System(Protocol):
    def processes(self) -> list[tuple[int, str]] | None: ...
    def open(self, pid: int) -> Process | None: ...
    def ask_to_stop(self, info: dict) -> bool: ...


def say(message: str) -> None:
    print(f"uninstall_windows: {message}", flush=True)


def _parts(path: str) -> list[str]:
    return [part.casefold() for part in path.replace("\\", "/").split("/") if part]


def within(path: str | None, folder: Path | str) -> bool:
    """Whether `path` is `folder` or inside it, as Windows compares paths (ignoring case)."""
    if not path:
        return False
    inner, outer = _parts(path), _parts(str(folder))
    return len(inner) >= len(outer) and inner[:len(outer)] == outer


def read_info(home: Path) -> dict | None:
    try:
        info = json.loads((home / "daemon.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and isinstance(info.get("pid"), int) else None


def stop_daemon(engines: Path, home: Path, system: System) -> bool:
    """Ask this install's daemon to stop and wait for it to go (step 1). True
    when one was asked."""
    info = read_info(home)
    if info is None:
        return False
    proc = system.open(info["pid"])
    if proc is None:
        return False
    try:
        began = info.get("began")
        if began is None or proc.began() != began or not within(proc.image(), engines):
            say(f"the daemon (pid {info['pid']}) isn't this install's: left running")
            return False
        if not system.ask_to_stop(info):
            say(f"the daemon (pid {info['pid']}) couldn't be asked to stop")
            return False
        gone = proc.wait(PAUSE_PATIENCE)
        say(f"the daemon (pid {info['pid']}) {'stopped' if gone else 'is still stopping'}")
        return True
    finally:
        proc.close()


def stop_engine_processes(engines: Path, system: System, own: int) -> list[int]:
    """End every process (but `own`) running from `engines` (step 2), and
    return their pids. Nothing is ended when the processes can't be listed."""
    listed = system.processes()
    if listed is None:
        say("the running processes can't be listed: none is stopped")
        return []
    ended = []
    for pid, image in listed:
        if pid == own or not within(image, engines):
            continue
        proc = system.open(pid)
        if proc is None:
            continue
        try:
            # Read again through the handle that ends it: only the process checked is ended.
            if within(proc.image(), engines) and proc.end():
                proc.wait(END_PATIENCE)
                ended.append(pid)
                say(f"stopped {image} (pid {pid})")
        finally:
            proc.close()
    return ended


def _is_link(path: Path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return path.is_symlink() or bool(isjunction and isjunction(path))


def remove(path: Path, keep: Path | None = None) -> None:
    """Remove `path` with all in it but `keep` (and the folders on the way to
    it), never through a link: a link is removed, not what it leads to.
    Whatever can't be removed (in use) is left."""
    if keep is not None and within(str(keep), path):
        if path.is_dir() and not _is_link(path) and not within(str(path), keep):
            for child in path.iterdir():
                remove(child, keep)
        return
    try:
        if _is_link(path):
            try:
                os.unlink(path)
            except OSError:
                os.rmdir(path)      # a directory link on Windows
        elif path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()
    except OSError as e:
        say(f"couldn't remove {path}: {e}")


def leftovers(path: Path) -> list[Path]:
    return sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else []


@dataclass
class Result:
    asked_daemon: bool = False
    ended: list[int] = field(default_factory=list)
    removed_data: list[Path] = field(default_factory=list)


def uninstall(install: Path, profile: Path, delete_data: bool, system: System, *,
              home: Path | None = None, own: int | None = None, keep: Path | None = None) -> Result:
    """Steps 1 to 4 for the install at `install`. `home`: where the daemon
    writes daemon.json (the app's brindle home); `keep`: the Python running
    this, left for the hook."""
    engines = install / "engine"
    result = Result()
    result.asked_daemon = stop_daemon(engines, home or profile / ".brindle", system)
    result.ended = stop_engine_processes(engines, system, os.getpid() if own is None else own)
    remove(engines, keep)
    for left in leftovers(engines):
        if keep is None or not within(str(left), keep):
            say(f"left (in use): {left}")
    if delete_data:
        for rel in DATA:
            path = profile / rel
            if path.exists() or _is_link(path):
                remove(path)
                result.removed_data.append(path)
                say(f"removed {path}")
    return result


class _WinProcess:
    """A process held by a Windows handle (opened by WindowsSystem.open)."""

    def __init__(self, k32, handle) -> None:
        self.k32, self.handle = k32, handle

    def image(self) -> str | None:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if not self.k32.QueryFullProcessImageNameW(self.handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value

    def began(self) -> int | None:
        """When it began, as pidctl.windows_began gives it; None once it has exited."""
        import ctypes
        from ctypes import wintypes

        code = wintypes.DWORD()
        still_active = 259
        if not self.k32.GetExitCodeProcess(self.handle, ctypes.byref(code)) or code.value != still_active:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self.k32.GetProcessTimes(self.handle, *map(ctypes.byref, times)):
            return None
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime

    def end(self) -> bool:
        return bool(self.k32.TerminateProcess(self.handle, 1))

    def wait(self, seconds: float) -> bool:
        wait_object_0 = 0
        return self.k32.WaitForSingleObject(self.handle, int(seconds * 1000)) == wait_object_0

    def close(self) -> None:
        self.k32.CloseHandle(self.handle)


class WindowsSystem:
    """The processes, as Windows lists them."""

    PROCESS_TERMINATE = 0x0001
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SYNCHRONIZE = 0x00100000

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
        k32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD))
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
        k32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.k32 = k32

    def _pids(self) -> list[int] | None:
        import ctypes
        from ctypes import wintypes

        class Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

        th32cs_snapprocess, error_no_more_files = 0x2, 18
        invalid = wintypes.HANDLE(-1).value
        snapshot = self.k32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
        if not snapshot or snapshot == invalid:
            return None
        try:
            entry = Entry(dwSize=ctypes.sizeof(Entry))
            pids = []
            more = self.k32.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                pids.append(entry.th32ProcessID)
                more = self.k32.Process32NextW(snapshot, ctypes.byref(entry))
            return pids if ctypes.get_last_error() == error_no_more_files else None
        finally:
            self.k32.CloseHandle(snapshot)

    def processes(self) -> list[tuple[int, str]] | None:
        pids = self._pids()
        if pids is None:
            return None
        listed = []
        for pid in pids:
            proc = self.open(pid)
            if proc is None:
                continue
            try:
                image = proc.image()
            finally:
                proc.close()
            if image:
                listed.append((pid, image))
        return listed

    def open(self, pid: int) -> _WinProcess | None:
        access = self.PROCESS_TERMINATE | self.PROCESS_QUERY_LIMITED_INFORMATION | self.SYNCHRONIZE
        handle = self.k32.OpenProcess(access, False, pid)
        return _WinProcess(self.k32, handle) if handle else None

    def ask_to_stop(self, info: dict) -> bool:
        """POST /v1/engine/stop with daemon.json's token, straight to its port
        (never through a proxy: the token is the daemon's alone)."""
        import http.client

        port, token = info.get("port"), info.get("token")
        if not isinstance(port, int) or not isinstance(token, str) or not token:
            return False
        conn = http.client.HTTPConnection(HOST, port, timeout=ASK_PATIENCE)
        try:
            conn.request("POST", "/v1/engine/stop", b"", {"Authorization": f"Bearer {token}"})
            return conn.getresponse().status == ACCEPTED
        except (OSError, ValueError, http.client.HTTPException):
            return False
        finally:
            conn.close()


def main(argv: Iterable[str] | None = None, system: System | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--install", type=Path, required=True, help="the app's folder ($INSTDIR)")
    parser.add_argument("--profile", type=Path, required=True, help="the person's profile ($PROFILE)")
    parser.add_argument("--delete-data", action="store_true", help="also remove brindle's data in the profile")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not (args.install / "engine").is_dir():
        say(f"{args.install}: no engine folder")
        return 0
    home = Path(os.environ["BRINDLE_HOME"]) if os.environ.get("BRINDLE_HOME") else None
    uninstall(args.install, args.profile, args.delete_data, system or WindowsSystem(),
              home=home, keep=Path(sys.executable).parent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
