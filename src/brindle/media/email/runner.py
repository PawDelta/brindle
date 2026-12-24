"""Process email versions whose send time has arrived and reconcile past sends."""

from __future__ import annotations

import logging

from brindle import airgap
from brindle.media import voice
from brindle.media.clock import Clock
from brindle.media.email import delivery, drafting
from brindle.media.store import MediaStore

log = logging.getLogger(__name__)


def run(store: MediaStore, clock: Clock) -> None:
    if not store.switched_on() or not store.exists() or airgap.enabled():
        return
    try:
        drafting.release_held(store, voice.load(store), clock)
        delivery.reconcile(store, clock)
    except Exception as exc:
        log.warning("Media email reconcile failed (%s)", type(exc).__name__)
