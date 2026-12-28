"""Local models for the desktop app: plain functions its daemon routes call.

Two separate things live here:

- a model server the person runs (Ollama, LM Studio, llama.cpp or another URL):
  find it, check it, try a tool call, save it as the person's own native
  profile with a routing preference per task size, and undo that;
- brindle's managed llama.cpp runtime: its status, setup in the background,
  the Light routing pick, and removal as a plan the person confirms.

Only the person's own settings choose a server, a file or a flag: a repo's
config is never read for them. ``repo_root`` is taken only to judge the org's
policy there. No key is ever sent to a server found or typed here.

A refusal is a ``ServiceError`` with a stable ``code``; what a call found out
(a server that doesn't answer, a model that makes no tool call) is its result.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import threading
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from brindle import agents, airgap, config, filelock, local_setup, model_availability, profiles, worker_models
from brindle.native import client, manage, route, runtime, serve
from brindle.pro import team_policy
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

SERVER_LOOK = 5.0           # seconds to wait on a server's model list
TOOL_TEST_SECONDS = 180.0   # a large model may have to load before it answers
PICKS = (runtime.PICK_ID, runtime.SMALL_PICK_ID)

# The discovery New session's list uses (native.leads), but never a kept answer:
# the person may have started the server a moment ago.
_CHECKER = model_availability.ModelAvailabilityChecker(ttl=0, timeout=SERVER_LOOK)


# -- a server the person runs ------------------------------------------------------


@dataclass(frozen=True)
class LocalServer:
    name: str
    base_url: str
    models: tuple[str, ...] = ()
    problem: str | None = None      # why its models couldn't be listed; it may still be running


def _server_url(url: str, confirmed: bool) -> tuple[str, str]:
    """(base URL, host) of the server at ``url``, ``/v1`` added when it names no
    path. Refuses a server that isn't on this machine until ``confirmed``, and
    never repeats a URL that may hold a password."""
    text = url.strip().rstrip("/")
    if "://" not in text:
        text = f"http://{text}"
    try:
        parsed = urlsplit(text)
        host, port = (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        host, port = "", None
    if (not host or not text.isprintable() or " " in text or parsed.scheme not in ("http", "https")
            or "@" in parsed.netloc or "?" in text or "#" in text):
        raise ServiceError("invalid_url", "Enter the server's address, such as http://127.0.0.1:8080, "
                                          "without a user name, password or query.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc += f":{port}"
    base = f"{parsed.scheme}://{netloc}{parsed.path or '/v1'}"
    if serve.is_llama(base):
        raise ServiceError("managed_server", "That address is brindle's own local runtime. Set it up as such.", 409)
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        if parsed.scheme != "https":
            raise ServiceError("insecure_server", f"{host} isn't this machine, so brindle needs an https address for it.")
        if not confirmed:
            raise ServiceError("confirm_server", f"{host} isn't this machine. Tasks routed to it send your code there.",
                               409, host=host)
        try:
            airgap.guard(base, "model server check")
        except airgap.AirGapError as e:
            raise ServiceError("airgap", str(e), 403) from None
    return base, host


def _look(name: str, base_url: str) -> LocalServer:
    asked = profiles.Profile(name="", description="", provider="native", prompt="", api="openai", base_url=base_url)
    found = _CHECKER._catalog(asked, dict(os.environ), None, None, None, None)
    if isinstance(found, model_availability.Catalog):
        return LocalServer(name, base_url, tuple(sorted(found.models)))
    return LocalServer(name, base_url, problem=found.explanation)


def find_servers() -> list[LocalServer]:
    """What answers on this machine at the usual ports of Ollama, LM Studio and
    llama.cpp: all three, each with its models or why they couldn't be listed."""
    places = [(name, f"http://127.0.0.1:{port}/v1") for port, name in route.LOCAL_PORTS.items()]
    with ThreadPoolExecutor(len(places)) as pool:
        return list(pool.map(lambda place: _look(*place), places))


def check_server(url: str, *, confirmed: bool = False) -> LocalServer:
    """The models of the server at ``url``. ``confirmed``: the person agreed to
    use a server that isn't this machine."""
    base, host = _server_url(url, confirmed)
    return _look(route.LOCAL_PORTS.get(urlsplit(base).port or 0, host), base)


@dataclass(frozen=True)
class ToolTest:
    ok: bool
    code: str = ""          # no_tool_call | key_required | memory | failed
    reason: str = ""


_ADD = client.ToolSpec("add_numbers", "Add two whole numbers and return the sum.", {
    "type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]})


def try_tool_call(url: str, model: str, *, confirmed: bool = False) -> ToolTest:
    """Whether ``model`` calls a tool when asked to, through the client a worker
    uses. Without that it can't do a task."""
    base, _ = _server_url(url, confirmed)
    endpoint = client.Endpoint(base, model, max_tokens=2048, retries=0, timeout=TOOL_TEST_SECONDS)
    ask = "Call the add_numbers tool with a=2 and b=3. Don't answer in text."
    try:
        reply = client.Client(endpoint).complete(None, [{"role": "user", "content": ask}], [_ADD])
    except client.CredentialError:
        return ToolTest(False, "key_required", "This server asks for a key. brindle doesn't send one from here.")
    except client.LocalMemoryError:
        return ToolTest(False, "memory", f"{model} doesn't fit in the memory that is free now.")
    except client.ClientError as e:
        said = f" (HTTP {e.status})" if e.status is not None else ""
        return ToolTest(False, "failed", f"The model didn't answer{said}.")
    except Exception as e:  # noqa: BLE001 - not HTTP, or JSON of another shape: whatever listens there isn't usable
        log.info("local model tool test failed: %s", type(e).__name__)
        return ToolTest(False, "failed", "This server's answer isn't one brindle can read.")
    # Small models often write a number as a string, which a worker's tools take too.
    if any(call.name == _ADD.name and not call.parse_error
           and [str(call.arguments.get(k)) for k in ("a", "b")] == ["2", "3"] for call in reply.tool_calls):
        return ToolTest(True)
    return ToolTest(False, "no_tool_call", f"{model} answered without a correct tool call, so it can't do tasks.")


# -- saving it ---------------------------------------------------------------------


@dataclass(frozen=True)
class SavedModel:
    profile: str
    base_url: str
    model: str
    sizes: tuple[str, ...]      # the task sizes that prefer it


_PREFIX = "dev.local-"
_SAVE = threading.Lock()


_DESCRIPTION = "Implements a small task on a local model (saved in Settings)"
_MARK = re.compile(r"^# Saved by brindle, unedited: ([0-9a-f]{64})\n", re.M)


def _profile(base_url: str, model: str) -> tuple[str, str]:
    """The name and text of the profile for ``model``. A comment in it holds the rest's
    hash: a file is brindle's to change or delete only while that matches, whatever
    version wrote it. Once edited, it's the person's."""
    slug = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")[:40]
    name = f"{_PREFIX}{slug}-" + agents.revision(f"{base_url}\n{model}")[:8]
    rest = (f"name: {name}\ndescription: {_DESCRIPTION}\n"
            f"extends: dev.qwen3-coder\napi: openai\nbase_url: {base_url}\nmodel: {model}\n---\n")
    mark = agents.revision("---\n" + rest)
    return name, f"---\n# Saved by brindle, unedited: {mark}\n{rest}"


def _path(name: str) -> Path:
    return config.user_profiles_dir() / f"{name}.md"


def _saved(name: object) -> tuple[profiles.Profile, str] | None:
    """The profile ``name`` and its text, if it was saved here and not edited since."""
    if not isinstance(name, str) or not name.startswith(_PREFIX) or not profiles.PROFILE_NAME.fullmatch(name):
        return None
    try:
        text = _path(name).read_text(encoding="utf-8")
        found = profiles._parse(text, name)
    except (OSError, ValueError, profiles.ProfileError):
        return None
    mark = _MARK.search(text)
    unedited = mark is not None and mark[1] == agents.revision(text[:mark.start()] + text[mark.end():])
    return (found, text) if unedited and found.name == name else None


@contextmanager
def _told() -> Iterator[None]:
    """Settings that can't be read or saved, as a ServiceError."""
    try:
        yield
    except ValueError as e:
        raise ServiceError("settings", str(e), 409) from None
    except OSError:
        raise ServiceError("settings", "Could not read or save your settings.", 409) from None


def _settings() -> dict:
    with _told():
        return config.user_settings()


def _update(key: str, change: Callable[[object], object]) -> None:
    """Change one of the person's settings. ``change`` may run more than once, each
    time on the newest value, so it must keep nothing from an earlier run."""
    with _told():
        config.update_user(key, change)


def _configured(user: dict, size: str, *, but: tuple[str, ...] = ()) -> bool:
    """Whether the person chose how ``size`` is routed: a rule, a list, or a pick not in ``but``."""
    routing, rules, pick = user.get("routing"), user.get("routing_rules"), user.get(f"routing_{size}")
    return bool((isinstance(routing, dict) and any(config.normalize_weight(key) == size for key in routing))
                or (isinstance(rules, dict) and rules.get(size)) or (pick and pick not in but))


def _sizes(name: str) -> tuple[str, ...]:
    rules = _settings().get("routing_rules")
    return tuple(size for size in config.WEIGHTS if rules.get(size) == {"always": name}) if isinstance(rules, dict) else ()


def saved_models() -> list[SavedModel]:
    """The models saved here, for the list and its undo."""
    _settings()     # refused whether or not there is a model to list
    names = sorted(path.stem for path in config.user_profiles_dir().glob(f"{_PREFIX}*.md"))
    return [SavedModel(name, saved[0].base_url or "", saved[0].model or "", _sizes(name))
            for name in names if (saved := _saved(name)) is not None]


def save_model(url: str, model: str, sizes: Iterable[str], *, repo_root: str | None = None,
               confirmed: bool = False) -> SavedModel:
    """Save ``model`` as the person's own native profile, and prefer it for ``sizes``
    (exactly those: saving again changes them). A size the person already routed
    some other way (a rule, a list or a pick) is refused: that is changed first.
    While the server is down, tasks go on to the usual models, as for any local one."""
    base, _ = _server_url(url, confirmed)
    sizes = tuple(dict.fromkeys(sizes))
    if unknown := [size for size in sizes if size not in config.WEIGHTS]:
        raise ServiceError("invalid", f"Unknown task size {unknown[0]!r}; use {', '.join(config.WEIGHTS)}")
    name, text = _profile(base, model)
    parsed = profiles._parse(text, name) if model.isprintable() else None
    if not model or parsed is None or (parsed.name, parsed.model, parsed.base_url) != (name, model, base):
        raise ServiceError("invalid_model", "This model's name can't be written to an agent file.")
    access = team_policy.access(repo_root)
    if not access.allows_profile(name, "native", model):
        raise ServiceError("policy", access.error or access.refusal("native")
                           or "Your organization's policy doesn't allow this model.", 403)
    if why := agents.protection(repo_root or "", name):
        raise ServiceError("profile_exists", why, 409)
    _settings()     # settings that can't be read fail here, before a file is made

    def prefer(rules):
        if rules is False and sizes:
            raise ServiceError("already_routed", "Your routing uses fixed lists. Choose this model in Agents.", 409)
        user = _settings()
        rules = dict(rules) if isinstance(rules, dict) else {}
        before = dict(rules)
        for size in config.WEIGHTS:
            rule = rules.get(size)
            if size in sizes:
                ours = isinstance(rule, dict) and set(rule) == {"always"} and (
                    rule["always"] == name or _saved(rule["always"]) is not None)
                if not ours and _configured(user, size):
                    raise ServiceError("already_routed", f"You already chose how {size} tasks are routed. "
                                                         "Change that first.", 409, size=size)
                rules[size] = {"always": name}
            elif rule == {"always": name}:
                del rules[size]
        return config.KEEP_SETTING if rules == before else rules or config.DROP_SETTING

    with _SAVE:
        path = _path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        created = False
        try:
            with open(path, "x", encoding="utf-8") as out:
                created = True
                out.write(text)
        except FileExistsError:
            if _saved(name) is None:
                raise ServiceError("profile_exists", f"You have an agent named {name} that brindle didn't write "
                                                     "or that was edited since. It was kept.", 409) from None
        except OSError:
            if created:
                path.unlink(missing_ok=True)
            raise
        try:
            _update("routing_rules", prefer)
            if set(_sizes(name)) != set(sizes):
                raise ServiceError("not_saved", "The routing choice couldn't be saved.", 409)
        except BaseException:
            with suppress(OSError, ServiceError):   # unknown routing: a profile it may name is kept
                if created and not _sizes(name):
                    path.unlink(missing_ok=True)
            raise
    return SavedModel(name, base, model, _sizes(name))


def forget_model(name: str, repo_root: str) -> None:
    """Undo :func:`save_model`: its routing preferences, then its profile. Refused,
    with nothing changed, once the person edited either or built an agent on it.
    ``repo_root``: the repo it is asked from, whose agents may build on it and
    whose governance log records it."""
    dropped: dict = {}      # what the last run of drop, the one that was saved, took out

    def drop(rules):
        nonlocal dropped
        dropped, kept = {}, rules
        if isinstance(rules, dict):
            dropped = {size: rule for size, rule in rules.items() if rule == {"always": name}}
            kept = {size: rule for size, rule in rules.items() if size not in dropped}
        # The name is unlike any other word, so any mention is a choice: a backup, a list, an agent's own model.
        if name in json.dumps({**_settings(), "routing_rules": kept}):
            raise ServiceError("still_routed", "Your settings still name this model. Change that in Agents first.", 409)
        return config.KEEP_SETTING if kept == rules else kept or config.DROP_SETTING

    def restore(rules):
        now = rules if isinstance(rules, dict) else {}
        return config.KEEP_SETTING if rules is False or not dropped else {**dropped, **now}

    with _SAVE:
        saved = _saved(name)
        if saved is None:
            raise ServiceError("not_saved_here", "brindle didn't save this model, or its agent file was edited since. "
                                                 "Remove it in Agents.", 409)
        with _told():
            child = agents._extended_by(repo_root, name)
        if child:
            raise ServiceError("extended", f"The agent {child} extends this one. Change or remove it first.", 409)
        _update("routing_rules", drop)
        if _sizes(name):
            raise ServiceError("not_saved", "The routing choice couldn't be removed.", 409)
        try:    # checks under the agent files' own lock that it is still this text
            agents.remove_definition(repo_root, name, expected_version=agents.revision(saved[1]))
        except (OSError, ValueError) as e:
            if _path(name).exists():
                _update("routing_rules", restore)
            raise ServiceError("conflict", str(e) if isinstance(e, ValueError)
                               else "The agent's file couldn't be removed.", 409) from None


# -- brindle's own runtime ---------------------------------------------------------


@dataclass(frozen=True)
class SetupJob:
    """One background setup, as it stands. ``total`` is None while the size is
    unknown or the phase isn't a download."""
    id: str
    model: str
    state: str = "running"      # running | done | failed
    phase: str = "prepare"      # runtime.Progress's
    file: str | None = None
    received: int = 0
    total: int | None = None
    code: str = ""              # local_setup.SetupResult's, or internal
    reason: str = ""


@dataclass(frozen=True)
class RuntimeStatus:
    """``offer``: what Set up would use, or None with ``refusal`` (code, reason).
    Files and routing are told either way, since cleanup needs no offer. None in
    a field below: it couldn't be read."""
    offer: Offer | None
    refusal: tuple[str, str] | None
    installed: bool | None      # the engine, and the offered model or the person's own files
    size: int | None            # bytes on disk
    removable: bool | None      # something of brindle's is there to remove
    running: bool | None        # the server brindle started
    routed: bool | None         # the person's Light pick is this runtime
    light_configured: bool | None   # they route Light some other way: that is changed in Agents
    overridden: bool | None     # this repo routes Light itself, so the pick has no effect here
    job: SetupJob | None


@dataclass(frozen=True)
class Offer:
    """What the person confirms before setup or routing. ``id`` changes with it."""
    id: str
    model: str
    custom: bool                # the person's own, unverified GGUF files
    size: int | None            # bytes: the download, or the custom files


_LOCK = threading.Lock()        # guards the two below
_job: SetupJob | None = None
_removal: tuple[str, manage.Removal] | None = None


def _offered(repo_root: str | None) -> tuple[worker_models.Model, runtime.Selection]:
    """The managed model for this machine and the person's files for it, once the
    platform, their settings and the org's policy allow it."""
    if not runtime.supported():
        raise ServiceError("unsupported", "The local runtime requires macOS on Apple Silicon.", 409)
    try:
        user = config.user_settings()
        spec = runtime.setup_model(local_setup.machine_memory_gb())
        choice = runtime.selection(spec.name) if spec else None
    except ValueError as e:
        raise ServiceError("settings", str(e), 409) from None
    except OSError:
        raise ServiceError("settings", "Could not read your runtime settings.", 409) from None
    if user.get("local_models") is False or user.get("local_runtime") is False:
        raise ServiceError("disabled", "The local runtime is turned off in your settings.", 409)
    if spec is None or choice is None:
        raise ServiceError("no_model", "No local model fits this machine's memory.", 409)
    pick = next(m for m in worker_models.CATALOG if m.how == worker_models.RUNTIME and m.model == spec.name)
    access = team_policy.access(repo_root)
    if not worker_models.allowed(access, pick, repo_root):
        raise ServiceError("policy", access.error or access.refusal(pick.provider)
                           or "Your organization's policy doesn't allow this model.", 403)
    return pick, choice


def _confirmed(repo_root: str | None, offer_id: str) -> tuple[worker_models.Model, runtime.Selection]:
    pick, choice = _offered(repo_root)
    if choice.alias != offer_id:
        raise ServiceError("changed", "The local model selection changed. Look at it again.", 409)
    return pick, choice


def runtime_status(repo_root: str | None = None) -> RuntimeStatus:
    offer = refusal = None
    try:
        pick, choice = _offered(repo_root)
        offer = Offer(choice.alias, pick.model or "", choice.unverified, choice.size)
    except ServiceError as e:
        refusal = (e.code, e.message)
    installed = size = removable = running = routed = configured = overridden = None
    with suppress(manage.RuntimeFilesError):
        found = manage.inventory()
        size, running = found.size, found.running
        model = any(found.models.values()) if offer is None else choice.weights or found.models.get(offer.model)
        installed = found.engine and bool(model)
        with suppress(OSError, ValueError, RuntimeError):
            removable = bool(manage._removable(found.files))
    with suppress(OSError, ValueError):
        user = config.user_settings()
        routed, configured = user.get("routing_light") in PICKS, _configured(user, "light", but=PICKS)
    with suppress(OSError, ValueError):
        paths = config.scope_paths(repo_root) if repo_root else {}
        overridden = any(_configured({**config._read_json(paths[scope]), "routing_light": None}, "light")  # picks are user-only
                         for scope in ("repo", "local") if scope in paths)
    return RuntimeStatus(offer, refusal, installed, size, removable, running, routed, configured, overridden, _job)


def setup_job() -> SetupJob | None:
    """The setup under way, or how the last one since the daemon started ended."""
    return _job


def _in_background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="local-runtime-setup", daemon=True).start()


def start_setup(repo_root: str | None, offer_id: str, *, on_change: Callable[[SetupJob], None] | None = None,
                background: Callable[[Callable[[], None]], None] = _in_background) -> SetupJob:
    """Download, verify and start the runtime the person confirmed (``Offer.id``),
    in the background. Routing isn't touched. A call while one runs gets that
    one. ``on_change`` gets the job at each step, on its thread."""
    global _job
    if _job is not None and _job.state == "running":
        return _job
    pick, choice = _confirmed(repo_root, offer_id)
    with _LOCK:
        if _job is not None and _job.state == "running":
            return _job
        _job = job = SetupJob(secrets.token_hex(8), pick.model or "")

    def update(**fields) -> None:
        global _job
        nonlocal job
        _job = job = replace(job, **fields)
        if on_change is not None:
            try:
                on_change(job)
            except Exception:  # noqa: BLE001 - a listener's failure must not stop the download
                log.exception("local runtime setup: progress wasn't delivered")

    def work() -> None:
        try:
            # None: only the person's own settings, never a repo's.
            result = local_setup.setup_runtime(None, say=lambda line: None, expected=choice, progress=lambda p: update(
                phase=p.phase, file=p.file, received=p.received, total=p.total))
        except Exception:  # noqa: BLE001 - every failure is the job's result
            log.exception("local runtime setup failed")
            update(state="failed", code="internal", reason="Setup stopped on an unexpected error.")
            return
        if result:
            update(state="done")
        else:
            update(state="failed", code=result.code, reason=result.reason)

    try:
        background(work)
    except BaseException:
        update(state="failed", code="internal", reason="Setup couldn't start.")
        raise
    return job


def turn_on_routing(repo_root: str | None, offer_id: str) -> None:
    """Send Light tasks to the runtime, once it serves what the person confirmed.
    Another Light choice of theirs is kept, and refused here."""
    pick, choice = _confirmed(repo_root, offer_id)

    def save(now):
        if _configured({**_settings(), "routing_light": now}, "light", but=PICKS):
            raise ServiceError("already_routed", "You already chose how light tasks are routed. "
                                                 "Change it in Agents.", 409)
        return pick.id

    try:
        # Shared, as setup and the picker hold it: removal can't start until the pick is saved.
        with filelock.locked(serve.llama_setup_lock(), shared=True, blocking=False):
            if not worker_models.ready(pick, []):
                raise ServiceError("not_ready", "The local model isn't running. Set it up first.", 409)
            # The probe takes a while: what was confirmed and allowed must still be.
            if _confirmed(repo_root, offer_id) != (pick, choice):
                raise ServiceError("changed", "The local model selection changed. Look at it again.", 409)
            _update("routing_light", save)
    except BlockingIOError:
        raise ServiceError("busy", "The local runtime is busy.", 409) from None
    if _settings().get("routing_light") != pick.id:
        raise ServiceError("not_saved", "The routing choice couldn't be saved.", 409)


def turn_off_routing() -> None:
    """Forget the runtime's Light pick, and only that. A running server stays up
    until brindle's own cleanup finds it unused."""
    _update("routing_light",lambda now: config.DROP_SETTING if now in PICKS else config.KEEP_SETTING)
    if _settings().get("routing_light") in PICKS:
        raise ServiceError("not_saved", "The routing choice couldn't be saved.", 409)


@dataclass(frozen=True)
class RemovalPlan:
    id: str
    size: int       # bytes
    files: int


def _refuse_during_setup() -> None:
    if _job is not None and _job.state == "running":
        raise ServiceError("busy", "The local runtime is being set up.", 409)


def plan_removal() -> RemovalPlan:
    """What removal would delete: brindle's verified downloads, never the person's
    own files. Hashes them, so it can take a while. Zero files: nothing to remove."""
    global _removal
    _refuse_during_setup()
    try:
        plan = manage.plan_removal()
    except manage.RuntimeFilesError as e:
        raise ServiceError(e.code, str(e), 409) from None
    shown = RemovalPlan(secrets.token_hex(8), plan.size, len(plan.files))
    with _LOCK:
        _removal = (shown.id, plan)
    return shown


def remove_downloads(plan_id: str) -> None:
    """Delete what the person confirmed. A plan works once: after any refusal, plan
    again. Code ``incomplete``: some files may be gone, so read the status again."""
    global _removal
    _refuse_during_setup()
    with _LOCK:
        if _removal is None or _removal[0] != plan_id:
            raise ServiceError("changed", "This removal is out of date. Look at it again.", 409)
        plan, _removal = _removal[1], None
    try:
        manage.apply_removal(plan)
    except manage.RuntimeFilesError as e:
        raise ServiceError(e.code, str(e), 409) from None
