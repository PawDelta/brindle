"""The Team chat not-built marker (docs/design/team-chat/spec.md, section 8).

A specified function that is not built yet is one line,
``raise NotBuilt("<card>", "<module.function>")``. It is a ``ServiceError``, so a
stub daemon route answers 501 ``not_built`` through ``_endpoint`` with no other
code. ``scripts/team_chat_check.py`` looks for the lines that remain; card z1
deletes this module once none does.
"""

from __future__ import annotations

from brindle.service.errors import ServiceError


class NotBuilt(ServiceError):
    def __init__(self, card: str, what: str) -> None:
        super().__init__("not_built", f"{what} is built by card {card}", 501)
        self.card = card
        self.what = what
