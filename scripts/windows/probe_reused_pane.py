"""On the Windows VM: why a just-opened pane can be listed and still not count as running.

Usage (from the checkout there): python scripts\\windows\\probe_reused_pane.py [rounds] [workers] [settle]

``settle``: seconds between opening the window and listing it (default 0, the test's own pace).

What tests/test_stale_supervisors.py::test_a_reused_pane_id_only_counts_for_the_newest_agent does,
``rounds`` times: a session and the test's own window (its running_window), then tmux.list_panes() at once. Every
psmux answer behind that listing is kept (the command as psmux got it and its raw stdout), so a
round where the new pane isn't alive shows the pane's own line. Such a round then lists again a few
times and asks Windows whether the pane's process runs. ``workers`` probes run side by side (the
suite runs with -n auto), each on a server name of its own (-L brindle-rpprobe-<pid>), never the
default one, under a BRINDLE_HOME of the probe's own. Each round's session is killed, and each
worker kills its server at the end. Prints each odd round as indented JSON, then a summary line per worker.
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path


def worker(rounds: int, settle: float) -> int:
    server = f"brindle-rpprobe-{os.getpid()}"
    os.environ["BRINDLE_TMUX_SOCKET"] = server
    home = Path.cwd() / "probe-home" / server
    home.mkdir(parents=True, exist_ok=True)
    os.environ["BRINDLE_HOME"] = str(home)
    os.environ["BRINDLE_NO_ACTIVE_PING"] = "1"
    sys.path.insert(0, str(Path.cwd() / "tests"))
    from types import SimpleNamespace

    from test_stale_supervisors import running_window

    from brindle import tmux

    seen: list[dict] = []
    real = tmux._start

    def start(base, args, input=None, authorize=None):
        proc = real(base, args, input) if authorize is None else real(base, args, input, authorize=authorize)
        if args[:1] == ("list-panes",):
            seen.append({"args": list(args[1:]), "exit": proc.returncode, "stdout": proc.stdout,
                         "stderr": (proc.stderr or "")[:300]})
        return proc

    tmux._start = start
    cwd = str(Path.cwd())
    wait = threading.Event()
    odd = 0
    try:
        for n in range(rounds):
            session = f"rp{n}"
            pane = running_window(SimpleNamespace(tmux_session=session, path=cwd), home / f"started-{n}")
            if settle:      # a slower test between the window and its listing: the pane's launcher gets further
                wait.wait(settle)
            seen.clear()
            try:
                panes = tmux.list_panes()
                verdict = panes.get(pane)
                record = {"outcome": panes.outcome, "alive": dict(panes), "exits": panes.exits}
            except tmux.PanesUnknown as e:
                verdict, record = None, {"unknown": e.outcome}
            if verdict is not True:
                odd += 1
                record.update(round=n, pane=pane, verdict=verdict, raw=list(seen))
                later = []
                for _ in range(10):
                    wait.wait(0.2)
                    seen.clear()
                    try:
                        again = tmux.list_panes().get(pane)
                    except tmux.PanesUnknown:
                        again = "unknown"
                    later.append({"alive": again, "raw": [s["stdout"] for s in seen]})
                record["later"] = later
                record["screen"] = [line for line in tmux.capture(pane).splitlines() if line.strip()][-5:]
                pids = tmux._tmux("list-panes", "-t", pane, "-F", "#{pane_pid}", check=False).stdout.split()
                record["pane_pids"] = pids
                record["tasklist"] = [subprocess.run(["tasklist", "/FI", f"PID eq {p}", "/FO", "CSV", "/NH"],
                                                     capture_output=True, text=True).stdout.strip() for p in pids]
                print(json.dumps(record, default=str, indent=1), flush=True)    # a line each: winvm_run cuts long ones
            tmux.kill_session(session)
    finally:
        tmux.kill_server()
    print(json.dumps({"worker": server, "rounds": rounds, "odd": odd}), flush=True)
    return 0


def main() -> int:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    settle = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
    if os.environ.get("RP_PROBE_WORKER"):
        return worker(rounds, settle)
    procs = [subprocess.Popen([sys.executable, __file__, str(rounds), "1", str(settle)],
                              env={**os.environ, "RP_PROBE_WORKER": "1"})
             for _ in range(workers)]
    return max(p.wait() for p in procs)


if __name__ == "__main__":
    sys.exit(main())
