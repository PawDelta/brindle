"""Hold new runs while the desktop app opens."""

import time

from brindle.config import brindle_home

LAUNCH_HOLD_MAX_S = 60


def opening_reason(now: float | None = None) -> str | None:
    """Ignore markers left behind by an app that never reached readiness."""
    try:
        modified = (brindle_home() / "app-opening").stat().st_mtime
    except OSError:
        return None

    age = (time.time() if now is None else now) - modified
    if 0 <= age < LAUNCH_HOLD_MAX_S:
        return "the app is opening"
    return None
