import os
import time

from brindle import disk, spawn


def test_app_opening_holds_new_runs(brindle_home, monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(disk, "low_disk", lambda repo_root=None: None)
    monkeypatch.setattr(spawn, "room", lambda: 1)
    monkeypatch.setattr(spawn, "_load", lambda: 0.0)
    monkeypatch.setattr(spawn, "pressure", lambda: 0)

    brindle_home.mkdir(exist_ok=True)
    marker = brindle_home / "app-opening"
    marker.touch()
    os.utime(marker, (clock[0], clock[0]))
    assert spawn.check_no_room() == "the app is opening"
    assert spawn.no_room() == "the app is opening"

    marker.unlink()
    assert spawn.check_no_room() is None
    assert spawn.no_room() is None

    marker.touch()
    os.utime(marker, (clock[0], clock[0]))
    clock[0] += 120
    assert spawn.check_no_room() is None
    assert spawn.no_room() is None
