"""Child-process bodies for the settings-file lock test (spawned by name)."""

from __future__ import annotations


def stale_setting_write(have_read, go, done):
    """Change an unrelated setting, pausing between reading the file and
    replacing it (as a daemon saving a theme does) until the test says go."""
    from brindle import config

    def change(_):
        have_read.set()
        go.wait(30)
        return "on"

    try:
        config.update_user("visuals", change)
    finally:
        done.set()
