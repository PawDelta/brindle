from datetime import datetime, timezone

import pytest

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


@pytest.mark.parametrize("history", ["fresh", "turned_on_then_off"])
def test_media_off_means_a_run_does_nothing(tmp_path, history):
    if history == "turned_on_then_off":
        earlier = MediaStore(tmp_path / "media.db")
        settings.set_enabled(earlier, True)
        settings.set_enabled(earlier, False)
        earlier.close()
    before = _files(tmp_path)
    store = MediaStore(tmp_path / "media.db")     # a new process opening the store
    spy = _Spy()

    assert settings.load(store).enabled is False
    result = agent.run_once(store, clock=_FixedClock(), connectors=[spy], writer=spy)

    assert result.ran is False
    assert spy.calls == 0
    assert _files(tmp_path) == before   # nothing created or changed on disk while off
