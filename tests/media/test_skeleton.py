import shutil
import sqlite3
from datetime import datetime, timezone

from brindle.media import agent, settings
from brindle.media.store import MediaStore


class _FixedClock:
    def now(self):
        return datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


class _Spy:
    """Stands in for a connector and a draft writer: records any call."""

    kind = "spy"
    source_id = "spy"

    def __init__(self):
        self.calls = 0

    def fetch(self, since):
        self.calls += 1
        return []

    def write(self, request):
        self.calls += 1
        return None


def _files(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def _disabled_wal_store_copied_without_shm(target):
    """A media.db as the earliest skeleton left it, in WAL mode with its last
    (disabling) write still in the -wal file, copied without its -shm, as a
    restore of the database and WAL pair would leave it."""
    origin = target.parent / "origin"
    origin.mkdir()
    conn = sqlite3.connect(origin / "media.db", isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE media_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO media_settings VALUES ('enabled', '1')")
    conn.execute("UPDATE media_settings SET value = '0' WHERE key = 'enabled'")
    target.mkdir()
    for name in ("media.db", "media.db-wal"):
        shutil.copyfile(origin / name, target / name)
    conn.close()


def test_media_off_means_a_run_does_nothing(tmp_path):
    # An old store is the hard case: opening it at all (to read a setting or set up the
    # schema) would change its bytes or add -shm, which a fresh folder would not show.
    folder = tmp_path / "home"
    _disabled_wal_store_copied_without_shm(folder)
    before = _files(folder)
    store = MediaStore(folder / "media.db")     # a new process opening the store
    store = MediaStore(tmp_path / "media.db")     # a new process opening the store
    spy = _Spy()

    assert settings.load(store).enabled is False
    result = agent.run_once(store, clock=_FixedClock(), connectors=[spy], writer=spy)

    assert result.ran is False
    assert spy.calls == 0
    assert _files(folder) == before   # nothing created or changed on disk while off


def test_turning_media_on_and_off_is_seen_by_another_process(tmp_path):
    person = MediaStore(tmp_path / "media.db")
    settings.set_enabled(person, True)
    assert settings.is_enabled(MediaStore(tmp_path / "media.db")) is True

    settings.set_enabled(person, False)
    assert settings.is_enabled(MediaStore(tmp_path / "media.db")) is False
