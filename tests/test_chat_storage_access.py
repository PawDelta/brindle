import errno
import os
from types import SimpleNamespace

import pytest

from brindle import chat_cache, chat_storage, config
from brindle.pro import auth, chat_link
from brindle.service.errors import ServiceError


@pytest.mark.variant("a sidecar or linked home missing from the deny list opens saved messages to an agent")
def test_agent_storage_denies_cover_sidecars_and_aliases(brindle_home, tmp_path, monkeypatch):
    database = tmp_path / "state.sqlite"
    database.touch()
    brindle_home.mkdir(exist_ok=True)
    config.db_path().symlink_to(database)
    denied = chat_storage.denied_paths()
    for suffix in ("", "-wal", "-shm", "-journal"):
        assert str(config.db_path()) + suffix in denied
        assert str(database) + suffix in denied
    assert str(chat_cache.files_dir("org").parent) in denied

    folder = chat_cache.files_dir("org", "conv")
    folder.mkdir(parents=True)
    (folder / "cached.txt").touch()     # chat is in use: there is something to protect
    alias = tmp_path / "shared"
    alias.symlink_to(folder, target_is_directory=True)
    assert chat_storage.protected(alias / "report.txt")
    assert chat_storage.protected(config.db_path())
    ordinary = config.db_path().with_name("brindle.db.example")
    ordinary.touch()
    assert not chat_storage.protected(ordinary)

    child = tmp_path / "data" / "child"
    child.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(child, target_is_directory=True)
    with monkeypatch.context() as patch:
        patch.setenv("BRINDLE_HOME", str(link / ".." / "state"))
        denied = chat_storage.denied_paths()
        resolved = config.brindle_home().resolve()
        for home in (tmp_path / "state", resolved):
            assert str(home / "chat" / "files") in denied
            assert str(home / "brindle.db") in denied
            assert str(home / "brindle.db-wal") in denied

    for source in (database, database.with_name("state.sqlite-wal"), folder / "report.txt"):
        source.touch()
        outside = tmp_path / ("linked-" + source.name)
        outside.hardlink_to(source)
        assert chat_storage.protected(outside)


@pytest.mark.variant("a caller that omits the policy resolver entirely must be denied before reading the cache")
def test_mediated_read_requires_live_member_policy(db, monkeypatch):
    me = {"sub": "member"}
    link = SimpleNamespace(org="org", expected_sub="member", me=me, off=False,
                           api=SimpleNamespace(pinned_signin="login"))
    monkeypatch.setattr(chat_link, "active", lambda: link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: ("org", "member"))
    monkeypatch.setattr(auth, "signin_generation", lambda: "login")
    chat_cache.set_person(db, "org", "me", me)
    chat_cache.set_person(db, "org", chat_link.SIGNIN, chat_link.signin_key("login"))
    allowed = {("org", "member")}

    def read():
        with chat_storage.agent_cache_read(db, "member", link, permitted=lambda o, s: (o, s) in allowed):
            return chat_cache.person(db, "org", "me")

    with pytest.raises(ServiceError):
        with chat_storage.agent_cache_read(db, "member", link):
            pytest.fail("read began without a policy")
    assert read() == me
    with pytest.raises(ServiceError):
        with chat_storage.agent_cache_read(db, "member", link, permitted=lambda o, s: (o, s) in allowed):
            allowed.clear()
    allowed.add(("org", "member"))
    monkeypatch.setattr(auth, "signin_generation", lambda: "new login")
    with pytest.raises(ServiceError):
        read()


@pytest.mark.variant("Windows names a path too long in two other ways, which only its own CI machines show")
def test_windows_answers_for_a_long_path_neither_hide_storage_nor_block_a_long_command(tmp_path, monkeypatch):
    storage, alias = tmp_path / "chat.db", tmp_path / "alias.txt"
    storage.touch()
    alias.hardlink_to(storage)
    monkeypatch.setattr(chat_storage, "denied_paths", lambda: (str(storage),))
    padded, command = f"{tmp_path}/{'./' * 2100}alias.txt", f"{tmp_path}/python3 -c {'x' * 300}"
    real = os.stat

    def windows_stat(path, *args, **kwargs):
        if path == padded:
            raise FileNotFoundError(errno.ENOENT, "missing")
        if path == command or str(path).endswith("*.txt"):
            raise OSError(errno.EINVAL, "invalid name")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", windows_stat)
    assert [chat_storage._is_storage(p) for p in (padded, command, f"{tmp_path}/ali*.txt")] == [True, False, True]
