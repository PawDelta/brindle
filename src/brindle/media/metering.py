"""The one place Media records each use of a paid model action, so a plan can price them later.

Nothing here bills anyone: it only counts. Each row says which action ran, when, and what it was about
(an id, never the person's words).
"""

from __future__ import annotations

from uuid import uuid4

from brindle.media.clock import Clock
from brindle.media.store import MediaStore

# Every metered action Media can take, with what it does in plain words.
ACTIONS = {
    "launch_sentence": "Read a launch, or a change to one, from a sentence",
}


def record(store: MediaStore, action: str, clock: Clock, *, subject: str = "") -> None:
    if action not in ACTIONS:
        raise ValueError(f"unknown metered action {action!r}")
    store.conn.execute(
        "INSERT INTO media_model_actions (id, action, subject, at) VALUES (?, ?, ?, ?)",
        (uuid4().hex, action, subject, clock.now().isoformat()),
    )


def counts(store: MediaStore) -> dict[str, int]:
    """How many times each action ran."""
    return {row["action"]: row["n"] for row in store.conn.execute(
        "SELECT action, COUNT(*) AS n FROM media_model_actions GROUP BY action")}
