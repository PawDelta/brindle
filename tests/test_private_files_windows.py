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

import pytest

from brindle import ci_federation, jobs_progress, private_file, providers, spawn
from brindle.db import DB

ICACLS_LIMIT = 30.0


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


WINDOWS_ONLY = ("its bug is Windows': there the file took its folder's ACL and this row failed; "
                "elsewhere the same lines run (a chmod, a kept mode) and pass")


@pytest.mark.parametrize("make", [
    _cloud_token,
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
