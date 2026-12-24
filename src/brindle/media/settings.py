"""The person's Media switch and settings. Media defaults on for staff, who
can turn it off without opening the database.

This is the person's own setting (Settings › Media, ``brindle media on|off``),
kept in Media's store. It is not a remote feature switch.

Other off switches from the plan live on the records they stop: an account's
``paused``, a source's ``paused``, and ``outreach`` here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from brindle import active_ping, config, debuglog, filelock
from brindle.media.store import MediaStore
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.service.errors import ServiceError

_ON = "1"
_OFF = "0"


def _sharing_key(team_id: str) -> str:
    return f"share_anonymous_results:{team_id}"


@dataclass(frozen=True)
class MediaSettings:
    enabled: bool = False       # the whole product
    dry_run: bool = True        # no account publishes for real until the person says so
    outreach: bool = False      # replies to strangers and DMs (rollout step 3)
    large_account_followers: int = 10_000
    hosted_posting: bool = False
    share_anonymous_results: bool = False


def load(store: MediaStore, team_id: str = LOCAL_TEAM_ID) -> MediaSettings:
    """The settings as stored, the defaults where nothing is. While Media is off
    this opens no database: the defaults stand and only the switch is read."""
    d = MediaSettings()
    if not store.switched_on():
        return d

    def flag(key: str, default: bool) -> bool:
        value = store.read_setting(key)
        return default if value is None else value == _ON

    try:
        threshold = int(store.read_setting("large_account_followers") or "")
    except ValueError:
        threshold = d.large_account_followers
    return MediaSettings(enabled=True,
                         dry_run=flag("dry_run", d.dry_run),
                         outreach=flag("outreach", d.outreach),
                         hosted_posting=flag("hosted_posting", d.hosted_posting),
                         large_account_followers=threshold if threshold > 0 else d.large_account_followers,
                         share_anonymous_results=shares_anonymous_results(store, team_id))


def shares_anonymous_results(store: MediaStore, team_id: str) -> bool:
    return store.switched_on() and store.exists() and store.read_setting(_sharing_key(team_id)) == _ON


def set_share_anonymous_results(store: MediaStore, team_id: str, enabled: bool) -> None:
    # Serialize consent changes with the transport's final check and send.
    with active_ping._locked(active_ping._dispatch_path(), blocking=True):
        store.write_setting(_sharing_key(team_id), _ON if enabled else _OFF)


def is_enabled(store: MediaStore) -> bool:
    """Whether Media is on. Never opens the database."""
    return store.switched_on()


def is_available() -> bool:
    return debuglog.staff() is True


def has_confirmed_staff() -> bool:
    """Revalidate only a sign-in already known to be staff on background paths."""
    return debuglog.cached_staff() is True and is_available()


def require_staff() -> None:
    if not is_available():
        raise ServiceError("forbidden", "Media is only available to brindle staff.", 403)


def server_session_path() -> Path:
    return config.brindle_home() / "media-server-connected"


def set_enabled(store: MediaStore, enabled: bool) -> None:
    require_staff()
    marker = server_session_path()
    with filelock.locked(marker.with_suffix(".lock")):
        if enabled and marker.exists():
            raise ServiceError("conflict", "Disconnect from the Media server before turning on the local engine.", 409)
        store.set_switch(enabled)
