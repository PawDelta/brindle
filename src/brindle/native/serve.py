"""Starting the local model server the native profiles need, in the background.

A native profile points at an endpoint; when that endpoint is Ollama on this
machine and it isn't answering, brindle starts it so a supervisor can hand work
to ``developer-local`` or get a ``reviewer-local`` review without anyone
remembering to run ``ollama serve`` first. It is started the way ``brindle
doctor`` recommends: with ``OLLAMA_CONTEXT_LENGTH`` covering the largest
``context_tokens`` any profile asks of it, since Ollama truncates a
conversation silently past its window. Then each model is loaded once, so
the first turn doesn't wait on a 20 GB read.

The reserved runtime ports use brindle's verified llama-server, one per model.
Remote hosts are left alone. ``"local_models": false`` in the repo
config turns all of this off.

A server brindle started is brindle's to stop: its pid and birth (when it
began) are recorded, and a pause that leaves it with no running brindle session
stops it along with the model it holds in memory. Nothing stops it for merely
sitting idle; a large one left running is mentioned once in the Inbox. A
server that was already running when brindle looked (the Ollama app, or one you
started) is never stopped, nor is a process that has since taken the pid.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import urlparse

from brindle import filelock, pidctl, private_file, spawn
from brindle.config import RepoConfig, brindle_home, load_repo_config
from brindle.native import runtime
from brindle.native.client import Endpoint
from brindle.profiles import list_profiles

if TYPE_CHECKING:
    from brindle.pro import team_policy

log = logging.getLogger(__name__)

LOG_NAME = "ollama.log"
PIDS_NAME = "ollama-pids.json"  # Shared with earlier versions of brindle.
KEEP_ALIVE = "0"            # release warmed models immediately
CONTEXT_HEADROOM = 8192     # what doctor adds over context_tokens for the reply
CONTEXT_BYTES_PER_TOKEN = 128 * 1024  # budget for the managed models' KV cache
PROBE_SECONDS = 1.0
START_TIMEOUT = 20.0        # seconds to wait for a fresh server to answer
WARM_TIMEOUT = 300.0        # a large model can take minutes to load
START_GRACE = 60.0          # a chat this new may not have its window recorded yet


@dataclass
class Server:
    """One local server and the profiles that need it."""

    host: str                                  # http://127.0.0.1:11434
    models: list[str] = field(default_factory=list)
    profiles: list[str] = field(default_factory=list)
    context_tokens: int = 0                    # the largest any profile asks

    @property
    def endpoint(self) -> Endpoint:
        return Endpoint(self.host + "/v1", self.models[0] if self.models else "")


class LaunchDenied(ValueError):
    """A managed launch refused by current user settings or org policy."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


NOTICE_SECONDS = 2 * 3600
NOTICE_BYTES = 4 * 1024**3
MODEL_VERIFY_EVERY = 3 * 3600


def log_path() -> Path:
    return brindle_home() / LOG_NAME


def pids_path() -> Path:
    return brindle_home() / PIDS_NAME


def _server_lock() -> Path:
    return pids_path().with_suffix(".lock")


def _record_data(*, strict: bool = False) -> dict:
    try:
        with private_file.open_shared(pids_path()) as records:
            data = json.load(records)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}
    if not isinstance(data, dict):
        if strict:
            raise ValueError("Invalid local server records")
        return {}
    return data


def _records(*, strict: bool = False, data: dict | None = None) -> dict[str, tuple[int, str | None]]:
    """Host -> (pid, birth). Legacy bare PIDs carry no ownership proof."""
    out: dict[str, tuple[int, str | None]] = {}
    for host, entry in (data if data is not None else _record_data(strict=strict)).items():
        pid, birth = (entry.get("pid"), entry.get("birth")) if isinstance(entry, dict) else (entry, None)
        if type(pid) is int and pid > 0:
            out[host] = (pid, birth if isinstance(birth, str) else None)
        elif strict and is_llama(host):
            raise ValueError("Invalid llama-server record")
    return out


def started_servers() -> dict[str, int]:
    """The local server processes brindle started, by host."""
    return {host: pid for host, (pid, _) in _records().items()}


def _save_started(records: dict[str, tuple[int, str | None]], *, launch: tuple[str, dict] | None = None) -> None:
    path = pids_path()
    if not records:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    prior = _record_data()
    data = {}
    for host, (pid, birth) in records.items():
        old = prior.get(host)
        data[host] = (old if isinstance(old, dict) and (old.get("pid"), old.get("birth")) == (pid, birth)
                      else {"pid": pid, "birth": birth})
    if launch is not None:
        data[launch[0]].update(launch[1])
    private_file.write_text(path, json.dumps(data))


def record_started(host: str, pid: int) -> None:
    """Record the server just started, while ``pid`` is still surely it."""
    with filelock.locked(_server_lock()):
        _record_started(host, pid)


def _record_started(host: str, pid: int, *, memory: int | None = None, alias: str | None = None,
                    identified: bool = False, digest_grant: dict | None = None) -> None:
    """``identified``: raise OSError, recording nothing, when the process can't be told."""
    from brindle import procs

    try:
        birth = procs.birth_of(pid, steady=True)
    except (OSError, subprocess.SubprocessError, spawn.Busy):
        birth = None     # it runs on, and brindle will never stop it
    if identified and not birth:
        raise OSError("could not identify the llama-server just started")
    records = _records()
    records[host] = (pid, birth)
    launch = {"memory": memory, "alias": alias, "at": time.time()}
    if digest_grant is not None:
        launch["digest_grant"] = digest_grant
    _save_started(records, launch=(host, launch))


def endpoint_hostname(base_url: str) -> str:
    """Return the host of an HTTP endpoint, or raise for a malformed address."""
    # urllib accepts surrounding whitespace, but URL parsing can silently drop
    # control characters inside the address before we get to validate them.
    if any(ord(char) <= 0x20 or char == "\x7f" for char in base_url.strip()):
        raise ValueError("Invalid model endpoint")
    try:
        url = urlparse(base_url)
        name, _ = url.hostname, url.port
    except ValueError:
        raise ValueError("Invalid model endpoint") from None
    authority = url.netloc.rpartition("@")[2]
    # urllib unquotes the authority and the socket layer applies IDNA.
    # A bracketed IPv6 literal can carry a percent-delimited scope ID.
    scoped_ipv6 = authority.startswith("[") and name and ":" in name
    if (not name or url.scheme not in ("http", "https") or not authority.isascii()
            or ("%" in authority and not scoped_ipv6)):
        raise ValueError("Invalid model endpoint")
    return name


def is_local(base_url: str, *, strict: bool = False) -> bool:
    """Whether the endpoint is on this machine. Strict lookups reject malformed addresses."""
    if not base_url:
        return False
    try:
        name = endpoint_hostname(base_url)
    except ValueError:
        if strict:
            raise
        return False
    return name in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def _host(base_url: str) -> str:
    base = base_url.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def is_llama(base_url: str) -> bool:
    """Whether the URL selects the reserved loopback runtime."""
    if not is_local(base_url):
        return False
    try:
        url = urlparse(base_url)
        return (url.scheme == "http" and url.port in runtime.MODEL_PORTS.values() and url.username is None
                and url.path.rstrip("/") in ("", "/v1") and not (url.query or url.fragment))
    except ValueError:
        return False


def llama_base_url(model: str | None = None) -> str:
    return f"http://127.0.0.1:{runtime.MODEL_PORTS.get(model, runtime.PORT)}/v1"


def _llama_key_path() -> Path:
    return brindle_home() / "runtime" / "llama-api-key"


def llama_setup_lock() -> Path:
    return brindle_home() / "runtime" / "setup.lock"


def llama_key() -> str | None:
    try:
        with private_file.open_shared(_llama_key_path()) as key_file:
            key = key_file.read().strip()
    except FileNotFoundError:
        return None
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise OSError("invalid local runtime API key file")
    return key


def llama_get(path: str, timeout: float, *, base_url: str | None = None):
    from brindle.native.client import _opener

    base = base_url or llama_base_url()
    if not is_llama(base):
        raise ValueError("Expected a reserved loopback endpoint")
    request = urllib.request.Request(_host(base) + path, headers={"Accept": "application/json"})
    if key := (llama_credentials("openai") if llama_owned(base) else None):
        request.add_unredirected_header("Authorization", f"Bearer {key}")
    return _opener(loopback=True).open(request, timeout=timeout)


def llama_owned(base_url: str) -> bool:
    """Whether brindle's recorded, birth-verified process owns this llama port."""
    from brindle import procs

    host = _host(base_url)
    try:
        record = _records(strict=True).get(host)
        return bool(record and record[1] and procs.birth_of(record[0], steady=True) == record[1])
    except (OSError, ValueError, subprocess.SubprocessError, spawn.Busy):
        return False


def llama_credentials(api: str) -> str | None:
    from brindle.native.client import CredentialError

    try:
        return llama_key()
    except OSError:
        raise CredentialError(api) from None


def _selected_llama_status(endpoint: Endpoint, seconds: float) -> tuple[bool, bool | None]:
    from brindle.native import runner

    try:
        alias = runtime.selection(endpoint.model).alias
    except (OSError, ValueError):
        return False, None
    return runner.llama_status(replace(endpoint, model=alias), seconds)


def llama_model_resident(alias: str, base_url: str | None = None) -> bool:
    """Credit the model only while the server we recorded still holds it."""
    from brindle import procs
    from brindle.native import runner

    base = base_url or llama_base_url()
    host = _host(base)
    record = _records().get(host)
    if not record or not record[1]:
        return False
    pid, birth = record
    try:
        if procs.birth_of(pid, steady=True) != birth:
            return False
        _, served = runner.llama_status(Endpoint(base, alias), PROBE_SECONDS)
        return (served is True and _records().get(host) == record
                and procs.birth_of(pid, steady=True) == birth)
    except (OSError, subprocess.SubprocessError, spawn.Busy):
        return False


def _live_llama_records(records: dict):
    from brindle import procs

    for host, (pid, birth) in _records(strict=True, data=records).items():
        if not is_llama(host):
            continue
        actual = procs.birth_of(pid, steady=True) if birth else None
        if actual is None and not procs.alive(pid):
            continue
        if actual is not None and actual != birth:
            continue
        yield host, records[host], actual


def llama_memory_reservations() -> tuple[int, int]:
    """Total managed allocations and the portion that may still be loading."""
    from brindle.native import runner

    total = loading = 0
    for host, entry, actual in _live_llama_records(_record_data(strict=True)):
        memory, alias = (entry.get("memory"), entry.get("alias")) if isinstance(entry, dict) else (None, None)
        if not actual or type(memory) is not int or memory <= 0 or not isinstance(alias, str) or not alias:
            raise ValueError("unknown allocation for a running llama-server")
        _, served = runner.llama_status(Endpoint(host + "/v1", alias), PROBE_SECONDS)
        if served is False:
            raise ValueError("running llama-server serves a different model than recorded")
        total += memory
        if served is None:
            loading += memory
    return total, loading


@dataclass(frozen=True)
class LlamaServer:
    """A managed server that runs, or may."""

    starting: bool          # it hasn't said yet that it serves its model
    memory: int | None      # resident bytes, its loaded weights included; None: can't be told


def llama_servers() -> dict[str, LlamaServer]:
    """The managed servers brindle started that run, or may, by model. Raises when
    that can't be told (OSError, ValueError, SubprocessError, spawn.Busy)."""
    from brindle import check_share
    from brindle.native import runner

    records = _record_data(strict=True)
    pids = _records(strict=True, data=records)
    ports = {port: model for model, port in runtime.MODEL_PORTS.items()}
    found = {}
    processes = None
    for host, entry, _ in _live_llama_records(records):
        model = ports[urlparse(host).port]
        alias = entry.get("alias") if isinstance(entry, dict) else None
        _, served = runner.llama_status(Endpoint(host + "/v1", alias or model), PROBE_SECONDS)
        if processes is None:
            processes = check_share.process_memory()
        row = processes.get(pids[host][0])
        found[model] = LlamaServer(served is None, row[2] if row else None)
    return found


def local_servers(repo_root: str | None) -> list[Server]:
    """The loopback endpoints the native profiles point at, one per host."""
    from brindle.native import runner

    by_host: dict[str, Server] = {}
    for p in list_profiles(repo_root):
        if p.provider != "native":
            continue
        try:
            ep = runner.endpoint_for(p)
            if not is_local(ep.base_url):
                continue
        except ValueError:
            continue
        host = _host(ep.base_url)
        s = by_host.setdefault(host, Server(host))
        if ep.model not in s.models:
            s.models.append(ep.model)
        s.profiles.append(p.name)
        s.context_tokens = max(s.context_tokens, p.context_tokens or 0)
    return list(by_host.values())


def reachable(server: Server, timeout: float = PROBE_SECONDS, *, require_model: bool = False) -> bool:
    from brindle.native import runner

    if require_model:
        if is_llama(server.host):
            try:
                return _llama_reachable(server, timeout)
            except (OSError, ValueError):
                return False
        return runner.llama_status(server.endpoint, timeout)[1] is True
    ok, _ = runner.probe(server.endpoint, timeout=timeout)
    return ok


def _llama_reachable(server: Server, seconds: float) -> bool:
    ready = llama_owned(server.host) and _selected_llama_status(server.endpoint, seconds)[1] is True
    require_model_identity(server.host)
    return ready


def ollama_available() -> bool:
    return shutil.which("ollama") is not None


def ollama_env(server: Server, env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment ``ollama serve`` gets: the caller's, plus the context
    length doctor would recommend (unless already set) and the host when it
    isn't Ollama's default."""
    out = dict(os.environ if env is None else env)
    out.setdefault("OLLAMA_KEEP_ALIVE", KEEP_ALIVE)
    if server.context_tokens and "OLLAMA_CONTEXT_LENGTH" not in out:
        out["OLLAMA_CONTEXT_LENGTH"] = str(server.context_tokens + CONTEXT_HEADROOM)
    port = urlparse(server.host).port or 11434
    if port != 11434:
        out["OLLAMA_HOST"] = f"127.0.0.1:{port}"
    return out


def start_ollama(server: Server, log: Path | None = None) -> subprocess.Popen:
    """``ollama serve`` detached from brindle, its output appended to the log."""
    log = log or log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    out = open(log, "ab")  # noqa: SIM115 -- handed to the child, closed with it
    out.write(f"\n== brindle: starting ollama serve for {', '.join(server.profiles)} "
              f"at {time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
    out.flush()
    proc = spawn.start(
        ["ollama", "serve"], env=ollama_env(server),
        stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    record_started(server.host, proc.pid)
    return proc


def llama_context_size(context_tokens: int, parallel: int) -> int:
    return (context_tokens + CONTEXT_HEADROOM) * parallel


def llama_server_present(host: str, answered: bool) -> bool:
    """Whether the port answered or its recorded process is still starting."""
    from brindle import procs

    prior = _records(strict=True).get(host)
    return answered or bool(prior and prior[1] and procs.birth_of(prior[0], steady=True) == prior[1])


def runtime_refusal(access: team_policy.Access, model: str, profiles: list[str], file_id: str | None) -> str | None:
    """Check the model's actual reserved endpoint and the grants for using it."""
    from brindle.pro import managed_models, team_policy
    from brindle.profiles import Profile

    profiles = profiles or [f"dev.{model}"]
    if access.managed is not None:
        asked = Profile(name=profiles[0], description="", provider="native", prompt="",
                        api="openai", base_url=llama_base_url(model), model=model)
        if why := managed_models.refusal(access.managed, asked):
            return why
    if not any(access.allows_native(profile, team_policy.LOCAL_RUNTIME, model, file_id) for profile in profiles):
        return access.native_denial(team_policy.LOCAL_RUNTIME, model, file_id)
    return None


def _launch_policy(repo_root: str | None, model: str, profiles: list[str], choice: runtime.Selection) -> str | None:
    """Recheck settings and policy at admission. Return the digest grant it needed."""
    from brindle import config
    from brindle.pro import team_policy

    user = config.user_settings()
    if user.get("local_models") is False or user.get("local_runtime") is False:
        raise LaunchDenied("disabled", "The local runtime is disabled in settings")
    if model != runtime.CUSTOM_MODEL and model not in runtime.MODELS:
        raise LaunchDenied("policy", "the local runtime model is unknown")
    access = team_policy.access(repo_root)
    if why := runtime_refusal(access, model, profiles, choice.file_id):
        raise LaunchDenied("policy", why)
    return access.native_digest_grant(team_policy.LOCAL_RUNTIME, model, choice.file_id)


def require_model_identity(base_url: str, *, data: dict | None = None) -> None:
    """Refuse a server marked by the verifier, even while shutdown is pending."""
    entry = (data if data is not None else _record_data(strict=True)).get(_host(base_url))
    if isinstance(entry, dict) and entry.get("verification_failed"):
        raise LaunchDenied("policy", "The running model failed its file identity check. Stop it and start it again.")


def require_model_verification(base_url: str, choice: runtime.Selection, file_id: str) -> None:
    """Enroll an owned server when sending it work authorized by a digest grant."""
    host = _host(base_url)
    if _model_verification_enrolled(host, _record_data(strict=True), choice, file_id):
        return
    with filelock.locked(_server_lock(), blocking=False):
        _require_model_verification_locked(host, choice, file_id)


def _model_verification_enrolled(host: str, data: dict, choice: runtime.Selection, file_id: str) -> bool:
    from brindle import procs

    require_model_identity(host, data=data)
    entry = data.get(host)
    pid, birth = _records(data={host: entry}).get(host, (None, None))
    if (not isinstance(entry, dict) or choice.weights is None or choice.file_id != file_id
            or entry.get("alias") != choice.alias or pid is None or birth is None
            or procs.birth_of(pid, steady=True) != birth):
        raise LaunchDenied("policy", "Could not verify the running model's identity. Stop it and start it again.")
    grant = entry.get("digest_grant")
    if isinstance(grant, dict) and grant.get("required"):
        if grant.get("id") != file_id or grant.get("path") != str(choice.weights):
            raise LaunchDenied("policy", "The authorized model file changed. Stop it and start it again.")
        return True
    return False


def _require_model_verification_locked(host: str, choice: runtime.Selection, file_id: str) -> None:
    data = _record_data(strict=True)
    if _model_verification_enrolled(host, data, choice, file_id):
        return
    # The recorded alias includes the path and fingerprint, including on older servers.
    if runtime.selection(runtime.CUSTOM_MODEL) != choice:
        raise LaunchDenied("changed", "The local runtime selection changed before reuse")
    _save_started(_records(strict=True, data=data), launch=(host, {"digest_grant": {
        "path": str(choice.weights), "id": file_id, "required": True,
    }}))


def start_llama(server: Server, *, context_tokens: int, parallel: int,
                repo_root: str | None,
                expected: runtime.Selection | None = None) -> subprocess.Popen | None:
    """Claim the runtime port and load the selected model, or reuse its server.
    ``repo_root`` selects the current org policy. User settings, policy and the
    complete model selection are checked immediately before process admission."""
    from brindle.local_setup import endpoint_memory_problem
    from brindle.native import runner

    if not is_llama(server.host) or len(server.models) != 1 or min(context_tokens, parallel) < 1:
        raise ValueError("llama-server requires one model and positive context and parallel slots")
    model = server.models[0]
    base = llama_base_url(model)
    host = _host(base)
    if urlparse(server.host).port != urlparse(base).port:
        raise ValueError("The model has a different reserved llama-server port")
    context = llama_context_size(context_tokens, parallel)
    with filelock.locked(_server_lock()):
        choice = runtime.selection(model)
        if expected is not None and choice != expected:
            raise ValueError("the local runtime selection changed before launch")
        answered, served = runner.llama_status(Endpoint(base, choice.alias), PROBE_SECONDS)
        if answered and not llama_owned(base):
            raise ValueError("unowned llama-server on the reserved port; refusing to send credentials or reuse it")
        if served is False:
            raise ValueError(f"the running llama-server does not serve the selected configuration for {model}")
        if llama_server_present(host, answered):
            require_model_identity(host)
            if runtime.selection(model) != choice:
                raise ValueError("the local runtime selection changed during the server check")
            if served is not True and choice.alias != model:
                raise ValueError("the running llama-server has not confirmed the selected runtime configuration")
            if model == runtime.CUSTOM_MODEL:
                grant = _launch_policy(repo_root, model, server.profiles, choice)
                if grant is not None:
                    _require_model_verification_locked(host, choice, grant)
            return None
        if problem := endpoint_memory_problem(host, model, None, choice, context=context):
            raise ValueError(problem)
        engine = runtime.engine_path()
        weights = choice.weights or runtime.model_path(model)
        if engine is None or weights is None:
            raise ValueError(f"the verified llama-server or model {model} is missing")
        key_path = _llama_key_path()

        digest_grant = None

        def launch_guard() -> None:
            nonlocal digest_grant
            required = _launch_policy(repo_root, model, server.profiles, choice)
            if runtime.selection(model) != choice:
                raise LaunchDenied("changed", "the local runtime selection changed before launch")
            if choice.weights is not None and choice.file_id is not None:
                digest_grant = {"path": str(choice.weights), "id": choice.file_id, "required": required is not None}

        launch_guard()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        # Rotate between groups of servers. A live peer still uses the current key.
        if not any(_live_llama_records(_record_data(strict=True))):
            private_file.write_text(key_path, secrets.token_hex(32) + "\n")
        elif llama_key() is None:
            raise OSError("missing API key for a running local runtime")
        # The engine's output can contain authentication diagnostics.
        proc = spawn.start(
            [str(engine), "--host", "127.0.0.1", "--port", str(urlparse(base).port), "--jinja",
             "--model", str(weights), "--alias", choice.alias,
             "--ctx-size", str(context),
             "--parallel", str(parallel), "--api-key-file", str(key_path),
             *(["--lora", str(choice.lora)] if choice.lora else []), *choice.extra],
            env={key: value for key, value in os.environ.items() if not key.startswith("LLAMA_ARG_")},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
            check=launch_guard,  # again: admission and policy checks take time
        )
        try:
            _record_started(host, proc.pid, memory=choice.size + context * CONTEXT_BYTES_PER_TOKEN,
                            alias=choice.alias, identified=True, digest_grant=digest_grant)
        except OSError:
            proc.terminate()
            raise
        return proc


def wait_reachable(
    server: Server, timeout: float = START_TIMEOUT,
    step: float = 0.5, *, proc: subprocess.Popen | None = None,
    expected: runtime.Selection | None = None,
) -> bool:
    def stopped() -> bool:
        if expected is not None and runtime.selection(server.endpoint.model) != expected:
            raise ValueError("the local runtime selection changed while loading")
        return proc is not None and proc.poll() is not None

    def check() -> bool:
        if is_llama(server.host):
            return _llama_reachable(server, PROBE_SECONDS)
        return reachable(server)

    return _wait_for(check, timeout, step, stopped=stopped)


def _wait_for(check: Callable[[], bool], timeout: float, step: float, *,
              stopped: Callable[[], bool] = lambda: False) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stopped():
            return False
        if check():
            return True
        time.sleep(step)
    return check()


def warm(server: Server, model: str, timeout: float = WARM_TIMEOUT) -> bool:
    """Verify that ``model`` can load, then release it immediately. False
    when RAM is insufficient or the model/server isn't available."""
    from brindle.local_setup import memory_problem
    from brindle.profiles import Profile

    profile = Profile("warm", "", "native", "", model=model, base_url=server.host)
    if memory_problem(profile):
        return False
    req = urllib.request.Request(
        server.host + "/api/generate",
        data=json.dumps({"model": model, "keep_alive": KEEP_ALIVE}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


_OTHERS_PORTS = (1234, 8080)     # LM Studio's and llama.cpp's own: never Ollama's to take


def _ollamas(server: Server) -> bool:
    """Whether brindle may start ``ollama serve`` there. A server saved in the app
    may be anyone's, so only Ollama's own port is; a hand-written profile also
    keeps any other port but those of the servers brindle knows."""
    port = urlparse(server.host).port
    saved = any(name.split(".", 1)[-1].startswith("local-") for name in server.profiles)
    return port == 11434 or not (saved or port in _OTHERS_PORTS)


def needed(repo_root: str | None, cfg: RepoConfig) -> list[Server]:
    """The local servers that aren't answering and that brindle can start."""
    if not cfg.local_models:
        return []
    ollama = ollama_available()
    pending = []
    for server in local_servers(repo_root):
        if is_llama(server.host):
            if cfg.local_runtime is False:
                continue
            answered, served = _selected_llama_status(server.endpoint, PROBE_SECONDS)
            if (not answered or served is False or len(server.models) != 1
                    or not llama_owned(server.host)):
                pending.append(server)
        elif ollama and _ollamas(server) and not reachable(server):
            pending.append(server)
    return pending


def ensure(repo_root: str | None, cfg: RepoConfig, *, log: Path | None = None,
           parallel: int | None = None, managed_only: bool = False) -> list[str]:
    """Start what's needed and warm every model. Returns one line per thing
    done, for the log; nothing is printed. Meant to run detached (``brindle
    _local-models``), since loading a model takes a while."""
    lines: list[str] = []
    if not cfg.local_models:
        return lines
    ollama = ollama_available()
    for server in local_servers(repo_root):
        if is_llama(server.host):
            if cfg.local_runtime is False:
                continue
            from brindle.local_setup import DEFAULT_CONTEXT_TOKENS

            try:
                choice = runtime.selection(server.endpoint.model)
                context, slots = llama_settings(cfg, server.context_tokens or DEFAULT_CONTEXT_TOKENS)
                private_file.make_dir(llama_setup_lock().parent)
                with filelock.locked(llama_setup_lock(), shared=True):
                    proc = start_llama(server, context_tokens=context,
                                       parallel=slots if parallel is None else parallel,
                                       repo_root=repo_root, expected=choice)
                    if proc is None:
                        continue
                    if wait_reachable(server, WARM_TIMEOUT, proc=proc, expected=choice):
                        if runtime.selection(server.endpoint.model) != choice:
                            raise ValueError("the local runtime selection changed while loading")
                        result = "started llama-server"
                        if choice.unverified:
                            result += " with unverified user-supplied files"
                    elif (status := proc.poll()) is not None:
                        result = f"llama-server exited with status {status} before its model was ready"
                    else:
                        result = "llama-server model did not become ready"
                    lines.append(f"{server.host}: {result}")
            except ValueError as e:
                lines.append(f"{server.host}: {e}")
            except (OSError, subprocess.SubprocessError):
                lines.append(f"{server.host}: could not start llama-server")
            continue
        if managed_only or not ollama or not _ollamas(server):
            continue
        if not reachable(server):
            start_ollama(server, log)
            if not wait_reachable(server):
                lines.append(f"{server.host}: ollama serve didn't answer within {START_TIMEOUT:.0f}s "
                             f"(see {log or log_path()})")
                continue
            lines.append(f"{server.host}: started ollama serve for {', '.join(server.profiles)}")
        for model in server.models:
            if warm(server, model):
                lines.append(f"{server.host}: {model} loaded (kept for {KEEP_ALIVE})")
            else:
                lines.append(f"{server.host}: couldn't load {model}; is it pulled? `ollama pull {model}`")
    return lines


def start_managed_in_background(repo_root: str | None) -> threading.Thread:
    """Start the servers of brindle's own runtime that this repo's profiles use,
    for a chat the app starts or continues (``brindle`` does it for the terminal).
    On a thread: loading a model takes a while."""
    def run() -> None:
        try:
            cfg = load_repo_config(repo_root) if repo_root else RepoConfig()
            lines = ensure(repo_root, cfg, managed_only=True)
            if lines:
                with open(log_path(), "a", encoding="utf-8") as f:
                    f.writelines(f"== brindle: {line}\n" for line in lines)
        except Exception:  # noqa: BLE001 -- a convenience; nobody to report to
            pass

    thread = threading.Thread(target=run, name="brindle-local-models", daemon=True)
    thread.start()
    return thread


def llama_settings(cfg: RepoConfig, default_context: int) -> tuple[int, int]:
    """Resolve per-agent context and simultaneous slots for the next launch."""
    context = cfg.local_runtime_context_tokens
    slots = cfg.local_runtime_parallel
    if context is None:
        context = default_context
    if type(context) is not int or context < 1 or type(slots) is not int or slots < 1:
        raise ValueError("Local runtime context and parallel slots must be positive integers")
    return context, slots


def llama_prompt_budget(requested: int, *, on_wait: Callable[[], None] | None = None,
                        base_url: str | None = None) -> int:
    """Before fitting a prompt, wait for the server to report its live context."""
    from brindle.native.client import ClientError, CredentialError

    window = 0
    waiting = False

    def unavailable() -> bool:
        nonlocal waiting
        if not waiting and on_wait is not None:
            on_wait()
        waiting = True
        return False

    def read_slot() -> bool:
        nonlocal window
        try:
            with llama_get("/props", PROBE_SECONDS, base_url=base_url) as response:
                reported = json.load(response)["default_generation_settings"]["n_ctx"]
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (401, 403):
                raise CredentialError("openai", status=e.code) from None
            if e.code == 503:
                return unavailable()
            raise ClientError(f"Could not read llama-server's active context size (HTTP {e.code})") from None
        except OSError:
            return unavailable()
        except (ValueError, KeyError, TypeError):
            raise ClientError("Could not read llama-server's active context size") from None
        if type(reported) is not int or reported <= CONTEXT_HEADROOM:
            raise ClientError("llama-server's active context is too small for the reply reserve")
        window = reported
        return True

    if not _wait_for(read_slot, WARM_TIMEOUT, 0.5):
        raise ClientError("llama-server did not report its context size before the model load deadline")
    return min(requested, window - CONTEXT_HEADROOM)


PS_SECONDS = 5


def _command_line(pid: int) -> str:
    """Command line of one server process. Raises when that can't be
    told (OSError, SubprocessError). On Windows the command line is read for
    that process alone (``pidctl.windows_command_line``), never from a listing
    of every process (``procs.table``: a PowerShell call a loaded machine may
    not answer within its limit, and then no server was ever stopped)."""
    if pidctl.WINDOWS:
        try:
            out = pidctl.windows_command_line(pid)[1]
        except ProcessLookupError:
            return ""
    else:
        out = spawn.read(["ps", "-ww", "-o", "command=", "-p", str(pid)], timeout=PS_SECONDS).stdout
    return out


def _is_ollama_serve(pid: int) -> bool:
    out = _command_line(pid)
    return "ollama" in out and "serve" in out


def _is_llama_server(pid: int) -> bool:
    command = _command_line(pid).strip()
    match = re.match(r'^"?(?:[^"\r\n]*[/\\])?llama-server(?:\.exe)?"?(?=\s|$)', command)
    return bool(match and " --api-key-file " in command[match.end():])


def _stop_group(pid: int, birth: str, grace: float) -> bool:
    """End the server born at ``birth`` and its model runners; False, with
    nothing ended, when ``pid`` is no longer that process.

    On POSIX, SIGTERM to its process group (it leads one: started with
    ``start_new_session``, and its runners share it), then SIGKILL to whatever
    is left after ``grace`` seconds. Windows has no group and no request: the
    server, if it is still the one born at ``birth``, and its descendants end
    at once, each identified by its birth and found by Windows' own snapshot
    (``pidctl.windows_end``), with no listing of every process through
    PowerShell."""
    from brindle import procs

    if pidctl.WINDOWS:
        try:
            began = int(birth)
        except ValueError:
            return False
        return pidctl.windows_end({pid: began}, listed=()) > 0
    if procs.birth_of(pid, steady=True) != birth:
        return False
    try:
        pidctl.terminate_tree(pid)
    except (ProcessLookupError, PermissionError):
        return False
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and procs.alive(pid):
        time.sleep(0.1)
    # With the server gone its group still holds the runners, and the pid isn't
    # given out while it does; another birth at the pid means the group emptied.
    if procs.birth_of(pid, steady=True) in (birth, None):
        try:
            pidctl.kill_tree(pid)
        except (ProcessLookupError, PermissionError):
            pass
    return True


def _running(agent, panes, now: float) -> bool:
    """Whether ``agent`` is at work or about to be: not paused or done, and its
    window alive or too new to have one."""
    from brindle import agents

    return agent.status not in ("paused", "done") and (
        agents.is_alive(agent, panes) or now - agent.created_at < START_GRACE)


class HostsUnknown(ValueError):
    """Which hosts the running sessions use can't be told."""


# agent_marks kind: the local hosts a native runner sends requests to, one a line
# (empty: none). Its profile may be edited, or overridden, after it chose them.
ENDPOINT_MARK = "native-endpoint"


def record_endpoint(db, agent_id: str, base_url: str, *, keep: bool = False) -> None:
    """Record where a native runner sends requests; ``keep``: as well as where it did."""
    hosts = set((db.mark(agent_id, ENDPOINT_MARK) or "").split()) if keep else set()
    if is_local(base_url, strict=True):
        hosts.add(_host(base_url))
    db.set_mark(agent_id, ENDPOINT_MARK, "\n".join(sorted(hosts)))


def _agent_hosts(db, agent) -> set[str]:
    """The local hosts a native agent sends requests to: what its runner recorded,
    or before it has started, what its launch profile (or recorded route) says.
    Raises HostsUnknown."""
    from brindle import agents
    from brindle.native import supervisor

    recorded = db.mark(agent.id, ENDPOINT_MARK)
    if recorded is not None:
        return set(recorded.split())
    if agent.transcript_path:      # it started, and its profile may not be what it read
        raise HostsUnknown(f"could not tell which server agent {agent.id} uses")
    try:
        profile = agents._base_launch_profile(agent, db.get_workspace(agent.workspace_id))
        profile = supervisor.recorded_route(db, agent, profile) or profile
        base = profile.base_url or ""
        if is_llama(base):     # the port goes by the model, whatever the URL says
            base = llama_base_url(profile.model)
        return {_host(base)} if is_local(base, strict=True) else set()
    except Exception:  # noqa: BLE001 - whatever stops the lookup, the use is unknown
        raise HostsUnknown(f"could not read the profile of agent {agent.id}") from None


def _host_users(db, *, gone: bool = False) -> dict[str, set[str]]:
    """Each local host some running brindle session uses, with the agents that
    hold it: a native agent for the hosts it sends requests to, and each
    session root (a chat) for the hosts its repo's native profiles point at.
    Running: not paused or done, and its window alive or too new to have one
    (``gone``: whatever its window, as for a chat whose CLI has just exited).
    Raises HostsUnknown, or TmuxError, when that can't be told."""
    from brindle import tmux

    from brindle.config import load_repo_config

    panes = tmux.list_panes()
    now = time.time()
    users: dict[str, set[str]] = {}

    def holds(a) -> bool:
        return a.status not in ("paused", "done") if gone else _running(a, panes, now)

    chats: dict[str, set[str]] = {}     # repo -> the session roots in it
    for a in db.list_agents():
        if a.provider == "native" and holds(a):
            for host in _agent_hosts(db, a):
                users.setdefault(host, set()).add(a.id)
        if a.mode == "interactive" and not a.parent_id and holds(a):
            ws = db.get_workspace(a.workspace_id)
            if ws:
                chats.setdefault(ws.repo_root, set()).add(a.id)
    for repo, ids in chats.items():
        try:
            load_repo_config(repo)    # listing profiles shrugs off a broken config; use must not
            servers = local_servers(repo)
        except (OSError, ValueError):
            raise HostsUnknown(f"could not read the agents of {repo}") from None
        for server in servers:
            users.setdefault(server.host, set()).update(ids)
    return users


def llama_agent_counts(db) -> dict[str, int]:
    """How many running agents hold each managed model: what a stop is refused for."""
    users = _host_users(db)
    return {model: len(users.get(_host(llama_base_url(model)), ())) for model in runtime.MODEL_PORTS}


def hosts_in_use(db) -> set[str]:
    """The local hosts some running brindle session uses (:func:`_host_users`)."""
    return set(_host_users(db))


def stop_unused(db, grace: float = 5.0, *, only: set[str] | None = None) -> list[str]:
    """Stop each local server brindle started that no running session uses,
    freeing the model it holds; ``only``: of these hosts. Never run on a timer: a
    model someone just started has no user yet. Returns one line per server stopped."""
    if not pids_path().exists():
        return []
    try:
        with filelock.locked(_server_lock(), blocking=False), ExitStack() as locks:
            return _stop_unused(db, grace, locks, only=only)
    except (BlockingIOError, HostsUnknown):     # unknown use: every server stays
        return []


def long_running(db, now: float | None = None) -> list[tuple[str, str, int]]:
    """Managed servers to tell the person about, once each: (occurrence, model,
    bytes). One qualifies when it holds much memory, has run for hours and no
    session is using it; it stays listed until it stops, so it is never news twice."""
    from brindle import procs, tmux

    if not pids_path().exists():
        return []
    now = time.time() if now is None else now
    ports = {urlparse(llama_base_url(model)).port: model for model in runtime.MODEL_PORTS}
    found, used = [], None
    for host, entry in _record_data().items():
        if not is_llama(host) or not isinstance(entry, dict):
            continue
        memory, at, birth, pid = (entry.get(k) for k in ("memory", "at", "birth", "pid"))
        if type(memory) is not int or memory < NOTICE_BYTES or not isinstance(at, float) or not birth:
            continue
        try:
            if procs.birth_of(pid, steady=True) != birth:
                continue
            if not entry.get("noticed"):
                if now - at < NOTICE_SECONDS:
                    continue
                used = hosts_in_use(db) if used is None else used
                if host in used:
                    continue
                with filelock.locked(_server_lock(), blocking=False):
                    records = _records()
                    if records.get(host) != (pid, birth):
                        continue    # stopped or replaced since it was read
                    _save_started(records, launch=(host, {"noticed": True}))
        except (OSError, subprocess.SubprocessError, spawn.Busy, HostsUnknown, tmux.TmuxError):
            continue
        found.append((f"{host}:{pid}:{birth}", ports[urlparse(host).port], memory))
    return found


def held_hosts(db) -> set[str]:
    """What a pause may free: the hosts in use before it. Empty when that can't be told."""
    from brindle import tmux

    if not pids_path().exists():
        return set()
    try:
        return set(_host_users(db, gone=True))
    except (OSError, HostsUnknown, tmux.TmuxError):
        return set()


def stop_llama(db, host: str, grace: float = 5.0) -> str:
    """Stop the managed server brindle started at ``host``, on the person's request:
    what :func:`stop_unused` does, for this one. Returns stopped, not_running,
    in_use (a running session uses it) or unknown (it can't be told to be ours, or
    wouldn't stop). BlockingIOError: a model is being loaded or removed."""
    # Not waited for: a removal holds it while it hashes gigabytes.
    with filelock.locked(_server_lock(), blocking=False):
        if host not in _records(strict=True):
            return "not_running"
        stopped = _stop_llama_locked(db, host, grace)
        if host in _records(strict=True):
            return "in_use" if host in hosts_in_use(db) else "unknown"
        # No line: its process had already ended.
        return "stopped" if stopped else "not_running"


def _stop_llama_locked(db, host: str, grace: float = 5.0, *, invalid: bool = False) -> list[str]:
    private_file.make_dir(llama_setup_lock().parent)
    with filelock.locked(llama_setup_lock(), blocking=False), ExitStack() as locks:
        return _stop_unused(db, grace, locks, only={host}, setup_locked=True, asked=True, invalid=invalid)


class ModelVerification:
    """One daemon watch's checks of the digest grant used to start the custom server."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.checked_at = None
        self.checked = None
        self.pending = None

    def sweep(self) -> None:
        from brindle import procs

        host = _host(llama_base_url(runtime.CUSTOM_MODEL))
        entry = _record_data().get(host)
        grant = entry.get("digest_grant") if isinstance(entry, dict) else None
        if not isinstance(grant, dict) or grant.get("required") is not True:
            self.checked = self.checked_at = self.pending = None
            return
        path_value, file_id = grant.get("path"), grant.get("id")
        if not isinstance(path_value, str) or not Path(path_value).is_absolute():
            return
        if not isinstance(file_id, str) or not re.fullmatch(r"gguf-[0-9a-f]{64}", file_id):
            return
        path = Path(path_value)
        fingerprint = runtime.model_fingerprint(path)
        pid, birth = _records(data={host: entry}).get(host, (None, None))
        if birth is None or pid is None:
            return
        now = self.clock()
        check = (pid, birth, path, file_id, fingerprint)
        failed = entry.get("verification_failed") is True
        if (not failed and self.checked == check and self.checked_at is not None
                and now - self.checked_at < MODEL_VERIFY_EVERY):
            return
        if procs.birth_of(pid, steady=True) != birth:
            return
        digest = None
        if not failed:
            if self.pending is not None and self.pending[0] == check:
                digest = self.pending[1]
            elif fingerprint is not None:
                try:
                    with runtime.model_hash_priority():
                        digest, opened = runtime.hash_model_file(path)
                except (OSError, ValueError):
                    pass  # A stable file that could not be read loses its identity.
                else:
                    if opened != fingerprint:
                        return
            self.pending = (check, digest)
            failed = digest is None or "gguf-" + digest != file_id
        with filelock.locked(_server_lock(), blocking=False):
            data = _record_data(strict=True)
            records = _records(strict=True, data=data)
            current = data.get(host, {})
            if (records.get(host) != (pid, birth) or not isinstance(current, dict)
                    or current.get("digest_grant") != grant or procs.birth_of(pid, steady=True) != birth):
                return
            if not current.get("verification_failed"):
                if not runtime.reconcile_model_identity(path, fingerprint, digest):
                    self.pending = None
                    return
                self.pending = None
                if not failed:
                    self.checked, self.checked_at = check, self.clock()
                    return
                try:
                    _save_started(records, launch=(host, {"verification_failed": True}))
                except OSError:
                    log.warning("Could not record the custom model verification failure before shutdown")
            # A revoked file admission applies even to a server with active clients.
            for line in _stop_llama_locked(None, host, invalid=True):
                log.warning("%s", line)


def _stop_unused(db, grace: float, locks: ExitStack, *, only: set[str] | None = None,
                 setup_locked: bool = False, asked: bool = False, invalid: bool = False) -> list[str]:
    from brindle import procs

    records = _records()
    if not records:
        return []
    in_use = set() if invalid else hosts_in_use(db)
    unknown = (OSError, subprocess.SubprocessError, HostsUnknown)
    lines = []
    for host, (pid, birth) in list(records.items()):
        if host in in_use or (only is not None and host not in only):
            continue
        try:
            llama = is_llama(host)
            actual_birth = procs.birth_of(pid, steady=True) if birth is not None else None
            if llama and actual_birth is None and procs.alive(pid):
                # Keep the record so runtime removal can refuse while this PID lives.
                continue
            identify = _is_llama_server if llama else _is_ollama_serve
            ours = birth is not None and actual_birth == birth and identify(pid)
            if llama and birth is not None and actual_birth == birth and not ours:
                continue
            if llama and ours:
                # Setup holds this until the server has loaded its model. Never
                # wait for it while holding the server record lock.
                if not setup_locked:
                    try:
                        locks.enter_context(filelock.locked(llama_setup_lock(), blocking=False))
                    except BlockingIOError:
                        continue
                    setup_locked = True
                if not invalid and host in hosts_in_use(db):
                    continue
        except unknown:
            continue     # can't be told: keep the record for the next sweep
        # Refused (spawn.Busy) past the request's deadline with nothing stopped
        # or forgotten; else the stop and the record run to their end.
        spawn.begin_write()
        if ours:
            try:
                stopped = _stop_group(pid, birth, grace)
                if stopped:
                    name = "llama-server" if llama else "ollama serve"
                    lines.append(f"stopped {name} at {host} (pid {pid}): "
                                 + ("model identity failed verification" if invalid else
                                    "asked to" if asked else "no brindle session uses it"))
                if llama and procs.alive(pid) and procs.birth_of(pid, steady=True) in (birth, None):
                    continue
            except unknown:
                continue
        del records[host]
    _save_started(records)
    return lines
