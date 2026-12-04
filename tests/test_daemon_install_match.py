import asyncio
import os
from unittest.mock import Mock

import uvicorn

import brindle
from brindle import upgrade
from brindle.daemon import lifecycle


def test_daemon_publishes_the_install_stamp_from_process_start(monkeypatch, tmp_path):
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

    monkeypatch.setattr(lifecycle, "bind_unix", Mock())
    sockets, info = lifecycle.prepare("token")
    try:
        assert lifecycle.read_info()["install_stamp"] == list(startup_stamp)
    finally:
        for sock in sockets:
            sock.close()
        lifecycle.cleanup(info)


def test_daemon_publishes_a_directory_change_once_it_listens(monkeypatch):
    monkeypatch.setattr(lifecycle, "bind_unix", Mock())
    sockets, info = lifecycle.prepare("token")
    path = lifecycle.info_path()
    # Keep the original file open so its inode cannot be reused on replacement.
    with path.open() as original:
        original_inode = os.fstat(original.fileno()).st_ino

        async def start_listening(server, sockets):
            assert path.stat().st_ino == original_inode
            server.started = True

        monkeypatch.setattr(uvicorn.Server, "startup", start_listening)
        try:
            server = lifecycle.make_server(Mock())
            server.connection_info = info
            asyncio.run(server.startup(sockets=sockets))
            assert path.stat().st_ino != original_inode
            assert lifecycle.read_info() == info
        finally:
            for sock in sockets:
                sock.close()
            lifecycle.cleanup(info)
