import json
from datetime import datetime, timezone

import pytest

from brindle.media import cli, digest, metrics, settings
from brindle.media.store import MediaStore
from brindle.media.types import Platform


class _Clock:
    def now(self):
        return datetime(2026, 12, 15, 9, tzinfo=timezone.utc)


class _Adapter:
    def __init__(self, values):
        self.values = values

    def stats(self, account, remote_id):
        return self.values[account.id, remote_id]


@pytest.fixture
def store(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    yield store
    store.close()


def _delivery(store, platform, ref, stamp, *, state="sent", kind="post", dry_run=False, paused=False):
    account_id = f"{platform.value}-{paused}"
    store.conn.execute(
        """INSERT INTO media_accounts (id, platform, handle, dry_run, paused, created_at)
           VALUES (?, ?, ?, 0, ?, ?) ON CONFLICT(id) DO NOTHING""",
        (account_id, platform.value, f"@{account_id}", paused, stamp),
    )
    store.conn.execute(
        """INSERT INTO media_drafts
             (id, account_id, platform, kind, text, stakes, state, content_hash, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, 'low', ?, ?, ?, ?)""",
        (ref, account_id, platform.value, kind, ref, state, ref, stamp, stamp),
    )
    store.conn.execute(
        """INSERT INTO media_deliveries
             (id, draft_id, revision, account_id, kind, due_at, state, dry_run, remote_id, sent_at, created_at)
           VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (ref, ref, account_id, kind, stamp, state, dry_run,
         f"remote-{ref}" if state == "sent" else None, stamp if state == "sent" else None, stamp),
    )
    return account_id, f"remote-{ref}"


def test_weekly_digest_uses_latest_live_post_stats(store):
    clock = _Clock()
    release = _delivery(store, Platform.X, "release", "2026-12-07T00:00:00+00:00")
    thread = _delivery(store, Platform.X, "thread", "2026-12-13T18:59:00-05:00", kind="thread")
    _delivery(store, Platform.X, "next-week", "2026-12-13T19:00:00-05:00")
    _delivery(store, Platform.X, "dry-run", "2026-12-08T12:00:00+00:00", dry_run=True)
    _delivery(store, Platform.X, "reply", "2026-12-08T13:00:00+00:00", kind="reply")
    adapter = _Adapter({release: {"impressions": 40, "clicks": 2},
                        thread: {"impressions": 60, "clicks": 0, "profile_visits": 0}})
    metrics.collect(store, "release", clock=clock, adapter=adapter)
    adapter.values[release] = {"impressions": 80, "profile_visits": 3, "clicks": 7}
    metrics.collect(store, "release", clock=clock, adapter=adapter)
    metrics.collect(store, "thread", clock=clock, adapter=adapter)

    report = digest.build(store, clock=clock)

    assert report.week == "2026-12-07"
    assert report.totals == report.by_platform[Platform.X] == digest.Totals(2, 140, 3, 7)
    assert release[1] in report.what_worked
    assert release[1] in report.what_will_change
    row = store.conn.execute("SELECT week, body_json FROM media_digests").fetchone()
    assert row["week"] == report.week
    assert json.loads(row["body_json"])["totals"]["clicks"] == report.totals.clicks


def test_bluesky_impressions_stay_missing(store):
    post = _delivery(store, Platform.BLUESKY, "sky", "2026-12-12T12:00:00+00:00")
    clock = _Clock()
    metrics.collect(store, "sky", clock=clock, adapter=_Adapter({post: {"likes": 4, "clicks": 0}}))

    report = digest.build(store, clock=clock)

    assert report.totals == report.by_platform[Platform.BLUESKY] == digest.Totals(1, None, None, 0)
    row = store.conn.execute("SELECT value FROM media_metrics WHERE name = 'impressions'").fetchone()
    assert row is not None and row["value"] is None


def test_media_status_reports_next_queued_post(store, monkeypatch, capsys):
    _delivery(store, Platform.X, "reply", "2026-12-15T08:00:00+00:00", state="scheduled", kind="reply")
    _delivery(store, Platform.BLUESKY, "paused", "2026-12-15T09:00:00+00:00", state="scheduled", paused=True)
    account, _ = _delivery(store, Platform.LINKEDIN, "post", "2026-12-15T10:00:00+00:00", state="deferred")
    _delivery(store, Platform.X, "sent", "2026-12-15T11:00:00+00:00")
    monkeypatch.setattr(cli, "MediaStore", lambda: MediaStore(store.path))

    cli.status()

    output = capsys.readouterr().out
    assert output.splitlines()[0].endswith("on")
    assert f"@{account}" in output
    assert output.splitlines()[-2].rsplit(maxsplit=1)[-1] == "3"
    assert "2026-12-15T10:00:00+00:00" in output
    assert "2026-12-15T09:00:00+00:00" not in output

    settings.set_enabled(store, False)

    class _DisabledStore(MediaStore):
        @property
        def conn(self):
            pytest.fail("status opened the database while Media was off")

    monkeypatch.setattr(cli, "MediaStore", lambda: _DisabledStore(store.path))
    cli.status()
    output = capsys.readouterr().out
    assert output.strip().endswith("off")
    assert f"@{account}" not in output
