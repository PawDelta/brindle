from types import SimpleNamespace

import pytest

from brindle import chat_cache, chat_storage, config
from brindle.pro import auth, chat_link
from brindle.service.errors import ServiceError


def test_sandbox_covers_sqlite_sidecars_before_creation(brindle_home, tmp_path):
    database = tmp_path / "state.sqlite"
    database.touch()
    brindle_home.mkdir(exist_ok=True)
    config.db_path().symlink_to(database)
    denied = chat_storage.denied_paths()
    for suffix in ("", "-wal", "-shm", "-journal"):
        assert str(config.db_path()) + suffix in denied
        assert str(database) + suffix in denied
    assert str(chat_cache.files_dir("org").parent) in denied


def test_agent_file_target_through_alias(brindle_home, tmp_path):
    folder = chat_cache.files_dir("org", "conv")
    folder.mkdir(parents=True)
    alias = tmp_path / "shared"
    alias.symlink_to(folder, target_is_directory=True)
    assert chat_storage.protected(alias / "report.txt")
    assert chat_storage.protected(config.db_path())
    assert not chat_storage.protected(config.db_path().with_name("brindle.db.example"))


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
