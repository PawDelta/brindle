"""Files that hold a secret are private on Windows too, where a mode (0600) means
nothing and a new file takes its folder's ACL: one row per way such a file now
goes through private_file.

Each file is made in a folder that lets Everyone read what is made in it (on
Windows its ACL says so; elsewhere the umask is the usual 022), then checked: on
Windows its own ACL must name nobody else (private_file.check_file), elsewhere
its mode must be 0600.
"""

import json
import os
import stat
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from brindle import (ci_federation, history, jobs_progress, permissions, private_file, provider_homes,
                     providers, spawn)
from brindle.db import DB

ICACLS_LIMIT = 30.0
THREAD_LIMIT = 10.0     # seconds a thread below is given to reach its next step


def _loosen(folder):
    """Let Everyone read whatever is made in ``folder`` from now on."""
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        done = spawn.action(["icacls", str(folder), "/grant", "*S-1-1-0:(OI)(CI)R"], timeout=ICACLS_LIMIT)
        assert done.returncode == 0, done.stdout + done.stderr
    return folder


def _assert_private(path):
    if sys.platform == "win32":
        fd = os.open(path, os.O_RDONLY)
        try:
            private_file.check_file(fd)
        finally:
            os.close(fd)
    else:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def _cloud_token(folder):        # write_text: the cloud OIDC token file
    ci_federation._write_private(str(folder / "aws-token"), "eyJ.token.sig")
    return folder / "aws-token"


def _job_history_key(folder):    # safe_dir's create_private: the job history's HMAC key
    jobs_progress._local_history_secret()
    return folder / "job-history.key"


def _database(folder):           # restrict_file: brindle's database, which holds session credentials
    DB(str(folder / "brindle.db")).conn.close()
    return folder / "brindle.db"


def _replaced_config(folder):    # is_private: a private config replaced keeps being private
    config = folder / ".claude.json"
    private_file.write_text(config, "{}")
    providers._update_config(str(config), lambda data: data.update(hasCompletedOnboarding=True),
                             lock_path=str(config))
    assert json.loads(config.read_text()) == {"hasCompletedOnboarding": True}
    return config


def _permission_store(folder):   # write_text: the permission store, which says what may run unasked
    permissions.load_store()     # none there yet: a new one is written
    return folder / permissions.FILE


WINDOWS_ONLY = ("its bug is Windows': there the file took its folder's ACL and this row failed; "
                "elsewhere the same lines run (a chmod, a kept mode) and pass")


@pytest.mark.parametrize("make", [
    pytest.param(_cloud_token, marks=pytest.mark.variant(WINDOWS_ONLY)),
    pytest.param(_permission_store, marks=pytest.mark.variant(WINDOWS_ONLY)),
    pytest.param(_job_history_key, marks=pytest.mark.variant(WINDOWS_ONLY)),
    pytest.param(_database, marks=pytest.mark.variant(WINDOWS_ONLY)),
    pytest.param(_replaced_config, marks=pytest.mark.variant(WINDOWS_ONLY)),
])
def test_a_secret_file_is_private_whatever_its_folder_allows(make, brindle_home):
    old = os.umask(0o022)
    try:
        path = make(_loosen(brindle_home))
    finally:
        os.umask(old)
    _assert_private(path)


def _archive_folders(folder, monkeypatch):    # make_dir: the history archive, and the folders down to a record
    leaf = history._private_dir(history.archive_dir() / "transcripts" / "a1")
    return [history.archive_dir(), leaf]


def _provider_home(folder, monkeypatch):      # make_dir: brindle's copy of a CLI's home, which holds its login
    where = folder / "opencode-home"
    monkeypatch.setenv("BRINDLE_OPENCODE_CONFIG_HOME", str(where))
    provider_homes.mark_signed_out("opencode")
    return [where]


def _ci_cloud_folder(folder, monkeypatch):    # make_temp_dir: a CI run's folder for its cloud token
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    tokens = ci_federation.StaticCloudToken(ci_federation.BEDROCK, {"AWS_ROLE_ARN": "arn:aws:iam::1:role/r"}, "t")
    return [Path(tokens.directory)]


@pytest.mark.parametrize("make", [
    pytest.param(_archive_folders, marks=pytest.mark.variant(WINDOWS_ONLY)),
    pytest.param(_provider_home, marks=pytest.mark.variant(WINDOWS_ONLY)),
    pytest.param(_ci_cloud_folder, marks=pytest.mark.variant(WINDOWS_ONLY)),
])
def test_a_secret_folder_is_private_without_cpython_making_it_so(make, brindle_home, monkeypatch):
    """Only CPython 3.12.4+ gives ``mkdir(mode=0o700)`` (and so ``tempfile.mkdtemp``) an ACL of
    the owner's on Windows; brindle supports older ones, whose folder takes the one above it. So
    the mode is dropped here, as those would, and the folder must be private by what brindle
    itself makes."""
    if sys.platform == "win32":
        real_mkdir = os.mkdir      # what Path.mkdir and tempfile.mkdtemp both call
        monkeypatch.setattr(os, "mkdir", lambda path, mode=0o777, **kw: real_mkdir(path, **kw))
    old = os.umask(0o022)
    try:
        made = make(_loosen(brindle_home), monkeypatch)
    finally:
        os.umask(old)
    for path in made:
        if sys.platform == "win32":
            assert private_file.is_private(path)
        else:
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o700


def _umask() -> int:
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


@pytest.mark.variant("two threads making private folders at once must not leave the process umask narrowed")
@pytest.mark.skipif(sys.platform == "win32", reason="Windows makes a folder private by its ACL, never the umask")
def test_folders_made_on_two_threads_at_once_leave_the_process_umask_as_it_was(tmp_path, monkeypatch):
    """make_dir set the process's umask to 0o077 and put back what it found. With two
    threads in it at once the second found the first's 0o077 and put that back last, so
    from then on every file the process made was 0600, for good. (A test that faked Windows
    took the Windows-only write path because of this and failed in a whole-suite run.)"""
    first, second = tmp_path / "a" / "first", tmp_path / "b" / "second"
    entered = {first: threading.Event(), second: threading.Event()}
    go = {first: threading.Event(), second: threading.Event()}
    real_mkdir = Path.mkdir

    def mkdir(self, *args, **kwargs):
        if self in go:      # held inside make_dir until the test lets it go on
            entered[self].set()
            assert go[self].wait(THREAD_LIMIT)
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    before = os.umask(0o022)
    try:
        threads = {path: threading.Thread(target=private_file.make_dir, args=(path,)) for path in (first, second)}
        for path in (first, second):        # the second enters while the first is still inside
            threads[path].start()
            assert entered[path].wait(THREAD_LIMIT)
        for path in (first, second):        # and leaves after it
            go[path].set()
            threads[path].join()
        assert _umask() == 0o022
    finally:
        os.umask(before)
    for made in (first, first.parent, second, second.parent):
        assert stat.S_IMODE(made.stat().st_mode) == 0o700
