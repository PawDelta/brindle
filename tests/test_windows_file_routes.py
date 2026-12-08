"""Viewing, editing and attaching a file where the OS has no directory
descriptors (native Windows): what the app's file and attachment routes call,
and the job monitor's log and history key.
Windows is forced, so these run on every platform; on Windows itself the
folder link is a real junction (what ``mklink /J`` makes)."""

import base64
import os
import sys

import pytest
from conftest import sh

from brindle import attachments, git, jobs, jobs_progress, pidctl, providers
from brindle.daemon import routes_actions
from brindle.db import Workspace
from brindle.service.errors import ServiceError


@pytest.fixture
def windows(monkeypatch):
    """``os`` as it is on Windows: no O_DIRECTORY, O_NOFOLLOW or fchmod, no ``dir_fd``."""
    for name in ("O_DIRECTORY", "O_NOFOLLOW", "fchmod"):
        monkeypatch.delattr(os, name, raising=False)
    monkeypatch.setattr(os, "supports_dir_fd", set())
    monkeypatch.setattr(pidctl, "WINDOWS", True)


def _folder_link(link, target):
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.fixture
def ws(repo, tmp_path):
    """The checkout as a workspace, with ``pkg/m.py`` committed and ``out``
    a folder link to a folder outside it."""
    (repo / "pkg").mkdir()
    (repo / "pkg" / "m.py").write_bytes(b"hi\n")
    sh("git add -A && git commit -qm pkg", repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "m.py").write_bytes(b"outside\n")
    _folder_link(repo / "out", outside)
    return Workspace("w", str(repo), "main", "worktree", "main", None, str(repo), None, "brindle-x", 0)


def test_a_file_in_the_worktree_is_read_written_and_attached(windows, ws, repo, tmp_path):
    name, folder, _, data, _ = routes_actions.read_edit_target(ws, "pkg/m.py")
    folder.close()
    assert (name, data) == ("pkg/m.py", b"hi\n")
    routes_actions.commit_edit(ws, name, b"bye\n", git.hash_blob(ws.path, data, name), "edit")
    routes_actions.commit_edit(ws, "new/dir/n.txt", b"new\n", None, "edit")
    # Written byte for byte (no newline translation), and committed.
    assert (repo / "pkg" / "m.py").read_bytes() == b"bye\n" and (repo / "new" / "dir" / "n.txt").read_bytes() == b"new\n"
    assert git.out(["show", "HEAD:new/dir/n.txt"], repo) == "new"
    routes_actions.commit_edit(ws, "new/dir/n.txt", None, git.hash_blob(ws.path, b"new\n", "new/dir/n.txt"), "delete")
    assert not (repo / "new" / "dir" / "n.txt").exists()

    claude = providers.PROVIDERS["claude"]
    pasted = attachments.attach(str(repo), claude, {"name": "x.png", "data_base64": base64.b64encode(b"png\n").decode()})
    source = tmp_path / "picture.png"
    source.write_bytes(b"picture\n")
    dropped = attachments.attach(str(repo), claude, {"path": str(source)})
    assert [open(r["paths"][0], "rb").read() for r in (pasted, dropped)] == [b"png\n", b"picture\n"]


@pytest.mark.parametrize("case", [
    pytest.param("link", marks=pytest.mark.variant("a junction on the file routes' read, not the attachment write")),
    "alias", "swap",
    pytest.param("attachments", marks=pytest.mark.variant("the attachment write's own walk, refused through a link out of the worktree"))])
def test_a_path_out_of_the_worktree_is_refused(windows, ws, repo, tmp_path, monkeypatch, case):
    outside = tmp_path / "outside"
    with pytest.raises(ServiceError) as refused:
        if case == "link":           # through the folder link (a junction on Windows)
            routes_actions.read_edit_target(ws, "out/m.py")
        elif case == "alias":        # Windows drops a trailing dot: ".git." would be .git
            routes_actions.commit_edit(ws, ".git./config", b"x\n", None, "edit")
        elif case == "swap":         # a folder swapped for a link after the read, before the write
            real = git.hash_blob

            def swap_then_hash(*a, **k):
                if not (repo / "pkg.moved").exists():
                    (repo / "pkg").rename(repo / "pkg.moved")
                    _folder_link(repo / "pkg", outside)
                return real(*a, **k)

            monkeypatch.setattr(git, "hash_blob", swap_then_hash)
            routes_actions.commit_edit(ws, "pkg/m.py", b"bye\n", real(ws.path, b"hi\n", "pkg/m.py"), "edit")
        else:                        # the attachment folder is a link out
            (repo / ".brindle").mkdir(exist_ok=True)
            _folder_link(repo / ".brindle" / "attachments", outside)
            attachments.attach(str(repo), providers.PROVIDERS["claude"], {"name": "x", "data_base64": "YQ=="})
    assert refused.value.code == "invalid"
    assert sorted(p.name for p in outside.iterdir()) == ["m.py"] and (outside / "m.py").read_bytes() == b"outside\n"


@pytest.mark.variant("`..` given to the helper itself: the walk must never step up out of the root")
def test_a_name_that_leaves_the_root_is_never_opened(windows, repo):
    from brindle import safe_dir

    with safe_dir.open_root(repo) as folder:
        for name in ("..", "../outside"):
            with pytest.raises(safe_dir.LinkError):
                folder.child(name)
            with pytest.raises(safe_dir.LinkError):
                folder.open(name, os.O_RDONLY)


def _job(log):
    return jobs.Job("job", "owner", "ws", "req", "key", "build", ".", 0.0, log_path=str(log))


def test_a_job_log_and_the_history_key_are_read(windows, brindle_home, tmp_path, monkeypatch):
    monkeypatch.delattr(os, "getuid", raising=False)     # no owner ids on Windows
    log = tmp_path / "job.log"
    log.write_bytes(b"built\n")
    assert jobs._read_job_log(_job(log), 100)[0] == b"built\n"
    key = jobs_progress._local_history_secret()          # made, then read back
    assert len(key) == 32 and jobs_progress._local_history_secret() == key


def test_a_job_log_swapped_for_a_link_is_not_read(windows, tmp_path, monkeypatch):
    secret = tmp_path / "secret"
    secret.write_bytes(b"secret\n")
    log = tmp_path / "job.log"
    log.write_bytes(b"built\n")
    real_open = os.open

    def swap_then_open(path, *args, **kwargs):     # after the link check, before the open
        if os.path.basename(path) == "job.log" and not log.is_symlink():
            log.unlink()
            log.symlink_to(secret)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    assert jobs._read_job_log(_job(log), 100) == (b"", None, None, False)
