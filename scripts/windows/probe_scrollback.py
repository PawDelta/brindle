"""On the Windows VM: does the app's view of a psmux pane (pty_view.ControlView) leave
xterm.js holding the pane's whole history, and each piece of it once?

Usage (from the repo root there):
    python scripts\\windows\\probe_scrollback.py <out.jsonl> [claude | drag | native | widen | widen-narrow
        | native-widen | native-widen-narrow] [seconds columns [lines]]

The view's own debug log (each resize it sent psmux, each redraw it looked for) goes to <out>.log.

It starts a psmux server of its own (-L brindle-sbprobe), a session as brindle makes one
(tmux.ensure_session: 50,000 lines of history) and a PowerShell pane, opens a real
ControlView on it and records everything the view posts (its frames and bytes), with a
mark wherever it took `capture-pane -p -S -` to compare with: once the pane has been quiet
after a flood of 60,000 lines, then after the view is resized. With `claude`, the same for a
Claude Code pane answering one prompt (the account's quota, one short turn). The server is
killed at the end.

`drag`: a Claude Code pane in psmux printing ANSWER (30 long lines of tokens L07w12), then
the view resized as dragging the app's window does, a column step at a time, narrower in
DRAG steps, wider in as many, then maximised and restored, with a mark after each (its
"check" asks the replay to count the answer's tokens). psmux's own output for the pane is
recorded too ("raw"), as it came, before the view made anything of it.

`native`: the baseline, no psmux: the same Claude Code on a ConPTY of its own (pywinpty,
as Windows Terminal hosts a program), resized in the same steps, its bytes recorded for
the replay to write into an xterm.js that reflows as Windows Terminal's buffer does.

`widen`: as `drag`, but narrowed to 50 columns at once, then back to 100 and on to 150.
`widen-narrow`: the answer printed while the pane is 50 columns, then 100, 150 and 160x45 at
once; or, given `seconds columns` with columns over 1, dragged wider to 150 in such steps.
`native-` before either: the same on the native baseline. The replay gives each mark the
rows each answer line takes and the widest of them (a line wrapped narrower than the view).

scripts/windows/replay_scrollback.mjs replays the recording into @xterm/headless 6, as
PtyTerminal writes it, and compares xterm.js's buffer with each mark's capture, or counts
the answer's tokens in it.
"""
import base64
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

SERVER = "brindle-sbprobe"
SESSION = "sbprobe"
FLOOD = "1..60000 | % { \"line $_ \" + ('x' * ($_ % 90)) }\r"
PROMPT = "Write the numbers from 1 to 300, each on its own line, and nothing else."
# Each line of the answer is 19 tokens no other text has (the prompt names none of them), so the replay can
# count every token once and spot a fragment of one.
LINES = 30      # `drag <seconds> <columns> <lines>`: a longer answer


def answer() -> str:
    return (f"Print {LINES} lines and nothing else, no code block, no list markers. Line n, for n from 1 to {LINES}, "
            "is the word Lnnn followed by the words Lnnnw01 to Lnnnw18, all separated by single spaces, "
            "where nnn is n written with three digits. Do not use any tools.")


def last_token() -> str:
    return f"L{LINES:03}w18"
SIZE = (100, 30)
# A drag: the window a column narrower each step (xterm.js resizes at each cell), about as fast as a hand moves it.
# `drag <seconds> <columns>` drags slower, in bigger steps: a hand that stops now and then.
DRAG_STEP = 0.02
DRAG_COLUMNS = 1


WIDEN = ""      # "wide" (`widen`) or "narrow" (`widen-narrow`): the docstring says what each does
NARROW = (50, 30)


def drag_plan() -> list[tuple[str, list[tuple[int, int]]]]:
    """Each stretch of resizes and the mark after it."""
    rows = SIZE[1]
    if WIDEN == "narrow" and DRAG_COLUMNS > 1:
        # Dragged wider by hand: a step of DRAG_COLUMNS every DRAG_STEP seconds, to 150.
        return [("dragged wider", [(c, rows) for c in range(NARROW[0] + DRAG_COLUMNS, 151, DRAG_COLUMNS)])]
    if WIDEN == "narrow":
        return [("widened", [(100, rows)]), ("wider still", [(150, rows)]), ("maximised", [(160, 45)])]
    if WIDEN:
        return [("narrow", [NARROW]), ("widened", [SIZE]), ("wider still", [(150, rows)])]
    drag = list(range(SIZE[0] - DRAG_COLUMNS, 59, -DRAG_COLUMNS))
    return [("narrower", [(c, rows) for c in drag]),
            ("wider", [(c, rows) for c in reversed(drag[:-1])] + [SIZE]),
            ("maximised", [(160, 45)]),
            ("restored", [SIZE])]


class Recorder:
    def __init__(self) -> None:
        self.records: list[dict] = []
        self.lock = threading.Lock()
        self.last = time.monotonic()
        self.ended = threading.Event()

    def add(self, record: dict) -> None:
        with self.lock:
            self.records.append(record)

    def post(self, item) -> None:
        with self.lock:
            self.last = time.monotonic()
            if isinstance(item, dict):
                self.records.append({"t": "frame", "v": item})
            elif isinstance(item, int):
                self.records.append({"t": "exit", "v": item})
                self.ended.set()
            else:
                self.records.append({"t": "bytes", "v": base64.b64encode(item).decode()})

    def quiet(self, seconds: float) -> None:
        """Until nothing was posted for ``seconds`` (from now, at the earliest)."""
        start = time.monotonic()
        while time.monotonic() - max(self.last, start) < seconds:
            self.ended.wait(0.25)

    def until(self, seen, limit: float = 900.0) -> bool:
        start = time.monotonic()
        while not seen():
            if time.monotonic() - start > limit or self.ended.is_set():
                return False
            self.ended.wait(0.5)
        return True

    def write(self, out: Path) -> None:
        out.write_text("".join(json.dumps(r) + "\n" for r in self.records))
        print("records:", len(self.records), "->", out)


def psmux(out: Path, mode: str) -> int:
    os.environ["BRINDLE_TMUX_SOCKET"] = SERVER
    from brindle import tmux
    from brindle.daemon import pty_view

    pty_view.own_servers = lambda: {SERVER}
    rec = Recorder()

    def mark(name: str, pane: str, view, check: bool = False) -> None:
        text = tmux._tmux("capture-pane", "-p", "-S", "-", "-t", pane).stdout
        info = tmux._tmux("display-message", "-p", "-t", pane,
                          "#{history_size} #{history_limit} #{pane_width} #{pane_height}").stdout.split()
        rec.add({"t": "mark", "name": name, "capture": text.split("\n")[:-1], "size": list(view.size),
                 "psmux": info, "check": LINES if check else 0})
        print(name, "history_size, history_limit, width, height:", info,
              "seeds so far:", sum(r["t"] == "frame" for r in rec.records))

    def open_view(pane: str, name: str):
        view = pty_view.PtyView.open(SERVER, pane, *SIZE)
        rec.add({"t": "open", "name": name, "size": list(SIZE)})
        output = view.dialect.view_output

        def raw(line: bytes):
            got = output(line)
            if got is not None:
                rec.add({"t": "raw", "pane": got[0], "v": base64.b64encode(got[1]).decode()})
            return got
        view.dialect.view_output = raw
        rec.ended.clear()
        view.start_reading(rec.post)
        rec.quiet(2.0)
        return view

    def watch(pane: str, name: str, start=None, settle: float = 3.0) -> None:
        view = open_view(pane, name)
        if start:
            start(view)
        rec.quiet(settle)
        mark(name, pane, view)
        view.resize(80, 25)
        rec.add({"t": "resize", "v": [80, 25]})
        rec.quiet(settle)
        mark(name + " resized", pane, view)
        view.close()

    def claude_pane(prompt: str) -> str:
        return tmux.new_window(SESSION, "claude", str(Path.cwd()), ["claude", prompt], {})

    def trusted(pane: str):
        def trust(view) -> None:
            """Past Claude Code's folder-trust question, if it asks it."""
            if "trust this folder" in tmux._tmux("capture-pane", "-p", "-t", pane).stdout:
                view.write(b"\x1b[B")
                view.write(b"\r")
        return trust

    tmux.kill_server()
    try:
        cwd = str(Path.cwd())
        tmux.ensure_session(SESSION, cwd, {}, size=SIZE)
        if mode == "drag":
            pane = claude_pane(answer())
            view = open_view(pane, "drag")
            trusted(pane)(view)
            answered = rec.until(lambda: last_token() in tmux._tmux("capture-pane", "-p", "-S", "-", "-t", pane).stdout)
            rec.quiet(5.0)
            mark("answered" if answered else "never answered", pane, view, check=True)
            step = threading.Event()
            for name, sizes in drag_plan():
                for cols, rows in sizes:
                    rec.add({"t": "resize", "v": [cols, rows]})
                    view.resize(cols, rows)
                    step.wait(DRAG_STEP)
                rec.quiet(5.0)
                mark(name, pane, view, check=True)
            view.close()
            return 0
        shell = tmux.new_window(SESSION, "shell", cwd, ["powershell", "-NoLogo", "-NoProfile"], {})
        watch(shell, "flood", lambda view: view.write(FLOOD.encode()))
        if mode == "claude":
            pane = claude_pane(PROMPT)
            watch(pane, "claude", trusted(pane), settle=10.0)
    finally:
        tmux.kill_server()
        rec.write(out)
    return 0


def native(out: Path) -> int:
    """Claude Code on a ConPTY of its own, as Windows Terminal hosts it: the baseline."""
    import shutil

    import winpty

    rec = Recorder()
    cols, rows = SIZE
    proc = winpty.PtyProcess.spawn([shutil.which("claude"), answer()], cwd=str(Path.cwd()), dimensions=(rows, cols))
    rec.add({"t": "open", "name": "native", "size": [cols, rows], "scrollback": 50000})
    text = [""]

    def read() -> None:
        while True:
            try:
                data = proc.read(65536)
            except EOFError:
                rec.post(0)
                return
            if data:
                text[0] = (text[0] + data)[-200000:]
                rec.post(data.encode("utf-8", "surrogateescape"))

    threading.Thread(target=read, daemon=True).start()
    try:
        # Claude Code places each word of its trust question with a cursor move: "Accessing" is one word of it.
        rec.until(lambda: "Accessing" in text[0] or last_token() in text[0], limit=30)
        if "Accessing" in text[0]:
            rec.quiet(1.0)
            proc.write("\x1b[B")
            proc.write("\r")
        answered = rec.until(lambda: last_token() in text[0])
        rec.quiet(5.0)
        rec.add({"t": "mark", "name": "answered" if answered else "never answered", "capture": [],
                 "size": [cols, rows], "check": LINES})
        step = threading.Event()
        for name, sizes in drag_plan():
            for cols, rows in sizes:
                rec.add({"t": "resize", "v": [cols, rows]})
                proc.setwinsize(rows, cols)
                step.wait(DRAG_STEP)
            rec.quiet(5.0)
            rec.add({"t": "mark", "name": name, "capture": [], "size": [cols, rows], "check": LINES})
            print(name, "marked")
    finally:
        proc.terminate(force=True)
        rec.write(out)
    return 0


def main() -> int:
    global DRAG_STEP, DRAG_COLUMNS, LINES, WIDEN, SIZE
    out, mode = Path(sys.argv[1]), (sys.argv[2:] or ["flood"])[0]
    if mode.removeprefix("native-").startswith("widen"):
        WIDEN = "narrow" if mode.endswith("-narrow") else "wide"
        SIZE = NARROW if WIDEN == "narrow" else SIZE
        mode = "native" if mode.startswith("native-") else "drag"
    # The view's own account of each resize and redraw it looked for, beside the recording.
    view_log = logging.getLogger("brindle.daemon.pty_view")
    view_log.setLevel(logging.DEBUG)
    handler = logging.FileHandler(out.with_suffix(".log"), mode="w")
    handler.setFormatter(logging.Formatter("%(relativeCreated)d %(message)s"))
    view_log.addHandler(handler)
    if len(sys.argv) > 4:
        DRAG_STEP, DRAG_COLUMNS = float(sys.argv[3]), int(sys.argv[4])
    if len(sys.argv) > 5:
        LINES = int(sys.argv[5])
    return native(out) if mode == "native" else psmux(out, mode)


if __name__ == "__main__":
    sys.exit(main())
