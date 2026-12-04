from unittest.mock import Mock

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
