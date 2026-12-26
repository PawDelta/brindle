"""Send public GitHub releases published since connection to the configured Media team.

POST {base}/api/v1/releases over HTTPS with Authorization: Bearer <team key>.
JSON fields: repo (owner/name), tag, title, url, published_at (ISO 8601),
body (release notes), and idempotency_key (owner/name:tag). A 2xx or 409
acknowledges the release. The response body is never used.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from brindle import airgap, config, filelock, keystore, private_file
from brindle.media import settings
from brindle.media.clock import Clock, SystemClock
from brindle.media.sources import SourceError, iso_time, utc
from brindle.media.sources.github import GitHubConnector, valid_repo
from brindle.media.sources.transport import get_source
from brindle.media.types import SourceItem
from brindle.service.errors import ServiceError

DEFAULT_BASE = "https://encore.getbrindle.io"
_RELEASE_PATH = "/api/v1/releases"
_REPOS = "media_release_repos"
_IO_SECONDS = 10


def _state_path() -> Path:
    return config.brindle_home() / "media-release-link.json"


def _state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(state: dict) -> None:
    private_file.write_text(_state_path(), json.dumps(state) + "\n")


def _state_lock():
    return filelock.locked(_state_path().with_suffix(".lock"))


def _repos(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(repo, str) and valid_repo(repo.strip()) for repo in value):
        raise ServiceError("invalid", "Enter GitHub repositories in owner/name form.")
    return list(dict.fromkeys(repo.strip().lower() for repo in value))


def _configured_repos() -> list[str]:
    try:
        return _repos(config.user_settings().get(_REPOS, []))
    except ServiceError:
        return []


def set_repos(repos: object) -> dict:
    with _state_lock():
        config.set_user(_REPOS, _repos(repos))
    return status()


def media_keychain(entry: str, label: str):
    backend = keystore.backend_name()
    account = entry + "-" + sha256(str(config.brindle_home().resolve()).encode()).hexdigest()
    if backend == "keychain":
        return keystore.KeychainStore("brindle-media", account, label)
    if backend == "secret-service":
        return keystore.SecretServiceStore("brindle-media", account, label)
    raise keystore.CredentialError("An OS keychain is required.")


def _vault():
    return media_keychain("release-link", "brindle Media release link")


def _keychain_error() -> ServiceError:
    return ServiceError("unavailable", "Could not access the OS keychain for the Media release link.", 503)


def _base_url(value: str) -> str:
    value = value.strip().rstrip("/") or DEFAULT_BASE
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and parsed.port != 0
                and parsed.username is None and parsed.password is None
                and "?" not in value and "#" not in value and "\\" not in value
                and all(33 <= ord(char) <= 126 for char in value)):
            return value
    except ValueError:
        pass
    raise ServiceError("invalid", "Enter an HTTPS URL for the Media server.")


def status() -> dict:
    state = _state()
    return {
        "available": keystore.backend_name() in ("keychain", "secret-service"),
        "connected": bool(state),
        "baseUrl": state.get("base", DEFAULT_BASE),
        "repos": _configured_repos(),
        "failure": state.get("failure"),
        "failureKind": state.get("failure_kind") if state.get("failure") else None,
        "keychainFailed": state.get("keychain_failed", False),
    }


def connect(key: object, base: object, *, clock: Clock | None = None) -> dict:
    if not isinstance(key, str) or not isinstance(base, str):
        raise ServiceError("invalid", "Enter your Media team key and server URL.")
    key = key.strip()
    if not (0 < len(key) <= 2048 and all(33 <= ord(char) <= 126 for char in key)):
        raise ServiceError("invalid", "Enter a valid Media team key.")
    base_url = _base_url(base)
    if key in base_url:
        raise ServiceError("invalid", "Enter an HTTPS URL for the Media server.")
    with _state_lock():
        state = _state()
        identity = uuid4().hex
        try:
            _vault().save({"key": key, "id": identity})
        except Exception:
            raise _keychain_error() from None
        if not state or state["base"] != base_url:     # another server has its own start and history
            state = {"connected_at": utc((clock or SystemClock()).now()).isoformat(), "attempted": {}}
        state.update(id=identity, base=base_url, failure=None, keychain_failed=False)
        _save(state)
    return status()


def disconnect() -> dict:
    with _state_lock():
        try:
            if _state():
                vault = _vault()
                if vault.load() is not None and not vault.delete():
                    raise keystore.CredentialError("Could not remove the release link.")
                _state_path().unlink()
        except Exception:
            raise _keychain_error() from None
    return status()


def dismiss_failure(failure: object) -> dict:
    with _state_lock():
        state = _state()
        if isinstance(failure, str) and state.get("failure") == failure:
            state["failure"] = None
            _save(state)
    return status()


@contextmanager
def post_team_json(base: str, key: str, path: str, payload: dict) -> Iterator[http.client.HTTPResponse]:
    url = urlsplit(base)
    with closing(http.client.HTTPSConnection(url.hostname, url.port, timeout=_IO_SECONDS)) as conn:
        conn.request("POST", url.path + path, body=json.dumps(payload).encode(), headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        })
        with conn.getresponse() as response:
            yield response


def _post(base: str, key: str, repo: str, item: SourceItem) -> bool:
    payload = {
        "repo": repo,
        "tag": item.external_id,
        "title": item.title,
        "url": item.link,
        "published_at": item.published_at.isoformat() if item.published_at else None,
        "body": item.text,
        "idempotency_key": f"{repo.lower()}:{item.external_id}",
    }
    with post_team_json(base, key, _RELEASE_PATH, payload) as response:
        return 200 <= response.status < 300 or response.status == 409


def _key(state: dict) -> str | None:
    try:
        record = _vault().load() or {}
        key = record.get("key")
        if record.get("id") != state["id"] or not isinstance(key, str) or not key:
            raise keystore.CredentialError("The Media team key is unavailable.")
    except Exception:
        if not state.get("keychain_failed"):
            state.update(keychain_failed=True, failure=uuid4().hex, failure_kind="keychain")
            _save(state)
        return None
    if state.get("keychain_failed"):
        state["keychain_failed"] = False
        _save(state)
    return key


def team_connection() -> tuple[str, str] | None:
    """Snapshot the configured base and its matching team key for a Media request."""
    with _state_lock(), keystore.uncached_reading():
        state = _state()
        key = _key(state) if state else None
        return (state["base"], key) if key is not None else None


def _claim(identity: str, repo: str, tag: str) -> bool:
    with _state_lock():
        state = _state()
        if state.get("id") != identity or repo not in _configured_repos() or airgap.enabled():
            return False
        tags = state["attempted"].setdefault(repo, [])
        if tag in tags:
            return False
        # Record the attempt before the POST so a later pass can't resend it.
        tags.append(tag)
        _save(state)
        return True


def _send_failure(identity: str) -> None:
    with _state_lock():
        state = _state()
        if state.get("id") == identity:
            state.update(failure=uuid4().hex, failure_kind="send")
            _save(state)


def _forward_repo(state: dict, key: str, repo: str, since: datetime) -> None:
    if _state().get("id") != state["id"] or repo not in _configured_repos() or airgap.enabled():
        return
    try:
        releases = GitHubConnector(repo, repo, get_source).fetch_public_releases()
    except SourceError:
        return
    attempted = set(state["attempted"].get(repo, []))
    for item in releases:
        if item.published_at is None or utc(item.published_at) < since or item.external_id in attempted:
            continue
        if not _claim(state["id"], repo, item.external_id):
            continue
        try:
            sent = _post(state["base"], key, repo, item)
        except Exception:
            sent = False
        if not sent:
            _send_failure(state["id"])


def forward() -> None:
    with _state_lock():
        state = _state()
        repos = _configured_repos()
        if not state or not repos or airgap.enabled():
            return
        since = iso_time(state.get("connected_at"))
        key = _key(state) if since is not None else None
    if key is not None and since is not None:
        for repo in repos:
            _forward_repo(state, key, repo, since)


def tick() -> None:
    """Run one release-link pass outside the Media database and run lock."""
    if not _state_path().exists() or airgap.enabled() or not settings.has_confirmed_staff():
        return
    with ExitStack() as stack:
        try:
            stack.enter_context(filelock.locked(_state_path().with_suffix(".sweep.lock"), blocking=False))
        except BlockingIOError:
            return
        forward()
