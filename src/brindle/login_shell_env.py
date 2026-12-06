"""Proxy and certificate settings of the person's login shell, for the
provider CLIs brindle launches.

The app's daemon is started by launchd with a Finder-launched app's
environment (daemon.rs ``daemon_plist``): no ``HTTPS_PROXY``, no
``NODE_EXTRA_CA_CERTS``. A CLI started from the person's terminal has them,
so a company's MCP hosts behind its proxy answered there and dropped in
brindle only.

When the daemon starts it runs the person's login shell once, without a
terminal (``$SHELL -l -c``, stdin closed, LIMIT seconds). The shell prints
only the names in ALLOWED, and of those only the ones whose values pass
``valid`` are kept. Nothing else of the shell's environment is asked for or
kept: never ``PATH``, ``NODE_OPTIONS``, ``DYLD_*``, ``LD_*`` or a
``*_PRELOAD``. A shell that hangs, fails or exits non-zero gives nothing.

What was read stays in this process's memory, and leaves it only for the
environment of a provider CLI: one the daemon launches, or one whose pane
asks for its own (below). The daemon's own activity-ping requests go through
the proxy it names too (``proxy_settings``). It is never logged, stored, put
in a message or shown: this module has no logger, and nothing it raises or
returns outside ``for_launch``, ``fetch`` and ``proxy_settings`` carries a
value.

A launch by the daemon (agents._window_environment: a session's own CLI, and
every agent of a session it brings back) adds those settings to the provider
CLI's own environment, and only the ones it would otherwise start without.

Only the daemon reads, and only what it read is ever added. A worker is
launched by a helper under its supervisor's CLI, whose environment an agent
can set (``HTTPS_PROXY=... brindle ...`` from its shell): proxy and CA
settings taken from there, or from a login shell started there, would let an
agent route another agent's traffic, and its credentials, through a proxy of
its choosing. So such a launch adds nothing itself, and its helper never
holds a value. Instead the pane asks the daemon as it starts: its command
runs through a shim (``shim``, ``start_pane``) that asks over the daemon's
Unix socket (``fetch``), sets what it is given and becomes the command. The
daemon knows the pane by the calling process (brindle.daemon.launch_env) and
answers only that agent's own pane, with only what its own launch of that
agent would have added. The shim takes only allowed names with valid values
from the answer, and never one its environment has already. With no daemon,
a refusal, or no answer within FETCH_SECONDS, the command starts as it did
before: without them.

``login_shell_env: "off"`` in ~/.brindle/config.json turns all of it off.

The activity ping (brindle.active_ping) takes its opt-outs and proxy
settings from that same one read. brindle never runs an interactive shell,
but a login shell runs the person's login profile and anything it sources
(~/.zprofile and ~/.zlogin, plus ~/.zshenv, for zsh; ~/.bash_profile, which
often sources ~/.bashrc, for bash; fish reads config.fish), so what those
set counts as theirs. Of the read's output the ping keeps,
apart from what a launch is given, the opt-outs and every proxy setting
whatever its value (_ping_setting): a proxy it can't use must stop its
send, never be dropped so that the send goes direct. Only a read that
failed (or reads turned off, so none ran) leaves the daemon not knowing
them (opt_outs_known): the app's sends then stay home. Windows has no login
shell: there the read answers at once, finding nothing, and the daemon's own
environment holds them. What the ping reads here is never added to a launch.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Callable, Mapping
from urllib.parse import urlsplit

from brindle import pidctl

SETTING = "login_shell_env"
LIMIT = 5.0             # seconds the login shell gets to print its environment
MAX_VALUE = 4096        # bytes: longer than any proxy URL or path
FETCH_PATH = "/v1/launch-env"   # where a pane asks the daemon (brindle.daemon.launch_env)
FETCH_SECONDS = 10.0    # how long a pane waits for the daemon's answer before it starts without
SHIM = "_launch-env"    # ``brindle _launch-env <agent> -- <command>``: see brindle.entry

PROXIES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")
HOST_LISTS = ("NO_PROXY", "no_proxy")
PATHS = ("NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
         "CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY")
PASSPHRASE = "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE"
# The activity ping's opt-outs (brindle.active_ping), set in a shell profile:
# the desktop app's daemon honours them too, and so do the CLIs it launches,
# all but the air gap, which only the ping reads from here (PING_ONLY).
OPT_OUTS = ("BRINDLE_NO_ACTIVE_PING", "DO_NOT_TRACK", "BRINDLE_AIRGAP")
PING_ONLY = frozenset({"BRINDLE_AIRGAP"})
# Claude Code's client certificate: no other provider's CLI is handed it.
CLAUDE_ONLY = frozenset({"CLAUDE_CODE_CLIENT_CERT", "CLAUDE_CODE_CLIENT_KEY", PASSPHRASE})
# Every name that is ever read. Nothing is added by config, a profile or the shell.
ALLOWED = frozenset({*PROXIES, *HOST_LISTS, *PATHS, PASSPHRASE, *OPT_OUTS})

_PROXY_SCHEMES = frozenset({"http", "https", "socks", "socks4", "socks4a", "socks5", "socks5h"})
# One NO_PROXY entry: a host, a domain (".corp.example", "*.corp.example"), an
# address or a network, with an optional port.
_HOST = re.compile(r"[A-Za-z0-9*._-]+(:\d+)?(/\d+)?|\[?[0-9A-Fa-f:.]+\]?(:\d+)?(/\d+)?")
# What the login shell itself is started with: enough to find the person's
# profile, none of the daemon's own settings or secrets.
_SHELL_ENV = ("HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG")
# What the login shell runs: /bin/sh printing the allowed names it inherited
# as NUL-terminated NAME=value records, and nothing else of the environment
# (`env -0` would print all of it, and older macOS has no -0). MARK, a record
# of its own, comes before the first and after the last: whatever the
# person's profile prints (a banner, with or without "=" in it) is outside
# them and never read. No single quote in it: it is handed to the shell
# inside one, which zsh, bash and fish read alike.
MARK = "brindle-login-shell-env"


def _printer(names) -> str:
    return (f'printf "\\0%s\\0" {MARK}; '
            "for n in " + " ".join(sorted(names)) + '; do eval "v=\\${$n-}"; '
            'if [ -n "$v" ]; then printf "%s=%s\\0" "$n" "$v"; fi; done; '
            f'printf "%s\\0" {MARK}')


_PRINT = _printer(ALLOWED)
PING_OPT_OUTS = OPT_OUTS


def enabled() -> bool:
    from brindle import config

    return config.login_shell_env_setting()


def _plain(value: str) -> bool:
    """Not empty, not huge, and nothing in it but printable text."""
    return (0 < len(value.encode("utf-8", "replace")) <= MAX_VALUE
            and not any(ord(c) < 32 or ord(c) == 127 or c == "�" for c in value))


def _proxy(value: str) -> bool:
    try:
        url = urlsplit(value)
        url.port     # raises on a port that is no port
    except ValueError:
        return False
    return url.scheme in _PROXY_SCHEMES and bool(url.hostname) and " " not in value


def _host_list(value: str) -> bool:
    hosts = [h.strip() for h in value.split(",") if h.strip()]
    return bool(hosts) and all(_HOST.fullmatch(h) for h in hosts)


def _path(name: str, value: str) -> bool:
    """An existing file or directory, by its absolute path (a directory list
    for SSL_CERT_DIR, as OpenSSL reads it)."""
    paths = value.split(os.pathsep) if name == "SSL_CERT_DIR" else [value]
    return all(os.path.isabs(p) and (os.path.isfile(p) or os.path.isdir(p)) for p in paths)


def valid(name: str, value: str) -> bool:
    """Whether ``value`` is what ``name`` is for: a proxy an http(s) or socks
    URL, NO_PROXY a list of hosts, a certificate, key or bundle a file or
    directory that exists. The passphrase and the opt-outs are only checked
    for being text."""
    if name not in ALLOWED or not _plain(value):
        return False
    if name in PROXIES:
        return _proxy(value)
    if name in HOST_LISTS:
        return _host_list(value)
    return name == PASSPHRASE or name in OPT_OUTS or _path(name, value)


def _ping_setting(name: str, value: str) -> bool:
    """What the ping keeps of the login read: its opt-outs (text), and every
    proxy setting whatever it holds, so that one it can't use (a scheme it
    doesn't speak, a URL that is none) stops its send (active_ping._proxy_for)
    rather than being dropped, which would send it direct."""
    if name in PROXIES or name in HOST_LISTS:
        return bool(value)
    return name in OPT_OUTS and _plain(value)


def parse(output: bytes, accept: Callable[[str, str], bool] = valid) -> dict[str, str]:
    """The settings ``accept`` takes (allowed, valid ones) among the
    NUL-terminated NAME=value records between the shell's two MARK records.
    What the person's profile printed before the first or after the last is
    not looked at; output without both (a shell cut short) gives nothing."""
    mark = MARK.encode()
    _, began, rest = output.partition(b"\0" + mark + b"\0")
    records = rest.split(b"\0")
    if not began or mark not in records:
        return {}
    found: dict[str, str] = {}
    for record in records[:records.index(mark)]:
        name, eq, value = record.decode("utf-8", "replace").partition("=")
        if eq and accept(name, value):
            found[name] = value
    return found


def _login_shell(environ: Mapping[str, str]) -> str | None:
    if pidctl.WINDOWS:     # no login shell there, whatever Git Bash sets SHELL to
        return None
    shell = environ.get("SHELL") or ""
    if not shell:
        try:
            import pwd

            shell = pwd.getpwuid(os.getuid()).pw_shell
        except (ImportError, KeyError, OSError):
            return None
    return shell if os.path.isabs(shell) else None


def _run(argv: list[str], **kw):
    """The login shell, through brindle's one gate for processes: its stdin
    closed, its own session, stopped (the whole group) at its time limit."""
    from brindle import spawn

    return spawn.read(argv, **kw)


def read(run: Callable | None = None, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Run the person's login shell once, without a terminal, and return the
    allowed, valid settings it exports. {} when it can't be run, runs past
    LIMIT, or exits non-zero; what went wrong is deliberately not reported,
    since a failed run's output and error carry the shell's environment."""
    output = _read_output(run, environ)
    return {} if output is None else parse(output)


def _read_output(run: Callable | None = None, environ: Mapping[str, str] | None = None) -> bytes | None:
    """The login shell's output (``$SHELL -l -c``, never ``-i``: it runs the
    person's login profile and anything that sources, such as ~/.bashrc from
    ~/.bash_profile, or fish's config.fish), or None when it can't be run,
    runs past LIMIT, exits non-zero or is cut short before its closing mark."""
    environ = os.environ if environ is None else environ
    shell = _login_shell(environ)
    if shell is None:
        return None
    try:
        proc = (run or _run)([shell, "-l", "-c", f"/bin/sh -c '{_PRINT}'"], text=False, timeout=LIMIT,
                             env={k: environ[k] for k in _SHELL_ENV if k in environ})
    except Exception:  # noqa: BLE001 - a hang, a missing shell, no room: nothing is read
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None
    if proc.stdout.count(MARK.encode() + b"\0") < 2:     # cut short before its closing mark
        return None
    return proc.stdout


def _yes(value: str, name: str) -> bool:
    # As the ping reads a value (active_ping.says_off).
    from brindle import active_ping

    return active_ping.says_off(value, name)


# What the daemon's one read found: in memory only, for this process's launches.
_values: dict[str, str] = {}
# What the ping keeps of that same read (_ping_setting): opt-outs and proxies.
_opt_outs: dict[str, str] = {}
# Whether that read answered (opt-outs or none): until it has, the ping
# can't tell "no opt-out" from "couldn't look" (opt_outs_known).
_opt_outs_read: bool = False
_loading: threading.Thread | None = None
_load_lock = threading.Lock()
# Whether this process is the one that reads (the daemon): its own launches add
# the settings, so their panes have nothing to ask for (asks_daemon).
_reader = False


def load(run: Callable | None = None) -> None:
    """Read the login shell once at daemon start, if login-shell reads are
    enabled: what a launch adds, and what the ping keeps (its opt-outs and
    proxies). An opt-out found is kept for good at once, so a command's
    send honours it too."""
    global _values, _opt_outs, _opt_outs_read, _reader
    _reader = True
    if not enabled():
        _values, _opt_outs, _opt_outs_read = {}, {}, False
        return
    if pidctl.WINDOWS:
        # No login shell exists there (_login_shell): nothing to read, so the
        # read has answered, finding nothing. The person's settings are in the
        # daemon's own environment, which the ping reads as well.
        _values, _opt_outs, _opt_outs_read = {}, {}, True
        return
    output = _read_output(run)
    if output is None:
        _values, _opt_outs, _opt_outs_read = {}, {}, False
        return
    _values, _opt_outs, _opt_outs_read = parse(output), parse(output, _ping_setting), True
    if any(_yes(_opt_outs.get(name, ""), name) for name in PING_OPT_OUTS):
        from brindle import active_ping

        active_ping.note_environment_opt_out()


def load_in_background() -> None:
    """``load`` off the daemon's way, so a slow profile never holds up its
    start. A launch waits for it (for_launch), at most the shell's limit."""
    global _loading, _reader
    _reader = True
    with _load_lock:
        _loading = threading.Thread(target=load, name="brindle-login-shell-env", daemon=True)
        _loading.start()


def wait_loaded() -> None:
    """Wait for the daemon's bounded shell read (at most LIMIT)."""
    with _load_lock:
        loader = _loading
    if loader is not None and loader is not threading.current_thread():
        loader.join()


def read_value(name: str, *, wait: bool = True) -> str | None:
    """What the daemon's read of the login shell found for ``name`` (waiting
    for it, at most the shell's limit, unless ``wait`` is False: then what
    it found so far). None in any other process."""
    if wait:
        wait_loaded()
    return _opt_outs.get(name, _values.get(name))


def opt_outs_known(*, wait: bool = True) -> bool:
    """Whether this process (the daemon) read the ping's opt-outs from the
    login shell, waiting for that read (unless ``wait`` is False: then
    whether it has answered yet), with reading the login shell turned on:
    False when the read failed, ran over, never ran or hasn't answered, or
    the person turned the reads off (then none runs), so the app's send
    stays home. The read takes the ping's state lock when it finds an
    opt-out (load), so a caller holding that lock never waits for it
    (active_ping._locked waits before taking the lock instead)."""
    if wait:
        wait_loaded()
    return _opt_outs_read is True and enabled()


def proxies_known(*, wait: bool = True) -> bool:
    """Whether the proxies the daemon's own requests go by are known: in any
    process but the daemon (which reads no shell), or once the daemon's read
    answered. A read that failed, hasn't answered or is turned off
    (``login_shell_env: off``: the profile may still name a proxy) leaves
    them unknown: the ping, its forget included, then sends nothing rather
    than go direct past a proxy the shell may name."""
    if wait:
        wait_loaded()
    return not _reader or (enabled() and _opt_outs_read is True)


def proxy_settings(*, wait: bool = True) -> dict[str, str]:
    """The proxy settings (PROXIES, HOST_LISTS) the daemon's read of the
    login shell found, for the daemon's own requests (the activity ping's,
    brindle.active_ping), waiting for that read unless ``wait`` is False:
    every one it exports, the ones a launch isn't given (_ping_setting)
    included. Nothing when turned off, and nothing in any other process."""
    if not enabled():
        return {}
    if wait:
        wait_loaded()
    return {n: v for n, v in {**_values, **_opt_outs}.items() if n in PROXIES or n in HOST_LISTS}


def for_launch(provider: str, present: Mapping[str, str] | frozenset[str] = frozenset(),
               environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The settings to add to the environment of a ``provider`` CLI being
    launched: what the daemon's read found, less every name in ``present``
    (what the launch sets already) and every name this process's own
    environment has. Claude Code's client certificate goes to Claude Code
    only. Nothing in a process that read nothing (any but the daemon)."""
    if not enabled():
        return {}
    wait_loaded()
    environ = os.environ if environ is None else environ
    return {n: v for n, v in _values.items()
            if n not in present and n not in PING_ONLY and not environ.get(n)
            and (provider == "claude" or n not in CLAUDE_ONLY)}


def kept(provider: str) -> frozenset[str]:
    """The allowed names that look like secrets (secrets.secret_looking) and so
    would be scrubbed from a pane: Claude Code's client key and its passphrase,
    which a Claude pane keeps (secrets.pane_unset's ``keep``)."""
    if provider != "claude" or not enabled():
        return frozenset()
    return frozenset({"CLAUDE_CODE_CLIENT_KEY", PASSPHRASE})


# -- a pane no daemon launched: it asks the daemon itself ----------------------------------------


def asks_daemon() -> bool:
    """Whether the pane of a launch by this process should ask the daemon for
    the settings (``shim``): not in the daemon, whose own launch adds them,
    not when turned off, and not with no daemon's socket to ask at."""
    if _reader or pidctl.WINDOWS or not enabled():
        return False
    from brindle.daemon import lifecycle

    return lifecycle.socket_path().exists()


def shim(agent_id: str, argv: list[str]) -> list[str]:
    """``argv`` as ``agent_id``'s pane starts it when it asks the daemon first:
    this same brindle (the one launching, whatever ``brindle`` is on the
    pane's PATH; from the macOS app its launcher, so the pane never starts a
    quarantined or half-replaced copy of the app), which becomes ``argv``.
    It names the agent and the command only: no value is ever on a command line."""
    from brindle.providers import own_invocation

    return [*own_invocation(), SHIM, agent_id, "--", *argv]


def fetch(agent_id: str) -> dict[str, str]:
    """What the daemon would have added to ``agent_id``'s pane, asked by that
    pane's own process over the daemon's Unix socket. {} when there is no
    daemon, it refuses (the caller isn't that agent's pane), or it doesn't
    answer within FETCH_SECONDS. Of the answer, only allowed names with valid
    values are kept, as of the login shell's own output."""
    from brindle.daemon import holds

    got = holds.call(FETCH_PATH, {"agent_id": agent_id}, FETCH_SECONDS)
    found = got.get("env") if got else None
    if not isinstance(found, dict):
        return {}
    return {n: v for n, v in found.items() if isinstance(n, str) and isinstance(v, str) and valid(n, v)}


def start_pane(agent_id: str, argv: list[str]) -> None:
    """The shim, as the pane's own process: ask the daemon, set what it gives
    where this environment has nothing, and become ``argv``. Whatever goes
    wrong with the asking, ``argv`` starts all the same; what went wrong is
    not reported, and nothing asked for is printed or kept anywhere else."""
    try:
        found = fetch(agent_id)
    except Exception:  # noqa: BLE001 - no answer is no reason not to start
        found = {}
    for name, value in found.items():
        if not os.environ.get(name):
            os.environ[name] = value
    from brindle import spawn

    spawn.become(argv)
