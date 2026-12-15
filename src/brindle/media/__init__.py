"""brindle Media: a sibling product to brindle Dev in the same app and Inbox.

The media agent reads a team's sources, writes posts, replies and DMs in the
team's voice, and puts them in the person's Inbox as one daily batch under a
Media filter. Nothing is published without approval unless the person accepted
an offer to automate that kind of message. X, Bluesky and LinkedIn are all
first class. The runner is local-first; it will be hosted later, so every part
takes its clock, store and network transport as arguments.

The whole product is off until the person turns it on (``settings``). While it
is off every entry point is a no-op and nothing is written to disk.

Rollout steps built here: (1) it drafts, the person posts; (2) an approval
publishes (dry-run by default), and a weekly digest.

Parts and their files (each has one failing test describing its main path):

==========================  ==========================================  =========================
Part                        Files                                       Test
==========================  ==========================================  =========================
Switch and settings         media/settings.py                           tests/media/test_skeleton.py
Store (own SQLite file)     media/store.py                              (used by every test)
Shared types, clock         media/types.py, media/clock.py              -
Runner (one pass)           media/agent.py                              tests/media/test_skeleton.py
Sources (connectors)        media/sources/__init__.py (interface,       tests/media/test_sources.py
                            collect), sources/github.py, rss.py,
                            website.py
Rules (per-source quoting)  media/rules.py                              tests/media/test_rules.py
Voice                       media/voice.py                              (covered via drafts)
Drafts                      media/drafts.py                             tests/media/test_drafts.py
Daily batch into the Inbox  media/batch.py                              tests/media/test_batch.py
Queue, pacing and caps      media/queue.py                              tests/media/test_queue.py
Adapters (dry-run default)  media/adapters/__init__.py (interface),     tests/media/test_adapters.py
                            adapters/x.py, bluesky.py, linkedin.py
Metrics and weekly digest   media/metrics.py, media/digest.py           tests/media/test_digest.py
CLI ``brindle media``       media/cli.py (one add_typer in cli.py)      tests/media/test_skeleton.py
App screens                 app/src/media/ (Today, Sources, Accounts)   app/src/media/media.test.tsx
==========================  ==========================================  =========================

Suggested split for five parallel workers (files do not overlap):

1. Sources + rules: ``sources/**``, ``rules.py``.
2. Voice + drafts + daily batch: ``voice.py``, ``drafts.py``, ``batch.py``.
   Wiring the batch into the Dev Inbox projection (``service/inbox.py``) reads
   ``batch.inbox_items``; it never writes Dev's database.
3. Queue, pacing and caps: ``queue.py``.
4. Adapters + metrics + digest: ``adapters/**``, ``metrics.py``, ``digest.py``.
5. App screens: ``app/src/media/**``.

Rules every part keeps:

- Code, secrets, file paths, customer names and internal links are never
  quoted from any source (``rules.ALWAYS_EXCLUDED``).
- Cold replies and DMs to strangers are "you send": brindle drafts them and
  hands them to the person (``types.Handoff.YOU_SEND``). LinkedIn has no DMs.
- No network in tests: connectors and adapters take an injected transport.
  Adapters are dry-run unless the account says otherwise.
- Media storage lives in ``store.py`` (its own ``media.db``); never edit
  ``brindle/db.py`` for Media.
- Time comes from a ``clock.Clock``; tests use a fake clock, never real waits.
"""
