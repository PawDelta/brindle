"""Local models for the desktop app: plain functions its daemon routes call.

Two separate things live here:

- a model server the person runs (Ollama, LM Studio, llama.cpp or another URL):
  find it, check it, try a tool call, save it as the person's own native
  profile with a routing preference per task size, and undo that; keep another
  server's address;
- brindle's managed llama.cpp runtime: its status and built-in models, setup or
  one model's download or the person's own file's identification in the
  background (and cancel), stopping one model's
  server, its settings, the routing pick per task size, and removal (all of it,
  or one model) as a plan the person confirms.
  Each model has its own server and each task size has its own routing pick.

Only the person's own settings choose a server, a file or a flag: a repo's
config is never read for them. ``repo_root`` is taken to judge the org's policy
there and to say what that repo overrides. No key is ever sent to a server found
or typed here.

A refusal is a ``ServiceError`` with a stable ``code``; what a call found out
(a server that doesn't answer, a model that makes no tool call) is its result.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from brindle import (
    agents, airgap, config, filelock, local_setup, model_availability, model_names, private_file, profiles, providers,
    spawn, tmux, worker_models,
)
from brindle.native import client, manage, route, runtime, serve
from brindle.pro import managed_models, team_policy
from brindle.service.errors import ServiceError
from brindle.service.routing import RoutingPolicy

log = logging.getLogger(__name__)

SERVER_LOOK = 5.0           # seconds to wait on a server's model list
TOOL_TEST_SECONDS = 180.0   # a large model may have to load before it answers
PICKS = tuple(pick.id for pick in worker_models.CATALOG if pick.how == worker_models.RUNTIME)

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
    code: str = ""                  # with problem: unreachable | unusable | key_required | airgap | unknown
    installed: bool | None = None   # find_servers only; None: can't be told
    complete: bool = True           # whether discovery returned the whole catalog
    blocked_by_org: bool = False


def _server_url(url: str, confirmed: bool) -> tuple[str, str]:
    """(base URL, host) of the server at ``url``, ``/v1`` added when it names no
    path. Refuses a server that isn't on this machine until ``confirmed``, and
    never repeats a URL that may hold a password."""
    text = url.strip().rstrip("/")
    if "://" not in text:
        text = f"http://{text}"
    try:
        parsed = urlsplit(text)
        host, port = serve.endpoint_hostname(text).lower(), parsed.port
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


# A discovery failure's name, as what a screen tells apart.
_PROBLEMS = {"unreachable": "unreachable", "timeout": "unreachable", "auth": "key_required", "failed": "unusable"}


def _look(name: str, base_url: str) -> LocalServer:
    asked = profiles.Profile(name="", description="", provider="native", prompt="", api="openai", base_url=base_url)
    found = _CHECKER._catalog(asked, dict(os.environ), None, None, None, None)
    if isinstance(found, model_availability.Catalog):
        return LocalServer(name, base_url, tuple(sorted(found.models)), complete=found.complete)
    return LocalServer(name, base_url, problem=found.explanation, code=_PROBLEMS.get(found.code, "unknown"))


def _server_refusal(access: team_policy.Access, base_url: str, kind: str) -> str | None:
    if access.error:
        return access.error
    if access.managed is not None:
        asked = profiles.Profile(name="local model", description="", provider="native", prompt="",
                                 api="openai", base_url=base_url)
        if why := managed_models.refusal(access.managed, asked):
            return why
    if not team_policy.kind_allowed(access.allowed_providers, kind):
        return access.native_denial(kind, None)
    return None


def offered_server(server: LocalServer, access: team_policy.Access) -> LocalServer:
    """Filter the Settings choices without changing discovery for inventory reporting."""
    kind = team_policy.native_kind("openai", server.base_url, access.managed_endpoint)
    if _server_refusal(access, server.base_url, kind):
        return replace(server, models=(), blocked_by_org=True)

    def offered(model: str) -> bool:
        name, _ = _profile(server.base_url, model)
        asked = profiles.Profile(name=name, description="", provider="native", prompt="",
                                 api="openai", base_url=server.base_url, model=model)
        effective, effective_kind = team_policy.effective_native(asked, access.managed)
        return effective.model == model and access.allows_native(name, effective_kind, model)

    return replace(server, models=tuple(model for model in server.models if offered(model)), blocked_by_org=False)


def _places(name: str) -> list[Path]:
    """Where the runtime's installer puts it on this platform, apart from PATH."""
    home, local = Path.home(), os.environ.get("LOCALAPPDATA")
    if sys.platform == "win32":
        if not local:
            raise OSError("LOCALAPPDATA isn't set")
        return {"Ollama": [Path(local, "Programs", "Ollama", "ollama.exe")],
                "LM Studio": [Path(local, "Programs", "LM Studio", "LM Studio.exe"),
                              home / ".lmstudio" / "bin" / "lms.exe"]}.get(name, [])
    brewed = [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    apps = [Path("/Applications"), home / "Applications"] if sys.platform == "darwin" else []
    return {"Ollama": [*(folder / "Ollama.app" for folder in apps), *(folder / "ollama" for folder in brewed)],
            "LM Studio": [*(folder / "LM Studio.app" for folder in apps), home / ".lmstudio" / "bin" / "lms"],
            "llama.cpp": [folder / "llama-server" for folder in brewed]}[name]


def _installed(name: str) -> bool | None:
    """Whether this runtime is on this machine. False only where its installer
    has a fixed place and it isn't there. None: it can't be told, as for a
    llama.cpp someone built, or LM Studio's AppImage."""
    command = {"Ollama": "ollama", "LM Studio": "lms", "llama.cpp": "llama-server"}[name]
    if providers.which_cli(command):
        return True
    try:
        for place in _places(name):
            try:
                os.stat(place)
                return True
            except (FileNotFoundError, NotADirectoryError):
                continue
    except (OSError, RuntimeError):     # RuntimeError: no home folder
        return None
    fixed = name == "Ollama" or (name == "LM Studio" and sys.platform in ("darwin", "win32"))
    return False if fixed else None


def find_servers(repo_root: str | None = None) -> list[LocalServer]:
    """What answers on this machine at the usual ports of Ollama, LM Studio and
    llama.cpp: all three, each with its models or why they couldn't be listed,
    and whether it is installed."""
    places = [(name, f"http://127.0.0.1:{port}/v1") for port, name in route.LOCAL_PORTS.items()]

    def look(place: tuple[str, str]) -> LocalServer:
        found = _look(*place)
        return replace(found, installed=True if found.problem is None else _installed(found.name))

    access = team_policy.access(repo_root)
    with ThreadPoolExecutor(len(places)) as pool:
        return [offered_server(server, access) for server in pool.map(look, places)]


def check_server(url: str, *, confirmed: bool = False, repo_root: str | None = None) -> LocalServer:
    """The models of the server at ``url``. ``confirmed``: the person agreed to
    use a server that isn't this machine."""
    base, host = _server_url(url, confirmed)
    return offered_server(_look(route.LOCAL_PORTS.get(urlsplit(base).port or 0, host), base),
                          team_policy.access(repo_root))


@dataclass(frozen=True)
class ToolTest:
    ok: bool
    code: str = ""          # no_tool_call | key_required | memory | failed
    reason: str = ""


_ADD = client.ToolSpec("add_numbers", "Add two whole numbers and return the sum.", {
    "type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]})


def try_tool_call(url: str, model: str, *, confirmed: bool = False, repo_root: str | None = None) -> ToolTest:
    """Whether ``model`` calls a tool when asked to, through the client a worker
    uses. Without that it can't do a task."""
    base, _ = _server_url(url, confirmed)
    gate = RoutingPolicy.load(repo_root or "", user_library=True)
    access = gate.access
    name, _ = _profile(base, model)
    saved = _saved(name)
    asked = profiles.Profile(name=name, description="", provider="native", prompt="",
                             api="openai", base_url=base, model=model)
    if saved is not None and (saved[0].base_url, saved[0].model) == (base, model):
        with _told():
            try:
                asked = replace(_saved_launch_profile(gate, name, saved[1]), api="openai", base_url=base, model=model)
            except (KeyError, profiles.ProfileError) as e:
                raise ServiceError("policy", str(e), 403) from None
    if gate.managed is not None:
        if why := managed_models.refusal(gate.managed, asked):
            raise ServiceError("policy", why, 403)
    effective, kind = team_policy.effective_native(asked, gate.managed)
    if effective.model != model:
        raise ServiceError("policy", f"You asked to test {model!r}, but your organization's gateway uses "
                                     f"{effective.model!r} for that request.", 403)
    assert effective.base_url is not None
    if not access.allows_native(asked.name, kind, effective.model):
        raise ServiceError("policy", access.native_denial(kind, effective.model), 403)
    endpoint = client.Endpoint(effective.base_url, model, max_tokens=2048, retries=0, timeout=TOOL_TEST_SECONDS)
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
    context_tokens: int | None = None   # None: the agent's usual context size
    refused: str | None = field(default=None, compare=False)  # policy isn't part of the saved state


_PREFIX = "dev.local-"
_SAVE = threading.Lock()


_DESCRIPTION = "Implements a small task on a local model (saved in Settings)"
_MARK = re.compile(r"^# Saved by brindle, unedited: ([0-9a-f]{64})\n", re.M)


def _profile(base_url: str, model: str, context_tokens: int | None = None) -> tuple[str, str]:
    """The name and text of the profile for ``model``. A comment in it holds the rest's
    hash: a file is brindle's to change or delete only while that matches, whatever
    version wrote it. Once edited, it's the person's."""
    slug = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")[:40]
    name = f"{_PREFIX}{slug}-" + agents.revision(f"{base_url}\n{model}")[:8]
    rest = (f"name: {name}\ndescription: {_DESCRIPTION}\n"
            f"extends: dev.qwen3-coder\napi: openai\nbase_url: {base_url}\nmodel: {model}\n"
            + (f"context_tokens: {context_tokens}\n" if context_tokens else "") + "---\n")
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


def _changed(what: str) -> ServiceError:
    return ServiceError("changed", f"{what} changed elsewhere, so nothing was saved. Open it again before saving.", 409)


def _sizes(name: str) -> tuple[str, ...]:
    rules = _settings().get("routing_rules")
    return tuple(size for size in config.WEIGHTS if rules.get(size) == {"always": name}) if isinstance(rules, dict) else ()


def saved_models(repo_root: str | None = None) -> list[SavedModel]:
    return _saved_models(RoutingPolicy.load(repo_root or "", user_library=True))


def _saved_launch_profile(gate: RoutingPolicy, name: str, text: str) -> profiles.Profile:
    sources = profiles.load_sources(name, None, text=text)
    return profiles.launch_profile(sources, gate.repo_root)


def _saved_refusal(gate: RoutingPolicy, name: str, text: str) -> str | None:
    with _told():
        try:
            return gate.refusal(_saved_launch_profile(gate, name, text))
        except (KeyError, profiles.ProfileError) as e:
            return str(e)


def _saved_models(gate: RoutingPolicy | None = None) -> list[SavedModel]:
    """All saved profiles, including those hidden by policy, for cleanup."""
    _settings()     # refused whether or not there is a model to list
    names = sorted(path.stem for path in config.user_profiles_dir().glob(f"{_PREFIX}*.md"))
    return [SavedModel(name, saved[0].base_url or "", saved[0].model or "", _sizes(name), saved[0].context_tokens,
                       refused=_saved_refusal(gate, name, saved[1]) if gate else None)
            for name in names if (saved := _saved(name)) is not None]


def save_model(url: str, model: str, sizes: Iterable[str], *, repo_root: str | None = None,
               confirmed: bool = False, context_tokens: int | None = None,
               expected: Iterable[SavedModel] | None = None) -> SavedModel:
    """Save ``model`` as the person's own native profile, and prefer it for ``sizes``
    (exactly those: saving again changes them). A size the person already routed
    some other way (a rule, a list or a pick) is refused: that is changed first.
    ``context_tokens``: the model's context less room for its reply; None keeps
    what was saved, or the agent's usual size. While the server is down, tasks go
    on to the usual models, as for any local one.
    ``expected``: the saved models the person was looking at. Refused as changed
    if this model, or which one has a size this save gives or takes away, is no
    longer as listed there."""
    base, _ = _server_url(url, confirmed)
    sizes = tuple(dict.fromkeys(sizes))
    if unknown := [size for size in sizes if size not in config.WEIGHTS]:
        raise ServiceError("invalid", f"Unknown task size {unknown[0]!r}; use {', '.join(config.WEIGHTS)}")
    if context_tokens is not None and (type(context_tokens) is not int or context_tokens < 1):
        raise ServiceError("invalid", "The context size must be a positive whole number of tokens.")
    name, text = _profile(base, model, context_tokens)
    parsed = profiles._parse(text, name) if model.isprintable() else None
    if not model or parsed is None or (parsed.name, parsed.model, parsed.base_url) != (name, model, base):
        raise ServiceError("invalid_model", "This model's name can't be written to an agent file.")
    refusal = _saved_refusal(RoutingPolicy.load(repo_root or "", user_library=True), name, text)

    def gives_back(rules: object = None) -> None:
        """A refused model may only give tasks back: nothing new is chosen for it.
        ``rules``: the routing rules the save changes, read under the config's
        writer lock, to check that each size asked for is still this model's."""
        current = _saved(name)
        if refusal is None:
            return
        if current is None or context_tokens not in (None, current[0].context_tokens) or (
                rules is not None and not all(isinstance(rules, dict) and rules.get(size) == {"always": name}
                                              for size in sizes)):
            raise ServiceError("policy", refusal, 403)

    gives_back()
    if why := agents.protection(repo_root or "", name):
        raise ServiceError("profile_exists", why, 409)
    _settings()     # settings that can't be read fail here, before a file is made
    seen = None if expected is None else {saved.profile: saved for saved in expected}

    def prefer(rules):
        gives_back(rules if rules is not None else {})
        if rules is False and sizes:
            raise ServiceError("already_routed", "Your routing uses fixed lists. Choose this model in Agents.", 409)
        user = _settings()
        rules = dict(rules) if isinstance(rules, dict) else {}
        before = dict(rules)
        for size in config.WEIGHTS:
            rule = rules.get(size)
            always = rule["always"] if isinstance(rule, dict) and set(rule) == {"always"} else None
            ours = always == name or _saved(always) is not None
            if seen is not None:
                shown = {profile for profile, saved in seen.items() if size in saved.sizes}
                # A rule left behind by a deleted file wasn't listed, so it isn't a change.
                now = {always} if ours and not (created and always == name) else set()
                if (size in sizes or name in shown | now) and shown != now:
                    raise _changed("This model or a task you chose")
            if size in sizes:
                if not ours and _configured(user, size):
                    raise ServiceError("already_routed", f"You already chose how {size} tasks are routed. "
                                                         "Change that first.", 409, size=size)
                rules[size] = {"always": name}
            elif rule == {"always": name}:
                del rules[size]
        return config.KEEP_SETTING if rules == before else rules or config.DROP_SETTING

    with _SAVE:
        gives_back()    # again, now no other save can change it
        path = _path(name)
        if seen is not None:
            was, now = seen.get(name), _saved(name)
            if (was is None) != (now is None) or (was and now and was.context_tokens != now[0].context_tokens):
                raise _changed("This model or a task you chose")
        path.parent.mkdir(parents=True, exist_ok=True)
        created, replaced = False, None
        try:
            with open(path, "x", encoding="utf-8") as out:
                created = True
                out.write(text)
        except FileExistsError:
            saved = _saved(name)
            if saved is None:
                raise ServiceError("profile_exists", f"You have an agent named {name} that brindle didn't write "
                                                     "or that was edited since. It was kept.", 409) from None
            if context_tokens is not None and saved[0].context_tokens != context_tokens:
                private_file.write_text(path, text)
                replaced = saved[1]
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
                elif replaced is not None:
                    private_file.write_text(path, replaced)
            raise
        kept = _saved(name)
    return SavedModel(name, base, model, _sizes(name), kept[0].context_tokens if kept else None, refused=refusal)


def forget_model(name: str, repo_root: str | None = None, *, repos: Iterable[str] = (),
                 expected: SavedModel | None = None) -> None:
    """Undo :func:`save_model`: its routing preferences, then its profile. Refused,
    with nothing changed, once the person edited either or built an agent on it.
    ``repo_root``: the repo it is asked from, whose governance log records it;
    None with no project open. ``repos``: the others brindle knows. The model is
    the person's in all of them, so an agent or a setting in any may name it.
    ``expected``: the model as the person was looking at it; refused if it differs."""
    dropped: dict = {}      # what the last run of drop, the one that was saved, took out

    def drop(rules):
        nonlocal dropped
        dropped, kept = {}, rules
        if isinstance(rules, dict):
            dropped = {size: rule for size, rule in rules.items() if rule == {"always": name}}
            kept = {size: rule for size, rule in rules.items() if size not in dropped}
        if model_names.named_in_config({**_settings(), "routing_rules": kept}, name):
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
        if expected is not None:
            now = SavedModel(name, saved[0].base_url or "", saved[0].model or "", _sizes(name), saved[0].context_tokens)
            if replace(expected, sizes=tuple(sorted(expected.sizes))) != replace(now, sizes=tuple(sorted(now.sizes))):
                raise ServiceError("changed", "This model changed elsewhere, so it wasn't removed. Look again.", 409)
        for root in dict.fromkeys((repo_root, *repos)):
            with _told():
                child = agents._extended_by(root, name)
            if child:
                where = "" if root == repo_root else f" in {Path(root).name}"
                raise ServiceError("extended", f"The agent {child}{where} extends this one. "
                                               "Change or remove it first.", 409)
            layers = _repo_layers(root)
            if None in layers:
                raise ServiceError("settings", f"Could not read the settings of {Path(root).name}, "
                                               "which may name this model.", 409)
            if any(model_names.named_in_config(layer, name) for layer in layers if layer):
                raise ServiceError("still_routed", f"The settings of {Path(root).name} still name this model. "
                                                   "Change that first.", 409)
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


# -- another server, kept ----------------------------------------------------------


_SERVERS = "local_model_servers"    # the person's own setting: base URLs


def _server_list(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(url, str) for url in value):
        raise ValueError(f"{_SERVERS} in your settings must be a list of addresses")
    return value


def _servers() -> list[str]:
    with _told():
        return _server_list(config.user_settings().get(_SERVERS))


def save_server(url: str, *, confirmed: bool = False, repo_root: str | None = None) -> LocalServer:
    """Look at the server at ``url`` and keep it, if its models can be listed.
    The result says why not; then nothing was saved."""
    base, host = _server_url(url, confirmed)
    access = team_policy.access(repo_root)
    kind = team_policy.native_kind("openai", base, access.managed_endpoint)
    if why := _server_refusal(access, base, kind):
        raise ServiceError("policy", why, 403)
    found = _look(host, base)
    if found.problem is None:
        def add(now: object):
            urls = _server_list(now)
            return config.KEEP_SETTING if base in urls else [*urls, base]

        with _SAVE:
            _update(_SERVERS, add)
            if base not in _servers():
                raise ServiceError("not_saved", "The server couldn't be saved.", 409)
    return offered_server(found, access)


def saved_servers(*, include_unreadable: bool = False) -> list[LocalServer]:
    """The kept servers, each looked at now. One that may no longer be contacted
    (an air gap) is listed with why, and isn't asked. Reports can include
    unreadable entries without their addresses."""

    def look(url: str) -> LocalServer | None:
        try:
            base, host = _server_url(url, True)     # kept servers were confirmed when saved
        except ServiceError as e:
            # An address edited in by hand may hold a password: it is never repeated.
            if e.code == "invalid_url":
                return LocalServer("", "", problem=e.message, code=e.code) if include_unreadable else None
            return LocalServer(urlsplit(url).hostname or "", url, problem=e.message, code=e.code)
        return _look(host, base)

    urls = _servers()
    if not urls:
        return []
    with ThreadPoolExecutor(min(len(urls), 8)) as pool:
        return [server for server in pool.map(look, urls) if server is not None]


def forget_server(base_url: str) -> None:
    """Stop keeping the server listed at ``base_url``. Refused while a saved
    model is on it: forget those first."""

    def drop(now: object):
        urls = _server_list(now)
        if base_url not in urls:
            return config.KEEP_SETTING
        return [url for url in urls if url != base_url] or config.DROP_SETTING

    with _SAVE:
        if names := [saved.profile for saved in _saved_models() if saved.base_url == base_url]:
            raise ServiceError("has_models", "Models from this server are still saved. Remove them first.",
                               409, profiles=names)
        _update(_SERVERS, drop)
        if base_url in _servers():
            raise ServiceError("not_saved", "The server couldn't be removed.", 409)


# -- brindle's own runtime ---------------------------------------------------------


@dataclass(frozen=True)
class SetupJob:
    """One background setup or download, as it stands. ``total`` is None while the
    size is unknown or the phase isn't a download."""
    id: str
    model: str
    kind: str = "setup"         # setup | download (one model's files, nothing started) | identify (the own file)
    state: str = "running"      # running | done | failed
    phase: str = "prepare"      # runtime.Progress's
    file: str | None = None
    received: int = 0
    total: int | None = None
    code: str = ""              # local_setup.SetupResult's, or internal, or cancelled
    reason: str = ""
    cause: str = ""             # why a download stopped: interrupted | checksum | disk_full | cancelled
    free: int | None = None     # for code memory, bytes of memory; for disk_full, of disk
    needed: int | None = None
    file_id: str | None = None  # an identify job's, once done
    identify_path: str | None = None


@dataclass(frozen=True)
class SizeRouting:
    """How one task size stands to the runtime. None: it couldn't be read."""
    routed: bool | None         # the person's pick for it is one of the runtime's models
    configured: bool | None     # they route it some other way: that is changed in Agents
    overridden: bool | None     # this repo routes it itself, so the pick has no effect here


@dataclass(frozen=True)
class RuntimeStatus:
    """``offer``: what Set up would use, or None with ``refusal`` (code, reason).
    Files and routing are told either way, since cleanup needs no offer. None in
    a field below: it couldn't be read."""
    offer: Offer | None
    refusal: tuple[str, str] | None
    engine: bool | None         # llama.cpp is installed
    installed: bool | None      # the engine, and the offered model or the person's own files
    size: int | None            # bytes on disk
    removable: bool | None      # something of brindle's is there to remove
    running: bool | None        # the server brindle started
    memory: int | None          # resident bytes of what runs, its loaded weights included
    routing: dict[str, SizeRouting]     # for each size a built-in model can take
    overrides: dict[str, object] | None     # what this repo sets over the person's RuntimeSettings
    job: SetupJob | None
    machine_memory: int | None = None   # bytes this computer has in all


@dataclass(frozen=True)
class RuntimeModel:
    """One built-in model. None: it couldn't be told."""
    name: str
    size: int                   # bytes of the whole download
    min_memory_gb: float
    fits: bool | None           # this machine's memory
    installed: bool | None
    on_disk: int | None         # bytes, an unfinished download included
    in_use: bool | None         # a running server was started on it
    sizes: tuple[str, ...]      # the task sizes it can take; none: brindle has no agent for it yet
    assigned: tuple[str, ...] | None    # those the person's pick gives it
    running: bool | None = None     # its server runs, or may
    starting: bool | None = None    # it is being set up, or its server is still loading
    memory: int | None = None       # resident bytes its server holds
    agents: int | None = None       # running agents that hold it; None too without a database
    refused: str | None = None
    file_id: str | None = None      # the person's own file: the id an org admin allows it by, once identified
    path: str | None = None         # the configured path of the person's own file


@dataclass(frozen=True)
class Offer:
    """What the person confirms before setup or routing. ``id`` changes with it."""
    id: str
    model: str
    custom: bool                # the person's own, unverified GGUF files
    size: int | None            # bytes: the download, or the custom files


_LOCK = threading.Lock()        # guards the three below
_job: SetupJob | None = None
_cancelled: str | None = None   # the id of the job the person asked to stop
_removal: tuple[str, manage.Removal] | None = None
_UNTOLD = (OSError, ValueError, subprocess.SubprocessError, spawn.Busy, tmux.TmuxError)


class _Cancelled(Exception):
    """Raised from a job's progress report, so no step of it catches this."""


def _pick(model: object) -> worker_models.Model | None:
    """The routing pick that runs the built-in ``model``."""
    return next((m for m in worker_models.CATALOG if m.how == worker_models.RUNTIME and m.model == model), None)


def _sizes_of(model: str) -> tuple[str, ...]:
    pick = _pick(model)
    return tuple(size for size in config.WEIGHTS if size in pick.tiers) if pick else ()


def _allowed(repo_root: str | None, model: str | None,
             fitting: Callable[[float], runtime.ModelSpec | None], *,
             launch: bool = True) -> tuple[runtime.ModelSpec, runtime.Selection | None]:
    """The built-in model ``fitting`` finds for this machine's memory, once the
    platform, the person's settings and the org's policy allow it."""
    if not runtime.supported():
        raise ServiceError("unsupported", "The local runtime requires macOS on Apple Silicon.", 409)
    if model is not None and model not in runtime.MODELS and model != runtime.CUSTOM_MODEL:
        raise ServiceError("unknown_model", "brindle has no local model of this name.", 404)
    with _told():
        user = config.user_settings()
        spec = fitting(local_setup.machine_memory_gb())
    if user.get("local_models") is False or user.get("local_runtime") is False:
        raise ServiceError("disabled", "The local runtime is turned off in your settings.", 409)
    if spec is None:
        if model == runtime.CUSTOM_MODEL:
            raise ServiceError("no_model", "Choose a GGUF file for the custom local model.", 409)
        raise ServiceError("no_model", "No local model fits this machine's memory." if model is None else
                           f"This model needs {runtime.MODELS[model].min_memory_gb:g} GB of memory.", 409)
    pick, access = _pick(spec.name), team_policy.access(repo_root)
    with _told():
        choice = runtime.selection(spec.name, user) if launch else None
    file_id = choice.file_id if choice else None
    profile = pick.profile if pick else f"dev.{spec.name}"
    if why := serve.runtime_refusal(access, spec.name, [profile], file_id):
        raise ServiceError("policy", why, 403)
    return spec, choice


def _offered(repo_root: str | None, model: str | None = None) -> tuple[worker_models.Model, runtime.Selection]:
    """What would run for ``model`` (None: the one for this machine): its pick, and
    the person's files and flags for it."""
    spec, choice = _allowed(repo_root, model, lambda memory: runtime.setup_model(memory, model))
    assert choice is not None
    pick = _pick(spec.name)
    if pick is None:
        raise ServiceError("no_agent", "brindle has no agent for this model yet, so it can only be downloaded.", 409)
    return pick, choice


def _confirmed(repo_root: str | None, offer_id: str,
               model: str | None) -> tuple[worker_models.Model, runtime.Selection]:
    pick, choice = _offered(repo_root, model)
    if choice.alias != offer_id:
        raise ServiceError("changed", "The local model selection changed. Look at it again.", 409)
    return pick, choice


def _repo_layers(repo_root: str | None) -> list[dict | None]:
    """What the repo's own files set, the one that wins last. None: unreadable."""
    layers: list[dict | None] = []
    for scope in ("repo", "local") if repo_root else ():
        try:
            layers.append(config._read_json(config.scope_paths(repo_root)[scope]))
        except (OSError, ValueError):
            layers.append(None)
    return layers


def _size_routing(size: str, user: dict | None, layers: list[dict | None]) -> SizeRouting:
    overridden = any(_configured({**layer, f"routing_{size}": None}, size)      # picks are user-only
                     for layer in layers if layer is not None) or (None if None in layers else False)
    if user is None:
        return SizeRouting(None, None, overridden)
    return SizeRouting(user.get(f"routing_{size}") in PICKS, _configured(user, size, but=PICKS), overridden)


def runtime_status(repo_root: str | None = None, model: str | None = None) -> RuntimeStatus:
    """The runtime as it stands. ``model``: offer this built-in model, not the one
    brindle would choose for this machine."""
    offer = refusal = None
    try:
        pick, choice = _offered(repo_root, model)
        offer = Offer(choice.alias, pick.model or "", choice.unverified, choice.size)
    except ServiceError as e:
        refusal = (e.code, e.message)
    engine = installed = size = removable = running = memory = user = overrides = None
    with suppress(manage.RuntimeFilesError):
        found = manage.inventory()
        engine, size, running, memory = found.engine, found.size, found.running, found.memory
        there = any(found.models.values()) if offer is None else choice.weights or found.models.get(offer.model)
        installed = engine and bool(there)
        with suppress(OSError, ValueError, RuntimeError):
            removable = bool(manage._removable(found.files))
    with suppress(OSError, ValueError):
        user = config.user_settings()
    layers = _repo_layers(repo_root)
    if None not in layers:
        overrides = {field: layer[key] for layer in layers for field, key in _REPO_SETTINGS.items() if key in layer}
    routing = {weight: _size_routing(weight, user, layers) for weight in config.WEIGHTS
               if any(weight in pick.tiers for pick in worker_models.CATALOG if pick.how == worker_models.RUNTIME)}
    return RuntimeStatus(offer, refusal, engine, installed, size, removable, running, memory, routing, overrides, _job,
                         int(total * 2**30) if (total := local_setup.machine_memory_gb()) else None)


def runtime_models(db=None, repo_root: str | None = None) -> list[RuntimeModel]:
    """Every built-in model, for the list to choose, download and delete from.
    ``db``: the session database, to count each model's agents."""
    memory_gb = local_setup.machine_memory_gb()
    found = user = servers = counts = None
    with suppress(manage.RuntimeFilesError):
        found = manage.inventory()
    with suppress(OSError, ValueError):
        user = config.user_settings()
    with suppress(*_UNTOLD):
        servers = serve.llama_servers()
    if db is not None:
        with suppress(*_UNTOLD):
            counts = serve.llama_agent_counts(db)
    job = _job

    def facts(name: str) -> dict:
        setting_up = job is not None and (job.state, job.kind, job.model) == ("running", "setup", name)
        server = None if servers is None else servers.get(name)
        return {
            "running": None if servers is None else server is not None,
            "starting": True if setting_up else None if servers is None else server is not None and server.starting,
            "memory": None if servers is None else server.memory if server else 0,
            "agents": None if counts is None else counts.get(name, 0),
        }

    def assigned(name: str) -> tuple[str, ...] | None:
        pick = _pick(name)
        return None if user is None else tuple(
            size for size in _sizes_of(name) if pick is not None and user.get(f"routing_{size}") == pick.id)

    models = [RuntimeModel(
        name, spec.size, spec.min_memory_gb, spec.min_memory_gb <= memory_gb if memory_gb else None,
        found and found.models[name], found and found.model_size(name),
        None if found is None or found.in_use is None else name in found.in_use,
        _sizes_of(name), assigned(name), **facts(name)) for name, spec in runtime.MODELS.items()]
    name = runtime.CUSTOM_MODEL
    configured_path = user.get("local_runtime_model_path") if user is not None else None
    path = configured_path if isinstance(configured_path, str) else None
    # A running one is listed to be stopped; an assigned one, so its tasks can be taken back.
    file_id = None
    if configured_path is not None or (servers and name in servers) or assigned(name):
        custom_size = None
        if configured_path is not None:
            # The file's id doesn't depend on the adapter or flags being usable.
            if path is not None:
                file_id = runtime.model_file_id(Path(path))
            with suppress(ValueError):
                custom_size = runtime.selection(name, user).size
        models.append(RuntimeModel(
            name, custom_size or 0, 0, custom_size < memory_gb * 2**30 if custom_size and memory_gb else None,
            found and found.engine and bool(custom_size), custom_size,
            None if found is None or found.in_use is None else name in found.in_use,
            _sizes_of(name), assigned(name), **facts(name), file_id=file_id, path=path))
    access = team_policy.access(repo_root)
    visible = []
    for row in models:
        pick = _pick(row.name)
        profile = pick.profile if pick else f"dev.{row.name}"
        identity = file_id if row.name == runtime.CUSTOM_MODEL else None
        if why := serve.runtime_refusal(access, row.name, [profile], identity):
            # A refusal stops a new choice. Keep existing items available for cleanup.
            if not (row.installed or row.on_disk or row.running or row.starting or row.assigned or row.in_use
                    or row.agents or row.name == runtime.CUSTOM_MODEL or found is None):
                continue
            row = replace(row, refused=why)
        visible.append(row)
    return visible


def stop_model(db, model: str) -> bool:
    """Stop the server brindle started for one model, freeing its memory. False:
    none was running. Refused while a running session uses it. Works whatever the
    settings or the policy say, as cleanup does."""
    if model not in runtime.MODEL_PORTS:
        raise ServiceError("unknown_model", "brindle has no local model of this name.", 404)
    if _job is not None and (_job.state, _job.kind, _job.model) == ("running", "setup", model):
        raise ServiceError("busy", "This model is still starting.", 409)
    try:
        outcome = serve.stop_llama(db, serve.llama_base_url(model).removesuffix("/v1"))
        if outcome == "in_use":
            raise ServiceError("in_use", "A running session uses this model. Pause or close it first.", 409,
                               agents=serve.llama_agent_counts(db).get(model, 0))
    except BlockingIOError:
        raise ServiceError("busy", "A local model is being loaded or removed. Try again once it has.", 409) from None
    except _UNTOLD:
        raise ServiceError("unreadable", "Could not tell what is running, so nothing was stopped.", 409) from None
    if outcome == "unknown":
        raise ServiceError("not_stopped", "brindle couldn't stop this model's server.", 409)
    return outcome == "stopped"


# The person's settings for the runtime, by the name the app uses. A repo may set
# the two that are only sizes for the servers started from it; never the others.
_REPO_SETTINGS = {"context_tokens": "local_runtime_context_tokens", "parallel": "local_runtime_parallel"}
_SETTINGS = {"model_path": "local_runtime_model_path", "lora_path": "local_runtime_lora_path",
             "extra": "local_runtime_extra", **_REPO_SETTINGS}


@dataclass(frozen=True)
class RuntimeSettings:
    """The person's own, as saved. None (or no ``extra``): brindle's default."""
    model_path: object = None       # their own GGUF, in place of the built-in models
    lora_path: object = None
    context_tokens: object = None   # for each agent
    parallel: object = None         # agents at once
    extra: object = None            # llama-server's threads, batch sizes and GPU layers
    problem: str | None = None      # why these can't be used, for what was edited by hand


def _settings_problem(user: dict) -> str | None:
    try:
        runtime.selection(runtime.CUSTOM_MODEL if user.get("local_runtime_model_path") is not None
                          else runtime.PREFERRED_MODEL, user)
        given = {key: user[key] for key in _REPO_SETTINGS.values() if key in user}
        serve.llama_settings(config.RepoConfig(**given), local_setup.DEFAULT_CONTEXT_TOKENS)
    except ValueError as e:
        return str(e)
    return None


def runtime_settings() -> RuntimeSettings:
    user = _settings()
    return RuntimeSettings(**{field: user.get(key) for field, key in _SETTINGS.items()},
                           problem=_settings_problem(user))


def save_runtime_settings(changes: dict[str, object], expected: dict[str, object] | None = None) -> RuntimeSettings:
    """Save these RuntimeSettings (None: back to brindle's default) in the person's
    own config, all or none, once they can be used together with the rest.
    Removing only the model path is allowed even if other settings need repair.
    Changes apply when the server next starts. Until then a running one no longer matches
    a changed file or ``extra``, and brindle sends it no more requests.
    ``expected``: the values the person was changing. Refused as changed if one
    of them is another by now."""
    expected = expected or {}
    if unknown := sorted((changes.keys() | expected.keys()) - _SETTINGS.keys()):
        raise ServiceError("invalid", f"Unknown runtime setting {unknown[0]!r}")

    def apply(user: dict):
        if any(user.get(_SETTINGS[field]) != value for field, value in expected.items()):
            raise _changed("This setting")
        before = dict(user)
        for field, value in changes.items():
            if value is None:
                user.pop(_SETTINGS[field], None)
            else:
                user[_SETTINGS[field]] = value
        if changes != {"model_path": None}:
            if problem := _settings_problem(user):
                raise ServiceError("invalid_settings", problem)
        return config.KEEP_SETTING if user == before else None

    with _told():
        private_file.make_dir(serve.llama_setup_lock().parent)      # as an install would; locking makes it public
        try:
            # Shared, as setup and the picker hold it: removal spares the files these settings
            # name, so they can't change between its check and its last delete.
            with filelock.locked(serve.llama_setup_lock(), shared=True, blocking=False):
                config.update_user_together(apply)
        except BlockingIOError:
            raise ServiceError("busy", "The local runtime is busy.", 409) from None
    saved = runtime_settings()
    if any(getattr(saved, field) != value for field, value in changes.items()):
        raise ServiceError("not_saved", "The runtime settings couldn't be saved.", 409)
    return saved


def setup_job() -> SetupJob | None:
    """The setup under way, or how the last one since the daemon started ended."""
    return _job


def _in_background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="local-runtime-setup", daemon=True).start()


def _under_way(kind: str, model: str | None) -> SetupJob | None:
    """The running job, if it is this one. Refuses while it is another."""
    job = _job
    if job is None or job.state != "running":
        return None
    if job.kind != kind or model not in (None, job.model):
        doing = {"setup": "set up", "identify": "identified"}.get(job.kind, "downloaded")
        raise ServiceError("busy", f"{job.model} is still being {doing}.", 409)
    return job


def start_setup(repo_root: str | None, offer_id: str, *, model: str | None = None,
                on_change: Callable[[SetupJob], None] | None = None,
                background: Callable[[Callable[[], None]], None] = _in_background) -> SetupJob:
    """Download, verify and start the runtime the person confirmed (``Offer.id``,
    from the status asked for the same ``model``), in the background. Routing isn't
    touched. A call while it runs gets the same job; another job is refused as
    busy. ``on_change`` gets the job at each step, on its thread."""
    if job := _under_way("setup", model):
        return job
    pick, choice = _confirmed(repo_root, offer_id, model)
    # None: only the person's own settings, never a repo's.

    def allow() -> object:      # the confirmed model, whatever the default is by now
        return _offered(repo_root, pick.model)

    return _start("setup", pick.model or "", lambda progress: local_setup.setup_runtime(
        repo_root, model=model, say=lambda line: None, expected=choice, progress=progress, user_only=True,
        authorize=allow),
        allow, on_change, background)


def start_download(repo_root: str | None, model: str, *, on_change: Callable[[SetupJob], None] | None = None,
                   background: Callable[[Callable[[], None]], None] = _in_background) -> SetupJob:
    """Download and verify one built-in model that fits this machine, as
    :func:`start_setup` does, without starting or choosing it."""
    if job := _under_way("download", model):
        return job
    if model not in runtime.MODELS:
        raise ServiceError("unknown_model", "brindle has no built-in model of this name.", 404)

    def allow() -> runtime.ModelSpec:
        return _allowed(repo_root, model, lambda memory: (
            runtime.MODELS[model] if runtime.MODELS[model].min_memory_gb <= memory else None), launch=False)[0]

    spec = allow()
    return _start("download", spec.name, lambda progress: local_setup.download_model(
        spec.name, say=lambda line: None, progress=progress, check=allow), allow, on_change, background)


def start_identify(*, path: str | None = None, on_change: Callable[[SetupJob], None] | None = None,
                   background: Callable[[Callable[[], None]], None] = _in_background) -> SetupJob:
    """Hash the person's own GGUF (their ``model_path`` setting) in the background,
    as :func:`start_download` runs, so its id can be sent to an org admin who
    allows it. ``path`` is the selection shown by Settings, optional for older
    clients. The done job carries ``file_id``. Reading the file needs no grant."""
    if not runtime.supported():
        raise ServiceError("unsupported", "The local runtime requires macOS on Apple Silicon.", 409)
    if path is None and (job := _under_way("identify", runtime.CUSTOM_MODEL)):
        return job
    selected = _settings().get(_SETTINGS["model_path"])
    if path is not None and path != selected:
        raise _changed("The model file selection")
    if not isinstance(selected, str) or not selected:
        raise ServiceError("no_model", "Choose a GGUF file for the custom local model.", 409)

    def commit(write: Callable[[], None]) -> None:
        def apply(user: dict):
            if user.get(_SETTINGS["model_path"]) != selected:
                raise _changed("The model file selection")
            write()
            return config.KEEP_SETTING

        config.update_user_together(apply)

    def identify(progress: runtime.OnProgress) -> str:
        if path is not None and _settings().get(_SETTINGS["model_path"]) != path:
            raise _changed("The model file selection")
        try:
            return runtime.register_model_file(Path(selected), progress, commit=commit)
        except (OSError, ValueError) as e:
            raise ServiceError("unreadable", f"The model file couldn't be identified: {e}") from None

    return _start("identify", runtime.CUSTOM_MODEL, identify, lambda: None, on_change, background,
                  identify_path=selected, expected_path=path)


def _start(kind: str, model: str, run: Callable[[runtime.OnProgress], local_setup.SetupResult | str],
           allow: Callable[[], object], on_change: Callable[[SetupJob], None] | None,
           background: Callable[[Callable[[], None]], None], *, identify_path: str | None = None,
           expected_path: str | None = None) -> SetupJob:
    global _job
    with _LOCK:
        if running := _under_way(kind, model):
            if expected_path is not None and running.identify_path != expected_path:
                raise _changed("The model file selection")
            return running
        _job = job = SetupJob(secrets.token_hex(8), model, kind, identify_path=identify_path)

    def keep(**fields) -> None:
        global _job
        nonlocal job
        _job = job = replace(job, **fields)

    def tell() -> None:
        if on_change is not None:
            try:
                on_change(job)
            except Exception:  # noqa: BLE001 - a listener's failure must not stop the download
                log.exception("local runtime setup: progress wasn't delivered")

    def report(p: runtime.Progress) -> None:
        with _LOCK:     # with cancel_job: it sees the launch, or this sees its request
            if _cancelled == job.id:
                raise _Cancelled
            keep(phase=p.phase, file=p.file, received=p.received, total=p.total)
        tell()

    def finish(state: str, **outcome) -> None:
        with _LOCK:     # with cancel_job: a cancel it accepted decides how a job that didn't succeed ends
            if state != "done" and _cancelled == job.id:
                reason = "Stopped at your request."
                if job.kind != "identify":
                    reason += " What was downloaded is kept."
                outcome = {"code": "cancelled", "cause": "cancelled", "reason": reason}
            keep(state=state, **outcome)
        tell()

    def work() -> None:
        try:
            allow()     # the job was queued: what was allowed then must still be
            result = run(report)
        except _Cancelled:
            finish("failed")
            return
        except ServiceError as e:
            finish("failed", code=e.code, reason=e.message)
            return
        except Exception:  # noqa: BLE001 - every failure is the job's result
            log.exception("local runtime setup failed")
            finish("failed", code="internal", reason="Setup stopped on an unexpected error.")
            return
        if isinstance(result, str):     # an identify job's file id
            finish("done", file_id=result)
        elif result:
            finish("done")
        else:
            finish("failed", code=result.code, reason=result.reason, cause=result.cause,
                   free=result.free, needed=result.needed)

    try:
        background(work)
    except BaseException:
        finish("failed", code="internal", reason="Setup couldn't start.")
        raise
    return job


def cancel_job(job_id: str) -> SetupJob:
    """Ask the running download or setup to stop. Once accepted, it ends as failed
    with code cancelled, keeping what was downloaded."""
    global _cancelled
    with _LOCK:
        job = _job
        if job is None or job.id != job_id or job.state != "running":
            raise ServiceError("changed", "That download has already ended.", 409)
        # From these reports on, what was asked for is being put in place.
        if job.phase in ("install", "launch"):
            raise ServiceError("not_cancellable", "This step can't be stopped. It will finish shortly.", 409)
        _cancelled = job_id
    return job


_ANY = object()


def turn_on_routing(repo_root: str | None, offer_id: str, *, model: str | None = None, size: str = "light",
                    expected: object = _ANY) -> None:
    """Send tasks of this size to the runtime (``model`` as in :func:`start_setup`),
    once it serves what the person confirmed. Another choice of theirs for the size
    is kept, and refused here; another built-in model's pick is replaced.
    ``expected``: the model the person saw this size assigned to, or None.
    Refused as changed if it has gone to a different one since."""
    pick, choice = _confirmed(repo_root, offer_id, model)
    if size not in pick.tiers:
        raise ServiceError("size_not_offered", f"This model can't be chosen for {size} tasks.", 409)
    key = f"routing_{size}"

    def save(now):
        if _configured({**_settings(), key: now}, size, but=PICKS):
            raise ServiceError("already_routed", f"You already chose how {size} tasks are routed. "
                                                 "Change it in Agents.", 409, size=size)
        if expected is not _ANY and now != pick.id:
            held = worker_models.find(now)
            if (held and held.model) != expected:
                raise _changed(f"The model for {size} tasks")
        return pick.id

    try:
        # Shared, as setup and the picker hold it: removal can't start until the pick is saved.
        with filelock.locked(serve.llama_setup_lock(), shared=True, blocking=False):
            if not worker_models.ready(pick, [], repo_root):
                raise ServiceError("not_ready", "The local model isn't running. Set it up first.", 409)
            # The probe takes a while: what was confirmed and allowed must still be.
            if _confirmed(repo_root, offer_id, model) != (pick, choice):
                raise ServiceError("changed", "The local model selection changed. Look at it again.", 409)
            _update(key, save)
    except BlockingIOError:
        raise ServiceError("busy", "The local runtime is busy.", 409) from None
    if _settings().get(key) != pick.id:
        raise ServiceError("not_saved", "The routing choice couldn't be saved.", 409)


def turn_off_routing(size: str = "light", *, model: str | None = None) -> None:
    """Forget the runtime's pick for this size, and only that; with ``model``, only
    while it is that model's. A running server stays up until a pause leaves it
    unused or the person stops it."""
    if size not in config.WEIGHTS:
        raise ServiceError("invalid", f"Unknown task size {size!r}; use {', '.join(config.WEIGHTS)}")
    key = f"routing_{size}"
    picks = PICKS if model is None else tuple(pick.id for pick in (_pick(model),) if pick)
    _update(key, lambda now: config.DROP_SETTING if now in picks else config.KEEP_SETTING)
    if _settings().get(key) in picks:
        raise ServiceError("not_saved", "The routing choice couldn't be saved.", 409)


@dataclass(frozen=True)
class RemovalPlan:
    id: str
    size: int       # bytes
    files: int


def _refuse_during_setup() -> None:
    if _job is not None and _job.state == "running":
        raise ServiceError("busy", "The local runtime is being set up or downloaded.", 409)


def plan_removal(model: str | None = None) -> RemovalPlan:
    """What removal would delete: brindle's verified downloads (only this built-in
    model's, if given; else the engine's too), never the person's own files. Hashes
    them, so it can take a while. Zero files: nothing to remove. Refused while a
    server runs on them, or may."""
    global _removal
    if model is not None and model not in runtime.MODELS:
        raise ServiceError("unknown_model", "brindle has no built-in model of this name.", 404)
    _refuse_during_setup()
    try:
        plan = manage.plan_removal(model)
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
