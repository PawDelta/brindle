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


def test_media_is_off_by_default_and_a_run_does_nothing(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    spy = _Spy()

    assert settings.load(store).enabled is False
    result = agent.run_once(store, clock=_FixedClock(), connectors=[spy], writer=spy)

    assert result.ran is False
    assert spy.calls == 0
    assert not store.exists()       # nothing written to disk while off
