"""A builder asks, while it builds a plan's version, to revise that plan; the person answers in the session.

Contract and stubs only: nothing calls these functions but their routes, and :func:`current` finds
nothing. Each part below replaces its stubs and drops its test's expected failure.

**What stays true.** A request writes its own row and an event, nothing else: the plan, its versions,
its queued work and its Library document are as they were until the person accepts. Only
``approval_sources.PERSON_IN_APP`` answers, handed over by the daemon's guarded route; the builder has
no tool that accepts. Accepting approves nothing: it opens the next draft and sends the builder the
feedback. The next version is asked for, signed off, approved and built as any other.

**The view** (a plain dict, as visual_offers returns; no DTO)::

    {"id", "plan_id", "title", "version", "rev", "reason", "state": "open" | "accepting", "requested_at"}

**Pins.** A row names the plan, the session that asked, the version building and ``plans.rev`` then. An
``open`` request counts only while all four still hold and that version is building. An ``accepting``
one has been answered: it follows its plan to another session, and counts while the draft it opened
(``draft_rev``) is the plan's draft: the pinned version is still the latest, the newest
``draft:<rev>`` event in plan_history_events is ``draft:<draft_rev>``, and ``plans.rev >= draft_rev``.
(A discard takes ``plans.rev`` back below it, and a draft started later has a newer event.) A row that
no longer counts is not shown, is refused as ``stale``, and becomes ``expired`` at the next
:func:`request` or :func:`recover`.

**Accepting** takes two steps, each recorded in the transaction of its own effect, so stopping
anywhere leaves either an ``open`` request and an untouched plan, or an ``accepting`` one that
:func:`recover` or a second press finishes::

    open --start_draft's transaction--> accepting --decide's transaction--> accepted

1. ``plans.start_draft(author=PERSON, rev=<pinned>, on_screen_version=<pinned>, claim=...)``. ``claim`` is
   a new optional ``(connection, draft_rev)`` callback run in its write transaction once the new
   revision is numbered. It sets state, draft_rev and note ``WHERE id=? AND state='open'`` and raises
   ``stale`` when no row matched, which rolls the draft back. start_draft opens the Library's draft
   first, so an unreachable Library leaves the request open.
2. A shared plan is synced *after* the draft opens and before the verdict, which brings in comments
   teammates wrote since the last pass. Then ``plans.decide(rev=<plans.rev now>, approved=False,
   note=<the row's>, approval=PERSON_IN_APP)`` sends the note and every open comment in one message, and
   lets the builder revise. decide writes no plan text, so words written in the draft meanwhile stay.
   In that transaction, once it has claimed the redirect, it calls :func:`finish`. Two finishers at
   once: decide lets one through, and the other finds the row ``accepted`` and reports success.

**The builder's text on a shared plan.** After start_draft, ``plan_shares.local_rev`` still names the
frozen version, so ``plan_docs.draft`` returns None: the builder's revision would stay on this machine,
come back as suggestions, and the next version would freeze the old words. ``plan_docs.draft`` must
also take a draft nobody has written in here (``shared_docs._unwritten_draft``) as the live one.

Errors (ServiceError): ``invalid`` 400, ``forbidden`` 403, ``not_found`` 404, ``not_building`` 409,
``already_requested`` 409, ``stale`` 409, ``library_refused`` 503.

Events, both with ``visual`` (the plan) and ``request``: ``visual.plan_revision_requested`` and
``visual.plan_revision_resolved``. The app reads the request again on either.

Parts:

1. Backend: this module; ``claim`` in ``plans.start_draft``; the :func:`finish` call in ``plans.decide``;
   :func:`recover` in ``daemon/lifecycle._sync_shared_docs``, before its Library sync, which raises when
   signed out; ``@mcp.tool()`` on ``mcp_server.request_plan_revision``.
   ``tests/test_plan_revision_request.py``.
2. App: ``PlanRevisionRequest.tsx``, and its mount beside OfferChip in SessionScreen.
   ``PlanRevisionRequest.test.tsx``.
3. Shared plans, after part 1: the sync in step 2 and the ``plan_docs.draft`` condition.
   ``tests/test_shared_plan_docs.py -k building_revision_request``.
"""

from __future__ import annotations

from sqlite3 import Connection
from typing import Any

from brindle.db import DB, Agent

# plan_revision_requests.state
OPEN = "open"               # waiting for the person
ACCEPTING = "accepting"     # accepted, its draft opened; the builder hasn't been sent the feedback yet
ACCEPTED = "accepted"
DECLINED = "declined"
EXPIRED = "expired"         # the plan moved on before it was answered, or its draft was discarded


def request(db: DB, caller: Agent | None, plan_id: str, version: Any, rev: Any, reason: Any) -> dict:
    """The plan's own supervisor (``not_found`` for any other caller) asks to revise the version it is
    building. ``version`` and ``rev`` are what it read; ``stale`` if the plan has moved, ``not_building``
    if no version is building, ``already_requested`` while one still counts. ``reason`` is required text,
    refused if it holds a secret. Returns the view."""
    raise NotImplementedError


def current(db: DB, root_id: str) -> dict | None:
    """The session's request that still counts, ``open`` or ``accepting``, as the view. Writes nothing."""
    return None


def resolve(db: DB, root_id: str, request_id: str, version: Any, rev: Any, accept: bool, note: Any = None, *,
            approval: Any) -> dict:
    """The person's answer to the request on screen, for the version and revision shown with it. Returns
    ``{"accepted", "plan_id", "version", "draft_rev"}`` (``draft_rev`` None when declined).

    Declining an ``open`` request records it and queues the builder's message, with the note, in one
    transaction. Accepting an ``accepting`` one finishes it with the note kept from the first press;
    declining it is ``stale``."""
    raise NotImplementedError


def finish(c: Connection, plan_id: str, note: str | None) -> list[str]:
    """In the transaction of any verdict that sends the plan back: mark its ``accepting`` request
    ``accepted`` and return the lines the builder's message opens with, saying its request was accepted
    and giving the kept note unless ``note``, the verdict's own, is the same. ``[]`` with none. So the
    person's own Request changes, made before recovery ran, finishes it too."""
    raise NotImplementedError


def recover(db: DB) -> int:
    """The daemon's pass: finish each ``accepting`` request that still counts and whose plan is ``open``,
    and expire those that no longer count. One on a plan closed with its session waits for it to reopen.
    One failure is logged and left for the next pass. Returns how many it finished."""
    raise NotImplementedError
