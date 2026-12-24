"""The team's voice: who they write for, how they sound, what they never say,
and examples. Built at onboarding from answers and past posts, then versioned:
every change, including what brindle learns from the person's edits, is a new
row in ``media_voice``."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from difflib import SequenceMatcher

from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import Platform


@dataclass(frozen=True)
class Voice:
    version: int = 0
    audience: str = ""
    tone: str = ""
    banned_phrases: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    # Per-platform overrides (LinkedIn often longer and plainer than X).
    platform_tone: dict[Platform, str] = field(default_factory=dict)
    removed_phrases: dict[str, int] = field(default_factory=dict, repr=False)


def load(store: MediaStore) -> Voice:
    """The newest voice, or an empty ``Voice()`` before onboarding."""
    if not store.switched_on() or not store.exists():
        return Voice()
    row = store.conn.execute(
        "SELECT version, data_json FROM media_voice ORDER BY version DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return Voice()
    data = json.loads(row["data_json"])
    return Voice(
        version=row["version"],
        audience=data["audience"],
        tone=data["tone"],
        banned_phrases=tuple(data["banned_phrases"]),
        examples=tuple(data["examples"]),
        platform_tone={Platform(key): tone for key, tone in data["platform_tone"].items()},
        removed_phrases=data.get("removed_phrases", {}),
    )


def save(store: MediaStore, voice: Voice, clock: Clock) -> Voice:
    """Store ``voice`` as the next version and return it with that version."""
    if not store.switched_on():
        return voice
    data = asdict(voice)
    del data["version"]
    row = store.conn.execute(
        "INSERT INTO media_voice (version, data_json, created_at) "
        "SELECT coalesce(max(version), 0) + 1, ?, ? FROM media_voice RETURNING version",
        (json.dumps(data), clock.now().isoformat()),
    ).fetchone()
    return replace(voice, version=row["version"])


def learn_from_edit(store: MediaStore, before: str, after: str, clock: Clock) -> Voice | None:
    """Fold what an approval edit says about the voice into a new version
    (a phrase the person keeps removing becomes banned). Text from private
    sources is never kept as an example. None when nothing was learned."""
    if not store.switched_on() or before == after or not after.strip():
        return None
    # The caller supplies reviewed language from a public story.
    current = load(store)
    removed = current.removed_phrases.copy()
    banned = list(current.banned_phrases)
    old_words, new_words = before.casefold().split(), after.casefold().split()
    changes = SequenceMatcher(a=old_words, b=new_words, autojunk=False)
    phrases = {
        " ".join(old_words[start:end]).strip(".,!?;:")
        for tag, start, end, _, _ in changes.get_opcodes()
        if tag in {"delete", "replace"} and 2 <= end - start <= 8
    }
    for phrase in sorted(phrases):
        if phrase not in after.casefold():
            removed[phrase] = removed.get(phrase, 0) + 1
            if removed[phrase] >= 2 and phrase not in banned:
                banned.append(phrase)
    examples = tuple(dict.fromkeys((*current.examples, after)))
    updated = replace(current, banned_phrases=tuple(banned), examples=examples,
                      removed_phrases=removed)
    return None if updated == current else save(store, updated, clock)
