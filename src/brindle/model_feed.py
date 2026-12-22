"""New model versions from the list getbrindle.io publishes, with no app update.

Once a day at most, in the background, brindle fetches ``URL`` and keeps the
last good copy under its home. ``listed`` is what that copy adds to the
built-in catalog; ``model_catalog``'s views read it, never the network.

The list can only add a newer version of a line the built-in catalog already
has for that provider, and move that line's own alias forward to it. Every row
is checked again at each read, against the catalog of the brindle that reads
it: a copy kept across an app update never overrides what the update shipped.
What an organization allows is decided by the built-in aliases alone
(``model_catalog.builtin_normalize``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from brindle import airgap, filelock, model_catalog, private_file
from brindle.config import brindle_home
from brindle.model_catalog import NOTHING_LISTED, Listed, Model, ModelName, Price

log = logging.getLogger(__name__)

HOST = "getbrindle.io"
URL = f"https://{HOST}/models.json"
SCHEMA = 1
FILE = "model-list.json"
DAY = 24 * 60 * 60
MAX_BYTES = 256 * 1024
MAX_PRICE = 10_000      # USD/MTok: far past any real rate
TIERS = ("light", "medium", "heavy", "advanced")
# These reach command lines, tmux and the app, so only plain characters.
_ID = re.compile(r"(?:opencode/)?[a-z0-9][a-z0-9.-]{0,79}")
_DISPLAY = re.compile(r"[\w .()+:‑-]{1,80}")
_EFFORT = re.compile(r"[a-z]{1,16}")


class _State(NamedTuple):
    listed: Listed
    checked_at: float


_Stamp = tuple[str, int, int, int]
_NO_COPY = _State(NOTHING_LISTED, 0.0)
_loaded: tuple[_Stamp, _State] | None = None
_tried: dict[Path, float] = {}      # when this process last asked, for a home it can't write to


def listed() -> Listed:
    """What the kept copy adds to the built-in catalog: the same object until
    the copy changes, whichever process fetched it."""
    return _load(brindle_home()).listed


def refresh_async() -> None:
    """Fetch the list on a background thread if today's check is still due."""
    try:
        home = brindle_home()
        if _due(home):
            threading.Thread(target=refresh, args=(home,), name="model-list", daemon=True).start()
    except Exception:  # noqa: BLE001 - never in the way of what called it
        log.debug("brindle: couldn't start the model list check", exc_info=True)


def refresh(home: Path) -> None:
    """Fetch the list now if today's check is due. A failed one counts as
    today's too, and keeps the last good copy. Another process at it already
    is left to finish: the lock is never waited for."""
    try:
        if not _due(home):
            return
        home.mkdir(parents=True, exist_ok=True)
        with (home / "model-list.lock").open("a") as lock:
            filelock.acquire(lock, blocking=False)
            if not _due(home):
                return
            now = _tried[home] = time.time()
            path = home / FILE
            try:
                kept = _document(_fetch())
            except Exception:  # noqa: BLE001 - offline or malformed
                log.debug("brindle: couldn't fetch the model list", exc_info=True)
                try:
                    kept = _document(path.read_bytes())
                except (OSError, ValueError, RecursionError):
                    kept = {}
            private_file.write_text(path, json.dumps({**kept, "checked_at": now}))
    except Exception:  # noqa: BLE001 - the lock is taken, or the home can't be written
        log.debug("brindle: the model list check didn't run", exc_info=True)


def _due(home: Path) -> bool:
    if "BRINDLE_NO_UPDATE_CHECK" in os.environ or airgap.enabled():
        return False
    last = max(_load(home).checked_at, _tried.get(home, 0.0))
    return not 0 <= time.time() - last < DAY


class _SameHost(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        to = urlsplit(newurl)
        if to.scheme != "https" or to.netloc != HOST:
            return None         # urllib then raises the redirect as an HTTPError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch() -> bytes:
    from brindle.model_availability import TIMEOUT

    # The same request from everyone: nothing about the person, install or version.
    request = Request(URL, headers={"Accept": "application/json", "User-Agent": "brindle"})
    with build_opener(_SameHost()).open(request, timeout=TIMEOUT) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("the model list is too large")
    return body


def _document(body: bytes) -> dict[str, Any]:
    """The list in ``body``, or ValueError when it isn't one this brindle reads."""
    data = json.loads(body)
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != SCHEMA:
        raise ValueError("not a model list of a known schema")
    if not isinstance(data.get("models"), list):
        raise ValueError("the model list has no models")
    return {"schema": SCHEMA, "models": data["models"]}


def _load(home: Path) -> _State:
    global _loaded
    path = os.path.join(home, FILE)
    try:
        st = os.stat(path)
    except OSError:
        return _NO_COPY
    stamp = (path, st.st_mtime_ns, st.st_size, st.st_ino)
    seen = _loaded
    if seen is not None and seen[0] == stamp:
        return seen[1]
    state = _NO_COPY
    try:
        body = Path(path).read_bytes()
        state = _State(NOTHING_LISTED, _checked_at(body))
        state = _State(_overlay(_document(body)["models"]), state.checked_at)
    except (OSError, ValueError, RecursionError):
        pass            # no usable copy: the built-in catalog alone
    _loaded = (stamp, state)
    return state


def _checked_at(body: bytes) -> float:
    data = json.loads(body)
    at = data.get("checked_at") if isinstance(data, dict) else None
    return float(at) if type(at) in (int, float) else 0.0


class _Line(NamedTuple):
    newest: str                 # the built-in id
    version: tuple[int, ...]


@cache
def _lines() -> dict[tuple[str, str], _Line]:
    """The built-in catalog's versioned lines, by provider and line."""
    lines: dict[tuple[str, str], _Line] = {}
    for key, model in model_catalog.BUILTIN.items():
        if split := model_catalog.split_version(key):
            line, version = split
            known = lines.get((model.provider, line))
            if known is None or version > known.version:
                lines[model.provider, line] = _Line(key, version)
    return lines


def _overlay(rows: list) -> Listed:
    """What ``rows`` may add. A row that breaks a rule is dropped alone."""
    found: dict[tuple[str, str], dict[tuple[int, ...], tuple[str, Model]]] = {}
    for row in rows:
        try:
            key, model, version = _row(row)
        except (KeyError, TypeError, ValueError):
            continue
        line = model.provider, model_catalog.split_version(key)[0]
        found.setdefault(line, {}).setdefault(version, (key, model))
    out = Listed()
    for line, versions in found.items():
        builtin = _lines()[line].newest
        for _, (key, model) in sorted(versions.items(), reverse=True):
            out.models[key] = model
            out.ahead.setdefault(builtin, []).append(key)
            for alias in model.aliases:
                out.aliases.setdefault(alias, key)      # the newest version that claims it
    return out


def _row(row: dict) -> tuple[str, Model, tuple[int, ...]]:
    """(id, model, version) of a row that adds a newer version to a built-in
    line; KeyError, TypeError or ValueError for any other."""
    key = _text(row["id"], _ID)
    split = model_catalog.split_version(key)
    if split is None or model_catalog.split_effort(key) != (key, None):
        raise ValueError("not a plain versioned id")
    line, version = split
    known = _lines()[_text(row["provider"], _EFFORT), line]
    if version <= known.version:
        raise ValueError("not newer than the built-in line")
    builtin = model_catalog.BUILTIN[known.newest]
    if (row["family"], row["maker"]) != (builtin.name.family, builtin.name.maker):
        raise ValueError("not the built-in line's family")
    tiers = tuple(tier for tier in TIERS if tier in _list(row["tiers"]))
    if not tiers or len(tiers) != len(row["tiers"]):
        raise ValueError("unknown or repeated tiers")
    price = row["price"]
    return key, Model(
        ModelName(builtin.name.family, _text(row["display"], _DISPLAY), builtin.name.maker),
        Price(*(_rate(price[kind]) for kind in ("input", "output", "cache_write", "cache_read"))),
        tiers, builtin.provider,
        aliases=tuple(a for a in _list(row.get("aliases", [])) if _moves(a, builtin.provider, line)),
        efforts=tuple(_text(effort, _EFFORT) for effort in _list(row.get("efforts", []))),
    ), version


def _moves(alias: object, provider: str, line: str) -> bool:
    """Whether ``alias`` is the line's own floating alias: built in, pointing
    into this line, and not itself the name of one version."""
    target = model_catalog.BUILTIN_ALIASES.get(alias) if isinstance(alias, str) else None
    if target is None or model_catalog.split_version(alias):
        return False
    return model_catalog.BUILTIN[target].provider == provider and model_catalog.split_version(target)[0] == line


def _text(value: object, shape: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not shape.fullmatch(value):
        raise ValueError("not a plain name")
    return value


def _list(value: object) -> list:
    if not isinstance(value, list):
        raise TypeError("not a list")
    return value


def _rate(value: object) -> float:
    if type(value) not in (int, float) or not 0 <= value <= MAX_PRICE:      # false for NaN too
        raise ValueError("not a price")
    return float(value)
