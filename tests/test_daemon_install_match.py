import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import uvicorn

import brindle
from brindle import upgrade
from brindle.daemon import lifecycle
from brindle.daemon.app import build_app


@pytest.mark.variant("the stamp must be the install loaded at process start, not one found on disk later")
def test_daemon_publishes_the_install_stamp_from_process_start(monkeypatch, tmp_path):
    monkeypatch.setattr(lifecycle, "MACOS", True)
    package = tmp_path / "brindle"
    package.mkdir()
    init = package / "__init__.py"
    init.write_text("")
    monkeypatch.setattr(brindle, "__file__", str(init))
    monkeypatch.setattr(upgrade, "install", upgrade.InstallWatch())
    startup_stamp = upgrade.stamp()

    replacement = tmp_path / "replacement.py"
    replacement.write_text("# replacement")
    replacement.replace(init)
    assert upgrade.stamp() != startup_stamp

    monkeypatch.setattr(
        lifecycle,
        "_bind_unix_with_identity",
        Mock(return_value=(Mock(), (1, 1))),
    )
    sockets, info = lifecycle.prepare("token")
    try:
        published = lifecycle.read_info()
        assert published["install_stamp"] == list(startup_stamp)
    finally:
        for sock in sockets:
            sock.close()
        lifecycle.cleanup(info)


def test_daemon_publishes_a_directory_change_once_it_listens(monkeypatch):
    monkeypatch.setattr(lifecycle, "MACOS", True)
    monkeypatch.setattr(
        lifecycle,
        "_bind_unix_with_identity",
        Mock(return_value=(Mock(), (1, 1))),
    )
    sockets, info = lifecycle.prepare("token")
    path = lifecycle.info_path()
    # POSIX: keep the original file open so its inode cannot be reused on replacement. Windows refuses
    # to replace a file held open, and needs no hold: an NTFS file id carries a sequence number.
    with open(os.devnull) if sys.platform == "win32" else path.open():
        original_inode = path.stat().st_ino

        async def start_listening(server, sockets):
            assert path.stat().st_ino == original_inode
            server.started = True

        monkeypatch.setattr(uvicorn.Server, "startup", start_listening)
        try:
            server = lifecycle.make_server(Mock())
            server.connection_info = info
            asyncio.run(server.startup(sockets=sockets))
            assert path.stat().st_ino != original_inode
            assert lifecycle.read_info() == {**info, "listening": True}
        finally:
            for sock in sockets:
                sock.close()
            lifecycle.cleanup(info)


def test_daemon_restart_requires_authentication_and_replies_before_shutdown(monkeypatch):
    app = build_app("old-token")
    server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(lifecycle.app_install, "settling", lambda: False)
    sent = []
    restarted = []

    async def restart():
        restarted.append(tuple(sent))
        lifecycle._restart_on_update(server, 0)

    app.state.restart_for_update = restart

    async def request(token):
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message["type"])
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        statuses = []
        scope = {"type": "http", "method": "POST", "path": "/v1/engine/restart",
                 "headers": [(b"authorization", f"Bearer {token}".encode())], "query_string": b""}
        sent.clear()
        await app(scope, receive, send)
        return statuses[0]

    assert asyncio.run(request("wrong")) == 401
    assert not restarted and not server.should_exit
    assert asyncio.run(request("old-token")) == 202
    assert restarted == [("http.response.start", "http.response.body")]
    assert server.should_exit
