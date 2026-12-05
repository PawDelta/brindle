"""On the Windows VM: what psmux's capture-pane gives of rows written wider than the pane is now.

Usage (from the repo root there): python scripts\\windows\\probe_capture_width.py

A server of its own (-L brindle-cwprobe), a 100-column PowerShell pane that prints 40 rows of 95
characters, the window then 60 columns: capture-pane -p -S - with and without -J, and once wider again.
"""
import os
import sys
import threading
from pathlib import Path

SERVER = "brindle-cwprobe"


def main() -> int:
    os.environ["BRINDLE_TMUX_SOCKET"] = SERVER
    from brindle import tmux

    tmux.kill_server()
    wait = threading.Event()
    try:
        cwd = str(Path.cwd())
        tmux.ensure_session("cw", cwd, {}, size=(100, 30))
        pane = tmux.new_window("cw", "shell", cwd, ["powershell", "-NoLogo", "-NoProfile"], {})
        wait.wait(3)
        tmux._tmux("send-keys", "-t", pane, "-l", "1..40 | % { 'row{0:d2} ' -f $_ + ('abcdefghij' * 9) }")
        tmux._tmux("send-keys", "-t", pane, "Enter")
        wait.wait(3)

        def show(what: str, *flags: str) -> None:
            rows = tmux._tmux("capture-pane", "-p", "-S", "-", *flags, "-t", pane).stdout.split("\n")
            ours = [r for r in rows if r.startswith("row")]
            print(what, flags, "rows", len(rows), "of ours", len(ours), "widths", sorted({len(r.rstrip()) for r in ours}))
        show("100 columns")
        tmux._tmux("resize-window", "-t", pane, "-x", "60", "-y", "30")
        wait.wait(2)
        show("60 columns")
        show("60 columns", "-J")
        show("60 columns", "-J", "-N")
        tmux._tmux("resize-window", "-t", pane, "-x", "100", "-y", "30")
        wait.wait(2)
        show("100 again")
    finally:
        tmux.kill_server()
    return 0


if __name__ == "__main__":
    sys.exit(main())
