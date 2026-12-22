"""New model versions from the list getbrindle.io publishes, with no app update.

Once a day at most, in the background, brindle fetches ``URL`` and keeps the
last good copy under its home. ``listed`` is what that copy adds to the
built-in catalog; ``model_catalog``'s views read it, never the network.

The list can only add a newer version of a line the built-in catalog already
has for that provider, and move that line's own alias forward to it. Every row
is checked again at each read, against the catalog of the brindle that reads
it: a copy kept across an app update never overrides what the update shipped.
What an organization allows is decided by the built-in aliases alone
(``model_catalog.builtin_normalize``), the task sizes a version suits are its
line's built-in ones, and a launch takes a listed version only when the
account's own CLI lists it too (``agents._with_newest_model``). An org that
allows no Opus brindle ships, only a listed one, can't run Opus workers until
an update ships that version (``team_policy.resolve_opus_model``).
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
    """Fetch the list now if today's check is due. The check is recorded, beside
    the last good copy, before the request: one that fails, or that the process
    exits in the middle of, counts as today's, and a home that can't be written
    is never asked for. Another process at it already is left to finish: the
    lock is never waited for."""
    try:
        if not _due(home):
            return
        home.mkdir(parents=True, exist_ok=True)
        with (home / "model-list.lock").open("a") as lock:
            filelock.acquire(lock, blocking=False)
            if not _due(home):
                return
            checked = {"checked_at": time.time()}
            path = home / FILE
            try:
                kept = _document(path.read_bytes())
            except (OSError, ValueError, RecursionError):
                kept = {}
            private_file.write_text(path, json.dumps({**kept, **checked}))
            reply = _document(_fetch())
            if reply["models"] and not any(map(_well_formed, reply["models"])):
                raise ValueError("no row of the model list is well formed")
            private_file.write_text(path, json.dumps({**reply, **checked}))
    except Exception:  # noqa: BLE001 - offline, malformed, the lock is taken, or the home can't be written
        log.debug("brindle: the model list wasn't updated", exc_info=True)


def _due(home: Path) -> bool:
    if "BRINDLE_NO_UPDATE_CHECK" in os.environ or airgap.enabled():
        return False
    return not 0 <= time.time() - _load(home).checked_at < DAY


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
    try:
        return float(at) if type(at) in (int, float) else 0.0
    except OverflowError:       # an integer past any float
        return 0.0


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
            added = _row(row)
        except (KeyError, TypeError, ValueError):
            continue
        if added is None:
            continue
        key, model, version = added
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


def _well_formed(row: object) -> bool:
    try:
        _row(row)
    except (KeyError, TypeError, ValueError):
        return False
    return True


def _row(row: Any) -> tuple[str, Model, tuple[int, ...]] | None:
    """(id, model, version) of a row that adds a newer version to a built-in
    line, or None for one that adds nothing to this brindle's catalog; KeyError,
    TypeError or ValueError for one that isn't well formed."""
    key, provider = _text(row["id"], _ID), _text(row["provider"], _EFFORT)
    name = ModelName(*(_text(row[part], _DISPLAY) for part in ("family", "display", "maker")))
    price = Price(*(_rate(row["price"][kind]) for kind in ("input", "output", "cache_write", "cache_read")))
    aliases = _list(row.get("aliases", []))
    efforts = tuple(_text(effort, _EFFORT) for effort in _list(row.get("efforts", [])))

    split = model_catalog.split_version(key)
    if split is None or model_catalog.split_effort(key) != (key, None):
        return None
    line, version = split
    known = _lines().get((provider, line))
    if known is None or version <= known.version:
        return None
    builtin = model_catalog.BUILTIN[known.newest]
    if (name.family, name.maker) != (builtin.name.family, builtin.name.maker):
        return None
    # The row's own "tiers" are not read: no saved pick loses a task size.
    return key, Model(name, price, builtin.tiers, provider, efforts=efforts,
                      aliases=tuple(a for a in aliases if _moves(a, provider, line))), version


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
