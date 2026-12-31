"""Bounded, non-generating discovery of a profile's selected model.

Integration API: keep a ``ModelAvailabilityChecker`` and call ``check(profile,
effective_env=..., cwd=...)`` after provisioning has applied managed models,
stored keys, env_allow and pane_auth exclusions. The environment is a complete
snapshot, NOT overrides: this module never restores denied keys or reads the
keystore. Only ``unavailable`` is suitable for rejecting a selected model.

``available`` means listed by the configured endpoint/CLI, not verified quota,
billing, tool support or permission to generate. Codex may return a bundled
catalog, so membership alone is unverified, as are missing IDs and unknown
aliases. Its availabilityNux metadata is a notice, not an entitlement flag;
the result surfaces its presence without interpreting or echoing provider prose.
No thread, turn, completion, model pull or server startup is performed.

Built-in discovery runs in a disposable process group on macOS/Linux and a job
object on Windows, with a wall timeout (including DNS, login helpers and
pagination) and output limits. Other platforms return unverified. Claude Code, Bedrock, Vertex and Foundry
identity/entitlement discovery is deliberately unsupported: no Claude CLI is
called. Native OpenAI/Anthropic-compatible HTTP catalogs are supported; generic
gateway lists are advisory. Ollama uses /api/tags on its conventional port.

Catalog snapshots live in memory for 30 seconds, keyed by salted identity digests.
CLI callers must supply ``account_identity`` (an opaque login/config revision)
to opt into caching, and change it on login/config/keyring changes. Without it
CLI discovery is uncached, since env alone cannot identify a subscription.
Provisioning may supply ``catalog_context`` to reuse equivalent project
settings across worktrees and omit launch bookkeeping from cache identity.
Those CLI results remain advisory, including when the local login revision is
unknown; external/keychain login changes may remain unseen for the 30s TTL.
``clear()`` also invalidates entries. Injected discovery functions accept a
Request and timeout in seconds and must honor that timeout; production callers
should use the default process-isolated discovery.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import ssl
import selectors
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Literal, Mapping, TYPE_CHECKING

if TYPE_CHECKING:
    from brindle.profiles import Profile

Status = Literal["available", "unavailable", "unverified"]
Source = Literal["claude", "codex", "antigravity", "ollama", "opencode", "openai", "anthropic", "compatible"]
TIMEOUT = 5.0
# Leave room in the foreground launch's three-second budget for provisioning
# and the discovery helper's bounded process-group cleanup.
PROVISIONING_TIMEOUT = 1.0
CACHE_TTL = 30.0
VERSION_DISCOVERY_PROVIDERS = ("codex", "antigravity", "opencode")
MAX_BYTES = 1024 * 1024
MAX_PAGES = 10
_MODEL_ID = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9._-]*/)*[A-Za-z0-9][A-Za-z0-9._-]*"
                       r"(?::[A-Za-z0-9][A-Za-z0-9._-]*)*")


@dataclass(frozen=True)
class Availability:
    status: Status
    explanation: str
    code: str = ""      # the discovery failure's name (a _FAILURES key); "" otherwise


@dataclass(frozen=True)
class Request:
    provider: str
    base_url: str | None = field(default=None, repr=False)
    api: str | None = None
    api_key_env: str | None = None
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    cwd: str | None = None
    setting_sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalog:
    models: frozenset[str]
    source: Source
    # A recognized complete list is not necessarily exhaustive for aliases or
    # custom deployments. Only authoritative catalogs justify a negative.
    complete: bool = True
    authoritative: bool = False
    # Codex's message-only availabilityNux is not a boolean access decision.
    availability_notices: frozenset[str] = frozenset()


class _DiscoveryError(Exception):
    pass


_FAILURES = {
    "timeout": "Model discovery timed out; retry or check the provider's connection and login.",
    "auth": "The catalog rejected authentication; check the worker's effective credentials and account.",
    "missing_key": "The configured API key is absent from the worker environment; configure it and retry.",
    "unsupported": "No supported read-only catalog for this provider; verify the model in its account console.",
    "platform": "Bounded discovery requires macOS, Linux or Windows; verify the model in the provider's console.",
    "failed": "Could not read a complete model catalog; check the CLI installation, login or endpoint and retry.",
    "unreachable": "Nothing answered at the model endpoint; check that its server is running.",
    "connection_refused": "Nothing answered at the model endpoint; check that its server is running.",
}


class ModelAvailabilityChecker:
    def __init__(self, *, discover: Callable[[Request, float], Catalog] | None = None,
                 timeout: float = TIMEOUT, ttl: float = CACHE_TTL,
                 clock: Callable[[], float] = time.monotonic):
        if not math.isfinite(timeout) or not 0 < timeout <= 30:
            raise ValueError("timeout must be positive and at most 30 seconds")
        if not math.isfinite(ttl) or not 0 <= ttl <= 60:
            raise ValueError("ttl must be between 0 and 60 seconds")
        self._discover = discover or _isolated_discovery
        self._timeout, self._ttl, self._clock = timeout, ttl, clock
        self._salt = os.urandom(32)
        self._cache: dict[bytes, tuple[float, Catalog | Availability]] = {}
        self._in_flight: dict[bytes, Future[Catalog | Availability]] = {}
        self._lock = threading.Lock()
        self._generation = 0

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._cache.clear()
            self._in_flight.clear()

    def check(self, profile: Profile, *, effective_env: Mapping[str, str],
              cwd: str | None = None, account_identity: str | None = None,
              catalog_context: str | None = None, timeout: float | None = None) -> Availability:
        """Check an explicit model using exactly the environment of its worker.

        Profile.env is intentionally not re-applied; effective_env has already
        resolved its precedence and may have removed credentials from it.
        Account identities, model names, URLs and error bodies are never echoed.
        """
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be positive and finite")
        model = profile.model
        if not model or not model.strip() or model == "default":
            return Availability("unverified", "No explicit model to check; keep the provider's default selection.")
        if profile.provider not in ("codex", "antigravity", "native"):
            return Availability("unverified", _FAILURES["unsupported"])
        if profile.provider == "native":
            from brindle.profiles import subscription_token_problem

            if subscription_token_problem(profile):
                return Availability("unverified", "Native discovery cannot use Claude subscription credentials; "
                                    "configure an API key for this profile.")
        result = self._catalog(profile, effective_env, cwd, account_identity, catalog_context, timeout)
        return _selected(model, result) if isinstance(result, Catalog) else result

    def first_listed(self, profile: Profile, candidates: list[str], *, effective_env: Mapping[str, str],
                     cwd: str, account_identity: str | None, catalog_context: str) -> str | None:
        """Use explicit CLI catalog membership for an automatic version upgrade."""
        if not candidates or profile.provider not in (*VERSION_DISCOVERY_PROVIDERS, "claude"):
            return None
        catalog = self._catalog(profile, effective_env, cwd, account_identity, catalog_context,
                                PROVISIONING_TIMEOUT)
        if isinstance(catalog, Catalog):
            return next((candidate for candidate in candidates if candidate in catalog.models), None)
        return None

    def _catalog(self, profile: Profile, effective_env: Mapping[str, str], cwd: str | None,
                 account_identity: str | None, catalog_context: str | None,
                 timeout: float | None) -> Catalog | Availability:
        from brindle import spawn

        discovery_timeout = self._timeout if timeout is None else min(self._timeout, timeout)
        wait_budget = spawn.left(discovery_timeout)
        request = Request(profile.provider, profile.base_url, profile.api,
                          profile.api_key_env, dict(effective_env), os.path.abspath(cwd or os.getcwd()),
                          tuple(profile.setting_sources or ()) if profile.provider == "claude" else ())
        # Hash the WHOLE effective environment: provider plugins may choose
        # their account via arbitrary env_key names. Never retain raw keys.
        identity_env = request.env
        if catalog_context is not None:
            from brindle.launch_health import _LAUNCH_ENV
            identity_env = {k: v for k, v in request.env.items()
                            if k not in _LAUNCH_ENV or k == request.api_key_env}
        payload = [request.provider, request.base_url, request.api, request.setting_sources,
                   request.api_key_env, sorted(identity_env.items()),
                   catalog_context if catalog_context is not None else request.cwd, account_identity]
        key = hmac.digest(self._salt, json.dumps(payload).encode(), hashlib.sha256)
        cacheable = bool(self._ttl and (request.provider == "native" or account_identity is not None
                                       or catalog_context is not None))
        now = self._clock()
        future: Future[Catalog | Availability] | None = None
        mine = False
        with self._lock:
            generation = self._generation
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            if cacheable:
                if key in self._cache:
                    return self._cache[key][1]
                future = self._in_flight.get(key)
                if future is None:
                    future = self._in_flight[key] = Future()
                    mine = True
        if future is not None and not mine:
            remaining = max(0.0, wait_budget - max(0.0, self._clock() - now))
            try:
                return future.result(remaining)
            except FutureTimeout:
                return Availability("unverified", _FAILURES["timeout"])
        try:
            try:
                result = self._discover(request, discovery_timeout)
            except (TimeoutError, subprocess.TimeoutExpired):
                result = Availability("unverified", _FAILURES["timeout"], "timeout")
            except _DiscoveryError as exc:
                name = "unreachable" if str(exc) == "connection_refused" else str(exc)
                if name not in _FAILURES:
                    name = "failed"
                result = Availability("unverified", _FAILURES[name], name)
            except Exception:  # Discovery must not break provisioning, nor echo secrets from errors.
                result = Availability("unverified", _FAILURES["failed"])
            if cacheable:
                with self._lock:
                    if self._in_flight.get(key) is future:
                        del self._in_flight[key]
                    if generation == self._generation:
                        if len(self._cache) >= 128:
                            self._cache.pop(next(iter(self._cache)))
                        self._cache[key] = (self._clock() + self._ttl, result)
            if future is not None:
                future.set_result(result)
            return result
        except BaseException as exc:
            if cacheable:
                with self._lock:
                    if self._in_flight.get(key) is future:
                        del self._in_flight[key]
            if future is not None and not future.done():
                future.set_exception(exc)
            raise


def _report_ids(models: Iterable[str]) -> list[str]:
    return sorted(model for model in models if len(model) <= 128 and _MODEL_ID.fullmatch(model))[:64]


def reportable_models(signed_in: list[str]) -> dict[str, list[str]] | None:
    """A machine-level snapshot for an org entitlement refresh.

    None leaves the previous report alone when the result is inconclusive.
    An empty snapshot requires a complete, empty answer from every probe.
    """
    from brindle import config, provider_homes, providers, providers_install
    from brindle.native import local_models, runtime
    from brindle.pro import team_policy

    requests = {
        name: Request(name, env={**os.environ, **provider_homes.launch_env(name)}, cwd=str(Path.home()))
        for name in ("codex", "antigravity", "opencode")
        if name in signed_in and not providers_install.turned_off(name)
    }
    requests["ollama"] = Request("native", base_url="http://127.0.0.1:11434", env=os.environ)
    legacy_ollama = bool(providers.which_cli("ollama"))

    # Claude's model listing is used in the context of an individual launch.
    report = {}
    empty_snapshot = True
    servers: list[Catalog | None] = []
    for name, request in requests.items():
        try:
            catalog = _isolated_discovery(request, PROVISIONING_TIMEOUT)
        except Exception as exc:  # A provider's catalog must never break entitlement refresh.
            # A conventional port that refused the connection and has no CLI is optional. A saved
            # address is still checked separately and can make the result inconclusive.
            if (name == "ollama" and not legacy_ollama and isinstance(exc, _DiscoveryError)
                    and exc.args == ("connection_refused",)):
                continue
            empty_snapshot = False
            continue
        if name == "ollama":
            servers.append(catalog)
        ids = _report_ids(catalog.models)
        if ids and (name != "ollama" or legacy_ollama):
            report[name] = ids
        if not catalog.complete or catalog.models:
            empty_snapshot = False
    try:
        for server in local_models.saved_servers(include_unreadable=True):
            # Entitlement refresh cannot load managed policy here.
            if server.base_url and team_policy.native_kind("openai", server.base_url) != team_policy.OWN_SERVER:
                continue
            servers.append(Catalog(frozenset(server.models), "compatible", complete=server.complete)
                           if server.base_url and server.problem is None else None)
    except Exception:  # Saved server settings or discovery may be unreadable.
        servers.append(None)

    downloaded = []
    own_file_id = None
    if runtime.supported():
        downloaded = [name for name in runtime.MODELS if runtime.model_path(name) is not None]
        try:
            weights, _ = runtime._custom_file(config.user_settings().get("local_runtime_model_path"),
                                              "local_runtime_model_path")
            if weights is not None:
                own_file_id = runtime.model_file_id(weights)
        except (ValueError, OSError, NotImplementedError):
            empty_snapshot = False

    local = local_report(downloaded, own_file_id, servers)
    if local is not None:
        report.update(local)
    return report if report or (empty_snapshot and local is not None) else None


def local_report(downloaded: Iterable[str], own_file_id: str | None,
                 servers: Iterable[Catalog | None]) -> dict[str, list[str]] | None:
    """The ``brindle-local`` and ``local-server`` entries of the available_models
    report. ``downloaded``: brindle's catalog models whose files are verified;
    ``own_file_id``: the person's own GGUF's id (runtime.model_file_id), if known;
    ``servers``: each own server's catalog (Ollama on 11434 and saved own
    servers), None for one that couldn't be listed. None when inconclusive."""
    report = {}
    installed = sorted(downloaded)
    if own_file_id is not None:
        installed.append(own_file_id)
    if installed:
        report["brindle-local"] = installed

    models: set[str] = set()
    complete = True
    for catalog in servers:
        if catalog is None:
            complete = False
        else:
            models.update(catalog.models)
            complete &= catalog.complete
    ids = _report_ids(models)
    if ids:
        report["local-server"] = ids
    return report if report or (complete and not models) else None


def provisioning_context(provider: str, cwd: str, env: Mapping[str, str]) -> str:
    """Reuse routing/preflight discovery when only launch bookkeeping changes.

    HTTP catalogs don't use cwd. CLI catalogs can load project settings, so
    include their ordered contents from the cwd ancestry, rather than absolute
    worktree names. Credentials and account revisions remain in the cache key.
    Custom CLI binaries may interpret cwd arbitrarily: retain it for those.
    CLI results are advisory even when no local login revision is available.
    """
    if provider == "native":
        return "native-http"
    if env.get("BRINDLE_CODEX_BIN") or env.get("BRINDLE_AGY_BIN") or env.get("BRINDLE_CLAUDE_BIN"):
        return os.path.abspath(cwd)
    settings = {"codex": (".codex/config.toml",),
                "claude": (".claude/settings.json", ".claude/settings.local.json")}.get(
                    provider, (".gemini/settings.json",))
    digest = hashlib.sha256()
    from brindle import providers_install

    if provider in providers_install.UPDATE_PROVIDERS:
        # Worker launchers in other processes also need a new cache key when
        # the daemon selects the verified install.
        digest.update(json.dumps(providers_install.selected(provider)).encode())
    path = Path(cwd).absolute()
    for parent in (*reversed(path.parents), path):
        for name in settings:
            try:
                content = (parent / name).read_bytes()
            except FileNotFoundError:
                continue
            except OSError:
                return str(path)  # unreadable settings cannot establish equivalence
            digest.update(json.dumps([name, hashlib.sha256(content).hexdigest()]).encode())
    return digest.hexdigest()


def _selected(model: str, catalog: Catalog) -> Availability:
    names = {model}
    if catalog.source == "ollama" and ":" not in model.rsplit("/", 1)[-1]:
        names.add(model + ":latest")
    if catalog.source == "codex" and names & catalog.models:
        if names & catalog.availability_notices:
            return Availability("unverified", "Codex lists the selected model with an availability notice; "
                                "check its model picker and account guidance before provisioning. "
                                "The notice does not verify generation access or quota.")
        return Availability("unverified", "Codex lists the selected model, but may be using a bundled or cached "
                            "catalog. Check its model picker and configured account before provisioning; "
                            "generation access and quota are not verified.")
    if names & catalog.models:
        return Availability("available", "The selected model is listed by the configured provider. "
                            "Generation access, quota and tool support are not verified.")
    if catalog.complete and catalog.authoritative:
        action = ("Pull the selected model on that Ollama server or choose an installed model."
                  if catalog.source == "ollama" else
                  "Choose a listed model or check the configured account and exact model ID.")
        return Availability("unavailable", "The selected model is absent from the provider's complete catalog. " + action)
    return Availability("unverified", "The selected model was not found in an advisory or partial catalog; "
                        "verify its exact ID or alias with the configured provider.")


def _kill_group(proc: subprocess.Popen, end_job: Callable[[], None] | None = None) -> None:
    # Kill the group even if its leader exited: a CLI's login helper can keep
    # pipes open. Only processes in our newly created session (on Windows, our
    # job) are targeted. Without a job there (it couldn't be made), the helper
    # is still suspended and has started nothing.
    from brindle import pidctl     # not at the top: this file also runs as a script (--discover)

    try:
        (end_job or (lambda: pidctl.kill_tree(proc.pid)))()
    except ProcessLookupError:
        pass
    proc.wait(timeout=1)


def _read_by_selector(proc: subprocess.Popen, deadline: float) -> bytearray:
    """All the helper prints, at most MAX_BYTES, by ``deadline``."""
    chunks = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                return chunks
            chunks.extend(chunk)
            if len(chunks) > MAX_BYTES:
                raise _DiscoveryError("failed")


def _read_by_thread(proc: subprocess.Popen, deadline: float) -> bytearray:
    """``_read_by_selector`` for Windows, whose select waits on sockets only.

    The reading thread takes the pipe over and closes it itself: closing it
    from here during a read would block until the read ended, past any
    deadline. Ending the helper's processes is what ends the read."""
    pipe, proc.stdout = proc.stdout, None
    chunks, done = bytearray(), threading.Event()

    def drain() -> None:
        try:
            with pipe:
                while len(chunks) <= MAX_BYTES and (chunk := os.read(pipe.fileno(), 65536)):
                    chunks.extend(chunk)
        finally:
            done.set()

    threading.Thread(target=drain, name="brindle-model-discovery", daemon=True).start()
    if not done.wait(max(0.0, deadline - time.monotonic())):
        raise TimeoutError
    if len(chunks) > MAX_BYTES:
        raise _DiscoveryError("failed")
    return chunks


def _isolated_discovery(request: Request, timeout: float) -> Catalog:
    from brindle import pidctl, spawn

    if request.provider == "antigravity":
        return _antigravity_catalog(request)
    if sys.platform not in ("darwin", "linux", "win32"):
        raise _DiscoveryError("platform")
    payload = json.dumps({"provider": request.provider, "base_url": request.base_url,
                          "api": request.api, "api_key_env": request.api_key_env,
                          "setting_sources": request.setting_sources,
                          "timeout": timeout}).encode()
    # A small stdin payload, never secrets in argv. The helper inherits exactly
    # the worker env, including HOME, PATH and credential exclusions.
    if len(payload) > 4096:
        raise _DiscoveryError("failed")
    deadline = time.monotonic() + spawn.left(timeout)     # never past the request's own
    try:     # the budget covers any wait for room: no helper starts after it is spent
        # brindle.entry runs _worker; from the macOS app through its launcher,
        # never a quarantined or half-replaced copy of the app.
        from brindle.providers import own_invocation

        proc = spawn.start([*own_invocation(), "_discover-models"], write=False,
                           until=deadline, env=dict(request.env), cwd=request.cwd, stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                           creationflags=pidctl.CREATE_SUSPENDED if pidctl.WINDOWS else 0)
    except spawn.Busy:
        raise TimeoutError from None
    end_job = None
    with proc:
        try:
            if pidctl.WINDOWS:     # no sessions there: a job holds the tree, before the helper runs
                end_job = pidctl.windows_job(proc.pid)
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            chunks = (_read_by_thread if pidctl.WINDOWS else _read_by_selector)(proc, deadline)
            proc.wait(timeout=max(0.001, deadline - time.monotonic()))
            data = json.loads(chunks)
            if "error" in data:
                raise _DiscoveryError(data["error"])
            if proc.returncode != 0:
                raise _DiscoveryError("failed")
            return Catalog(frozenset(data["models"]), data["source"],
                           data["complete"], data["authoritative"],
                           frozenset(data.get("availability_notices", [])))
        finally:
            _kill_group(proc, end_job)


def _ids(data: object, field_name: str, id_name: str) -> set[str]:
    if not isinstance(data, dict) or not isinstance(data.get(field_name), list):
        raise _DiscoveryError("failed")
    names = set()
    for item in data[field_name]:
        if not isinstance(item, dict) or not isinstance(item.get(id_name), str) or not item[id_name]:
            raise _DiscoveryError("failed")
        names.add(item[id_name])
    return names


def _codex_catalog() -> Catalog:
    from brindle import spawn
    from brindle.providers import codex_binary

    # Protocol: https://developers.openai.com/codex/app-server#models
    # No thread/start, turn/start, login or auth commands. The outer helper
    # process owns the wall timeout and this child's process group.
    with spawn.start([codex_binary(), "app-server"], write=False, stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        total = 0

        def send(message):
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            proc.stdin.flush()

        def rpc(number, method, params):
            nonlocal total
            send({"id": number, "method": method, "params": params})
            while True:
                line = proc.stdout.readline(MAX_BYTES + 1)
                total += len(line)
                if not line or total > MAX_BYTES:
                    raise _DiscoveryError("failed")
                message = json.loads(line)
                if message.get("id") == number:
                    if "error" in message:
                        raise _DiscoveryError("failed")
                    return message["result"]

        try:
            rpc(1, "initialize", {"clientInfo": {"name": "brindle_model_discovery",
                                                "title": "brindle model discovery", "version": "1"}})
            send({"method": "initialized", "params": {}})
            models: set[str] = set()
            notices: set[str] = set()
            cursor = None
            seen = set()
            for page in range(MAX_PAGES):
                data = rpc(page + 2, "model/list", {"limit": 100, "includeHidden": True, "cursor": cursor})
                models.update(_ids(data, "data", "model"))
                # Current model/list exposes a message-only availabilityNux,
                # not a per-model entitlement decision. hidden/isDefault and
                # service tiers are picker/capability metadata, not access.
                # Preserve notices but never classify their free-form prose.
                notices.update(item["model"] for item in data["data"]
                               if item.get("availabilityNux") is not None)
                cursor = data.get("nextCursor")
                if cursor is None:
                    return Catalog(frozenset(models), "codex", availability_notices=frozenset(notices))
                if not isinstance(cursor, str) or not cursor or cursor in seen:
                    raise _DiscoveryError("failed")
                seen.add(cursor)
            return Catalog(frozenset(models), "codex", complete=False,
                           availability_notices=frozenset(notices))
        finally:
            proc.kill()
            proc.wait(timeout=1)


def _claude_catalog(request: Request) -> Catalog:
    from brindle import providers, spawn

    # Claude Code's Agent SDK initialize reply exposes its account-aware
    # model choices. Send no prompt and keep hooks and extensions disabled.
    init = {"type": "control_request", "request_id": "brindle-models", "request": {"subtype": "initialize"}}
    argv = [providers.claude_binary(), "--safe-mode", "-p", "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose", "--no-session-persistence", "--no-chrome",
            "--settings", '{"disableAllHooks":true}']
    if request.setting_sources:
        argv += ["--setting-sources", ",".join(request.setting_sources)]
    with spawn.start(argv, write=False, stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        proc.stdin.write((json.dumps(init) + "\n").encode())
        proc.stdin.close()
        output = proc.stdout.read(MAX_BYTES + 1)
        if len(output) > MAX_BYTES:
            proc.kill()
            raise _DiscoveryError("failed")
        if proc.wait() != 0:
            raise _DiscoveryError("failed")
    return _parse_claude_catalog(output, init["request_id"])


def _parse_claude_catalog(output: bytes, request_id: str) -> Catalog:
    for line in output.splitlines():
        message = json.loads(line)
        if message.get("type") != "control_response":
            continue
        response = message["response"]
        if response.get("request_id") != request_id or response.get("subtype") != "success":
            continue
        payload = response["response"]
        account = payload["account"]
        if account.get("apiProvider") == "firstParty" and all(
            account.get(field) in (None, "", "none") for field in ("subscriptionType", "tokenSource", "apiKeySource")
        ):
            raise _DiscoveryError("missing_key")
        _ids(payload, "models", "value")
        models = {item.get("resolvedModel") or item["value"] for item in payload["models"]}
        return Catalog(frozenset(models), "claude")
    raise _DiscoveryError("failed")


def _cli_models(binary: str) -> str:
    from brindle import spawn

    with spawn.start([binary, "models"], write=False, stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            output = proc.stdout.read(MAX_BYTES + 1)
            if len(output) > MAX_BYTES or proc.wait() != 0:
                raise _DiscoveryError("failed")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=1)
    return output.decode("utf-8")


def _antigravity_catalog(request: Request) -> Catalog:
    """The list the sign-in check already read. Never a run of its own (nor a wait for one):
    a discovery's budget is shorter than agy may take. That check runs in the home folder,
    so a project whose own agy settings differ gets no answer from it."""
    from brindle import providers

    home = provisioning_context("antigravity", str(Path.home()), request.env)
    if request.cwd and provisioning_context("antigravity", request.cwd, request.env) != home:
        raise _DiscoveryError("failed")
    with providers.no_sign_in_probes():
        models = providers.agy_account_models(request.env)
    if not models:
        raise _DiscoveryError("failed")
    return Catalog(models, "antigravity", complete=False)


def antigravity_model_problem(model: str | None, models: frozenset[str]) -> str | None:
    """For routing, a nonempty account catalog is evidence of which IDs agy accepts."""
    if model and model != "default" and models and model not in models:
        return f"Antigravity does not list {model} for this account"
    return None


def _opencode_catalog() -> Catalog:
    from brindle.opencode import binary

    # The command prints one provider/model ID per line.
    models = frozenset(line for line in _cli_models(binary()).splitlines()
                       if "/" in line and _MODEL_ID.fullmatch(line))
    if not models:
        raise _DiscoveryError("failed")
    return Catalog(models, "opencode")


def _parse_antigravity(output: str) -> Catalog:
    # Versions differ in presentation. JSON and explicit ID columns/lines are
    # accepted; unrecognized output is never treated as an empty catalog.
    try:
        data = json.loads(output)
    except ValueError:
        text = re.sub(r"\x1b\[[0-9;]*m", "", output)
        models = set(re.findall(
            r"(?m)^\s*(?:[│|*•-]\s*|(?:Model )?ID:\s*)?"
            r"([a-z][a-z0-9]*[-/][a-z0-9./:_-]+)(?=\s|$)", text))
        if not models:
            raise _DiscoveryError("failed")
        return Catalog(frozenset(models), "antigravity", complete=False)
    if isinstance(data, list):
        data = {"models": data}
    models = _ids(data, "models", "id")
    return Catalog(frozenset(models), "antigravity")


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a worker's credentials to a catalog-supplied location.
        return None


def _get_json(url: str, headers: Mapping[str, str], timeout: float) -> dict:
    try:
        loopback = ipaddress.ip_address(urllib.parse.urlsplit(url).hostname or "").is_loopback
    except ValueError:
        loopback = False
    # For literal loopback addresses, a refusal must come from the endpoint, not a proxy.
    handlers = [urllib.request.ProxyHandler({})] if loopback else []
    opener = urllib.request.build_opener(*handlers, _NoRedirects())
    try:
        with opener.open(urllib.request.Request(url, headers=dict(headers), method="GET"),
                         timeout=timeout) as response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise _DiscoveryError("auth" if exc.code in (401, 403) else "failed") from None
    except urllib.error.URLError as exc:
        if loopback and isinstance(exc.reason, ConnectionRefusedError):
            raise _DiscoveryError("connection_refused") from None
        raise _DiscoveryError("failed" if isinstance(exc.reason, ssl.SSLError) else "unreachable") from None
    if len(body) > MAX_BYTES:
        raise _DiscoveryError("failed")
    try:
        return json.loads(body)
    except ValueError:
        raise _DiscoveryError("failed") from None


def _native_catalog(request: Request, timeout: float, *, get=_get_json) -> Catalog:
    base = (request.base_url or "").rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment:
        raise _DiscoveryError("unsupported")
    if parsed.username or parsed.password:
        raise _DiscoveryError("unsupported")
    if parsed.scheme == "http" and parsed.hostname != "localhost":
        # Plain HTTP is only safe for local gateways. Check literal addresses
        # without DNS resolution, before constructing or sending credentials.
        try:
            loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise _DiscoveryError("unsupported")
    api = (request.api or "openai").lower()
    if api not in ("openai", "anthropic"):
        raise _DiscoveryError("unsupported")
    key = request.env.get(request.api_key_env) if request.api_key_env else None
    if request.api_key_env and not key:
        raise _DiscoveryError("missing_key")
    headers = {"Accept": "application/json"}
    if key:
        header = "x-api-key" if api == "anthropic" else "Authorization"
        headers[header] = key if api == "anthropic" else f"Bearer {key}"
    if api == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    if parsed.port == 11434 and parsed.path in ("", "/v1") and api == "openai":
        url = urllib.parse.urlunsplit(parsed._replace(path="/api/tags"))
        data = get(url, headers, timeout)
        return Catalog(frozenset(_ids(data, "models", "name")), "ollama", authoritative=True)
    # Match native.client.Endpoint's URL convention: OpenAI base includes its
    # API prefix; Anthropic bases may omit /v1.
    url = base + ("/v1/models" if api == "anthropic" and not base.endswith("/v1") else "/models")
    source: Source = "compatible"
    if api == "openai" and parsed.hostname == "api.openai.com" and parsed.path == "/v1":
        source = "openai"
    elif api == "anthropic" and parsed.hostname == "api.anthropic.com" and parsed.path in ("", "/v1"):
        source = "anthropic"
    models: set[str] = set()
    cursor = None
    seen = set()
    for _ in range(MAX_PAGES):
        page_url = url + ("?" + urllib.parse.urlencode({"after_id": cursor}) if cursor else "")
        data = get(page_url, headers, timeout)
        models.update(_ids(data, "data", "id"))
        if "has_more" in data and not isinstance(data["has_more"], bool):
            raise _DiscoveryError("failed")
        if data.get("has_more") is not True:
            # Unknown pagination schemes cannot justify a negative result.
            complete = not any(data.get(k) for k in ("next", "nextCursor", "next_page_token"))
            return Catalog(frozenset(models), source, complete, source in ("openai", "anthropic"))
        cursor = data.get("last_id")
        if api != "anthropic" or not isinstance(cursor, str) or not cursor or cursor in seen:
            return Catalog(frozenset(models), source, complete=False)
        seen.add(cursor)
    return Catalog(frozenset(models), source, complete=False)


def _worker() -> None:
    try:
        args = json.loads(sys.stdin.buffer.read(4097))
        request = Request(args["provider"], args["base_url"], args["api"], args["api_key_env"], dict(os.environ),
                          setting_sources=tuple(args.get("setting_sources", ())))
        if request.provider == "claude":
            catalog = _claude_catalog(request)
        elif request.provider == "codex":
            catalog = _codex_catalog()
        elif request.provider == "opencode":
            catalog = _opencode_catalog()
        elif request.provider == "native":
            catalog = _native_catalog(request, args["timeout"])
        else:
            raise _DiscoveryError("unsupported")
        output = {"models": sorted(catalog.models), "source": catalog.source,
                  "complete": catalog.complete, "authoritative": catalog.authoritative,
                  "availability_notices": sorted(catalog.availability_notices)}
    except _DiscoveryError as exc:
        output = {"error": str(exc) if str(exc) in _FAILURES else "failed"}
    except Exception:
        output = {"error": "failed"}
    print(json.dumps(output))
