"""Persist the active topic clusters and their source provenance."""

import json
from collections import defaultdict
from datetime import datetime, timedelta
from sqlite3 import Connection

from brindle.media import drafts, rules
from brindle.media.sources import iso_time, utc
from brindle.media.store import MediaStore
from brindle.media.topics.sources import (
    LOCAL_TEAM_ID, Topic, TopicKind, TopicSignal, _digest, _label_key, _url_key, company_evidence,
)
from brindle.media.types import Visibility

REPORT_DAYS = 4  # The UTC days a late post reward can still change.


def _record_signal_days(conn: Connection, team_id: str, first: str, last: str) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO media_topic_signal_days (team_id, day, source, external_id)
           SELECT team_id, date(fetched_at), source, external_id FROM media_topic_signals
           WHERE team_id = ? AND date(fetched_at) BETWEEN ? AND ?""", (team_id, first, last))


def _clusters(signals: list[TopicSignal]) -> list[list[int]]:
    parents = list(range(len(signals)))
    seen: dict[tuple[str, str], int] = {}

    def root(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, signal in enumerate(signals):
        for key in (("title", _label_key(signal.title)), ("url", _url_key(signal.url) if signal.url else "")):
            if key[1]:
                parents[root(index)] = root(seen.setdefault(key, index))
    groups = defaultdict(list)
    for index in range(len(signals)):
        groups[root(index)].append(index)
    return list(groups.values())


def _authorized(store: MediaStore, events: list, item_id: str, now: datetime) -> bool:
    """Whether a company item may still seed topics: the same visibility and quote rules as
    company_evidence, without its freshness cutoff (an item that only aged out stays authorized)."""
    row = store.conn.execute(drafts._SOURCE_ITEMS + " AND i.id = ?", (item_id,)).fetchone()
    if row is None:
        return False
    source = drafts._evidence(row, events, now)
    return source.item.visibility is Visibility.PUBLIC and source.decision.outcome is rules.Outcome.QUOTE


def refresh_topics(store: MediaStore, team_id: str, public_signals: list[TopicSignal],
                   now: datetime, *, observe_company: bool = True) -> list[Topic]:
    stamp = now.isoformat()
    day = utc(now).date()
    first_day = (day - timedelta(days=REPORT_DAYS - 1)).isoformat()
    last_day = day.isoformat()
    with store.transaction() as conn:
        if not store.switched_on():
            return []
        # Older stores only hold the latest fetch. Capture it before a new observation overwrites it.
        _record_signal_days(conn, team_id, first_day, last_day)
        company = company_evidence(store, now) if team_id == LOCAL_TEAM_ID else {}
        events = drafts._events(store)
        old_topics = {row["id"]: row for row in conn.execute(
            "SELECT * FROM media_topics WHERE team_id = ?", (team_id,),
        )}
        previous = {}
        active = {}
        stored_signals = conn.execute("SELECT * FROM media_topic_signals WHERE team_id = ?", (team_id,)).fetchall()
        signalled = {row["topic_id"] for row in stored_signals}
        for row in stored_signals:
            key = (row["source"], row["external_id"])
            expires = iso_time(row["expires_at"])
            expired = expires is not None and expires <= now
            item = row["source_item_id"]
            if item and (not _authorized(store, events, item, now) or (not expired and item not in company)):
                # A revoked company source leaves no trace, whether or not its signal had already expired.
                conn.execute("DELETE FROM media_topic_signals WHERE team_id = ? AND source = ? AND external_id = ?",
                             (team_id, *key))
                continue
            if row["title"] == "":
                continue  # Expired earlier: only its source and times remain, for the dashboard's history.
            if expired:
                # An ordinary expiry keeps the counts behind past suggestions; only the text and link go.
                conn.execute("UPDATE media_topic_signals SET title = '', url = NULL "
                             "WHERE team_id = ? AND source = ? AND external_id = ?", (team_id, *key))
                continue
            previous[key] = row["topic_id"]
            active[key] = (TopicSignal(*key, row["title"], row["url"], iso_time(row["published_at"]),
                                       row["source_item_id"], expires), row["fetched_at"])
        company_signals = [signal for signal, _ in company.values()]
        for signal in [*public_signals, *company_signals]:
            if signal.expires_at is None or signal.expires_at > now:
                key = (signal.source, signal.external_id)
                if signal.source_item_id is None or observe_company:
                    active[key] = signal, stamp
                elif key in active:
                    active[key] = signal, active[key][1]

        keys = sorted(active)
        signals = [active[key][0] for key in keys]
        topics = []
        used = set()
        aliases = {}
        for cluster in _clusters(signals):
            members = tuple(signals[index] for index in cluster)
            member_keys = [keys[index] for index in cluster]
            prior_ids = {previous[key] for key in member_keys if key in previous} - used
            first = min(prior_ids, key=lambda key: (old_topics[key]["first_seen_at"], key), default=None)
            topic_id = first or _digest(json.dumps(member_keys[0]))
            if first is None and (topic_id in used or topic_id in old_topics):
                topic_id = _digest(json.dumps((member_keys, stamp)))
            used.add(topic_id)
            for prior_id in prior_ids:
                aliases.setdefault(prior_id, topic_id)
            title = next((signal.title for signal in members if signal.source_item_id), members[0].title)
            kind = TopicKind.TRENDING if any(signal.source_item_id is None for signal in members) else TopicKind.EVERGREEN
            tags = tuple(sorted({word for signal in members for word in _label_key(signal.title).split()}))
            stamps = [active[key][1] for key in member_keys]
            first_seen = old_topics[first]["first_seen_at"] if first is not None else min(stamps)
            last_seen = max(stamps)
            expirations = [signal.expires_at for signal in members if signal.expires_at is not None]
            expires = max(expirations) if len(expirations) == len(members) else None
            conn.execute(
                """INSERT INTO media_topics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(team_id, id) DO UPDATE SET title = excluded.title, kind = excluded.kind,
                   tags_json = excluded.tags_json, last_seen_at = excluded.last_seen_at, expires_at = excluded.expires_at""",
                (team_id, topic_id, topic_id, title, kind, json.dumps(tags), first_seen, last_seen,
                 expires.isoformat() if expires else None),
            )
            for key, signal in zip(member_keys, members):
                conn.execute(
                    """INSERT INTO media_topic_signals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(team_id, source, external_id) DO UPDATE SET topic_id = excluded.topic_id,
                       title = excluded.title, url = excluded.url, source_item_id = excluded.source_item_id,
                       published_at = excluded.published_at, fetched_at = excluded.fetched_at, expires_at = excluded.expires_at""",
                    (team_id, topic_id, *key, signal.title, signal.url, signal.source_item_id,
                     signal.published_at.isoformat() if signal.published_at else None, active[key][1],
                     signal.expires_at.isoformat() if signal.expires_at else None),
                )
            topics.append(Topic(topic_id, title, kind, tags, members, datetime.fromisoformat(first_seen),
                                datetime.fromisoformat(last_seen), expires))

        # A topic with nothing left behind it is retired, not deleted: its suggestions, decisions and the
        # posts made from them stay. Only its title and tags go, and it expires now so nothing serves it.
        # An unexpired topic that never had a signal, stored before the team's first shortlist pass, has no
        # evidence to lose, so it stays. Every other topic with nothing left behind it is retired.
        first_pass = store.read_setting(f"topic_shortlist_batch:{team_id}") is None

        def seed(topic_id: str) -> bool:
            expires = iso_time(old_topics[topic_id]["expires_at"])
            return first_pass and topic_id not in signalled and (expires is None or expires > now)

        retired = {topic_id for topic_id, row in old_topics.items() if row["title"] != "" and not seed(topic_id)} - used
        if retired:
            conn.executemany("UPDATE media_topic_suggestions SET topic_id = ? WHERE team_id = ? AND topic_id = ?",
                             [(aliases[old], team_id, old) for old in retired if old in aliases])
            # Drafts and learning choices keep their suggestion link: the suggestion row is never deleted.
            conn.executemany(
                """UPDATE media_topics SET title = '', tags_json = '[]',
                   expires_at = CASE WHEN expires_at IS NULL OR julianday(expires_at) > julianday(?)
                                     THEN ? ELSE expires_at END
                   WHERE team_id = ? AND id = ?""",
                [(stamp, stamp, team_id, old) for old in retired])
        _record_signal_days(conn, team_id, last_day, last_day)
        conn.execute("DELETE FROM media_topic_signal_days WHERE team_id = ? AND day < ?", (team_id, first_day))
    return topics
