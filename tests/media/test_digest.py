import json
from datetime import datetime, timedelta, timezone

import pytest

from brindle.media import agent, cli, digest, metrics, settings
from brindle.media.adapters.x import XAdapter
from brindle.media.store import MediaStore
from brindle.media.types import Platform

from media.media_fixtures import Writer


class _Clock:
    def __init__(self):
        self.current = datetime(2026, 12, 15, 9, tzinfo=timezone.utc)

    def now(self):
        now = self.current
        self.current += timedelta(seconds=1)
        return now


class _Reader:
    def __init__(self, *posts):
        self.posts = {post.post_id: post for post in posts}

    def read_stats(self, post_ids):
        return [self.posts[post_id] for post_id in post_ids]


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
    release_at = "2026-12-07T00:00:00+00:00"
    thread_at = "2026-12-13T18:59:00-05:00"
    account_id, release = _delivery(store, Platform.X, "release", release_at)
    _, thread = _delivery(store, Platform.X, "thread", thread_at, kind="thread")
    _delivery(store, Platform.X, "next-week", "2026-12-13T19:00:00-05:00")
    _delivery(store, Platform.X, "dry-run", "2026-12-08T12:00:00+00:00", dry_run=True)
    _delivery(store, Platform.X, "reply", "2026-12-08T13:00:00+00:00", kind="reply")
    reader = _Reader(
        metrics.PostStats(release, Platform.X, datetime.fromisoformat(release_at), impressions=40, clicks=2),
        metrics.PostStats(thread, Platform.X, datetime.fromisoformat(thread_at), impressions=60,
                          clicks=0, profile_visits=0),
    )
    digest.build(store, clock=clock, readers={account_id: reader})
    reader.posts[release] = metrics.PostStats(
        release, Platform.X, datetime.fromisoformat(release_at), impressions=80, profile_visits=3, clicks=7,
    )

    report = digest.build(store, clock=clock, readers={account_id: reader})

    assert report.week == "2026-12-07"
    assert report.totals == report.by_platform[Platform.X] == digest.Totals(2, 140, 3, 7)
    assert release in report.what_worked
    assert release in report.what_will_change
    row = store.conn.execute("SELECT week, body_json FROM media_digests").fetchone()
    assert row["week"] == report.week
    assert json.loads(row["body_json"])["totals"]["clicks"] == report.totals.clicks


def test_runner_feeds_adapter_stats_into_the_weekly_digest(store):
    posted_at = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
    account_id, post = _delivery(store, Platform.X, "release", posted_at.isoformat())
    observation = metrics.PostStats(post, Platform.X, posted_at, clicks=7)

    class AdapterWithStats(XAdapter):
        def read_stats(self, post_ids):
            return [observation] if post in post_ids else []

    clock = _Clock()
    agent.run_once(store, clock=clock, connectors=[], writer=Writer(), adapters={account_id: AdapterWithStats()})

    assert digest.build(store, clock=clock).totals.clicks == observation.clicks


def test_bluesky_impressions_stay_missing(store):
    posted_at = "2026-12-12T12:00:00+00:00"
    account_id, post = _delivery(store, Platform.BLUESKY, "sky", posted_at)
    reader = _Reader(metrics.PostStats(post, Platform.BLUESKY, datetime.fromisoformat(posted_at),
                                       impressions=0, likes=4, clicks=0))

    report = digest.build(store, clock=_Clock(), readers={account_id: reader})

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
