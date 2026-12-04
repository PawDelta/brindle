"""On the Windows VM: does the app's view of a psmux pane (pty_view.ControlView) leave
xterm.js holding the pane's whole history?

Usage (from the repo root there): python scripts\\windows\\probe_scrollback.py <out.jsonl> [claude]

It starts a psmux server of its own (-L brindle-sbprobe), a session as brindle makes one
(tmux.ensure_session: 50,000 lines of history) and a PowerShell pane, opens a real
ControlView on it and records everything the view posts (its frames and bytes), with a
mark wherever it took `capture-pane -p -S -` to compare with: once the pane has been quiet
after a flood of 60,000 lines, then after the view is resized. With `claude`, the same for a
Claude Code pane answering one prompt (the account's quota, one short turn). The server is
killed at the end.

scripts/windows/replay_scrollback.mjs replays the recording into @xterm/headless 6, as
PtyTerminal writes it, and compares xterm.js's buffer with each mark's capture.
"""
import base64
import json
import os
import sys
import threading
import time
from pathlib import Path

SERVER = "brindle-sbprobe"
SESSION = "sbprobe"
FLOOD = "1..60000 | % { \"line $_ \" + ('x' * ($_ % 90)) }\r"
PROMPT = "Write the numbers from 1 to 300, each on its own line, and nothing else."


def main() -> int:
    out, claude = Path(sys.argv[1]), "claude" in sys.argv[2:]
    os.environ["BRINDLE_TMUX_SOCKET"] = SERVER
    from brindle import tmux
    from brindle.daemon import pty_view

    pty_view.own_servers = lambda: {SERVER}
    records, lock, last = [], threading.Lock(), [time.monotonic()]
    ended = threading.Event()

    def post(item) -> None:
        with lock:
            last[0] = time.monotonic()
            if isinstance(item, dict):
                records.append({"t": "frame", "v": item})
            elif isinstance(item, int):
                records.append({"t": "exit", "v": item})
                ended.set()
            else:
                records.append({"t": "bytes", "v": base64.b64encode(item).decode()})

    def quiet(seconds: float) -> None:
        """Until the view has posted nothing for ``seconds`` (from now, at the earliest)."""
        start = time.monotonic()
        while time.monotonic() - max(last[0], start) < seconds:
            ended.wait(0.25)

    def mark(name: str, pane: str, view) -> None:
        text = tmux._tmux("capture-pane", "-p", "-S", "-", "-t", pane).stdout
        info = tmux._tmux("display-message", "-p", "-t", pane,
                          "#{history_size} #{history_limit} #{pane_width} #{pane_height}").stdout.split()
        with lock:
            records.append({"t": "mark", "name": name, "capture": text.split("\n")[:-1],
                            "size": list(view.size), "psmux": info})
        print(name, "history_size, history_limit, width, height:", info,
              "seeds so far:", sum(r["t"] == "frame" for r in records))

    def watch(pane: str, name: str, start=None, settle: float = 3.0) -> None:
        view = pty_view.PtyView.open(SERVER, pane, 100, 30)
        with lock:
            records.append({"t": "open", "name": name, "size": [100, 30]})
        ended.clear()
        view.start_reading(post)
        quiet(2.0)
        if start:
            start(view)
        quiet(settle)
        mark(name, pane, view)
        view.resize(80, 25)
        with lock:
            records.append({"t": "resize", "v": [80, 25]})
        quiet(settle)
        mark(name + " resized", pane, view)
        view.close()

    tmux.kill_server()
    try:
        cwd = str(Path.cwd())
        tmux.ensure_session(SESSION, cwd, {}, size=(100, 30))
        shell = tmux.new_window(SESSION, "shell", cwd, ["powershell", "-NoLogo", "-NoProfile"], {})
        watch(shell, "flood", lambda view: view.write(FLOOD.encode()))
        if claude:
            pane = tmux.new_window(SESSION, "claude", cwd, ["claude", PROMPT], {})

            def trust(view) -> None:
                """Past Claude Code's folder-trust question, if it asks it."""
                if "trust this folder" in tmux._tmux("capture-pane", "-p", "-t", pane).stdout:
                    view.write(b"\x1b[B")
                    view.write(b"\r")
            watch(pane, "claude", trust, settle=10.0)
    finally:
        tmux.kill_server()
        out.write_text("".join(json.dumps(r) + "\n" for r in records))
    print("records:", len(records), "->", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
