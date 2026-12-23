"""What brindle's own branch, worktree and process functions do on native Windows, one case at a time.

Usage, on the Windows machine in a checkout: uv run python scripts/windows/probe_worktrees.py [case ...]
Prints one JSON object per case: {"case", "works", "saw"}. "works" is whether the function did what
it does on POSIX; "saw" is the evidence. Everything happens in a temporary folder with a
BRINDLE_HOME of its own, and nothing of the person's is read or changed. A development aid for the
native Windows port; scripts/windows/suite-triage.json quotes its results.
"""
import http.server
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

BASE = Path(tempfile.mkdtemp(prefix="brindle-probe-")).resolve()
os.environ["BRINDLE_HOME"] = str(BASE / "home")
os.environ["BRINDLE_NO_ACTIVE_PING"] = "1"
(BASE / "home").mkdir()
(BASE / "gitconfig").write_text("[user]\n\tname = probe\n\temail = probe@example.com\n", encoding="utf-8")
os.environ["GIT_CONFIG_GLOBAL"] = str(BASE / "gitconfig")      # not the VM owner's core.longpaths

from brindle import disk, git, history, pidctl, procs, trash, workspaces, worktree_cleanup  # noqa: E402
from brindle.db import DB, Workspace  # noqa: E402

CASES = []


def case(fn):
    CASES.append(fn)
    return fn


def g(args: list[str], cwd: Path, check: bool = True) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and done.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout.strip() or done.stderr.strip()


def repo(name: str, files: dict[str, bytes] | None = None) -> Path:
    root = BASE / name
    root.mkdir()
    g(["init", "-q", "-b", "main"], root)
    for path, data in (files or {"a.txt": b"one\ntwo\n"}).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    g(["add", "-A"], root)
    g(["commit", "-q", "-m", "first"], root)
    return root


def tree(root: Path, branch: str) -> Path:
    path = root / ".brindle" / "worktrees" / branch
    git.add_worktree(root, path, branch, "main")
    return path


def tried(fn) -> str:
    """What ``fn`` did: "ok", or its exception's type with its first and last lines."""
    try:
        got = fn()
        return "ok" if got in (None, "") else f"ok: {got}"
    except BaseException as e:  # noqa: BLE001 - the failure is the finding
        lines = str(e).splitlines() or [""]
        return f"{type(e).__name__}: {' ... '.join(dict.fromkeys((lines[0], lines[-1])))}"


def shown(value):
    """``value`` without this run's folder or the person's home, however the path is spelled."""
    if isinstance(value, dict):
        return {k: shown(v) for k, v in value.items()}
    if not isinstance(value, str):
        return value
    for real, name in ((BASE, "<tmp>"), (Path.home(), "<home>")):
        path = str(real)
        for spelling in (path.replace("\\", "\\\\"), path, real.as_posix()):
            value = re.sub(re.escape(spelling), lambda m, name=name: name, value, flags=re.I)
    return value


def holder(code: str, cwd: Path) -> subprocess.Popen:
    """Another process that runs ``code``, says so, and stays until its stdin closes."""
    p = subprocess.Popen([sys.executable, "-c", f"{code}\nprint('held', flush=True)\ninput()"], cwd=cwd,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    p.stdout.readline()
    return p


def let_go(p: subprocess.Popen) -> None:
    p.communicate("\n")


@case
def add_worktree_and_path_spelling():
    root = repo("paths")
    path = tree(root, "feat/one")
    listed = git.worktree_for_branch(root, "feat/one")
    top, main = git.toplevel(path), git.main_repo_root(path)
    return (path / "a.txt").exists() and listed == str(path) and top == str(path), {
        "asked for": str(path), "worktree list says": listed, "toplevel says": top, "main_repo_root says": main}


@case
def workspace_found_by_git_path():
    root = repo("bypath")
    path = tree(root, "feat/one")
    db = DB()
    db.add_workspace(Workspace(id="p/one", repo_root=str(root), name="one", kind="worktree", branch="feat/one",
                               base_branch="main", path=str(path), port_base=1, tmux_session="s",
                               created_at=time.time(), session_root=None))
    top = git.toplevel(path)
    asked = {"as stored": str(path), "git's toplevel": top, "lower-case drive": str(path)[0].lower() + str(path)[1:]}
    found = {how: db.workspace_by_path(p) is not None for how, p in asked.items()}
    current = workspaces.current(db, str(path))
    found["workspaces.current"] = current is not None
    return all(found.values()), found


@case
def remove_worktree_unforced():
    root = repo("remove")
    path = tree(root, "gone")
    saw = tried(lambda: git.remove_worktree(root, path))
    refs = g(["for-each-ref", "--format=%(refname)", "refs/brindle-trash", "refs/brindle-trash-index"], root)
    return saw == "ok" and not path.exists(), {"git.remove_worktree": saw, "folder left": path.exists(),
                                               "trash refs left": bool(refs)}


@case
def remove_worktree_forced():
    root = repo("removeforced")
    path = tree(root, "gone")
    (path / "new.txt").write_text("x", encoding="utf-8")
    saw = tried(lambda: git.remove_worktree(root, path, force=True))
    return saw == "ok" and not path.exists(), {"git.remove_worktree(force)": saw, "folder left": path.exists()}


@case
def remove_in_place_fallback():
    root = repo("inplace")
    clean, readonly = tree(root, "clean"), tree(root, "readonly")
    first = tried(lambda: git._remove_in_place(root, clean, False))
    (readonly / "ro.txt").write_text("x", encoding="utf-8")
    os.chmod(readonly / "ro.txt", stat.S_IREAD)
    second = tried(lambda: git._remove_in_place(root, readonly, True))
    return first == "ok" and second == "ok" and not clean.exists() and not readonly.exists(), {
        "unforced, clean": first, "forced, a read-only file in it": second, "read-only one left": readonly.exists()}


@case
def remove_in_place_with_a_process_in_the_folder():
    root = repo("cwdheld")
    path = tree(root, "held")
    p = holder("", path)
    try:
        saw = tried(lambda: git._remove_in_place(root, path, False))
        left = sorted(x.name for x in path.iterdir()) if path.exists() else None
        registered = git.worktree_for_branch(root, "held") is not None
    finally:
        let_go(p)
    return saw == "ok" and left is None, {"git worktree remove": saw, "left in the folder": left,
                                          "still registered": registered}


@case
def remove_in_place_with_a_file_open():
    root = repo("filehold")
    path = tree(root, "held")
    p = holder("f = open('a.txt')", path)
    try:
        saw = tried(lambda: git._remove_in_place(root, path, False))
        left = sorted(x.name for x in path.iterdir()) if path.exists() else None
        registered = git.worktree_for_branch(root, "held") is not None
    finally:
        let_go(p)
    return saw == "ok" and left is None, {"git worktree remove": saw, "left in the folder": left,
                                          "still registered": registered}


def powershell_in(cwd: Path) -> subprocess.Popen:
    """A PowerShell whose folder is ``cwd``, until its stdin closes."""
    p = subprocess.Popen(["powershell", "-NoProfile", "-Command", "Write-Output held; [Console]::In.ReadLine()"],
                         cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    p.stdout.readline()
    return p


def merged_tree(root: Path, branch: str) -> Path:
    path = tree(root, branch)
    (path / f"{branch}.txt").write_text("work\n", encoding="utf-8")
    g(["add", "-A"], path)
    g(["commit", "-q", "-m", branch], path)
    g(["merge", "-q", "--no-ff", "-m", f"merge {branch}", branch], root)
    return path


@case
def which_folder_each_process_is_in():
    root = repo("cwds")
    path = tree(root, "busy")
    (path / "a").mkdir()
    p = powershell_in(path / "a")
    try:
        found = procs.cwds()
        mine = {os.getpid(): found.get(os.getpid()), p.pid: found.get(p.pid)}
    except OSError as e:
        found, mine = {}, {"procs.cwds raised": f"{type(e).__name__}: {e}"}
    finally:
        let_go(p)
    return (mine.get(p.pid) or "").rstrip("\\").lower() == str(path / "a").lower(), {
        "processes read": len(found), "this one and the PowerShell": mine}


@case
def a_worktree_with_a_powershell_in_it_is_kept_and_an_empty_one_removed():
    db = DB()
    root = repo("inuse")
    busy, nested, empty = merged_tree(root, "busy"), merged_tree(root, "nested"), merged_tree(root, "empty")
    (nested / "deep").mkdir()
    history.record(db, str(root), "merge", branch="empty")    # a repo brindle knows
    shells = [powershell_in(busy), powershell_in(nested / "deep")]
    try:
        live = {name: tried(lambda p=p: disk.live_in(db, p)) for name, p in
                (("busy", busy), ("nested", nested), ("empty", empty))}
        held = {name: tried(lambda p=p: wincwd_held(p)) for name, p in (("busy", busy), ("empty", empty))}
        removed = tried(lambda: sorted(Path(r["path"]).name for r in disk.sweep_merged(db, now=time.time() + 30 * 86400)))
        left = {name: p.is_dir() for name, p in (("busy", busy), ("nested", nested), ("empty", empty))}
    finally:
        for p in shells:
            let_go(p)
    works = left == {"busy": True, "nested": True, "empty": False}
    return works, {"disk.live_in": live, "held open (exclusive open fails)": held, "sweep_merged removed": removed,
                   "folders left": left}


def wincwd_held(path: Path) -> bool:
    from brindle import wincwd

    return wincwd.API.held(str(path))


@case
def rmtree_of_a_git_repo():
    root = repo("objects")
    saw = tried(lambda: shutil.rmtree(root))
    again = repo("objects2")
    shutil.rmtree(again, ignore_errors=True)
    return saw == "ok" and not again.exists(), {"shutil.rmtree(repo)": saw.replace(str(BASE), "<tmp>"),
                                                "left with ignore_errors": again.exists()}


@case
def drop_branch():
    root = repo("drop")
    g(["branch", "old"], root)
    saw = tried(lambda: disk.drop_branch(str(root), "old", disk.tip(str(root), "old")))
    return saw == "ok" and not git.branch_exists(root, "old"), {"disk.drop_branch": saw}


@case
def mktree_with_text_input():
    root = repo("mktree")
    oid = g(["rev-parse", "HEAD:a.txt"], root)
    made = git.run(["mktree", "--missing"], root, input=f"100644 blob {oid}\t0\n").stdout.strip()
    names = subprocess.run(["git", "ls-tree", "-z", made], cwd=root, capture_output=True).stdout
    return names.endswith(b"\t0\x00"), {"entry name git stored": repr(names.split(b"\t")[-1])}


@case
def merged_by_patch():
    root = repo("patchid", {"a.txt": b"one\ntwo\n"})
    g(["checkout", "-q", "-b", "feat"], root)
    (root / "a.txt").write_bytes(b"one\ntwo\nthree\n")
    g(["commit", "-q", "-am", "third"], root)
    g(["checkout", "-q", "main"], root)
    g(["merge", "-q", "--squash", "feat"], root)
    g(["commit", "-q", "-m", "squashed"], root)
    (root / "b.txt").write_bytes(b"b\n")
    g(["add", "-A"], root)
    g(["commit", "-q", "-m", "more"], root)
    saw = tried(lambda: disk.merged(str(root), "feat", "main"))
    return saw == "ok: True", {"disk.merged(a squash-merged branch)": saw}


@case
def merge_into_and_sync():
    root = repo("merge")
    path = tree(root, "feat/m")
    (path / "b.txt").write_bytes(b"b\n")
    g(["add", "-A"], path)
    g(["commit", "-q", "-m", "b"], path)
    (root / "c.txt").write_bytes(b"c\n")
    g(["add", "c.txt"], root)
    g(["commit", "-q", "-m", "c"], root)
    sync = tried(lambda: git.merge_local_base(path, "main"))
    into = tried(lambda: git.merge_into(root, root, "feat/m", False))
    return into == "ok" and (root / "b.txt").exists() and sync.startswith("ok"), {
        "merge_local_base": sync[:60], "merge_into": into}


@case
def merge_into_with_a_file_open_in_the_target():
    root = repo("mergeheld")
    path = tree(root, "feat")
    (path / "a.txt").write_bytes(b"changed\n")
    g(["commit", "-q", "-am", "changed"], path)
    p = holder("f = open('a.txt')", root)
    try:
        saw = tried(lambda: git.merge_into(root, root, "feat", False))
        status = g(["status", "--porcelain", "--untracked-files=no"], root)
    finally:
        let_go(p)
    return saw == "ok", {"merge_into": saw, "target's tracked changes after": status}


@case
def attribution_hook_runs_and_chains():
    root = repo("hooks")
    hooks = root / ".git" / "hooks"
    (hooks / "commit-msg").write_bytes(b"#!/bin/sh\necho ran >> \"$(git rev-parse --git-common-dir)/ran\"\n")
    (hooks / "pre-commit").write_bytes(b"#!/bin/sh\necho pre >> \"$(git rev-parse --git-common-dir)/ran\"\n")
    path = tree(root, "h")
    installed = tried(lambda: git.install_attribution_hook(path))
    (path / "b.txt").write_bytes(b"b\n")
    g(["add", "-A"], path)
    committed = tried(lambda: g(["commit", "-q", "-m", "b\n\nCo-Authored-By: C <noreply@anthropic.com>"], path) and None)
    body = g(["log", "-1", "--format=%B"], path)
    ran = (root / ".git" / "ran").read_text().split() if (root / ".git" / "ran").exists() else []
    return committed == "ok" and "Co-Authored" not in body and sorted(ran) == ["pre", "ran"], {
        "install": installed, "commit": committed, "message": body, "the repo's own hooks that ran": ran}


@case
def autocrlf_status_and_saved_patch():
    root = repo("crlf", {"lf.txt": b"one\ntwo\n", "crlf.txt": b"one\r\ntwo\r\n"})
    path = tree(root, "c")
    on_disk = (path / "lf.txt").read_bytes()
    dirty = git.dirty_files(path)
    (path / "lf.txt").write_bytes(b"one\ntwo\nthree\n")
    (path / "bin.dat").write_bytes(bytes(range(256)))
    patch, saved = worktree_cleanup.save_patch(str(path), "c")
    clean = tree(root, "c2")
    applied = tried(lambda: g(["apply", "--binary", str(patch)], clean) and None)
    same = applied == "ok" and (clean / "bin.dat").read_bytes() == bytes(range(256))
    return not dirty and same and worktree_cleanup.snapshot(str(path)) == saved, {
        "core.autocrlf": g(["config", "--get", "core.autocrlf"], root, check=False),
        "an LF file is checked out as": repr(on_disk), "dirty after checkout": dirty,
        "saved patch applies": applied, "binary file comes back whole": same}


@case
def diff_of_crlf_content():
    root = repo("crlfdiff", {".gitattributes": b"* -text\n", "w.txt": b"one\r\ntwo\r\n"})
    (root / "w.txt").write_bytes(b"one\ntwo\n")
    through = git.run(["diff"], root).stdout
    raw = subprocess.run(["git", "diff"], cwd=root, capture_output=True).stdout
    lost = raw.count(b"\r") - through.count("\r")
    return lost == 0, {"CRs in git's diff": raw.count(b"\r"), "CRs after spawn's text mode": through.count("\r")}


@case
def branches_that_differ_in_case():
    root = repo("case")
    first = tree(root, "feat/one")
    other = tried(lambda: git.add_worktree(root, root / ".brindle" / "worktrees" / "Feat" / "two", "Feat/two", "main"))
    branches = g(["for-each-ref", "--format=%(refname:short)", "refs/heads"], root).split()
    same = tried(lambda: git.add_worktree(root, root / ".brindle" / "worktrees" / "x", "FEAT/ONE", "main"))
    exists = git.branch_exists(root, "FEAT/ONE")
    return not exists and other == "ok" and "Feat/two" in branches, {
        "Feat/two beside feat/one": other, "branches then": branches,
        "branch_exists('FEAT/ONE')": exists, "add_worktree('FEAT/ONE')": same.replace(str(BASE), "<tmp>"),
        "first still checked out": (first / "a.txt").exists()}


@case
def branch_named_like_a_device():
    root = repo("device")
    saw = {}
    for branch in ("aux", "con", "fix/nul", "feat/com1"):
        name = git.sanitize_branch(branch)
        saw[branch] = tried(lambda name=name: tree(root, name) and None).replace(str(BASE), "<tmp>")
    return all(v == "ok" for v in saw.values()), saw


@case
def long_paths():
    deep = "/".join(["folder-with-a-long-name-" + str(i) for i in range(8)]) + "/file.txt"
    root = repo("long")
    g(["-c", "core.longpaths=true", "update-index", "--add", "--cacheinfo",
       f"100644,{g(['rev-parse', 'HEAD:a.txt'], root)},{deep}"], root)
    g(["commit", "-q", "-m", "deep"], root)
    path = root / ".brindle" / "worktrees" / "feat" / "a-branch-with-a-name-of-fifty-characters-or-so"
    saw = tried(lambda: git.add_worktree(root, path, "feat/long", "main"))
    return saw == "ok" and (path / deep).exists(), {
        "length of the file's path": len(str(path / deep)), "git.add_worktree": saw.replace(str(BASE), "<tmp>")[:300]}


@case
def symlink_in_the_repo():
    root = repo("links", {"target.txt": b"t\n"})
    oid = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=root, input=b"target.txt",
                         capture_output=True).stdout.decode().strip()
    g(["update-index", "--add", "--cacheinfo", f"120000,{oid},link.txt"], root)
    g(["commit", "-q", "-m", "link"], root)
    path = tree(root, "l")
    is_link = (path / "link.txt").is_symlink()
    dirty = git.dirty_files(path)
    return not dirty, {"checked out as a symlink": is_link, "its text otherwise": repr((path / "link.txt").read_bytes()),
                       "dirty": dirty}


@case
def replace_onto_a_file_another_process_reads():
    target = BASE / "state.json"
    target.write_text("{}", encoding="utf-8")
    p = holder("f = open('state.json')", BASE)
    try:
        saw = tried(lambda: disk._replace(target, lambda out: out.write(b"new") and None))
    finally:
        let_go(p)
    return saw == "ok", {"disk._replace (os.replace)": saw.replace(str(BASE), "<tmp>")}


@case
def replace_under_a_busy_reader():
    """How often os.replace is refused while another process re-reads the file, as wake's waiters,
    the sidebars and the daemon's clients do."""
    target = BASE / "busy.json"
    target.write_text("{}", encoding="utf-8")
    reader = holder("import threading\ndef loop():\n    while True:\n        open('busy.json').read()\n"
                    "threading.Thread(target=loop, daemon=True).start()", BASE)
    refused = 0
    try:
        for i in range(500):
            refused += tried(lambda: disk._replace(target, lambda out: out.write(b"new") and None)) != "ok"
    finally:
        reader.kill()
        reader.wait()
    return refused == 0, {"writes": 500, "refused (PermissionError)": refused}


@case
def background_git_asks_nobody():
    """A remote that wants a password: brindle's background fetch must fail by itself, with no dialog."""
    class Refuse(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="probe"')
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Refuse)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = repo("auth")
    g(["remote", "add", "origin", f"http://127.0.0.1:{server.server_port}/x.git"], root)
    began = time.monotonic()
    done = git.background(["fetch", "origin"], root, 30)
    took = time.monotonic() - began
    git.background_fetch(root, ["origin"], 30)     # this one puts the refusal on record
    server.shutdown()
    said = (done.stderr.strip().splitlines() or [""])[0] if done else "no answer before the limit"
    return done is not None and done.returncode != 0, {
        "git said": re.sub(r":\d+", ":<port>", said), "seconds": round(took, 1), "on record": git.fetch_refused(root)}


@case
def main_checkout_is_the_root_workspace():
    root = repo("adopt")
    ws = workspaces.adopt_root(DB(), str(root))
    return ws.name == workspaces.ROOT_NAME and ws.base_branch is None, {
        "name": ws.name, "base branch": ws.base_branch, "path recorded": ws.path, "repo root recorded": ws.repo_root}


@case
def worktree_adopted_a_second_time():
    """What a process in a worker's worktree that has no agent id does (mcp_server._caller, the CLI)."""
    root = repo("twice")
    path = tree(root, "feat/one")
    db = DB()
    db.add_workspace(Workspace(id="t/one", repo_root=str(root), name="one", kind="worktree", branch="feat/one",
                               base_branch="main", path=str(path), port_base=1, tmux_session="s",
                               created_at=time.time(), session_root=None))
    got = workspaces.current(db, str(path)) or workspaces.adopt_root(db, str(path))
    rows = [w.id for w in db.find_workspaces() if Path(w.path).resolve() == path.resolve()]
    return got.id == "t/one" and len(rows) == 1, {"workspace found": got.id, "rows for the one folder": rows}


@case
def exec_keeps_the_process():
    """os.execv, with which `brindle mcp` and the sidebar move to an updated install in place."""
    after = "import os; input(); print('new', os.getpid(), flush=True)"
    p = subprocess.Popen([sys.executable, "-c", "import os, sys; print('old', os.getpid(), flush=True); "
                          "os.execv(sys.executable, [sys.executable, '-c', sys.argv[1]])", f'"{after}"'],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    old = p.stdout.readline().split()[1]
    end = time.monotonic() + 10
    while p.poll() is None and time.monotonic() < end:
        pass
    gone = p.poll() is not None      # the launched process has exited though its successor is to run on
    try:
        new = p.communicate("\n")[0].split()
    except OSError as e:
        new = [type(e).__name__]
    return not gone and new[-1:] == [old], {"exited though it exec'd": gone, "same pid after": new[-1:] == [old],
                                            "the successor said": new[:1]}


@case
def process_tree_is_ended():
    p = subprocess.Popen([sys.executable, "-c", "import subprocess, sys\nc = subprocess.Popen([sys.executable, '-c', "
                          "'input()'], stdin=subprocess.PIPE)\nprint(c.pid, flush=True)\ninput()"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    child = int(p.stdout.readline())
    saw = tried(lambda: pidctl.terminate_tree(p.pid))
    p.wait()
    return saw == "ok" and not pidctl.exists(child), {"pidctl.terminate_tree": saw,
                                                      "its child still runs": pidctl.exists(child)}


@case
def process_table():
    table = tried(lambda: len(procs.table()))
    found = tried(lambda: procs.agent_pids(["no-such-agent"]))
    stop = tried(lambda: procs.stop(["no-such-agent"]))
    birth = tried(lambda: procs.birth_of(os.getpid()) is not None)
    line = tried(lambda: len(procs.lineage()) > 0)
    return all(x.startswith("ok") for x in (table, found, stop)) and birth == line == "ok: True", {
        "procs.table": table, "procs.agent_pids": found, "procs.stop": stop,
        "procs.birth_of(this process)": birth, "procs.lineage": line}


@case
def credential_files_are_denied():
    """What the permission rules say of reading a credential store, by each spelling of its path. Reads nothing."""
    from brindle import permissions

    permissions.apply_preset("standard")
    here, key = str(BASE), Path.home() / ".ssh" / "id_rsa"
    asked = {}
    for how, path in (("~", "~/.ssh/id_rsa"), ("forward slashes", key.as_posix()), ("backslashes", str(key))):
        if how != "~":      # a path no tool gives: asked about on POSIX too
            asked[f"Read, {how}"] = permissions.Request("claude", "read", "Read", here, here, here, path=path)
        asked[f"cat, {how}"] = permissions.Request("claude", "bash", "Bash", here, here, here, command=f"cat {path}")
        asked[f"cat, {how}, quoted"] = permissions.Request("claude", "bash", "Bash", here, here, here,
                                                          command=f"cat '{path}'")
    saw = {how: permissions.decide(req).decision for how, req in asked.items()}
    return set(saw.values()) == {"deny"}, saw


@case
def scope_rules_know_windows_paths():
    from types import SimpleNamespace

    from brindle import guardrails

    root = str(BASE / "wt")
    p = SimpleNamespace(write_scope=["src/api/**"], read_scope=["**"])
    saw = {"write inside the scope": guardrails.tool_denial(p, "Write", {"file_path": f"{root}\\src\\api\\a.py"}, root),
           "write outside it": guardrails.tool_denial(p, "Write", {"file_path": f"{root}\\src\\core.py"}, root),
           "write outside the worktree": guardrails.tool_denial(p, "Write", {"file_path": str(BASE / "x.md")}, root)}
    refused = {how: bool(said) for how, said in saw.items()}
    return list(refused.values()) == [False, True, True], {"refused": json.dumps(refused)}


@case
def trash_restore():
    """A worktree with a read-only file to the trash and back."""
    root = repo("restore")
    path = tree(root, "r")
    (path / "ro.txt").write_text("x", encoding="utf-8")
    g(["add", "ro.txt"], path)
    g(["commit", "-q", "-m", "read-only"], path)
    os.chmod(path / "ro.txt", stat.S_IREAD)
    put = tried(lambda: trash.put(root, path))
    entries = trash.entries()
    back = tried(lambda: trash.restore(entries[0]["id"])) if entries else "no entry"
    restored = (path / "ro.txt").exists() and git.worktree_for_branch(root, "r") == str(path)
    return put == "ok" and back.startswith("ok") and restored and not trash.entries(), {
        "trash.put": put, "trash.restore": back, "restored and registered": str(restored),
        "entries left": str(len(trash.entries()))}


@case
def remove_workspace_with_powershell_in_it():
    """workspaces.remove (forced, as a sweep forces) while a PowerShell process has its location in the
    worktree: kept whole with its row and said why; removed once that process has gone."""
    import uuid

    root = repo("pwshheld")
    path = tree(root, "held")
    (path / "notes.txt").write_text("work", encoding="utf-8")
    db = DB()
    ws = Workspace(id="p/held", repo_root=str(root), name="held", kind="worktree", branch="held",
                   base_branch="main", path=str(path), port_base=1,
                   tmux_session=f"brindle-probe-{uuid.uuid4().hex[:8]}", created_at=time.time(), session_root=None)
    db.add_workspace(ws)
    before = sorted(x.name for x in path.iterdir())
    shell = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              "Write-Output held; [Console]::In.ReadLine() | Out-Null"],
                             cwd=path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    shell.stdout.readline()
    try:
        held = tried(lambda: workspaces.remove(db, ws, force=True, delete_branch=False))
        whole = path.exists() and sorted(x.name for x in path.iterdir()) == before
        row = db.get_workspace(ws.id) is not None
        registered = git.worktree_for_branch(root, "held") is not None
    finally:
        let_go(shell)
    later = tried(lambda: workspaces.remove(db, ws, force=True, delete_branch=False))
    gone = not path.exists() and db.get_workspace(ws.id) is None
    return held.startswith("WorkspaceError") and whole and row and registered and later.startswith("ok") and gone, {
        "with PowerShell in it": held, "folder whole": str(whole), "row kept": str(row),
        "still registered": str(registered), "once it has gone": later, "removed then": str(gone)}


@case
def checkout_for_a_pinned_check():
    """workspaces.checkout_for_check, its folder let go of and with a file in it open in another process."""
    from types import SimpleNamespace

    from brindle.config import RepoConfig

    root = repo("pinned")
    sha = g(["rev-parse", "HEAD"], root)
    path = tree(root, "pinned")
    (path / "b.txt").write_bytes(b"later\n")
    g(["add", "-A"], path)
    g(["commit", "-q", "-m", "second"], path)
    ws = Workspace(id="p/pinned", repo_root=str(root), name="pinned", kind="worktree", branch="pinned",
                   base_branch="main", path=str(path), port_base=1, tmux_session="s", created_at=time.time(),
                   session_root=None)
    used = SimpleNamespace(path=None, holder=None, only_the_old_commit=False)

    def check(held: bool) -> None:
        with workspaces.checkout_for_check(ws, sha, RepoConfig()) as pinned:
            used.path = Path(pinned.path)
            used.only_the_old_commit = not (used.path / "b.txt").exists()
            if held:
                used.holder = holder("f = open('a.txt')", used.path)

    saw = {}
    for how, held in (("free", False), ("a file open in another process", True)):
        said = tried(lambda held=held: check(held))
        saw[how] = {"said": said, "folder left": str(used.path.exists()), "pinned": str(used.only_the_old_commit),
                    "registered": str(used.path.name in g(["worktree", "list"], root).replace("\\", "/"))}
        if used.holder:
            let_go(used.holder)
    wanted = {"said": "ok", "folder left": "False", "pinned": "True", "registered": "False"}
    return all(v == wanted for v in saw.values()), saw


@case
def baseline_in_a_scratch_worktree():
    """brindle baseline: a command run on the base commit, in a worktree made for it and removed after."""
    from brindle import baseline

    root = repo("baseline")
    path = tree(root, "fix")
    code = "import os, sys; print(os.path.exists('a.txt')); sys.exit(1)"
    results = []
    said = tried(lambda: results.extend(baseline.run([[sys.executable, "-c", code]], cwd=path, base="main")))
    left = len(g(["worktree", "list"], root).splitlines()) - 2
    ran = [(r.returncode, r.stdout.split()) for r in results]
    return said == "ok" and ran == [(1, ["True"])] and not left, {
        "said": said, "ran": str(ran), "worktrees left": str(left)}


@case
def pool_rebind():
    """A pool worktree turned into a branch's, after its base moved on."""
    from brindle import pool
    from brindle.db import PoolEntry

    root = repo("pool")
    first = g(["rev-parse", "HEAD"], root)
    path = tree(root, "brindle-pool/one")
    (root / "b.txt").write_bytes(b"later\n")
    g(["add", "b.txt"], root)
    g(["commit", "-q", "-m", "second"], root)
    entry = PoolEntry(path=str(path), repo_root=str(root), base_branch="main", base_sha=first,
                      branch="brindle-pool/one", fingerprint="", port_base=1, ready=1, created_at=time.time())
    said = tried(lambda: pool.rebind(str(root), entry, "feat/new", g(["rev-parse", "HEAD"], root)))
    branch, moved = g(["branch", "--show-current"], path), (path / "b.txt").exists()
    return said == "ok" and branch == "feat/new" and moved, {"said": said, "branch": branch, "moved on": str(moved)}


@case
def rewind_snapshot_and_restore():
    """A turn's snapshot (an edit, a new file) put back after more edits, free and with the file open elsewhere."""
    from types import SimpleNamespace

    from brindle import rewind

    root = repo("rewind")
    path = tree(root, "turns")
    ws = Workspace(id="p/turns", repo_root=str(root), name="turns", kind="worktree", branch="turns",
                   base_branch="main", path=str(path), port_base=1, tmux_session="s", created_at=time.time(),
                   session_root=None)
    agent = SimpleNamespace(id="probe", mode=sorted(rewind.SNAPSHOT_MODES)[0])
    (path / "a.txt").write_bytes(b"turn one\n")
    (path / "new.txt").write_bytes(b"new\n")
    saw = {"snapshot": tried(lambda: rewind.snapshot(None, agent, ws, summary="one"))}
    turns = rewind.turns(str(root), agent.id)

    def back(held: bool) -> str:
        (path / "a.txt").write_bytes(b"turn two, longer\n")
        (path / "new.txt").unlink(missing_ok=True)
        (path / "extra.txt").write_bytes(b"extra\n")
        p = holder("f = open('a.txt')", path) if held else None
        said = tried(lambda: rewind.restore(ws, turns[-1][1]))
        if p:
            let_go(p)
        edit = (path / "a.txt").read_bytes()
        same = {"edit": edit.replace(b"\r\n", b"\n") == b"turn one\n", "new file": (path / "new.txt").exists(),
                "later file gone": not (path / "extra.txt").exists()}
        wrong = ", ".join(what for what, right in same.items() if not right) or "nothing"
        added = b"\r" in edit
        return f"{said}; not as it was: {wrong}; a CR was added: {added}"

    if turns:
        saw["restore"] = back(False)
        saw["restore, a file open in another process"] = back(True)
    return len(saw) == 3 and all("not as it was: nothing" in v for v in list(saw.values())[1:]), saw


@case
def sync_by_rebase_and_merge():
    """git.sync: a branch brought up to its base both ways."""
    root = repo("sync")
    saw = {}
    for how in ("rebase", "merge"):
        path = tree(root, how)
        (path / f"{how}.txt").write_bytes(b"mine\n")
        g(["add", "-A"], path)
        g(["commit", "-q", "-m", how], path)
        (root / f"base-{how}.txt").write_bytes(b"base\n")
        g(["add", f"base-{how}.txt"], root)
        g(["commit", "-q", "-m", f"base {how}"], root)
        said = tried(lambda how=how, path=path: git.sync(path, "main", how))
        saw[how] = f"{said}; has both: {(path / f'base-{how}.txt').exists() and (path / f'{how}.txt').exists()}"
    return all(v.startswith("ok") and v.endswith("True") for v in saw.values()), saw


def main() -> int:
    wanted = sys.argv[1:]
    for fn in CASES:
        if wanted and fn.__name__ not in wanted:
            continue
        try:
            works, saw = fn()
        except Exception as e:  # noqa: BLE001 - a case that breaks says so, the rest go on
            works, saw = None, {"the probe itself failed": f"{type(e).__name__}: {str(e)[:300]}"}
        print(json.dumps({"case": fn.__name__, "works": works, "saw": shown(saw)}), flush=True)
    for folder, _, files in os.walk(BASE):
        for name in files:
            os.chmod(os.path.join(folder, name), stat.S_IREAD | stat.S_IWRITE)
    shutil.rmtree(BASE, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
