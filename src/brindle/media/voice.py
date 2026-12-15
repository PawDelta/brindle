"""The team's voice: who they write for, how they sound, what they never say,
and examples. Built at onboarding from answers and past posts, then versioned:
every change, including what brindle learns from the person's edits, is a new
row in ``media_voice``."""

from __future__ import annotations

from dataclasses import dataclass, field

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


def load(store: MediaStore) -> Voice:
    """The newest voice, or an empty ``Voice()`` before onboarding."""
    raise NotImplementedError("voice.load: worker 2")


def save(store: MediaStore, voice: Voice, clock: Clock) -> Voice:
    """Store ``voice`` as the next version and return it with that version."""
    raise NotImplementedError("voice.save: worker 2")


def learn_from_edit(store: MediaStore, before: str, after: str, clock: Clock) -> Voice | None:
    """Fold what an approval edit says about the voice into a new version
    (a phrase the person keeps removing becomes banned). Text from private
    sources is never kept as an example. None when nothing was learned."""
    raise NotImplementedError("voice.learn_from_edit: worker 2")
