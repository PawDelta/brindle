"""The credentials file on native Windows, where every mode reads 0o777 or 0o666
and the ACL says who may read.

On Windows these run against the real ACLs. Elsewhere the platform is forced to
Windows and the ACL calls are faked, over files whose modes are as loose as
Windows reports them.
"""

import os
import sys

import pytest

from brindle import pidctl, private_file, spawn
from brindle.keystore import CredentialError, FileStore
from brindle.service.errors import from_exception

SECRET = "refresh-token-0123456789abcd"
CREDS = {"refresh_token": SECRET}
ME, EVERYONE = "S-1-5-21-1-2-3-1001", "S-1-1-0"
ICACLS_LIMIT = 30.0


class _FakeAcls:
    """The ACL of each file, as private_file's Windows calls would set and read it:
    whether it is protected, and its entries (an SID, and whether it was inherited)."""

    def __init__(self, monkeypatch):
        self.acls = {}
        real_mkdir = os.mkdir

        def mkdir(path, mode=0o777, **kwargs):     # whatever mode was asked for
            real_mkdir(path, **kwargs)
            os.chmod(path, 0o777)

        monkeypatch.setattr(os, "mkdir", mkdir)
        monkeypatch.setattr(pidctl, "WINDOWS", True)
        for name, fake in (("_windows_create", self.create), ("_windows_make_dir", self.make_dir),
                           ("_windows_acl", self.read), ("_windows_protect", self.protect)):
            monkeypatch.setattr(private_file, name, fake, raising=False)

    def _key(self, target):
        return (os.fstat(target) if isinstance(target, int) else os.lstat(target)).st_ino

    def protect(self, target):
        self.acls[self._key(target)] = (True, [(ME, False)])

    def create(self, path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        os.fchmod(fd, 0o666)
        self.protect(fd)
        return fd

    def make_dir(self, path):
        os.mkdir(path)
        self.protect(path)

    def read(self, target):
        protected, entries = self.acls[self._key(target)]
        return private_file.Acl(ME, ME, protected, tuple(private_file.Entry(*entry) for entry in entries))

    def inherited(self, path):
        path.mkdir(parents=True)
        self.acls[self._key(path)] = (False, [(ME, True), (EVERYONE, True)])

    def grant_everyone(self, path):
        self.acls[self._key(path)][1].append((EVERYONE, False))


class _RealAcls:
    """The same, with the ACLs Windows has."""

    def _icacls(self, *args):
        done = spawn.action(["icacls", *map(str, args)], timeout=ICACLS_LIMIT)
        assert done.returncode == 0, done.stdout + done.stderr

    def inherited(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._icacls(path.parent, "/grant", f"*{EVERYONE}:(OI)(CI)R")
        path.mkdir()
        # An elevated process leaves what it makes to Administrators.
        self._icacls(path, "/setowner", os.environ["USERNAME"])

    def grant_everyone(self, path):
        self._icacls(path, "/grant", f"*{EVERYONE}:R")


@pytest.fixture
def acls(monkeypatch):
    return _RealAcls() if sys.platform == "win32" else _FakeAcls(monkeypatch)


@pytest.mark.parametrize("existing", [
    False,
    pytest.param(True, marks=pytest.mark.variant("a folder brindle made earlier inherited its parent's readers")),
])
def test_what_is_saved_is_loaded_where_modes_say_nothing(tmp_path, acls, existing):
    store = FileStore(tmp_path / "home" / "pro")
    if existing:
        acls.inherited(store.dir)
    store.save(CREDS)
    assert store.load() == CREDS
    for target in (store.dir, store.path):
        acl = private_file._windows_acl(os.fspath(target))
        assert acl.owner == acl.user and acl.protected
        assert {entry.sid for entry in acl.entries} == {acl.user}


@pytest.mark.parametrize("which", ["dir", "path"])
def test_a_store_someone_else_may_read_is_refused(tmp_path, acls, which):
    store = FileStore(tmp_path / "pro")
    store.save(CREDS)
    acls.grant_everyone(getattr(store, which))
    with pytest.raises(CredentialError) as refused:
        store.load()
    assert SECRET not in str(refused.value)
    shown = from_exception(refused.value)     # what the app says
    assert shown.code != "internal" and shown.message == str(refused.value)
    if which == "dir":
        with pytest.raises(CredentialError):
            store.save(CREDS)


def test_a_store_whose_acl_cannot_be_read_is_refused(tmp_path, acls, monkeypatch):
    store = FileStore(tmp_path / "pro")
    store.save(CREDS)

    def unreadable(target):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(private_file, "_windows_acl", unreadable)
    for use in (store.load, lambda: store.save(CREDS)):
        with pytest.raises(CredentialError):
            use()
