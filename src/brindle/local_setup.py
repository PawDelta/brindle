"""Local Ollama model setup for the CLI worker picker.

When a user picks a local Ollama model in ``brindle -s`` (the workers screen),
the picker calls :func:`setup_model` to make that model ready on this machine:

1. Check that the machine has enough physical memory for the model (for example,
   ``qwen3-coder:30b`` needs at least 24 GB of RAM) and return a fallback
   :class:`SetupResult` if memory is too small.
2. Check whether ``ollama`` is on ``PATH`` (via :func:`brindle.native.serve.ollama_available`).
   If not, never prompt without a TTY (return a fallback result immediately when
   non-interactive); otherwise ask for confirmation before running the install
   command, returning a fallback result if declined.
3. Ensure the local Ollama server is running using :mod:`brindle.native.serve`
   (:class:`~brindle.native.serve.Server`, :func:`~brindle.native.serve.reachable`,
   :func:`~brindle.native.serve.start_ollama`, :func:`~brindle.native.serve.wait_reachable`).
4. Pull the model with ``ollama pull <model>``, streaming progress output lines
   to ``say``.
5. Verify that the model is present in Ollama's ``GET /api/tags`` catalog and
   return a ready :class:`SetupResult` (or a fallback result with the reason).
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from brindle import config, filelock, spawn
from brindle.native import runtime, serve

DEFAULT_MODEL = "qwen3-coder:30b"
DEFAULT_HOST = "http://localhost:11434"
DEFAULT_CONTEXT_TOKENS = 32_000
MIN_MEMORY_GB = 24.0
TAGS_TIMEOUT = 5.0
INSTALL_CMD = ("brew", "install", "ollama")

MODEL_MEMORY_GB: dict[str, float] = {
    "qwen3-coder:30b": 24.0,
    "qwen2.5-coder:32b": 24.0,
    "qwen2.5-coder:14b": 12.0,
    "qwen2.5-coder:7b": 8.0,
}


@dataclass(frozen=True)
class SetupResult:
    """Outcome of preparing a local model for worker routing."""

    ready: bool
    model: str = DEFAULT_MODEL
    reason: str = ""
    fallback: bool = False
    status: str = "ready"
    code: str = ""          # setup_runtime's failures: stable, where ``reason`` is for people
    cause: str = ""         # why a download stopped: interrupted | checksum | disk_full
    free: int | None = None     # bytes of memory, or of disk for disk_full, when too few
    needed: int | None = None

    def __bool__(self) -> bool:
        return self.ready


class MemoryShortage(str):
    """Why a model doesn't fit in memory, with the bytes it was judged on."""

    free: int | None
    needed: int | None

    def __new__(cls, text: str, free: int | None = None, needed: int | None = None):
        self = super().__new__(cls, text)
        self.free, self.needed = free, needed
        return self


def _shortage(text: str, free_gb: float, needed_gb: float) -> MemoryShortage:
    return MemoryShortage(text, max(0, int(free_gb * 2**30)), int(needed_gb * 2**30))


def _cause(error: BaseException | None) -> str:
    if isinstance(error, runtime.DownloadError):
        return error.cause
    if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
        return "disk_full"
    if isinstance(error, (ConnectionError, TimeoutError, http.client.HTTPException)):
        return "interrupted"
    return ""


def _ready(model: str) -> SetupResult:
    return SetupResult(ready=True, model=model, reason="", fallback=False, status="ready")


def _fallback(model: str, reason: str, code: str = "", error: BaseException | None = None) -> SetupResult:
    numbers = reason if isinstance(reason, MemoryShortage) else error
    return SetupResult(ready=False, model=model, reason=str(reason), fallback=True, status="fallback", code=code,
                       cause=_cause(error), free=getattr(numbers, "free", None),
                       needed=getattr(numbers, "needed", None))


def required_memory_gb(model: str = DEFAULT_MODEL) -> float:
    """Minimum physical memory (in GiB) required to run ``model`` locally."""
    return MODEL_MEMORY_GB.get(model, MIN_MEMORY_GB)


def machine_memory_gb() -> float:
    """Total physical memory on this machine in GiB, or 0.0 when it can't be told."""
    return config._memory_gb()


def free_memory_gb() -> float:
    """Currently available RAM, without counting swap, in GiB."""
    if sys.platform == "darwin":
        # free_count already includes speculative pages (mach/vm_statistics.h);
        # compressed or inactive application pages are not room for a new model.
        return _mac_vm_stats()[0] * os.sysconf("SC_PAGE_SIZE") / 2**30
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024 / 2**30
    raise OSError("cannot read free RAM")


def _mac_vm_stats():
    """macOS ``vm_statistics64`` as 32-bit words. Raises OSError."""
    import ctypes

    libc = ctypes.CDLL(None)
    stats = (ctypes.c_uint32 * 38)()
    count = ctypes.c_uint32(len(stats))
    libc.mach_host_self.restype = ctypes.c_uint32
    if libc.host_statistics64(libc.mach_host_self(), 4, ctypes.byref(stats), ctypes.byref(count)) != 0:
        raise OSError("cannot read free RAM")
    return stats


def file_cache_gb() -> float:
    """Inactive file cache macOS can drop for a new model, in GiB; 0 elsewhere
    (Linux and Windows already count it as available)."""
    if sys.platform != "darwin":
        return 0.0
    stats = _mac_vm_stats()
    # inactive_count and external_page_count (file-backed): only pages that can
    # be both, so application memory is never counted.
    return min(stats[2], stats[34]) * os.sysconf("SC_PAGE_SIZE") / 2**30


def memory_problem(profile) -> str | None:
    """A fresh memory check for local native profiles; unknown size fails closed."""
    if profile.provider != "native":
        return None
    return endpoint_memory_problem(profile.base_url or "", profile.model or "")


def endpoint_memory_problem(base_url: str, model: str, ollama: bool | None = None,
                            choice: runtime.Selection | None = None, *, context: int = 0) -> str | None:
    """Check free RAM against the Ollama or managed llama model plus margin.

    Remote and unmanaged non-Ollama servers skip this check. ``ollama`` is
    the caller's prior discovery, when available. Failed discovery and
    unknown memory or size for a managed runtime prevent loading."""
    try:
        if not serve.is_local(base_url, strict=True):
            return None
    except ValueError as e:
        return str(e)
    llama = serve.is_llama(base_url)
    if not llama and ollama is None:
        from brindle.native import client, runner

        ollama = runner.ollama_kind(client.Endpoint(base_url, model), TAGS_TIMEOUT)
    if not llama and ollama is False:
        return None
    if not llama and ollama is None:
        return f"cannot tell whether {base_url} is Ollama, so cannot verify free memory for {model}"
    host = base_url.rstrip("/").removesuffix("/v1")
    try:
        total, loading = serve.llama_memory_reservations() if llama and context else (0, 0)
        free = config.windows_memory()[1] / 2**30 if llama and sys.platform == "win32" else free_memory_gb()
        margin = float(os.environ.get("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "4"))
        if margin < 0 or not margin < float("inf"):
            raise ValueError("invalid margin")
        if llama:
            choice = choice or runtime.selection(model)
            size = choice.size / 2**30 if choice.size is not None else 0
            if not 0 < size < float("inf") or not 0 < free < float("inf"):
                raise ValueError("unknown model size or free memory")
            if context:
                size += context * serve.CONTEXT_BYTES_PER_TOKEN / 2**30
                physical = machine_memory_gb()
                if not 0 < physical < float("inf"):
                    raise ValueError("unknown physical memory")
                if total:
                    # File cache can contain the weights of a managed server.
                    free = min(free - loading / 2**30, physical - total / 2**30)
                else:
                    cache = file_cache_gb() if free < size + margin else 0.0
                    if not 0 <= cache < float("inf"):
                        raise ValueError("unknown file cache size")
                    free = min(free + cache, physical)
                if free < size + margin:
                    return _shortage(f"insufficient free memory for {model}: {free:.1f} GiB available, "
                                     f"{size:.1f} GiB for weights and context + {margin:g} GiB margin",
                                     free, size + margin)
                return None
            if free >= size + margin:
                return None
            # A just-downloaded model fills the file cache, which would
            # otherwise refuse the first start.
            cache = file_cache_gb()
            if not 0 <= cache < float("inf"):
                raise ValueError("unknown file cache size")
            free += cache
            resident = size if serve.llama_model_resident(choice.alias, base_url) else 0.0
            if free + resident < size + margin:
                return _shortage(f"insufficient free memory for {model}: {free:.1f} GiB free, "
                                 f"{size:.1f} GiB model ({resident:.1f} GiB resident) + {margin:g} GiB margin",
                                 free + resident, size + margin)
            return None
        sizes = []
        resident = 0.0
        for path in ("/api/ps", "/api/tags"):
            with urllib.request.urlopen(host + path, timeout=TAGS_TIMEOUT) as response:
                data = json.load(response)
            for entry in data.get("models", []):
                name = entry.get("name") or entry.get("model")
                if name not in (model, model + ":latest"):
                    continue
                size = float(entry["size"]) / 2**30
                if not 0 < size < float("inf"):
                    raise ValueError("invalid model size")
                sizes.append(size)
                if path == "/api/ps":
                    resident = size
        if not sizes:
            return f"cannot determine local model size for {model}"
        size = max(sizes)
        if free + resident < size + margin:
            return _shortage(f"insufficient free memory for {model}: {free:.1f} GiB free, "
                             f"{size:.1f} GiB model ({resident:.1f} GiB resident) + {margin:g} GiB margin",
                             free + resident, size + margin)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError, spawn.Busy):
        return f"cannot verify free memory and local model size for {model}"
    return None


def is_tty() -> bool:
    """Whether standard input is an interactive terminal."""
    return sys.stdin.isatty()


def _tty_confirm(prompt: str) -> str:
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        return ""


def _confirmed(answer: bool | str) -> bool:
    return answer if isinstance(answer, bool) else answer.strip().lower() in ("y", "yes")


def _run_streaming(
    argv: list[str],
    say: Callable[[str], None],
    env: dict[str, str] | None = None,
) -> bool:
    """Run ``argv`` with combined output, forwarding each non-empty progress line to ``say``."""
    try:
        proc = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except OSError:
        return False
    if proc.stdout is not None:
        for raw in proc.stdout:
            line = raw.strip()
            if line:
                say(line)
    return proc.wait() == 0


def install_ollama(say: Callable[[str], None] = print) -> bool:
    """Install Ollama via ``INSTALL_CMD`` and verify that ``ollama`` is then on ``PATH``."""
    say("Installing Ollama (`brew install ollama`)...")
    if not _run_streaming(list(INSTALL_CMD), say):
        return False
    return serve.ollama_available()


def pull_model(
    server: serve.Server,
    model: str,
    say: Callable[[str], None] = print,
) -> bool:
    """Pull ``model`` onto ``server`` with ``ollama pull``, streaming progress output to ``say``."""
    say(f"Pulling {model}...")
    return _run_streaming(["ollama", "pull", model], say, env=serve.ollama_env(server))


def _get_tags_json(url: str, timeout: float = TAGS_TIMEOUT) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def verify_tags(
    host: str,
    model: str,
    *,
    timeout: float = TAGS_TIMEOUT,
    get_json: Callable[[str, float], dict] | None = None,
) -> bool:
    """Return True when ``model`` is listed by Ollama's ``GET <host>/api/tags`` endpoint."""
    url = serve._host(host) + "/api/tags"
    fetch = get_json or _get_tags_json
    try:
        data = fetch(url, timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    items = data.get("models") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return False
    names = {
        str(m.get("name") or m.get("model") or "")
        for m in items
        if isinstance(m, dict)
    }
    candidates = {model, f"{model}:latest"} if ":" not in model else {model}
    return bool(candidates & names)


def setup_model(
    model: str = DEFAULT_MODEL,
    *,
    host: str = DEFAULT_HOST,
    context_tokens: int = DEFAULT_CONTEXT_TOKENS,
    min_memory_gb: float | None = None,
    memory_gb: float | None = None,
    tty: bool | None = None,
    ask: Callable[[str], bool | str] | None = None,
    say: Callable[[str], None] = print,
    log: Path | None = None,
    get_json: Callable[[str, float], dict] | None = None,
) -> SetupResult:
    """Make ``model`` ready on local Ollama, or return a fallback :class:`SetupResult`."""
    avail_gb = machine_memory_gb() if memory_gb is None else float(memory_gb)
    need_gb = required_memory_gb(model) if min_memory_gb is None else float(min_memory_gb)
    if avail_gb < need_gb:
        return _fallback(
            model,
            f"{model} needs at least {need_gb:g} GB of memory (this machine has {avail_gb:.0f} GB); "
            "falling back to a non-local worker model",
        )

    if not serve.ollama_available():
        has_tty = is_tty() if tty is None else tty
        if not has_tty:
            return _fallback(
                model,
                "Ollama is not installed and cannot prompt for installation without a TTY",
            )
        prompt_fn = ask or _tty_confirm
        if not _confirmed(prompt_fn("Ollama is not installed. Install Ollama now? [y/N] ")):
            return _fallback(
                model,
                "Ollama installation was declined; falling back to another worker model",
            )
        if not install_ollama(say=say):
            return _fallback(
                model,
                "Failed to install Ollama (`brew install ollama`)",
            )

    server = serve.Server(
        host=serve._host(host),
        models=[model],
        profiles=["dev.qwen3-coder"],
        context_tokens=context_tokens,
    )
    if not serve.reachable(server):
        serve.start_ollama(server, log=log)
        if not serve.wait_reachable(server):
            return _fallback(
                model,
                f"Ollama server at {server.host} did not become reachable",
            )

    if not pull_model(server, model, say=say):
        return _fallback(
            model,
            f"Failed to pull {model} with `ollama pull {model}`",
        )

    if not verify_tags(server.host, model, get_json=get_json):
        return _fallback(
            model,
            f"{model} was not found in Ollama's /api/tags after pull",
        )
    return _ready(model)


class _Withdrawn(ValueError):
    """What was confirmed no longer holds."""

    def __init__(self, message: str, code: str = "changed"):
        super().__init__(message)
        self.code = code


def download_model(
    model: str,
    *,
    say: Callable[[str], None] = print,
    progress: runtime.OnProgress | None = None,
    check: Callable[[], object] | None = None,
) -> SetupResult:
    """Download and verify one of the managed runtime's models, without starting it.
    ``check``: raises when it may no longer be fetched."""
    report = {} if progress is None else {"progress": progress}
    if check is not None:
        report["check"] = check
    try:
        runtime.ensure_model(model, say, **report)
    except _Withdrawn as e:
        return _fallback(model, str(e), e.code)
    except RuntimeError as e:
        return _fallback(model, str(e), "model", e)
    except OSError as e:
        return _fallback(model, f"Could not install {model} ({e.strerror or type(e).__name__})", "model", e)
    except (ValueError, http.client.HTTPException) as e:
        return _fallback(model, f"Could not download or verify {model}", "model", e)
    return _ready(model)


def setup_runtime(
    repo_root: str | Path | None = None,
    *,
    model: str | None = None,
    say: Callable[[str], None] = print,
    progress: runtime.OnProgress | None = None,
    expected: runtime.Selection | None = None,
    user_only: bool = False,
    authorize: Callable[[], object] | None = None,
) -> SetupResult:
    """Install and start brindle's managed runtime, without saving a routing pick.
    ``model``: the built-in model the person chose, else the one for this machine.
    ``progress`` gets each phase and the bytes of each file. ``expected``: what the
    person confirmed; anything else selected by now is refused before a download.
    The selected model, custom files and flags are checked again by the server
    immediately before process admission."""
    import tarfile

    from brindle.native import runner
    from brindle.service.errors import ServiceError

    report = {} if progress is None else {"progress": progress}
    if progress is not None:
        progress(runtime.Progress("prepare"))
    preferred = runtime.PREFERRED_MODEL
    changed = "The local runtime selection changed during setup"
    if not runtime.supported():
        return _fallback(preferred, "The local runtime requires macOS on Apple Silicon", "unsupported")

    def settings() -> tuple[int, int]:
        cfg = config.load_repo_config(repo_root or ".", user_only=user_only or repo_root is None)
        if not cfg.local_models or cfg.local_runtime is False:
            raise ValueError("The local runtime is disabled in settings")
        return serve.llama_settings(cfg, DEFAULT_CONTEXT_TOKENS)

    memory = machine_memory_gb()
    try:
        spec = runtime.setup_model(memory, model)
    except (OSError, ValueError):
        return _fallback(preferred, "Could not read the user runtime settings", "settings")
    if spec is None:
        return _fallback(preferred, f"No local runtime model fits this machine's {memory:.0f} GiB of memory", "no_model")

    model = spec.name
    root = None if repo_root is None else str(repo_root)
    server = serve.Server(serve.llama_base_url(model).removesuffix("/v1"), models=[model])
    try:
        context, parallel = settings()
        choice = runtime.selection(model)
    except ValueError as e:
        return _fallback(model, str(e), "settings")
    except OSError:
        return _fallback(model, "Could not read the user runtime settings", "settings")
    if expected is not None and choice != expected:
        return _fallback(model, changed, "changed")
    if authorize is not None:
        authorize()  # preserve early caller refusal before any downloads
    try:
        serve._launch_policy(root, model, server.profiles, choice)
    except serve.LaunchDenied as e:
        return _fallback(model, str(e), e.code)
    if choice.unverified:
        say("User-supplied GGUF model and adapter files are unverified.")
    try:
        answered, served = runner.llama_status(replace(server.endpoint, model=choice.alias), serve.PROBE_SECONDS)
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError, spawn.Busy) as e:
        return _fallback(model, "Could not check the running llama-server", "launch", e)
    if answered and not serve.llama_owned(server.host):
        return _fallback(model, "unowned llama-server on the reserved port; refusing to use it", "other_server")

    def recheck() -> str | None:
        if authorize is not None:
            authorize()
        try:
            settings()
            grant = serve._launch_policy(root, model, server.profiles, choice)
            current = runtime.selection(model)
        except serve.LaunchDenied as e:
            raise _Withdrawn(str(e), e.code) from None
        except (OSError, ValueError) as e:
            raise _Withdrawn(str(e)) from None
        if current != choice:
            raise _Withdrawn(changed)
        return grant

    def finish_setup(*, check_owner: bool = False) -> SetupResult:
        try:
            grant = recheck()
            if grant is not None:
                serve.require_model_verification(server.host, choice, grant)
            else:
                if check_owner and not serve.llama_owned(server.host):
                    return _fallback(model, "unowned llama-server on the reserved port; refusing to use it", "other_server")
                serve.require_model_identity(server.host)
        except (_Withdrawn, serve.LaunchDenied, ServiceError) as e:
            return _fallback(model, str(e), e.code)
        except (BlockingIOError, spawn.Busy):
            return _fallback(model, "The local runtime is busy updating its server record", "launch")
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return _fallback(model, "Could not verify the running llama-server", "launch", e)
        return _ready(model)

    if served is True:
        if progress is not None:
            progress(runtime.Progress("launch"))
        return finish_setup(check_owner=True)
    if served is False:
        return _fallback(model, f"The running llama-server does not serve the selected configuration for {model}",
                         "other_server")
    try:
        with filelock.locked(serve._server_lock()):
            if not serve.llama_server_present(server.host, answered):
                if problem := endpoint_memory_problem(
                    server.host, model, None, choice, context=serve.llama_context_size(context, parallel)
                ):
                    return _fallback(model, problem, "memory")
    except (OSError, ValueError, subprocess.SubprocessError, spawn.Busy):
        return _fallback(model, "Could not verify local runtime memory", "memory")

    try:
        runtime.ensure_engine(say, **report)
    except RuntimeError as e:
        return _fallback(model, str(e), "engine", e)
    except OSError as e:
        return _fallback(model, f"Could not install the llama.cpp engine ({e.strerror or type(e).__name__})",
                         "engine", e)
    except (ValueError, http.client.HTTPException, tarfile.TarError) as e:
        return _fallback(model, "Could not download or verify the pinned llama.cpp engine", "engine", e)
    if choice.weights is None and not (
            downloaded := download_model(model, say=say, progress=progress, check=recheck)):
        return downloaded

    if progress is not None:
        progress(runtime.Progress("launch"))
    try:
        with filelock.locked(serve.llama_setup_lock(), shared=True):
            context, parallel = settings()
            proc = serve.start_llama(server, context_tokens=context, parallel=parallel,
                                     repo_root=root, expected=choice)
            if serve.wait_reachable(server, serve.WARM_TIMEOUT, proc=proc, expected=choice):
                return finish_setup()
    except ValueError as e:
        # start_llama checks memory again under its lock, and raises what it found.
        if e.args and isinstance(e.args[0], MemoryShortage):
            return _fallback(model, e.args[0], "memory")
        return _fallback(model, str(e), getattr(e, "code", "launch"))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return _fallback(model, "Could not start llama-server", "launch")
    if proc is not None and (status := proc.poll()) is not None:
        return _fallback(model, f"llama-server exited with status {status} before {model} was ready", "launch")
    return _fallback(model, f"llama-server did not become ready with {model}", "launch")


__all__ = [
    "DEFAULT_CONTEXT_TOKENS",
    "DEFAULT_HOST",
    "DEFAULT_MODEL",
    "INSTALL_CMD",
    "MIN_MEMORY_GB",
    "MODEL_MEMORY_GB",
    "SetupResult",
    "download_model",
    "install_ollama",
    "is_tty",
    "machine_memory_gb",
    "pull_model",
    "required_memory_gb",
    "setup_model",
    "setup_runtime",
    "verify_tags",
]
