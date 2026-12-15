"""The person's Media switch and settings. Off by default: until the person
turns Media on, every Media entry point returns without doing anything, and
nothing is written to disk.

This is the person's own setting (Settings › Media, ``brindle media on|off``),
kept in Media's store. It is not a remote feature switch.

Other off switches from the plan live on the records they stop: an account's
``paused``, a source's ``paused``, and ``outreach`` here.
"""

from __future__ import annotations

from dataclasses import dataclass

from brindle.media.store import MediaStore

_ON = "1"
_OFF = "0"


@dataclass(frozen=True)
class MediaSettings:
    enabled: bool = False       # the whole product
    dry_run: bool = True        # no account publishes for real until the person says so
    outreach: bool = False      # replies to strangers and DMs (rollout step 3)


def load(store: MediaStore) -> MediaSettings:
    """The settings as stored, the defaults where nothing is. Never creates the store."""
    def flag(key: str, default: bool) -> bool:
        value = store.read_setting(key)
        return default if value is None else value == _ON

    d = MediaSettings()
    return MediaSettings(enabled=flag("enabled", d.enabled),
                         dry_run=flag("dry_run", d.dry_run),
                         outreach=flag("outreach", d.outreach))


def is_enabled(store: MediaStore) -> bool:
    return load(store).enabled


def set_enabled(store: MediaStore, enabled: bool) -> None:
    store.write_setting("enabled", _ON if enabled else _OFF)
