"""The supervisor picker: choose the CLI the supervisor chat runs on.

It lists only the CLIs this person may use (``team_policy.access``), tags the
one they picked last and the ones that need setting up, and sets up a CLI
that isn't ready (installs it if it's missing, opens its sign-in, then checks
with ``doctor.signed_in_providers``) when it's chosen. Keys move with the
arrows and Enter, or a number picks a row; a terminal that can't give
single keys gets a numbered list and a line prompt instead.

Other screens open from it by a letter: ``w`` workers, ``k`` API keys. They
register themselves in :data:`SCREENS`; until one does, its letter isn't
offered.
"""

from __future__ import annotations

import os
import shlex
import sys
import time
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Thread
from typing import Callable

import typer

# The value `brindle -s` gets when it's given no CLI (see cli._PickerGroup):
# open the picker instead of switching straight to one.
PICK = "<pick>"

# letter -> (what it opens, the screen): "w" workers and "k" keys, once built.
SCREENS: dict[str, tuple[str, Callable[[], None]]] = {}

LOGIN_TIMEOUT = 600.0


@dataclass(frozen=True)
class Row:
    provider: str
    label: str
    tags: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.tags or self.tags == ["current"]


def supervisor_rows(acc, current: str | None, signed_in: list[str], installed: list[str]) -> list[Row]:
    """One row per supervisor CLI ``acc`` allows and that isn't turned off in
    brindle, tagged ``current``, ``not installed`` or ``needs sign-in``.
    brindle's own loop (native) leads on a model the person picks, which
    New session lists (native.leads) and this CLI picker can't: it isn't a row.
    acc.clis() names only the CLIs."""
    from brindle import providers_install
    from brindle.pro.team_policy import CLI_NAMES
    from brindle.providers import SUPERVISOR_PROVIDERS

    rows = []
    for p in acc.clis():
        if p not in SUPERVISOR_PROVIDERS or p == "native" or providers_install.turned_off(p):
            continue
        tags = ["current"] if p == current else []
        if p not in installed:
            tags.append("not installed")
        elif p not in signed_in:
            tags.append("needs sign-in")
        rows.append(Row(p, CLI_NAMES.get(p, p), tags))
    return rows


def raw_keys() -> bool:
    """Whether this terminal can hand over single key presses."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        import termios  # noqa: F401
    except ImportError:
        return False
    return True


_ARROWS = {"\x1b[A": "up", "\x1bOA": "up", "\x1b[B": "down", "\x1bOB": "down",
           "\r": "enter", "\n": "enter", "\x1b": "q", "\x03": "q"}


def read_key() -> str:
    """One key press: a character, or ``up``, ``down``, ``enter``, ``q``."""
    import click

    k = click.getchar()
    return _ARROWS.get(k, k)


def _lines(rows: list[Row], at: int, raw: bool) -> list[str]:
    out = ["Which CLI should the supervisor run on?"]
    for i, r in enumerate(rows):
        mark = ">" if raw and i == at else " "
        tags = f"  ({', '.join(r.tags)})" if r.tags else ""
        out.append(f" {mark} {i + 1}) {r.label} [{r.provider}]{tags}")
    hints = ["↑/↓ or a number, Enter to pick" if raw else "a number to pick"]
    hints += [f"{k} {what}" for k, (what, _) in SCREENS.items()]
    hints.append("q cancel")
    out.append("  " + " · ".join(hints))
    return out


def pick_supervisor(acc, current: str | None = None, *, signed_in: list[str] | None = None,
                    installed: list[str] | None = None, key: Callable[[], str] | None = None,
                    setup: Callable[[str], bool] | None = None,
                    echo: Callable[..., None] = typer.echo) -> str | None:
    """Show the picker and return the chosen CLI, ready to run (set up first
    if it wasn't), or None when the person cancels or nothing is allowed.
    ``key`` reads one choice (default: a key press, or a line where the
    terminal can't do keys); ``setup`` sets a CLI up (default: :func:`sign_in`)."""
    from brindle import doctor

    if installed is None:
        installed = doctor.signin_providers()
    if signed_in is None:
        signed_in = doctor.signed_in_providers()
    rows = supervisor_rows(acc, current, signed_in, installed)
    if not rows:
        echo(f"No supervisor CLI is available to you here{f': {acc.error}' if acc.error else ''}.")
        return None
    raw = key is None and raw_keys()
    if key is None:
        key = read_key if raw else (lambda: typer.prompt("Pick", default="", show_default=False).strip().lower())
    setup = setup or sign_in
    at = next((i for i, r in enumerate(rows) if r.provider == current), 0)
    shown = 0
    while True:
        if raw and shown:
            echo(f"\x1b[{shown}F\x1b[J", nl=False)     # redraw in place
        lines = _lines(rows, at, raw)
        echo("\n".join(lines))
        shown = len(lines)
        k = key()
        chosen = None
        if k == "up":
            at = (at - 1) % len(rows)
        elif k == "down":
            at = (at + 1) % len(rows)
        elif k == "enter" or (k == "" and not raw):
            chosen = rows[at]
        elif k.isdigit() and 1 <= int(k) <= len(rows):
            chosen = rows[int(k) - 1]
        elif k in ("q", "quit"):
            return None
        elif k in SCREENS:
            SCREENS[k][1]()
            shown = 0
        if chosen is None:
            continue
        if chosen.ready or setup(chosen.provider):
            return chosen.provider
        shown = 0      # the setup printed below the list: draw it afresh


def pick_row(title: str, rows: list[str], actions: dict[str, str], *, key: Callable[[], str] | None = None,
             echo: Callable[..., None] = typer.echo, at: int = 0) -> tuple[str, int] | None:
    """A list of ``rows`` to choose from. Returns ``("enter", i)`` for Enter on
    the highlighted row or a number, ``(letter, i)`` for one of ``actions``
    (letter -> what it does) on the highlighted row, or None on cancel.
    ``at`` is the row highlighted to begin with."""
    import unicodedata

    # Row text comes from prompts and branch names: no escape sequences on the terminal.
    rows = ["".join(c if unicodedata.category(c)[0] != "C" else " " for c in r) for r in rows]
    raw = key is None and raw_keys()
    if key is None:
        key = read_key if raw else (lambda: typer.prompt("Pick", default="", show_default=False).strip().lower())
    shown = 0
    while True:
        if raw and shown:
            echo(f"\x1b[{shown}F\x1b[J", nl=False)
        lines = [title] + [f" {'>' if raw and i == at else ' '} {i + 1}) {r}" for i, r in enumerate(rows)]
        hints = ["↑/↓ or a number, Enter to open" if raw else "a number or Enter to open"]
        hints += [f"{k} {what}" for k, what in actions.items()] + ["q cancel"]
        lines.append("  " + " · ".join(hints))
        echo("\n".join(lines))
        shown = len(lines)
        k = key()
        if k == "up":
            at = (at - 1) % len(rows)
        elif k == "down":
            at = (at + 1) % len(rows)
        elif k == "enter" or (k == "" and not raw):
            return "enter", at
        elif k.isdigit() and 1 <= int(k) <= len(rows):
            return "enter", int(k) - 1
        elif k in actions:
            return k, at
        elif k in ("q", "quit"):
            return None


def _setup_worker_model(m, *, is_ready, cli_setup, local_setup, read_secret, echo) -> bool:
    """Set up the selected model's CLI, local server or API key."""
    from brindle import key_check, keystore, worker_models

    if is_ready(m):
        return True
    if m.how == worker_models.CLI:
        return cli_setup(m.provider)
    if m.how == worker_models.LOCAL:
        res = local_setup(m.model)
        if not res:
            echo(f"✗ {res.reason}")
        return bool(res)
    page = key_check.key_page(m.key_env)
    echo(f"{m.label} runs on OpenRouter and needs a key{f' (create one at {page})' if page else ''}.")
    value = read_secret(m.key_env).strip()
    if not value:
        return False
    problem = key_check.verify(m.key_env, value)
    if problem:
        echo(f"✗ {problem}")
        return False
    keystore.set_key(m.key_env, value)
    echo(f"✓ key checked and stored on this machine ({m.key_env}).")
    return True


def workers_screen(acc=None, *, key: Callable[[], str] | None = None, is_ready=None, cli_setup=None,
                   local_setup=None, runtime_setup=None, runtime_confirm=None, read_secret=None,
                   echo: Callable[..., None] = typer.echo) -> None:
    """Pick a model for each task size (light, medium, heavy): only the ones
    ``acc`` allows, grouped by how they run. One that isn't ready is set up
    first; the pick is saved as ``routing_<size>`` in the user config."""
    import os

    from brindle import doctor, filelock, worker_models
    from brindle import local_setup as local
    from brindle.config import KEEP_SETTING, set_user, update_user, user_settings
    from brindle.native import serve
    from brindle.pro import team_policy

    acc = acc or team_policy.access(os.getcwd())
    if key is None:
        key = read_key if raw_keys() else (lambda: typer.prompt("Pick", default="q", show_default=False).strip().lower())
    if is_ready is None:
        signed_in = doctor.signed_in_providers()
        is_ready = lambda m: worker_models.ready(m, signed_in, os.getcwd())      # noqa: E731
    cli_setup = cli_setup or sign_in
    local_setup = local_setup or (lambda model: local.setup_model(
        model, say=echo, ask=lambda p: typer.confirm(p.replace(" [y/N]", "").strip(), default=False)))
    runtime_setup = runtime_setup or (lambda **kwargs: local.setup_runtime(os.getcwd(), say=echo, **kwargs))
    runtime_confirm = runtime_confirm or (lambda prompt: typer.confirm(prompt, default=False))
    read_secret = read_secret or (lambda name: typer.prompt(f"Paste the key for {name} (hidden; Enter to cancel)",
                                                            hide_input=True, default="", show_default=False))
    while True:
        picks = user_settings()
        echo("Which model should each task size run on?")
        for i, t in enumerate(worker_models.TIERS, 1):
            m = worker_models.find(picks.get(f"routing_{t}"))
            echo(f"  {i}) {t}: {m.label if m else 'built-in'}")
        echo("  a number to change one · q back")
        k = key()
        if k not in ("1", "2", "3"):
            if k in ("q", "quit"):
                return
            continue
        tier = worker_models.TIERS[int(k) - 1]
        current = worker_models.find(picks.get(f"routing_{tier}"))
        models = worker_models.offered(acc, tier, os.getcwd())
        echo(f"Models for {tier} tasks:")
        n = 0
        for how, title in worker_models.HOW.items():
            group = [m for m in models if m.how == how]
            if group:
                echo(f" {title}")
            for m in group:
                n += 1
                state = "" if is_ready(m) else "  (needs setting up)"
                echo(f"  {n}) {m.label}{'  (current)' if current == m else ''}{state}")
        echo("  0) built-in · q back")
        ordered = [m for how in worker_models.HOW for m in models if m.how == how]
        k = key()
        if k == "0":
            set_user(f"routing_{tier}", None)
        elif k.isdigit() and 1 <= int(k) <= len(ordered):
            m = ordered[int(k) - 1]
            if m.how == worker_models.RUNTIME:
                from brindle.native import runtime

                try:
                    choice = runtime.selection(m.model)
                except (OSError, ValueError) as e:
                    echo(f"✗ Could not resolve the local runtime selection ({e}).")
                    continue
                if choice.weights is not None:
                    prompt = "The local runtime will load your unverified GGUF model. Continue?"
                else:
                    size = runtime.MODELS[m.model].size / 1e9
                    prompt = f"The local model needs a {size:.0f} GB download the first time. Continue?"
                if not runtime_confirm(prompt):
                    continue
                setting = f"routing_{tier}"
                try:
                    with filelock.locked(serve.llama_setup_lock(), shared=True):
                        if runtime.selection(m.model) != choice:
                            echo("✗ The local runtime selection changed. Choose it again to save routing.")
                            continue
                        res = runtime_setup(model=m.model, expected=choice)
                        if not res:
                            echo(f"✗ {res.reason}. Keeping the current worker routing.")
                            continue
                        if res.model != m.model or runtime.selection(m.model) != choice:
                            # Setup reads the memory budget again after confirmation.
                            echo("✗ The selected local model changed during setup. Choose it again to save routing.")
                            continue
                        if not worker_models.allowed(team_policy.access(os.getcwd()), m, os.getcwd()):
                            echo("✗ The runtime choice is no longer allowed by your team policy.")
                            continue
                        update_user(setting, lambda now: m.id if now == picks.get(setting) else KEEP_SETTING)
                except (OSError, ValueError):
                    echo("✗ Could not finish local runtime setup. Check the runtime and settings directories.")
                    continue
                if user_settings().get(setting) != m.id:
                    echo("Worker routing changed during setup. The new routing was kept.")
                continue
            if _setup_worker_model(m, is_ready=is_ready, cli_setup=cli_setup, local_setup=local_setup,
                                   read_secret=read_secret, echo=echo):
                worker_models.ensure_profile(m)
                set_user(f"routing_{tier}", m.id)


def _open_workers() -> None:
    workers_screen()


SCREENS["w"] = ("workers", _open_workers)


# Sign-in methods a provider's CLI lets you pick with a flag.
LOGIN_METHODS: dict[str, dict[str, str]] = {
    "claude": {"claudeai": "--claudeai", "console": "--console", "sso": "--sso"},
    "codex": {"device": "--device-auth"},
}


def _login_command(provider: str, method: str | None = None) -> list[str]:
    from brindle import antigravity, opencode, providers

    flag = [LOGIN_METHODS[provider][method]] if method else []
    if provider == "claude":
        return [providers.claude_binary(), "auth", "login", *flag]
    if provider == "codex":
        return [providers.codex_binary(), "login", *flag]
    if provider == "opencode":
        return [opencode.binary(), "auth", "login"]
    return [antigravity.binary()]      # agy signs in on its first screen


def login_terminal_command(provider: str, method: str | None) -> list[str]:
    from brindle.providers import own_invocation

    return [*own_invocation(), "_provider-login", provider, *([method] if method else [])]


def _opencode_auth_revision(env: dict[str, str]) -> tuple[int, int, int] | None:
    root = Path(env.get("XDG_DATA_HOME") or Path(env.get("HOME") or Path.home()) / ".local" / "share")
    try:
        st = (root / "opencode" / "auth.json").stat()
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _run_antigravity_login(open_terminal: Callable[[], int], env: dict[str, str], home: str) -> int:
    from brindle import provider_health, providers

    providers.invalidate_signed_in("antigravity")
    before = providers._agy_probe(env, sign_in=True)
    began_at = time.time()
    stop, repaired = Event(), Event()

    def confirm() -> None:
        provider_health.login_completed("antigravity", home, began_at=began_at)
        repaired.set()

    def observe() -> None:
        end = time.monotonic() + provider_health.REFUSED_SECONDS
        while not stop.is_set() and time.monotonic() < end:
            if providers._agy_probe(env, sign_in=True).confirmed and not stop.is_set():
                confirm()
                return
            stop.wait(providers.LOGIN_CHECK_TTL)

    signed_out = bool(before.reason) and before.reason != providers._AGY_NO_KEY
    if signed_out:
        # The browser can finish the login while agy stays at its chat prompt.
        Thread(target=copy_context().run, args=(observe,), daemon=True).start()
    try:
        code = open_terminal()
    finally:
        stop.set()
        providers.invalidate_signed_in("antigravity")
    if code == 0 and signed_out and not repaired.is_set() and providers._agy_probe(env, sign_in=True).confirmed:
        confirm()
    return code


def run_provider_login(provider: str, method: str | None = None, *, env=None, run=None,
                       limit: float | None = LOGIN_TIMEOUT) -> int:
    """Run sign-in in the caller's terminal and record evidence of repair."""
    from brindle import company_login, provider_health, providers

    run = run or company_login.run_cmd
    full = dict(os.environ) if env is None else env
    home = provider_health.credential_home(provider, full, "")

    def open_terminal() -> int:
        code, _ = run(_login_command(provider, method), timeout=limit, interactive=True, env=env)
        return code

    if provider == "antigravity":
        return _run_antigravity_login(open_terminal, full, home)
    before = _opencode_auth_revision(full) if provider == "opencode" else None
    began_at = time.time()
    code = open_terminal()
    providers.invalidate_signed_in(provider)
    if code != 0:
        return code
    confirmed = True
    if provider == "opencode":
        # Its login prompt can return normally on cancel.
        after = _opencode_auth_revision(full)
        confirmed = after is not None and after != before
    if confirmed:
        provider_health.login_completed(provider, home, began_at=began_at)
    return code


def _wsl_browser_env() -> dict[str, str] | None:
    """Under WSL with no Linux browser, an environment that opens a sign-in in
    the Windows browser; None (inherit) otherwise. Without any opener the CLI
    prints its URL, which is then the person's to open."""
    from brindle import providers

    if any(os.environ.get(v) for v in ("BROWSER", "DISPLAY", "WAYLAND_DISPLAY", "SSH_CONNECTION", "SSH_TTY")):
        return None
    opener = providers.windows_browser()
    return {**os.environ, "BROWSER": opener} if opener else None


def sign_in(provider: str, *, run=None, confirm: Callable[..., bool] = typer.confirm,
            echo: Callable[..., None] = typer.echo) -> bool:
    """Get ``provider``'s CLI ready to run a chat: install it if it's missing
    (after asking), open its sign-in, and check that it took. True when it is
    signed in afterwards."""
    from brindle import company_login, doctor
    from brindle.pro.team_policy import CLI_NAMES

    run = run or company_login.run_cmd
    name = CLI_NAMES.get(provider, provider)
    if provider not in doctor.signin_providers():
        cmd = company_login.INSTALL.get(provider)
        if not cmd:
            echo(f"{name} isn't installed. Install it ({doctor.CLI_INSTALL[provider][1]}), then pick it again.")
            return False
        if not confirm(f"{name} isn't installed. Install it now (`{cmd}`)?", default=True):
            return False
        # An installer piped from curl needs a shell; anything else runs as is.
        argv = ["sh", "-c", cmd] if "|" in cmd else shlex.split(cmd)
        code, _ = run(argv, timeout=LOGIN_TIMEOUT, interactive=True)
        if code != 0:
            echo(f"✗ installing {name} failed; run `{cmd}` yourself, then pick it again.")
            return False
    echo(f"Opening {name}'s sign-in; come back here when you're done.")
    from brindle import provider_homes

    # The CLI signs in to brindle's config home for it, which brindle uses from then on.
    homes, browser = provider_homes.login_env(provider), _wsl_browser_env()
    env = {**(browser or os.environ), **homes} if homes or browser else None
    code = run_provider_login(provider, env=env, run=run)
    if code == 0 and provider in doctor.signed_in_providers():
        echo(f"✓ {name} is signed in.")
        return True
    echo(f"✗ {name} still isn't signed in; `brindle doctor` shows what it sees.")
    return False
