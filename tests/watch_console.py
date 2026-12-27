"""The child of tests/test_watch.py's Windows console test: the dashboard on the
real curses (PDCurses, from windows-curses) in a console of its own. Console
input records stand for the person's keys, mouse and window resize, and each
step is checked against the text the console shows. Only tmux is stubbed: the
test has no psmux server.

``watch_console.py drive OUT`` runs the dashboard and keeps OUT up to date with
what happened, as this console's own output is lost; a child that hangs dumps
its stacks beside OUT and exits. ``watch_console.py attached FLAG`` is what
Enter "attaches" to."""

import ctypes
import faulthandler
import json
import os
import sys
import traceback
from ctypes import wintypes as w
from pathlib import Path

from brindle import agents, config, tmux, watch

SHIFT, KEYPAD = 0x10, 0x100            # dwControlKeyState: Shift held, an "enhanced" (keypad) key
STEPS = ["drawn", "help", "closed help", "wheel", "click", "resize", "keypad enter attaches and comes back",
         "attach refused inside psmux"]


class Key(ctypes.Structure):
    _fields_ = [("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD), ("scan", w.WORD), ("char", w.WCHAR),
                ("state", w.DWORD)]


class Mouse(ctypes.Structure):
    _fields_ = [("at", w._COORD), ("buttons", w.DWORD), ("state", w.DWORD), ("flags", w.DWORD)]


class Event(ctypes.Union):
    _fields_ = [("key", Key), ("mouse", Mouse)]


class Record(ctypes.Structure):
    _fields_ = [("type", w.WORD), ("event", Event)]


class Info(ctypes.Structure):
    _fields_ = [("size", w._COORD), ("cursor", w._COORD), ("attrs", w.WORD), ("window", w.SMALL_RECT),
                ("largest", w._COORD)]


def kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = w.HANDLE
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    k.CloseHandle.argtypes = [w.HANDLE]
    k.WriteConsoleInputW.argtypes = [w.HANDLE, ctypes.POINTER(Record), w.DWORD, ctypes.POINTER(w.DWORD)]
    k.GetConsoleScreenBufferInfo.argtypes = [w.HANDLE, ctypes.POINTER(Info)]
    k.ReadConsoleOutputCharacterW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w._COORD, ctypes.POINTER(w.DWORD)]
    k.SetConsoleWindowInfo.argtypes = [w.HANDLE, w.BOOL, ctypes.POINTER(w.SMALL_RECT)]
    k.SetConsoleScreenBufferSize.argtypes = [w.HANDLE, w._COORD]
    return k


def with_console(name, use):
    """``use(kernel32, handle)`` on CONIN$ or CONOUT$ (the screen buffer showing now)."""
    k = kernel32()
    handle = k.CreateFileW(name, 0xC0000000, 3, None, 3, 0, None)
    try:
        return use(k, handle)
    finally:
        k.CloseHandle(handle)


def send(*records):
    array = (Record * len(records))(*records)
    with_console("CONIN$", lambda k, h: k.WriteConsoleInputW(h, array, len(records), ctypes.byref(w.DWORD())))


def press(char, vk, state=0):
    send(*(Record(1, Event(key=Key(down, 1, vk, 0, char, state))) for down in (True, False)))


def mouse(x, y, buttons, flags=0):
    return Record(2, Event(mouse=Mouse(w._COORD(x, y), buttons, 0, flags)))


def window():
    """The console window's (rows, columns) and its text, row by row."""
    def read(k, h):
        info = Info()
        k.GetConsoleScreenBufferInfo(h, ctypes.byref(info))
        view, rows = info.window, []
        width = view.Right - view.Left + 1
        for y in range(view.Top, view.Bottom + 1):
            buf, n = ctypes.create_unicode_buffer(width + 1), w.DWORD()
            k.ReadConsoleOutputCharacterW(h, buf, width, w._COORD(view.Left, y), ctypes.byref(n))
            rows.append(buf[:n.value])
        return (view.Bottom - view.Top + 1, width), rows
    return with_console("CONOUT$", read)


def buffer_size():
    def read(k, h):
        info = Info()
        k.GetConsoleScreenBufferInfo(h, ctypes.byref(info))
        return info.size.Y, info.size.X
    return with_console("CONOUT$", read)


def resize(rows, cols):
    """Shrink the window, then its buffer, as dragging it smaller does."""
    def apply(k, h):
        k.SetConsoleWindowInfo(h, True, ctypes.byref(w.SMALL_RECT(0, 0, cols - 1, rows - 1)))
        k.SetConsoleScreenBufferSize(h, w._COORD(cols, rows))
    with_console("CONOUT$", apply)


def drive(out: Path) -> None:
    for name in ("TMUX", "TMUX_PANE", "PSMUX_SESSION"):
        os.environ.pop(name, None)
    flag = out.with_suffix(".attached")
    stacks = out.with_suffix(".stacks").open("w")
    faulthandler.dump_traceback_later(45, exit=True, file=stacks)

    def panes(*a, **k):     # every agent's pane is alive
        listed = tmux.PaneSnapshot(tmux.current_server())    # the one the test's agents are recorded on
        listed.update({f"%{i}": True for i in range(40)})
        return listed

    tmux.list_panes = tmux.shared_panes = panes
    agents.reconcile = lambda db, agent, **k: agent          # there are no screens to read
    tmux.select_window = lambda target: None
    tmux.attach_command = lambda session, window=None: [sys.executable, __file__, "attached", str(flag)]
    watch._cull_in_background = lambda: None
    passed, seen = [], {"rows": [], "reads": 0, "clicked": 0, "waited": []}
    real_read = watch._read_key

    def step(stdscr):
        size, rows = window()
        seen["rows"] = rows
        text = "\n".join(rows)
        name = STEPS[len(passed)] if len(passed) < len(STEPS) else None
        marked = [y for y, row in enumerate(rows) if row.startswith("▌")]
        ready = name is not None and {
            "drawn": lambda: "brindle" in text and "40 agents" in text and marked,
            "help": lambda: "Keys" in text and "this help" in text,
            "closed help": lambda: "this help" not in text and marked,
            "wheel": lambda: "↑ more" in text,
            "click": lambda: marked == [seen["clicked"]],
            "resize": lambda: size == (20, 60) == stdscr.getmaxyx() and "brindle" in text,
            "keypad enter attaches and comes back":
                lambda: flag.exists() and stdscr.getmaxyx() == size and "? keys" in rows[-1],   # drawn to fit
            "attach refused inside psmux":
                lambda: "brindle can't move this terminal" in " ".join(row.strip() for row in rows),
        }[name]()
        if not ready:
            seen["reads"] += 1
            seen["waited"].append(f"{name}: window {size}, buffer {buffer_size()}, curses {stdscr.getmaxyx()}, "
                                  f"attached {flag.exists()}")
            if name is None or seen["reads"] > 5:     # done, or stuck: quit and report
                press("q", 0x51)
            return
        passed.append(name)
        seen["reads"] = 0
        if name == "drawn":
            press("?", 0xBF, SHIFT)
        elif name == "help":
            press("z", 0x5A)
        elif name == "closed help":
            send(mouse(5, 10, 0xFF880000, flags=4))              # the wheel, one notch down
        elif name == "wheel":
            seen["clicked"] = max(y for y, row in enumerate(rows) if "○" in row and not row.startswith("▌"))
            send(mouse(5, seen["clicked"], 1), mouse(5, seen["clicked"], 0))
        elif name == "click":
            resize(20, 60)
        elif name == "resize":
            press("\r", 0x0D, KEYPAD)                            # the keypad's Enter
        elif name == "keypad enter attaches and comes back":
            os.environ["TMUX"] = "psmux"                         # as if typed in one of brindle's panes
            press("\r", 0x0D)
        else:
            press("q", 0x51)

    result = {"error": None, "started": None}

    def report():
        logs = [config.brindle_home() / n for n in ("watch.log", "sidebar.log")]
        result.update(passed=passed, screen=seen["rows"], waited=seen["waited"],
                      log="".join(p.read_text(encoding="utf-8", errors="replace") for p in logs if p.exists()))
        out.write_text(json.dumps(result), encoding="utf-8")

    def read_key(stdscr, state):
        try:
            step(stdscr)
            report()
        except Exception as e:  # the loop would log it and carry on for ever
            raise SystemExit("a step failed") from e
        return real_read(stdscr, state)

    watch._read_key = read_key
    report()
    try:
        result["started"] = watch.run(None)
    except BaseException:  # noqa: BLE001 - the parent reports it
        result["error"] = traceback.format_exc()
    report()


if __name__ == "__main__":
    mode, path = sys.argv[1], Path(sys.argv[2])
    if mode == "drive":
        drive(path)
    else:
        resize(18, 50)      # the person resizes while away from the dashboard
        path.write_text("attached", encoding="utf-8")
