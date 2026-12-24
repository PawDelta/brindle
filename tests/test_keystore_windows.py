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
from brindle.keystore import CredentialError, FileStore, _decode
from brindle.service.errors import from_exception

SECRET = "refresh-token-0123456789abcd"
CREDS = {"refresh_token": SECRET}
ME, EVERYONE = "S-1-5-21-1-2-3-1001", "S-1-1-0"
SYSTEM, ADMINISTRATORS = "S-1-5-18", "S-1-5-32-544"
ICACLS_LIMIT = 30.0


class _FakeAcls:
    """The ACL of each file, as private_file's Windows calls would set and read it:
    whether it is protected, and its entries (an SID, and whether it was inherited);
    and its owner, where that isn't the user."""

    def __init__(self, monkeypatch):
        self.acls, self.owners = {}, {}
        real_mkdir = os.mkdir

        def mkdir(path, mode=0o777, **kwargs):     # whatever mode was asked for
            real_mkdir(path, **kwargs)
            os.chmod(path, 0o777)

        monkeypatch.setattr(os, "mkdir", mkdir)
        monkeypatch.setattr(pidctl, "WINDOWS", True)
        monkeypatch.setattr(private_file, "WINDOWS", True)     # its ACL calls, faked here
        for name, fake in (("_windows_create", self.create), ("_windows_make_dir", self.make_dir),
                           ("_windows_acl", self.read), ("_windows_protect", self.protect),
                           ("_windows_open_no_link", self.open_no_link), ("_windows_replace", os.replace)):
            monkeypatch.setattr(private_file, name, fake, raising=False)

    @staticmethod
    def open_no_link(path, flags):     # posix-only: the fake stands in for Windows on other hosts; a file it makes has no ACL of its own
        return os.open(path, flags | os.O_NOFOLLOW, 0o666)

    def _key(self, target):
        return (os.fstat(target) if isinstance(target, int) else os.lstat(target)).st_ino

    def protect(self, target, *, own=False):
        self.acls[self._key(target)] = (True, [(ME, False)])
        if own:
            self.owners.pop(self._key(target), None)

    def create(self, path):     # posix-only: the acls fixture makes a _FakeAcls only off Windows
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        os.fchmod(fd, 0o666)
        self.protect(fd, own=True)
        return fd

    def make_dir(self, path):
        os.mkdir(path)
        self.protect(path, own=True)

    def read(self, target):
        protected, entries = self.acls[self._key(target)]
        return private_file.Acl(self.owners.get(self._key(target), ME), ME, protected,
                                tuple(private_file.Entry(*entry) for entry in entries))

    def set_owner(self, path, sid):
        self.owners[self._key(path)] = sid

    def another_user(self, path):
        return "S-1-5-21-1-2-3-1002"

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

    def set_owner(self, path, sid):
        self._icacls(path, "/setowner", f"*{sid}")

    def another_user(self, path):     # one there is, or icacls refuses it: Guest
        return private_file._windows_acl(os.fspath(path)).user.rpartition("-")[0] + "-501"

    def grant_everyone(self, path):
        self._icacls(path, "/grant", f"*{EVERYONE}:R")


@pytest.fixture
def acls(monkeypatch):
    return _RealAcls() if sys.platform == "win32" else _FakeAcls(monkeypatch)


def test_what_is_saved_is_loaded_where_modes_say_nothing(tmp_path, acls):
    new, existing = FileStore(tmp_path / "new" / "pro"), FileStore(tmp_path / "home" / "pro")
    acls.inherited(existing.dir)     # as a brindle that set no ACL left it, open to its parent's readers
    elevated = FileStore(tmp_path / "elevated" / "pro")
    acls.inherited(elevated.dir)     # the same, made by an elevated process
    acls.set_owner(elevated.dir, ADMINISTRATORS)
    for store in (new, existing, elevated):
        store.save(CREDS)
        assert store.load() == CREDS
        for target in (store.dir, store.path):
            acl = private_file._windows_acl(os.fspath(target))
            assert acl.owner == acl.user and acl.protected
            assert {entry.sid for entry in acl.entries} == {acl.user}


@pytest.mark.variant("which owners are accepted, of a folder that can't be taken over and of a file, is one condition's input")
@pytest.mark.parametrize("which", ["dir", "path"])
def test_a_tight_store_may_be_owned_by_administrators_or_system_but_no_other_user(tmp_path, acls, which, monkeypatch):
    def denied(*args, **kwargs):     # the user can't take it over
        raise PermissionError(13, "Access is denied")

    store = FileStore(tmp_path / "pro")
    store.save(CREDS)
    monkeypatch.setattr(private_file, "_windows_protect", denied)
    for owner in (ADMINISTRATORS, SYSTEM):
        acls.set_owner(getattr(store, which), owner)
        assert store.load() == CREDS
    acls.set_owner(getattr(store, which), acls.another_user(store.dir))
    with pytest.raises(CredentialError):
        store.load()


@pytest.mark.parametrize("which", ["dir", pytest.param("path", marks=pytest.mark.variant(
    "the file itself opened to everyone, in a folder that is still private: only its own ACL shows it"))])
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


@pytest.mark.variant("an ACL that cannot be read must refuse the store, not pass as private; its Windows branch is what it checks; on the Linux coverage run it reaches only lines other tests reach")
def test_a_store_whose_acl_cannot_be_read_is_refused(tmp_path, acls, monkeypatch):
    store = FileStore(tmp_path / "pro")
    store.save(CREDS)

    def unreadable(target):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(private_file, "_windows_acl", unreadable)
    for use in (store.load, lambda: store.save(CREDS)):
        with pytest.raises(CredentialError):
            use()


@pytest.mark.variant("on Windows the save is refused while a load that doesn't share delete has the file open")
def test_a_sign_in_is_saved_while_another_thread_loads_the_store(tmp_path):
    # The daemon reads the credentials all the time; a sign-in, refresh or org switch writes them.
    store = FileStore(tmp_path / "pro")
    old = {"refresh_token": "old"}
    store.save(old)
    fd = private_file.open_no_link(store.path, os.O_RDONLY)     # as load opens it
    with os.fdopen(fd, "r", encoding="ascii") as reader:
        store.save(CREDS)
        assert _decode(reader.read()) == old                     # what it opened
    assert store.load() == CREDS


@pytest.mark.variant("on Windows the file is made write-only, then reopened to read and to go on close")
def test_a_private_temp_file_reads_back_and_leaves_nothing(tmp_path):
    with private_file.open_temp(tmp_path) as file:
        file.write(b"a\r\nb")
        file.seek(0)
        assert file.read() == b"a\r\nb"
    assert not list(tmp_path.iterdir())
