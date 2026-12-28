"""brindle command line."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Callable, Optional, TextIO

import typer

from brindle import agents, git, identity_lock, pidctl, tmux, workspaces
from brindle import history as history_mod
from brindle import db_compact, keys_cmds, repo_cmds
from brindle.usage import format_tokens
from brindle.config import write_template
from brindle.db import DB, Workspace
from brindle.media import cli as media_cli
from brindle.profiles import list_profiles, load_profile

class _App(typer.Typer):
    """`brindle` as a command. A tmux server that isn't answering (see
    tmux.TmuxTimeout) is reported in one line, whichever command it bit,
    instead of as a traceback: nothing can be done with it from here."""

    def __call__(self, *args, **kwargs):
        try:
            return super().__call__(*args, **kwargs)
        except tmux.TmuxTimeout as e:
            typer.secho(str(e), fg="red", err=True)
            raise SystemExit(1)


SUPERVISOR_FLAGS = ("-s", "--supervisor")
_group_supervisor: Optional[str] = None      # -s given before the subcommand (set by default())


def _bare_supervisor_flag(args: list[str], commands) -> list[str]:
    """``args`` with picker.PICK after each ``-s``/``--supervisor`` that has
    no CLI after it (it's last, or an option or a command follows), so a bare
    ``brindle -s`` opens the picker: a Typer option can't take an optional
    value."""
    from brindle.picker import PICK

    split = []
    for a in args:
        # Click would read "-s=codex" as the value "=codex".
        split += ["-s", a[3:]] if a.startswith("-s=") else [a]
    args = split
    out = []
    for i, a in enumerate(args):
        out.append(a)
        if a == "--":
            return out + list(args[i + 1:])
        if a in SUPERVISOR_FLAGS:
            nxt = args[i + 1] if i + 1 < len(args) else None
            if nxt is None or nxt.startswith("-") or nxt in commands:
                out.append(PICK)
    return out


class _PickerGroup(typer.core.TyperGroup):
    def parse_args(self, ctx, args):
        return super().parse_args(ctx, _bare_supervisor_flag(args, self.commands))


class _WorkCommand(typer.core.TyperCommand):
    """Trigger activity after Click has handled help and parsed the command."""

    def invoke(self, ctx):
        name = ctx.info_name
        if _person_command(name):
            takes_screen = name in _TAKES_SCREEN or (name == "new" and ctx.params["attach"])
            # `goal` (and its hidden alias `autopilot`) only shows progress unless asked to `check`.
            count_activity = name not in ("goal", "autopilot") or ctx.params["action"] == "check"
            _active_ping_command(takes_screen=takes_screen, count_activity=count_activity)
        return super().invoke(ctx)


app = _App(cls=_PickerGroup, add_completion=False, help="""brindle: run coding agents in parallel, each on its own git branch.

Run `brindle` with no arguments to open (or reopen) a supervisor chat here, with
the live dashboard underneath. Outside a git repo it starts a scratch session;
`brindle transfer <repo>` moves that work into a real repository later.

Paid features (hosted learning, per-worktree services, team policies):
`brindle account` shows what you have and how to get the rest.""")
agent_app = typer.Typer(no_args_is_help=True, help="Manage agents.")
app.add_typer(agent_app, name="agent")
app.add_typer(agent_app, name="agents", hidden=True)
app.add_typer(repo_cmds.app, name="repo")
app.add_typer(keys_cmds.app, name="keys")
app.add_typer(media_cli.app, name="media")
app.add_typer(db_compact.app, name="db")
trash_app = typer.Typer(no_args_is_help=True, help="Recover removed worktrees.")
app.add_typer(trash_app, name="trash")


@trash_app.command("list")
def trash_list():
    from brindle import disk, trash

    for entry in trash.entries():
        typer.echo(f"{entry['id']}  {disk.human(entry['size'])}  {entry['path']}")


@trash_app.command("restore")
def trash_restore(ident: str):
    from brindle import trash

    try:
        typer.echo(trash.restore(ident))
    except (OSError, git.GitError) as e:
        _fail(str(e))


@trash_app.command("empty")
def trash_empty(yes: bool = typer.Option(False, "--yes", "-y")):
    from brindle import trash

    if not yes:
        typer.confirm("Permanently empty the worktree trash?", abort=True)
    try:
        typer.echo(f"Removed {len(trash.empty())} trash entry(s)")
    except (OSError, git.GitError) as e:
        _fail(str(e))


def _fail(msg: str) -> None:
    typer.secho(msg, fg="red", err=True)
    raise typer.Exit(1)


def _ws(db: DB, ref: Optional[str]) -> Workspace:
    try:
        if ref:
            return workspaces.resolve(db, ref)
        ws = workspaces.current(db)
        if ws:
            return ws
    except workspaces.WorkspaceError as e:
        _fail(str(e))
    _fail("not inside a brindle workspace; pass a workspace name")
    raise AssertionError


def _attach(ws: Workspace, window: str | None = None) -> None:
    try:
        if not tmux.has_session(ws.tmux_session):
            tmux.ensure_session(ws.tmux_session, ws.path, workspaces.workspace_env(ws))
        if window:
            tmux.select_window(window)
        if not sys.stdin.isatty():
            # A script or a chat's `!` has no terminal of its own. From a pane
            # of this server, switching "our" client would move the person's
            # real terminal into the new session; attaching would just fail.
            typer.echo(f"No terminal here; run `brindle attach {ws.name}` in one "
                       f"(tmux session {ws.tmux_session}).")
            return
        if tmux.inside_this_server():
            # From inside one of this server's panes (TMUX set, or only
            # TMUX_PANE left after `env -u TMUX brindle`): switch the client
            # there. Never attach a second client from within the server's
            # own pane, which hung the whole server once (see
            # tmux.inside_this_server).
            if not tmux.switch_client(window or f"={ws.tmux_session}"):
                typer.echo(f"No terminal is attached here; run `brindle attach {ws.name}` in one.")
            return
    except tmux.TmuxError as e:
        _fail(str(e))
    subprocess.run(tmux.attach_command(ws.tmux_session))
    _after_detach(ws)


def _after_detach(ws: Workspace) -> None:
    """Back at the user's own prompt: say what happened and what's still running."""
    from brindle import scratch

    if tmux.has_session(ws.tmux_session):
        typer.echo("Detached; everything is still running. Run `brindle` here to reopen.")
        return
    agents._stop_local_models(DB())  # the Ollama brindle started, if nothing else uses it
    typer.echo("brindle session paused: nothing is running, and all work is saved.")
    typer.echo("  `brindle continue` picks it up where you left off; `brindle` starts fresh.")
    if scratch.is_scratch(ws.path) and not scratch.transferred_to(ws.path):
        typer.echo(f"  Scratch work is saved in {ws.path}; `brindle transfer <repo>` moves it into a repo.")


def _run(fn, *args, **kwargs):
    from brindle.scratch import ScratchError
    from brindle.service.errors import ServiceError

    try:
        return fn(*args, **kwargs)
    except (git.GitError, workspaces.WorkspaceError, agents.AgentError,
            tmux.TmuxError, ScratchError, ServiceError, KeyError, ValueError) as e:
        _fail(str(e).strip("'\""))


def _say(notes) -> None:
    """Print a service call's notes (brindle.service.sessions.Note), in order."""
    for n in notes:
        if n.tone:
            typer.secho(n.text, fg={"ok": "green", "warn": "yellow"}[n.tone])
        else:
            typer.echo(n.text)


# -- workspaces --------------------------------------------------------------


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def baseline(ctx: typer.Context, base: Optional[str] = typer.Option(None, "--base")) -> None:
    """Check that a test fails on base source: brindle baseline [--base REF] -- COMMAND."""
    from brindle.baseline import main
    raise typer.Exit(main(list(ctx.args), base))


@app.command()
def init(
    yes: bool = typer.Option(False, "--yes", "-y", help="Write the config without asking."),
) -> None:
    """Set brindle up in this repo: detect setup and test commands, write .brindle/config.json, check the tools.

    Reads the repo's lockfiles and manifests to fill in `setup` (what a new
    worktree needs), `checks` (what must pass before a branch merges) and
    `copy` (git-ignored env files), then runs the same checks as `brindle
    doctor`. An existing config is left alone."""
    from brindle import detect, doctor as doctor_mod
    from brindle.config import CONFIG_DIR, CONFIG_FILE

    try:
        root = git.main_repo_root(os.getcwd())
    except git.GitToolsMissing as e:
        _fail(str(e))       # `git init` would raise Apple's install dialog itself
    except git.GitError:
        _fail("not in a git repo. Run `git init` first, or just run `brindle`: "
              "outside a repo it starts a scratch session you can transfer later.")
    path = Path(root) / CONFIG_DIR / CONFIG_FILE
    found = detect.detect(root)
    typer.echo(f"detected: {', '.join(found.stacks) or 'no known stack'}")
    values = {"setup": found.setup, "checks": found.checks, "copy": found.copy}
    for key, cmds in values.items():
        typer.echo(f"  {key:<7} {'; '.join(cmds) if cmds else '-'}")
    for note in found.notes:
        typer.secho(f"  ! {note}", fg="yellow")
    if path.exists():
        typer.echo(f"kept {path} (it already exists; add anything above it's missing)")
    else:
        if sys.stdin.isatty() and not yes:
            typer.confirm(f"write {path.relative_to(root)}?", default=True, abort=True)
        write_template(root, values)
        typer.secho(f"✓ wrote {path}", fg="green")
    typer.echo("")
    results = [c for group in doctor_mod.stream(root) for c in group if c.level != doctor_mod.OK]
    # .brindle/ is meant to be committed (the local file in it is gitignored)
    # and brindle reads it uncommitted meanwhile, so init's own output is a
    # step to take, not an uncommitted-changes warning.
    ours, others = _uncommitted(root)
    if ours and not others:
        results = [c for c in results if c.name != "working tree"]
    # Optional pieces (Codex, a local model, ...) are one line on a first run.
    optional = [c.name for c in results if doctor_mod.is_optional(c)]
    shown = [c for c in results if not doctor_mod.is_optional(c)]
    if shown:
        typer.echo(doctor_mod.render(shown))
    if optional:
        typer.echo(f"optional, not set up: {', '.join(optional)} (`brindle doctor` says how)")
    if ours:
        typer.echo(f"Next: commit {CONFIG_DIR}/ to share this config with your team: "
                   f"git add {CONFIG_DIR} && git commit -m 'Add brindle config'")
    if any(c.level == doctor_mod.FAIL for c in results):
        raise typer.Exit(1)
    typer.secho("Ready. Run `brindle` and tell the supervisor what to build.", fg="green")


def _uncommitted(root: str) -> tuple[bool, bool]:
    """Whether .brindle/ has uncommitted changes, and whether anything else in ``root`` does."""
    from brindle.config import CONFIG_DIR

    out = git.run(["status", "--porcelain", "--untracked-files=all"], root, check=False).stdout
    paths = [line[3:].strip('"') for line in out.splitlines() if line.strip()]
    ours = [p for p in paths if p.startswith(f"{CONFIG_DIR}/")]
    return bool(ours), len(ours) < len(paths)


@app.command(cls=_WorkCommand)
def demo(
    local: bool = typer.Option(False, "--local", help="Workers and reviewers on a local model (Ollama) instead of Claude/Codex."),
    attach: bool = typer.Option(True, "--attach/--no-attach"),
) -> None:
    """Watch brindle work on a tiny practice repo: two workers in parallel, reviews, gated merges, verified milestones.

    Creates a small Python repo under ~/.brindle/demo/ with two failing test
    files and a two-milestone goal, then starts the supervisor there to
    verify the goal. Takes a few minutes; nothing is created where you run it."""
    from brindle import demo as demo_mod
    from brindle.service import sessions as svc

    # Pick before writing the worker/reviewer profiles: a Codex-only first
    # run must not inherit demo.create's Claude workers. --local still wins
    # for workers and reviewers inside the demo config.
    provider = _group_supervisor or svc.default_provider(None)
    root = demo_mod.create(local=local, provider=provider)
    typer.echo(f"demo repo: {root}")
    os.chdir(root)
    start(prompt=None, provider=provider, attach=attach, watch=True,
          autopilot=None, branch=None, worktree=None, demo=True)


@app.command(cls=_WorkCommand)
def new(
    branch: Optional[str] = typer.Argument(None, help="Branch for the workspace (created if needed). Required unless --pr is given."),
    base: Optional[str] = typer.Option(None, "--base", "-b", help="Base branch (default: repo default). Not allowed with --pr."),
    pr: Optional[int] = typer.Option(None, "--pr", help="Check out this GitHub PR's head branch (via `gh`), based on the PR's base branch. Don't also pass BRANCH or --base; the head branch is always fetched."),
    no_agent: bool = typer.Option(False, "--no-agent", help="Only create the worktree; start no supervisor."),
    prompt: Optional[str] = typer.Option(None, "--prompt", "-p", help="First message for the supervisor."),
    provider: Optional[str] = typer.Option(
        None, "--supervisor", "-s", help="Run the supervisor on this CLI instead of Claude Code (codex, antigravity, opencode). Workers keep their own profiles' providers.",
    ),
    no_fetch: bool = typer.Option(False, "--no-fetch", help="Don't fetch the base branch first."),
    no_setup: bool = typer.Option(False, "--no-setup", help="Skip setup commands."),
    attach: bool = typer.Option(False, "--attach", help="Attach to the tmux session afterward."),
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't open the supervisor picker: use your last pick, else the default.")] = False,
    provider_alias: Annotated[Optional[str], typer.Option("--provider", hidden=True)] = None,
) -> None:
    """Create a worktree on a new branch and start a supervisor in it."""
    from brindle.providers import NOT_SUPERVISOR, SUPERVISOR_PROVIDERS

    provider = provider or provider_alias
    if provider and provider in NOT_SUPERVISOR:
        _fail(f"the {provider} provider can't run the supervisor; use one of: "
              f"{', '.join(SUPERVISOR_PROVIDERS)}")
    if pr is not None:
        if branch:
            _fail("pass either BRANCH or --pr, not both (--pr uses the PR's head branch)")
        if base:
            _fail("--base can't be combined with --pr (the PR's base branch is used)")
    elif not branch:
        _fail("missing BRANCH (or pass --pr <number>)")
    if not no_agent:
        try:
            root = git.main_repo_root(os.getcwd())
        except git.GitToolsMissing as e:
            _fail(str(e))
        except git.GitError:
            root = None
        provider =_resolve_supervisor(root, provider, yes=yes)
    db = DB()
    if pr is not None:
        created = _run(workspaces.create_from_pr, db, os.getcwd(), pr, run_setup=not no_setup)
    else:
        created = _run(
            workspaces.create, db, os.getcwd(), branch, base,
            fetch=False if no_fetch else None, run_setup=not no_setup,
        )
    ws = created.workspace
    typer.secho(f"✓ {ws.id}", fg="green", bold=True)
    typer.echo(f"  branch  {ws.branch} ({created.how}, from {created.start_point})")
    typer.echo(f"  path    {ws.path}")
    typer.echo(f"  ports   {ws.port_base}-{ws.port_base + 9}  (BRINDLE_PORT_BASE)")
    if created.copied:
        typer.echo(f"  copied  {', '.join(created.copied)}")
    if created.setup:
        if created.setup.ok:
            typer.echo("  setup   ok")
        else:
            typer.secho(f"  setup   {'WAITING' if created.setup.waiting else 'FAILED'}\n{created.setup.log}",
                        fg="yellow")
            typer.echo(f"  (workspace kept; fix and re-run with `brindle setup {ws.name}`)")

    window = None
    if not no_agent:
        # A native lead's route, resolved and validated as `brindle start` and the app do.
        route = (_preflight(agents.SUPERVISOR, provider, ws.repo_root, db, ws)
                 if _leads_natively(provider, ws.repo_root) else None)
        a = _run(agents.spawn, db, ws, agents.SUPERVISOR, prompt=prompt, provider_name=provider,
                 autopilot=True, **({"route": route} if route is not None else {}))
        window = a.tmux_window
        typer.echo(f"  agent   {a.id} ({a.profile}/{a.provider})")
        _say_autopilot(db, a.id)
    typer.echo(f"\n  brindle attach {ws.name}")
    if attach:
        _attach(ws, window)


@app.command(cls=_WorkCommand)
def start(
    prompt: Optional[str] = typer.Option(None, "--prompt", "-p"),
    provider: Optional[str] = typer.Option(
        None, "--supervisor", "-s", help="Run the supervisor on this CLI instead of Claude Code (codex, antigravity, opencode). Workers keep their own profiles' providers.",
    ),
    attach: bool = typer.Option(True, "--attach/--no-attach"),
    watch: bool = typer.Option(True, "--watch/--no-watch", help="Show the brindle watch dashboard in a pane under the agent."),
    autopilot: Optional[bool] = typer.Option(None, "--autopilot/--no-autopilot", hidden=True),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="Run in the worktree for this branch, creating the branch and worktree if needed."),
    worktree: Optional[str] = typer.Option(None, "--worktree", "-w", help="Run in the worktree at this path (created with --branch if it doesn't exist)."),
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't open the supervisor picker: use your last pick, else the default.")] = False,
    provider_alias: Annotated[Optional[str], typer.Option("--provider", hidden=True)] = None,
    demo: Annotated[bool, typer.Option("--demo-run", hidden=True)] = False,
) -> None:
    """Start a fresh supervisor chat here, with the dashboard alongside. A launch only ever starts a supervisor; it starts the other agents itself.

    If a session is still running here, you choose: open it, start another
    here alongside it, start the new one in its own worktree (both run at
    once either way), or pause it and start fresh. Without a terminal to ask
    in, the new one starts here alongside it. With --branch or --worktree it
    runs in that worktree instead, which gets the repo's .brindle config."""
    from brindle import picker
    from brindle.providers import NOT_SUPERVISOR, SUPERVISOR_PROVIDERS, get_provider
    from brindle.service import sessions as svc

    if isinstance(autopilot, bool):
        typer.echo("brindle's goal driver is always on; --autopilot/--no-autopilot is deprecated and ignored.")

    provider = provider or provider_alias or _group_supervisor
    if provider and provider != picker.PICK:
        if provider in NOT_SUPERVISOR:
            _fail(f"the {provider} provider can't run the supervisor; use one of: "
                  f"{', '.join(SUPERVISOR_PROVIDERS)}")
        try:
            get_provider(provider)
        except KeyError as e:
            _fail(str(e).strip("'\""))
    db = DB()
    if branch or worktree:
        # An existing explicit checkout can belong to a different repository.
        # A new checkout inherits the current repo's config; check before creating it.
        target = Path(worktree).expanduser().resolve() if worktree else Path.cwd()
        identity_path = target if (target / ".git").exists() else Path.cwd()
        _run(git.require_user_identity, identity_path)
        ws = _run(workspaces.checkout_for, db, os.getcwd(), branch=branch, worktree=worktree)
    else:
        ws = _here_or_scratch(db, reuse_scratch=False)
        _run(git.require_user_identity, ws.repo_root)
        if attach and not yes and sys.stdin.isatty():
            got = _run(svc.place, db, ws)
            if isinstance(got, svc.Conflict):
                asked = _ask_about_running(got.sessions, provider, here=ws.id)
                if asked is None:
                    raise typer.Exit(0)
                choice, picked = asked
                got = _run(svc.place, db, ws, choice, picked.root.id, live=got.sessions)
            if isinstance(got, svc.Opened):
                _attach(got.workspace, got.root.tmux_window)
                return
            _say(got.notes)
            ws = got.workspace

    if not branch and not worktree:
        ws, notes = svc.tidy_branch(db, ws)
        _say(notes)

    provider = _resolve_supervisor(ws.repo_root, provider, yes=yes, demo=demo)
    route = _preflight(agents.SUPERVISOR, provider, ws.repo_root, db, ws)
    _trust_codex_hook(ws.repo_root)
    # Nothing slow before the chat starts: a paused session's leftover
    # processes, old paused sessions' worktrees and the pool refill are all
    # handled by the detached cull.
    _pause_transferred(db, ws)
    _check_updates(ws.repo_root)
    _say(svc.pull_main(db, ws))
    agents.TERMINAL_LAUNCH = True
    started = _run(svc.launch, db, ws, provider=provider, prompt=prompt, watch=watch, autopilot=autopilot,
                   **({"route": route} if route is not None else {}))
    a = started.agent
    # After the chat's window exists and is recorded: the cull's session
    # retention closes dropped sessions' windows by their stored pane ids,
    # which a freshly started tmux server hands out again from %0.
    _cull_detached(ws.repo_root)
    typer.echo(f"✓ {a.profile} agent {a.id} in {ws.id} ({ws.branch})")
    _local_models_detached(ws.repo_root)
    _settings_sync_detached()
    if started.autopilot:
        _say_autopilot(db, a.id)
    if attach:
        _attach(ws, a.tmux_window)


def _check_updates(repo_root: str) -> None:
    from brindle import updates
    from brindle.config import load_repo_config

    cfg = load_repo_config(repo_root)
    latest = updates.newer_version()
    if not latest or cfg.auto_update is not True:
        return
    try:
        subprocess.Popen(["uv", "tool", "upgrade", "brindle"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except OSError:
        return
    typer.echo(f"  updating brindle to {latest} in the background; the new version takes effect after a restart")


def _leads_natively(provider: Optional[str], repo_root: str) -> bool:
    """Whether a new supervisor here runs on brindle's own loop: asked for,
    or, with none asked for, the supervisor profile's own provider."""
    from brindle.profiles import load_profile

    return (provider or _run(load_profile, agents.SUPERVISOR, repo_root).provider) == "native"


def _preflight(agent: str, provider: Optional[str], repo_root: str, db: DB | None = None, ws=None):
    """Stop before launching when the chat can't start (no tmux, no CLI).
    A lead on brindle's own loop (native: asked for, the owner's choice, or
    the supervisor profile's own) has its route resolved and validated here,
    as the app's start does (svc.native_route): returned, for the launch to
    record and run. None for a CLI."""
    from brindle.service import sessions as svc

    route, lead = None, {}
    if db is not None and ws is not None and _leads_natively(provider, repo_root):
        route, credentials = _run(svc.native_route, db, ws)
        lead = {"route": route, "credentials": credentials}
    problems = _run(svc.preflight, agent, provider, repo_root, **lead)
    if problems:
        for p in problems:
            typer.secho(f"✗ {p}", fg="red", err=True)
        _fail("brindle can't start yet. `brindle doctor` checks everything else.")
    return route


def _is_ci_env() -> bool:
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "CIRCLECI", "TF_BUILD", "JENKINS_URL", "BRINDLE_CI"):
        val = (os.environ.get(key) or "").strip().lower()
        if val and val not in ("0", "false", "no", "off"):
            return True
    return False


def _can_prompt(yes: bool = False, demo: bool = False) -> bool:
    return bool(sys.stdin.isatty() and yes is not True and demo is not True and not _is_ci_env())


def _resolve_supervisor(repo_root: str | None, provider: Optional[str], *,
                        yes: bool = False, demo: bool = False) -> str:
    """The CLI the supervisor runs on, by the rule a start from the app uses
    (service.sessions.supervisor_provider). ``-s CLI`` picks it for this run
    only (signed in or installed first where brindle may ask); a bare ``-s``
    opens the picker, whose choice is remembered. Otherwise the default one
    (the person's last pick first), asked in the picker instead on the first
    launch or when that pick isn't usable, and only where brindle may ask.
    A CLI that isn't usable is refused, whichever way it came, and with none
    usable nothing starts."""
    from brindle import picker
    from brindle.config import SUPERVISOR_KEY, set_user, supervisor_pick
    from brindle.pro import team_policy
    from brindle.service import sessions as svc

    acc = team_policy.access(repo_root)
    pick = supervisor_pick()

    def refuse(what: str, why: str) -> None:
        usable = svc.usable_providers(repo_root)
        _fail(f"can't run the supervisor on {what}: {why}"
              + (f" (usable here: {', '.join(usable)}; `brindle -s` to pick)" if usable else ""))

    def ask() -> str:
        chosen = picker.pick_supervisor(acc, pick)
        if chosen is None:
            typer.echo("No supervisor picked; nothing was started.")
            raise typer.Exit(1)
        return chosen

    from_picker = False
    if provider == picker.PICK:
        if not _can_prompt(yes, demo):
            _fail("`brindle -s` on its own opens the supervisor picker, which needs a terminal; "
                  "name the CLI instead, e.g. `brindle -s codex`")
        provider = ask()
        from_picker = True
    elif provider:
        problem = svc.supervisor_problem(provider, repo_root, acc)
        if problem and (problem[0] != "setup" or not _can_prompt(yes, demo)):
            refuse(provider, problem[1])
        if problem and not picker.sign_in(provider):
            raise typer.Exit(1)
    elif _can_prompt(yes, demo) and not (pick and svc.supervisor_problem(pick, repo_root, acc) is None):
        provider = ask()
        from_picker = True
    else:
        provider = svc.default_provider(repo_root)
        if provider is None:
            refuse("any CLI", "none is installed, signed in, turned on and allowed by your organization's "
                   "policy here; set one up with `brindle -s`")
    # Whichever way it came (the picker, a sign-in just done), it runs only if usable now.
    problem = svc.supervisor_problem(provider, repo_root, acc)
    if problem:
        refuse(provider, problem[1])
    # only the interactive picker saves a choice; a -s flag is this session's override
    if from_picker and provider != pick:
        set_user(SUPERVISOR_KEY, provider)
    typer.echo(f"Supervisor: {provider} ({'your pick' if from_picker else 'this run'}) · brindle -s to change")
    return provider


def _trust_codex_hook(repo_root: str) -> None:
    """With the permission policy on and Codex installed, trust brindle's Codex
    hook if it isn't yet (or brindle moved), and say so in one line, so Codex
    workers follow the policy from their first launch. A hook the person
    turned off in Codex stays off; `brindle doctor` points at it."""
    from brindle import codex_hook
    from brindle.providers import codex_binary, codex_config_path, which_cli

    try:
        binary = codex_binary()
        if not codex_hook.policy_on(repo_root) or not (which_cli(binary) or os.path.isfile(binary)):
            return
        command = codex_hook.hook_command()
        before = codex_hook.status(command)
        if before not in (codex_hook.NEW, codex_hook.MOVED):
            return
        if codex_hook.ensure(binary, command) == codex_hook.TRUSTED:
            typer.echo(f"✓ trusted brindle's Codex permission hook (in {codex_config_path()}): "
                       "Codex workers follow permission_policy")
    except Exception:  # noqa: BLE001 - a convenience; never block the start
        pass


def _local_models_detached(repo_root: str) -> None:
    """Start the local model server the native profiles need, if it isn't
    running, without making the person wait (see brindle.native.serve). Says so
    on one line when there's something to start."""
    from brindle.config import load_repo_config
    from brindle.native import serve
    from brindle.providers import brindle_invocation

    try:
        pending = serve.needed(repo_root, load_repo_config(repo_root))
    except Exception:  # noqa: BLE001 -- a convenience; never block the start
        return
    if not pending:
        return
    who = ", ".join(sorted({n for s in pending for n in s.profiles}))
    actions = {"checking llama-server" if serve.is_llama(s.host) else "starting ollama" for s in pending}
    typer.echo(f"  local models: {' and '.join(sorted(actions))} in the background "
               f"for {who} (log: {serve.log_path()})")
    subprocess.Popen([*brindle_invocation(), "_local-models", "--repo", repo_root], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _settings_sync_detached() -> None:
    """Pull this person's synced settings (brindle Pro) without making them
    wait; the helper does nothing unless the plan includes settings sync."""
    from brindle.providers import brindle_invocation

    subprocess.Popen([*brindle_invocation(), "_sync-settings"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _cull_detached(repo_root: str | None = None) -> None:
    """Clean up leftover agent processes and stale workers (and, given
    ``repo_root``, apply its paused-session retention) without making the
    person wait for it (see brindle.cull, brindle.sessions.enforce)."""
    from brindle.service import sessions as svc

    svc.cull_detached(repo_root)


def _say_autopilot(db: DB, root_id: str) -> None:
    from brindle import autopilot as pilot

    ap = db.get_autopilot(root_id)
    if ap and ap.goal:
        done, total = pilot.counts(db, root_id)
        typer.echo(f"  goal: {ap.goal} ({done} of {total} milestones verified)")
    else:
        typer.echo("  Tell the supervisor what we're building; brindle drives toward a verified goal.")


def _ask_about_running(live: list, wanted: Optional[str] = None, here: Optional[str] = None):
    """Pick among the repo's live sessions (any worktree): open one, start
    another here alongside, start a new session in its own worktree, or pause
    one and start fresh. Returns ``(choice, session)`` with choice "o", "a",
    "n" or "p", or None when cancelled. ``wanted`` is the CLI asked for with
    -s: Enter on a session that runs on another one starts a fresh one
    alongside instead, since opening it wouldn't give that.
    ``here`` is the current checkout's workspace id: its session starts highlighted."""
    from brindle import picker
    from brindle.service import sessions as svc

    rows = [f"{s.root.id}  {s.goal or '(no goal yet)'}  {s.branch}  {svc.ago(s.age)}"
            + (f"  {s.workers} worker(s) running" if s.workers else "") for s in live]
    differs = [bool(wanted) and wanted != picker.PICK and wanted != s.root.provider for s in live]
    got = picker.pick_row("Sessions running in this repo:", rows, svc.RUNNING_CHOICES,
                          at=next((i for i, s in enumerate(live) if s.workspace.id == here), 0))
    if got is None:
        return None
    k, i = got
    if k == "enter":
        k = "a" if differs[i] else "o"
    return k, live[i]


def _ask_about_paused(db: DB, available: list):
    """Pick the paused session to resume (newest first); None to cancel."""
    from brindle import picker
    from brindle.service import sessions as svc

    rows = []
    for s in available:
        ap = db.get_autopilot(s.root.id)
        goal = next((ln.strip() for ln in (ap.goal if ap and ap.goal else "").splitlines() if ln.strip()), "")
        goal = goal if len(goal) <= 60 else goal[:59] + "…"
        workers = s.members[1:]
        running = sum(1 for m in workers if m.status == "running")
        branches = ", ".join(s.branches[:3]) + (" …" if len(s.branches) > 3 else "")
        rows.append(f"{s.root.id}  {goal or '(no goal yet)'}  paused {svc.ago(time.time() - s.paused_at)} ago  "
                    f"{branches or '-'}  {running}/{len(workers)} workers")
    got = picker.pick_row("Paused sessions:", rows, {})
    return None if got is None else available[got[1]]


def _pause_transferred(db: DB, ws: Workspace) -> None:
    """Pause scratch session chats whose work moved into this repo; live
    sessions here keep running alongside the new one."""
    from brindle.service import sessions as svc

    _say(_run(svc.pause_transferred, db, ws))


@app.command("continue", cls=_WorkCommand)
def continue_cmd(
    session_id: Optional[str] = typer.Argument(None, help="Session to resume (default: the most recent)."),
    attach: bool = typer.Option(True, "--attach/--no-attach"),
) -> None:
    """Pick up a paused session: the chat and its workers resume where they stopped."""
    from brindle.service import sessions as svc

    db = DB()
    ws = _run(svc.continue_workspace, db, os.getcwd())
    _check_updates(ws.repo_root)
    agents.TERMINAL_LAUNCH = True
    got = _run(svc.continue_, db, ws, session_id, ask=attach and sys.stdin.isatty())
    if isinstance(got, svc.Conflict):
        chosen = _ask_about_paused(db, got.sessions)
        if chosen is None:
            raise typer.Exit(0)
        got = _run(svc.continue_, db, ws, chosen.root.id)
    if got.state == "running":
        typer.echo(f"Session {got.root.id} is already running.")
        if attach:
            _attach(ws, got.root.tmux_window)
        return
    if got.state == "recovered":
        typer.secho(f"↺ recovered live session {got.root.id} ({got.restarted} failed agent(s) restarted)", fg="green")
        if attach:
            _attach(ws, got.root.tmux_window)
        return
    _say(got.notes)
    typer.secho(f"↺ continuing {svc.describe(got.session)} ({got.restarted} agent(s) restarted)", fg="green")
    _local_models_detached(ws.repo_root)
    if got.others:
        typer.echo("Other paused sessions (brindle continue <id>):")
        for s in got.others:
            typer.echo(f"  {svc.describe(s)}")
    if attach:
        _attach(got.workspace, got.root.tmux_window)


@app.command("sessions")
def sessions_cmd() -> None:
    """List paused sessions in this repo, with the disk their worktrees use."""
    from brindle.service import sessions as svc

    db = DB()
    root = _run(git.main_repo_root, os.getcwd())
    found = svc.list_(db, root)
    if not found:
        typer.echo("no paused sessions")
        return
    for p in found:
        typer.echo(f"{svc.describe(p.session)}  ({p.disk / 1e6:.0f} MB in worktrees)")


@app.command()
def rename(
    session: str = typer.Argument(..., help="Session ID or unambiguous agent ID prefix."),
    name: str = typer.Argument(..., help="New session name. Pass an empty string to clear it."),
) -> None:
    """Set the session's name in the sidebar."""
    from brindle import sessions

    if not session:
        _fail("pass a session ID")
    db = DB()
    root = _run(agents.get, db, session)
    saved = _run(sessions.rename, db, root.id, name)
    typer.echo(f"Session {root.id} renamed." if saved else f"Session {root.id} name cleared.")


@app.command()
def prune() -> None:
    """Clean up now: old paused sessions, merged worktrees and leftover tmux sessions.

    Drops paused sessions past the retention setting and old scratch sessions
    with nothing left to transfer. Removes the worktrees of
    finished workers whose branch is already merged, brindle tmux sessions that
    only hold idle shells and no running agent, leftover brindle tmux servers,
    stale locks and empty worktree folders. A removed worktree's branch goes
    too once fully merged (unless delete_merged_branches is false); nothing is
    merged, unmerged branches are kept, and worktrees with uncommitted changes
    stay."""
    from brindle import sessions

    db = DB()
    dropped = 0
    try:
        dropped = sessions.enforce(db, git.main_repo_root(os.getcwd()))
    except git.GitError:
        pass
    removed = sessions.prune_scratch(db)
    typer.echo(f"dropped {dropped} paused session(s), removed {removed} old scratch session(s)")
    from brindle import cull

    for line in cull.prune(db):
        typer.echo(line)


_RETAIN_VERB = {"log to rotate": "rotate", "archived records past retention": "trim"}
_RETAIN_DONE = {"log to rotate": "rotated", "archived records past retention": "trimmed"}


@app.command()
def clean(
    dry_run: bool = typer.Option(False, "--dry-run", help="List what would be removed; remove nothing."),
    branches: bool = typer.Option(False, "--branches", help="Also delete the dead local branches listed "
                                  "(each tip is kept under refs/brindle-archive/<branch>)."),
    abandoned: bool = typer.Option(False, "--abandoned", help="Also remove every abandoned worktree "
                                   "and its branch (asks first)."),
    worktree: Optional[str] = typer.Option(None, "--worktree", help="Remove just this worktree, merged "
                                           "or abandoned, and its branch (asks first)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask before removing."),
    caches: bool = typer.Option(False, "--caches", help="Only prune the shared build caches "
                                "(~/.brindle/cache): build copies no live checkout uses (found by a "
                                "test build in each, which --dry-run runs too), caches of repos brindle "
                                "no longer knows, then least recently used repos' cargo targets, down to --to."),
    to: Optional[float] = typer.Option(None, "--to", min=0, max=1e9, help="GB to prune the shared caches "
                                       "down to (default: retention.cache_gb)."),
) -> None:
    """Give disk space back: merged worktrees, old backups, aged archive, big logs.

    Removes the worktrees brindle made whose branch is merged (squash merges
    too), with their local branch, keeping each tip under
    refs/brindle-archive/<branch>; database backups beyond the newest few;
    archived transcripts past `retention`; and old temp folders from dead pytest
    runs (not on Windows). It also rotates brindle's logs. Abandoned
    worktrees (unmerged, untouched for `stale_branch_days`) are only listed,
    with their size: --abandoned or --worktree removes them after asking. A
    worktree with uncommitted changes or a live session is never removed, and
    the database itself never is."""
    from brindle import disk

    if to is not None and not caches:
        raise typer.BadParameter("--to only applies with --caches", param_hint="--to")
    db = DB()
    try:
        here = git.main_repo_root(os.getcwd())
    except git.GitError:
        here = None
    if caches:
        for r in disk.prune_caches(db, disk.cache_cap(to), here, dry_run=dry_run):
            verb = (f"kept ({r['why']})" if r["why"] else "would remove" if dry_run else "removed")
            typer.echo(f"{verb} {r['path']} ({disk.human(r['size'])})")
        typer.echo(f"shared caches: {disk.human(disk.size_of(disk.cache_top()))}")
        return
    if dry_run:
        for line in disk.report_lines(disk.storage_report(db, here)):
            typer.echo(line)
        for it in disk.retain(dry_run=True):
            typer.echo(f"would {_RETAIN_VERB.get(it.why, 'remove')} {it.path} "
                       f"({disk.human(it.size)}, {it.why})")
        for folder in disk.clean_pytest_leftovers(dry_run=True):
            typer.echo(f"would remove {folder} (pytest leftovers, unless in use)")
        return

    def removed(r: dict) -> None:
        typer.echo(f"removed {r['state']} worktree {r['path']} ({disk.human(r['size'])}); "
                   + (f"kept branch {r['branch']}: {r['branch_kept']}" if r["branch_kept"] else
                      f"branch {r['branch']} deleted, restore with: git branch {r['branch']} {r['archived']}"))

    if worktree or abandoned:
        what = worktree or "every abandoned worktree"
        if not yes and not typer.confirm(f"Remove {what} and its branch? Each tip is kept under "
                                         f"{disk.ARCHIVE_REF}<branch>.", default=False):
            return
        done = disk.clean(db, path=os.path.abspath(worktree) if worktree else None,
                          abandoned=not worktree, here=here)
        for r in done["removed"]:
            removed(r)
        for k in done["kept"]:
            typer.echo(k["reason"])
    for t in disk.all_trees(db, here, sizes=False):
        if t.state == disk.MERGED and t.reason is None:
            try:
                removed(disk.remove_tree(db, t.path, states=(disk.MERGED,)))
            except (disk.CantClean, git.GitError) as e:
                typer.echo(str(e))
    for it in disk.retain():
        typer.echo(f"{_RETAIN_DONE.get(it.why, 'removed')} {it.path} ({disk.human(it.size)})")
    for folder in disk.clean_pytest_leftovers():
        typer.echo(f"removed {folder} (pytest leftovers)")
    left = disk.storage_report(db, here)
    for t in left["worktrees"]:
        if t["state"] == disk.ABANDONED or t["dirty"]:
            typer.echo(f"kept {t['state']} worktree {t['path']} ({disk.human(t['size'])})"
                       + (f": {t['reason']}" if t["reason"] else ": `brindle clean --abandoned` removes it"))
    dead = left["dead_branches"]
    for b in dead:
        typer.echo(f"branch {b['name']} in {b['repo_root']}: {'merged' if b['merged'] else 'unmerged'}, "
                   "no worktree")
    if not dead or not branches:
        return
    if not yes and not typer.confirm(f"Delete {len(dead)} branch(es)? Each tip is kept under "
                                     f"{disk.ARCHIVE_REF}<branch>.", default=False):
        return
    for b in dead:   # just the ones confirmed, each only at the commit listed
        try:
            disk.delete_branch(db, b["repo_root"], disk.Branch(b["name"], b["sha"], b["last_commit"], b["merged"]))
            typer.echo(f"deleted {b['name']} (restore: git branch {b['name']} {disk.ARCHIVE_REF}{b['name']})")
        except git.GitError as e:
            typer.echo(f"kept {b['name']}: {e}")


def _here_or_scratch(db: DB, reuse_scratch: bool) -> Workspace:
    """This checkout, or (outside any git repo) a scratch session for this folder."""
    from brindle import scratch

    cwd = os.getcwd()
    try:
        git.main_repo_root(cwd)
    except git.GitToolsMissing as e:
        _fail(str(e))       # not "outside a repo": a scratch session would run git too
    except git.GitError:
        existing = scratch.for_origin(db, cwd) if reuse_scratch else None
        if existing:
            typer.echo(f"↺ scratch session {existing.id}")
            return existing
        ws = _run(scratch.create, db, cwd)
        typer.secho(f"No git repository here, so this is a scratch session, tracked in {ws.path}", fg="cyan")
        typer.echo("Nothing is created in this folder. When you're ready, move the work into a real repo:")
        typer.echo("  brindle transfer ~/path/to/repo    (or ask the supervisor to do it)")
        return ws
    _offer_pending_scratch(db, cwd)
    return _run(workspaces.adopt_root, db, cwd)


def _offer_pending_scratch(db: DB, cwd: str) -> None:
    """Inside a real repo: offer to bring in scratch work that hasn't moved yet."""
    from brindle import scratch

    if scratch.is_scratch(cwd) or not sys.stdin.isatty():
        return
    for s in scratch.pending(db)[:3]:
        n = scratch.commit_count(s)
        dirty = " + uncommitted changes" if git.dirty_files(s.path) else ""
        started = scratch.origin_of(s.path) or "?"
        if typer.confirm(f"Bring scratch session {s.name} ({n} commit(s){dirty}, started in {started}) into this repo?", default=False):
            _do_transfer(db, s, cwd, None)


def _do_transfer(db: DB, s: Workspace, target: str, branch: Optional[str]) -> None:
    from brindle import scratch

    t = _run(scratch.transfer, db, s, target, branch)
    extra = " (uncommitted work was committed first)" if t.snapshot else ""
    typer.secho(f"✓ moved {t.commits} commit(s){extra} onto branch {t.workspace.branch}", fg="green")
    typer.echo(f"  workspace {t.workspace.id} at {t.workspace.path}")
    typer.echo(f"  review: brindle diff {t.workspace.name}   merge: brindle merge {t.workspace.name}   PR: brindle pr {t.workspace.name}")


@app.command(cls=_WorkCommand)
def transfer(
    target: Optional[str] = typer.Argument(None, help="A folder inside the real git repo (default: here)."),
    source: Optional[str] = typer.Option(None, "--from", help="Scratch session name or id (default: the one you're in, or the newest)."),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="Branch to create (default: brindle/from-<session>)."),
) -> None:
    """Move a scratch session's work into a real repository, on its own branch."""
    from brindle import scratch

    db = DB()
    here = os.getcwd()
    if source:
        s = _ws(db, source)
    elif scratch.is_scratch(here):
        s = _ws(db, None)
    else:
        options = scratch.pending(db)
        if not options:
            _fail("no scratch sessions with work to transfer")
        s = options[0]
    dest = target or here
    if scratch.is_scratch(dest):
        _fail("give the path of the real repository to move the work into, e.g. brindle transfer ~/Projects/myapp")
    _do_transfer(db, s, dest, branch)


@app.command()
def switch(provider: str,
           session: Optional[str] = typer.Option(None, "--session", help="Session ID or unambiguous prefix.")) -> None:
    """Move this session and its workers to PROVIDER."""
    from brindle import session_switch
    from brindle.service import sessions as svc

    provider = provider.strip()
    if not provider:
        _fail("give a provider to switch to")
    db = DB()
    if caller_id := os.environ.get("BRINDLE_AGENT_ID"):
        from brindle import spawn

        if session and _run(agents.get, db, session).id != caller_id:
            _fail("Only the session supervisor can switch providers.")
        command = _run(session_switch.self_switch_command, db, caller_id, provider, time.time())
        typer.echo(f"Session {caller_id} will pause and switch to {provider}.")
        if _run(spawn.orphan, command):
            _fail("could not start the provider switch")
        return
    root_id = _run(agents.get, db, session).id if session else _run(svc.session_root, db, os.getcwd())
    now = time.time()
    revision = _run(session_switch.recovery_billing_revision, db, root_id, provider, now)
    consent = {"billing_revision": revision} if revision is not None else {}
    result = _run(session_switch.switch, db, root_id, provider, now, **consent)
    typer.echo(f"Session {result['root_id']} · {result['workers_moved']} worker(s) moved")


@app.command(cls=_WorkCommand)
def handover(
    to: str = typer.Option(..., "--to", help="Branch or worktree path for the new supervisor (created if needed)."),
    note: Optional[str] = typer.Option(None, "--note", "-n", help="Handoff note: the new supervisor's first message includes it."),
    attach: bool = typer.Option(True, "--attach/--no-attach"),
) -> None:
    """Hand this repo's supervisor session to a new supervisor on another branch or worktree.

    The goal and milestones, workers, queued tasks and your note move to the
    new supervisor; the old one is paused."""
    from brindle.service import sessions as svc

    db = DB()
    h = _run(svc.handover, db, os.getcwd(), to, note)
    typer.secho(f"✓ handed {h.old_id} over to {h.agent.id} in {h.workspace.id} ({h.workspace.branch})", fg="green")
    if h.why:
        typer.echo(f"  {h.why}")
    if attach:
        _attach(h.workspace, h.agent.tmux_window)


def _is_terminal(stream: TextIO | None) -> bool:
    try:
        if stream is None or not stream.isatty():
            return False
        # Windows' isatty() is true of any character device, NUL included: a console has a console mode.
        return sys.platform != "win32" or _windows_console(stream.fileno())
    except (ValueError, OSError):   # closed
        return False


def _windows_console(fd: int) -> bool:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_mode = ctypes.WinDLL("kernel32", use_last_error=True).GetConsoleMode  # type: ignore[attr-defined]
    get_mode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    get_mode.restype = wintypes.BOOL
    mode = wintypes.DWORD()
    return bool(get_mode(msvcrt.get_osfhandle(fd), ctypes.byref(mode)))  # type: ignore[attr-defined]


def _stderr_is_terminal() -> bool:
    return _is_terminal(sys.stderr)


def _stdout_is_terminal() -> bool:
    return _is_terminal(sys.stdout)


def _stdin_is_terminal() -> bool:
    return _is_terminal(sys.stdin)


def _in_ci() -> bool:
    from brindle.active_ping import in_ci

    return in_ci()


def _in_foreground(fd: int) -> bool:
    # Whether this command is the foreground job of ``fd``'s terminal: only
    # that one can read from it (POSIX), and only its output is surely the
    # person's to see.
    if os.name != "posix":
        return True
    try:
        return os.tcgetpgrp(fd) == os.getpgrp()
    except OSError:
        return False


def _person_can_see() -> bool:
    # Both output streams must be terminals to acknowledge the notice, and
    # the command their foreground job. Pagers, redirections, setup probes and
    # background jobs leave the first send waiting. Nor can a CI job, whose
    # log may well be a terminal, or a coding agent or terminal wrapper that
    # runs the command in a terminal of its own.
    from brindle.active_ping import agent_terminal

    return (not _in_ci() and _stdout_is_terminal() and _stderr_is_terminal() and _in_foreground(2)
            and not agent_terminal())


def _show_privacy_notice(notice: str) -> bool:
    if not _person_can_see():
        return False
    typer.echo(notice, err=True)
    return True


def _terminal_line() -> str:
    # The next line typed, as the terminal hands it over: with no newline when
    # Ctrl-D ended it, which readline would go on to read past. A read alone
    # can miss Ctrl-C until the next key: one that lands just before the read
    # blocks doesn't wake it. Here the signal also writes a byte to a pipe this
    # waits on, whenever it lands, and Python then raises its KeyboardInterrupt.
    if os.name != "posix":
        return sys.stdin.readline()
    import select
    import signal

    keyboard = sys.stdin.fileno()
    woken, wake = os.pipe()
    try:
        os.set_blocking(wake, False)
        signal.set_wakeup_fd(wake, warn_on_full_buffer=False)
        while True:
            # Blocks nothing: it raises for a signal from before the pipe was
            # set (or this wait's), which Python may not have noticed yet.
            signal.pthread_sigmask(signal.SIG_BLOCK, ())
            ready = select.select([keyboard, woken], [], [])[0]
            if keyboard in ready:
                break
            os.read(woken, 1)
        return os.read(keyboard, 65536).decode(errors="replace")     # one line at most, longer than any can be
    finally:
        signal.set_wakeup_fd(-1)    # no command has one of its own here; clearing it can't fail
        os.close(woken)
        os.close(wake)


def _read_answer() -> str:
    """Read a terminal line, returning "\\n" for Enter or "" at EOF."""
    try:
        return _terminal_line()
    except (EOFError, OSError, ValueError):
        return ""


def _person_at_keyboard() -> bool:
    return _stdin_is_terminal() and _in_foreground(0)


def _drop_typeahead() -> bool:
    # What was typed before a prompt is no answer to it. False: the terminal went away.
    if sys.platform == "win32":
        import msvcrt

        while msvcrt.kbhit():  # type: ignore[attr-defined]
            msvcrt.getwch()  # type: ignore[attr-defined]
        return True
    import termios

    try:
        termios.tcflush(0, termios.TCIFLUSH)
    except termios.error:
        return False
    return True


def _prompt_line(prompt: str) -> str | None:
    # The line the person types after ``prompt``, in the terminal's normal
    # mode; None at EOF. Ctrl-C aborts the command.
    if not _drop_typeahead():
        return None
    try:
        typer.echo(prompt, err=True, nl=False)
        line = _read_answer()
    except KeyboardInterrupt:
        typer.echo("", err=True)
        raise
    if line.endswith("\n"):
        return line
    typer.echo("", err=True)    # Finish the prompt line at EOF.
    return None


def _ask_privacy_opt_in(notice: str, keep: Callable[[bool], bool]) -> None:
    # Where the region requires an opt-in: any command asks for it, and only
    # where the person can answer (never an agent that `brindle privacy on`
    # would refuse). Unasked or unanswered, a later command asks.
    from brindle.active_ping import OPT_IN_QUESTION

    if not (_person_at_keyboard() and _person_can_see()) or _run_by_an_agent():
        return
    typer.echo(notice, err=True)
    # Only a whole line that says so is an answer: ordinary typing never is.
    while (line := _prompt_line(f"{OPT_IN_QUESTION} ")) is not None:
        yes = {"y": True, "yes": True, "n": False, "no": False}.get(line.strip().lower())
        if yes is None:
            continue
        if not keep(yes):
            typer.echo(f"Your answer couldn't be saved. To save it, run: brindle privacy {'on' if yes else 'off'}",
                       err=True)
        return


def _show_privacy_notice_and_wait(notice: str) -> bool:
    # A command about to take the screen over (tmux attaching, a dashboard)
    # would hide the notice the moment it's written: it is shown only where
    # the person can answer at the keyboard, and seen only once they press
    # Enter.
    return (_person_at_keyboard() and _show_privacy_notice(notice)
            and _prompt_line("Press Enter to continue.") is not None)


def _launch_active_ping(owned: int, *, count_activity: bool = True, prompt_day: str | None = None,
                        cwd: str | None = None) -> None:
    # A short CLI command can exit before a thread has a chance to send. The
    # helper runs this engine's code (brindle.entry), from the macOS app
    # through its launcher, never a quarantined or half-replaced copy; with
    # no app, this interpreter with its flags (the packaged launcher's -I -B).
    # It inherits ``owned``, the lock that reserves the pending send for it
    # (active_ping._reserved_pending), held until it ends.
    from brindle.providers import own_invocation

    handed: dict = {"start_new_session": True, "pass_fds": (owned,)}
    number = owned
    if pidctl.WINDOWS:
        # No descriptor reaches a child there: the reservation's handle is
        # handed over, it alone, and the helper takes its lock itself
        # (active_ping._taken_over: a Windows lock is its process's own).
        import msvcrt

        from brindle import spawn

        number = msvcrt.get_osfhandle(owned)  # type: ignore[attr-defined]
        os.set_handle_inheritable(number, True)  # type: ignore[attr-defined]
        handed = {"creationflags": spawn._OWN_CONSOLE, "close_fds": True,
                  "startupinfo": subprocess.STARTUPINFO(lpAttributeList={"handle_list": [number]})}  # type: ignore[attr-defined]
    args = [*own_invocation(subprocess._args_from_interpreter_flags()), "_active-ping", str(number)]
    if prompt_day is not None:
        args.extend(("--prompt-day", prompt_day))
    elif not count_activity:
        args.append("--privacy-only")
    # This helper waits off-process. The prompt hook can hand off its reservation
    # even while the regular process admission gate is full, so this is a plain
    # Popen rather than spawn.detach.
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, cwd=cwd, **handed)


def _active_ping_command(takes_screen: bool = False, *, count_activity: bool = False) -> None:
    from brindle.active_ping import cli_trigger

    # A command that takes the screen over at once (tmux attaching, a live
    # dashboard) shows the notice before it does and waits for Enter
    # (_show_privacy_notice_and_wait). Where the region requires an opt-in, any
    # command asks for it and waits (_ask_privacy_opt_in). The state isn't
    # locked while either waits.
    cli_trigger(_show_privacy_notice_and_wait if takes_screen else _show_privacy_notice, _ask_privacy_opt_in,
                _launch_active_ping, count_activity=count_activity, waits=takes_screen)


# Commands that take the terminal over as they start: bare `brindle` (not
# `--version`), and the ones that attach to tmux, draw a live dashboard, open
# a pager (`diff`) or may open a terminal editor (`open`).
_TAKES_SCREEN = frozenset({"start", "supervisor", "continue", "attach", "watch", "demo", "handover", "diff", "open"})
# `account` and `login` handle the notice once they ran: a login first asks the account
# whether its person saw the privacy notice elsewhere (_run_account).
_TRIGGERS_ITSELF = frozenset({"account", "login"})


# Commands that tools run (hooks, status lines, the MCP server, the app's
# daemon, CI, cloud credential helpers) or that brindle runs for its own
# reasons (every hidden `_` command), tmux's key bindings and hooks (`sidebar`,
# from prefix S), and `privacy` and `usage-stats`, which set or show the ping
# and the usage counts (privacy's only request is a forget): none of them is
# a person using brindle at a prompt. `ci run` never counts, wherever it runs.
_NO_ACTIVE_PING = frozenset({"mcp", "daemon", "db", "privacy", "usage-stats", "ci", "cloud-credential", "sidebar"})
# Nor is any command an agent runs in its pane (agents.agent_env), the
# sidebar brindle starts beside a session (`watch --sidebar`, restarts too),
# or a tool's probe (BRINDLE_PROBE=1: the desktop app's setup checks, the
# installer). A probe isn't the person's opt-out (BRINDLE_NO_ACTIVE_PING,
# which is kept for good once seen): it only leaves this one run out.
_NO_ACTIVE_PING_ENV = ("BRINDLE_AGENT_ID", "BRINDLE_SIDEBAR_ROOT", "BRINDLE_PROBE")


def _person_command(name: str | None) -> bool:
    if any(os.environ.get(v) for v in _NO_ACTIVE_PING_ENV):
        return False
    return not (name and (name.startswith("_") or name in _NO_ACTIVE_PING))


def _brindle_home_exists() -> bool:
    from brindle.config import brindle_home

    return brindle_home().exists()


@app.callback(invoke_without_command=True)
def default(
    ctx: typer.Context,
    cont: bool = typer.Option(False, "--continue", "-c", help="Pick up the most recent paused session instead of starting fresh."),
    autopilot: Optional[bool] = typer.Option(None, "--autopilot/--no-autopilot", hidden=True),
    provider: Optional[str] = typer.Option(
        None, "--supervisor", "-s", help="Run the supervisor on this CLI instead of Claude Code (codex, antigravity, opencode). Workers keep their own profiles' providers.",
    ),
    show_version: bool = typer.Option(False, "--version", help="Print brindle's version and exit."),
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't open the supervisor picker: use your last pick, else the default.")] = False,
    provider_alias: Annotated[Optional[str], typer.Option("--provider", hidden=True)] = None,
) -> None:
    """Bare `brindle`: a fresh supervisor chat here (a scratch session outside git)."""
    # An opt-out in the environment is kept whatever runs: a hook or a daemon
    # command sees the person's environment as much as a command they type.
    # A fresh install keeps it too. Only a detached `_` helper, which brindle
    # starts from a process that already saw the same environment, skips a
    # home that is gone: it never makes it again.
    name = ctx.invoked_subcommand or ""
    person = _person_command(name)
    if (any(os.environ.get(var) for var in ("DO_NOT_TRACK", "BRINDLE_NO_ACTIVE_PING", "BRINDLE_AIRGAP"))
            and (not name.startswith("_") or _brindle_home_exists())):
        from brindle.active_ping import note_environment_opt_out

        note_environment_opt_out(queue_only=name == "db")
    if person and (show_version or (
            name not in _TRIGGERS_ITSELF and not isinstance(ctx.command.get_command(ctx, name), _WorkCommand))):
        bare_start = not name and not show_version
        _active_ping_command(takes_screen=bare_start or (name in _TAKES_SCREEN and not show_version),
                             count_activity=bare_start)
    provider = provider or provider_alias
    global _group_supervisor
    _group_supervisor = provider if ctx.invoked_subcommand else None   # `-s codex start`
    if isinstance(autopilot, bool):
        typer.echo("brindle's goal driver is always on; --autopilot/--no-autopilot is deprecated and ignored.")
    if show_version:
        from brindle import __version__

        typer.echo(f"brindle {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        from brindle import legacy

        try:
            legacy_root = git.main_repo_root(os.getcwd())
        except git.GitToolsMissing as e:
            _fail(str(e))
        except git.GitError:
            legacy_root = None
        legacy.warn_once(legacy_root)
        if cont:
            if provider:
                _fail("--continue resumes the session on the CLI it had; drop -s, "
                      "or run `brindle -s <cli>` to start fresh")
            continue_cmd(session_id=None, attach=True)
        else:
            start(prompt=None, provider=provider, attach=True, watch=True,
                  autopilot=None, branch=None, worktree=None, yes=yes)


@app.command(cls=_WorkCommand)
def supervisor(
    prompt: Optional[str] = typer.Option(None, "--prompt", "-p"),
    provider: Optional[str] = typer.Option(
        None, "--supervisor", "-s", help="Run the supervisor on this CLI instead of Claude Code (codex, antigravity, opencode). Workers keep their own profiles' providers.",
    ),
    attach: bool = typer.Option(True, "--attach/--no-attach"),
    watch: bool = typer.Option(True, "--watch/--no-watch", help="Show the brindle watch dashboard in a pane under the agent."),
    autopilot: Optional[bool] = typer.Option(None, "--autopilot/--no-autopilot", hidden=True),
    branch: Optional[str] = typer.Option(None, "--branch", "-b", help="Run in the worktree for this branch, creating the branch and worktree if needed."),
    worktree: Optional[str] = typer.Option(None, "--worktree", "-w", help="Run in the worktree at this path (created with --branch if it doesn't exist)."),
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't open the supervisor picker: use your last pick, else the default.")] = False,
    provider_alias: Annotated[Optional[str], typer.Option("--provider", hidden=True)] = None,
) -> None:
    """Start an explicit supervisor session to coordinate coding agents."""
    provider = provider or provider_alias
    start(prompt=prompt, provider=provider, attach=attach, watch=watch,
          autopilot=autopilot, branch=branch, worktree=worktree, yes=yes)


def _session_root(db: DB) -> str:
    """This repo's current session: the one running here, else the newest
    paused one."""
    from brindle.service import sessions as svc

    return _run(svc.session_root, db, os.getcwd())


@app.command("delegation")
def delegation_cmd(
    level: Optional[str] = typer.Argument(None, help="conservative, balanced or fast. Omit to show the current one."),
    repo: bool = typer.Option(False, "--repo", help="Only for this repo (.brindle/config.local.json), not every repo."),
) -> None:
    """How readily the supervisor hands work to workers: conservative, balanced (default) or fast.

    conservative does most work in its own chat (fewest tokens); fast splits
    work across parallel workers straight away (quickest, most tokens). It's
    saved in ~/.brindle/config.json for every repo and session (with --repo,
    for this repo only), and a running supervisor is told at once."""
    from brindle import autopilot as pilot
    from brindle.config import RepoConfig, load_repo_config, set_local, set_user, user_settings

    try:
        root = git.out(["rev-parse", "--show-toplevel"], os.getcwd())
    except git.GitError:
        root = None
    if level is None:
        current = load_repo_config(root).delegation if root else \
            user_settings().get("delegation", RepoConfig().delegation)
        typer.echo(f"delegation: {current}  (conservative, balanced, fast)")
        return
    if level not in pilot.DELEGATIONS:
        _fail("delegation must be conservative, balanced or fast")
    if repo:
        if not root:
            _fail("--repo needs to run inside a git repo")
        set_local(root, "delegation", level)
        typer.echo(f"✓ delegation {level} for this repo (.brindle/config.local.json)")
    else:
        path = set_user("delegation", level)
        typer.echo(f"✓ delegation {level} for every repo ({path})")
    _tell_supervisors_about_delegation(DB())


def _tell_supervisors_about_delegation(db: DB) -> None:
    """Send each running supervisor its repo's delegation rule as it now stands."""
    from brindle import autopilot as pilot
    from brindle.config import load_repo_config
    from brindle.service import sessions as svc

    for ws in db.find_workspaces():
        for running in svc.live_here(db, ws):
            try:
                rule = pilot.delegation_rule(load_repo_config(ws.repo_root))
                agents.send_message(db, running.id, "[brindle] The person changed how readily you delegate. "
                                    "From now on this replaces your earlier delegation rule:\n\n" + rule)
                typer.echo(f"  told the running supervisor ({running.id})")
            except (agents.AgentError, ValueError):
                pass


@app.command("goal", cls=_WorkCommand)
@app.command("autopilot", hidden=True, cls=_WorkCommand)
def autopilot_cmd(
    action: Optional[str] = typer.Argument(None, help="check runs the milestone checks now. Omit to show progress."),
) -> None:
    """Show the goal's progress or run its milestone checks."""
    from brindle import autopilot as pilot

    db = DB()
    root_id = _session_root(db)
    root = db.get_agent(root_id)
    if action in ("on", "off"):
        typer.echo("brindle's goal driver is always on; on/off is deprecated and ignored. Pause the session to stop it.")
        return
    if action == "check":
        ws = db.get_workspace(root.workspace_id) if root else None
        if ws is None or db.get_autopilot(root_id) is None:
            _fail("no goal is set up for this session")
        typer.echo(_run(pilot.check_milestones, db, root_id, ws))
        return
    if action:
        _fail(f"unknown action {action!r}: use check")
    typer.echo(pilot.progress(db, root_id))
    u = pilot.usage()
    if u:
        typer.echo(pilot.usage_note(u))


@app.command("audit-decision")
def audit_decision_cmd(
    finding: str = typer.Argument(..., help="The finding or gap from the completion audit to accept."),
    rationale: str = typer.Option("", "--rationale", "-r", help="Reasoning for accepting this finding without code changes."),
) -> None:
    """Record acceptance of a completion audit finding with rationale."""
    from brindle import autopilot as pilot
    db = DB()
    root_id = _session_root(db)
    decision = f"Accepted finding '{finding}': {rationale}" if rationale else f"Accepted finding '{finding}'"
    pilot.record_accepted_decision(db, root_id, decision)
    typer.echo(f"Recorded audit decision for finding {finding!r}.")


@app.command()
def doctor(
    fix: bool = typer.Option(False, "--fix", help="Offer to let Claude Code use an exported ANTHROPIC_API_KEY without asking, and agy a GEMINI_API_KEY (modelProvider \"gemini\")."),
) -> None:
    """Check that brindle has what it needs, and say what to do about anything missing.

    tmux, the agent CLIs, a writable home, leftover processes; in a repo, its
    config, checks and code map."""
    from brindle import doctor as doctor_mod

    if fix:
        def ask(prompt: str) -> bool:
            try:
                return typer.confirm(prompt, default=False)
            except typer.Abort:
                return False

        for line in doctor_mod.fix(ask, os.getcwd()):
            typer.echo(line)

    results = []
    for group in doctor_mod.stream(None, disk=True, cwd=os.getcwd()):
        for c in group:
            typer.echo(doctor_mod.render_line(c))   # as each check finishes: never silent
            results.append(c)
    typer.echo(doctor_mod.summary(results))
    if any(c.level == doctor_mod.FAIL for c in results):
        raise typer.Exit(1)


APP_DOWNLOAD_URL = "https://github.com/PawDelta/brindle-app/releases"


def _app_bundle() -> str | None:
    """The brindle.app to open on macOS: the one holding this engine, else the installed copy."""
    m = re.match(r"(.*\.app)/Contents/Resources/engine(/|$)", sys.executable)
    if m:
        return m.group(1)
    for path in ("/Applications/brindle.app", os.path.expanduser("~/Applications/brindle.app")):
        if os.path.isdir(path):
            return path
    return None


def _windows_app() -> str | None:
    """Find the Windows desktop app from WSL, including per-user NSIS installs."""
    candidates = []
    try:
        local = subprocess.run(
            ["cmd.exe", "/d", "/c", "echo", "%LOCALAPPDATA%"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        if local and local != "%LOCALAPPDATA%":
            path = subprocess.run(
                ["wslpath", "-u", local], capture_output=True, text=True, check=True,
            ).stdout.strip()
            if path:
                candidates.append(os.path.join(path, "brindle", "brindle.exe"))
    except (OSError, subprocess.CalledProcessError):
        pass
    candidates.extend((
        "/mnt/c/Program Files/brindle/brindle.exe",
        "/mnt/c/Program Files (x86)/brindle/brindle.exe",
    ))
    return next((path for path in candidates if os.path.isfile(path)), None)


@app.command("app")
def app_cmd() -> None:
    """Open the brindle desktop app, or print where to download it."""
    from brindle import providers

    if sys.platform == "darwin":
        bundle = _app_bundle()
        if bundle is None:
            typer.echo(f"the brindle app isn't installed. Download it from {APP_DOWNLOAD_URL}")
            return
        cmd = ["open", bundle]
    elif providers.is_wsl():
        executable = _windows_app()
        if executable is None:
            typer.echo(f"the Windows brindle app isn't installed. Download it from {APP_DOWNLOAD_URL}")
            return
        try:
            subprocess.Popen(
                [executable], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
        except OSError:
            typer.echo(f"couldn't open the Windows brindle app. Download it from {APP_DOWNLOAD_URL}")
            return
        typer.echo("opened the brindle app")
        return
    else:
        cmd = ["xdg-open", "brindle://"]
    try:
        opened = subprocess.run(cmd, capture_output=True).returncode == 0
    except OSError:
        opened = False
    if opened:
        typer.echo("opened the brindle app")
    else:
        typer.echo(f"the brindle app isn't installed. Download it from {APP_DOWNLOAD_URL}")


@app.command("ls")
def list_cmd(
    all_repos: bool = typer.Option(False, "--all", help="Every repo, not just this one."),
    as_json: bool = typer.Option(False, "--json", help="Print a JSON array instead of a table."),
) -> None:
    """List workspaces and their agents."""
    from brindle.service import sessions as svc

    db = DB()
    rows = svc.ls(db, None if all_repos else _here_repo())
    if as_json:
        typer.echo(json.dumps([e for _, e in rows], indent=2))
        return
    if not rows:
        typer.echo("no workspaces")
        return
    several = len({ws.repo_root for ws, _ in rows}) > 1
    shown_repo = None
    for ws, e in rows:
        if several and ws.repo_root != shown_repo:
            shown_repo = ws.repo_root
            typer.secho(f"{os.path.basename(ws.repo_root.rstrip(os.sep))}  ({ws.repo_root})", fg="cyan")
        if not os.path.isdir(ws.path):
            typer.secho(f"{ws.id}  (missing: {ws.path})", fg="red")
            continue
        info = ""
        if e["ahead"] is not None:
            dirty = f" *{e['dirty']}" if e["dirty"] else ""
            info = f"  ↑{e['ahead']} ↓{e['behind']}{dirty} vs {ws.base_branch}"
        typer.secho(f"{ws.id}", bold=True, nl=False)
        typer.echo(f"  [{ws.branch}]{info}")
        for a in e["agents"]:
            tokens = f"  {a['tokens']}" if a.get("tokens") else ""
            wait_str = f"  {a['waiting_on']}" if a.get("waiting_on") else ""
            typer.echo(f"    {a['id']}  {a['profile']:<12} {a['provider']:<7} {a['status']:<11} {a['mode']}{tokens}{wait_str}")


@app.command()
def history(
    limit: int = typer.Option(50, "--limit", help="Most recent rows to show."),
    kind: Optional[str] = typer.Option(
        None, "--kind", help=f"Only this kind: one of {', '.join(history_mod.KINDS)}."
    ),
    all_repos: bool = typer.Option(False, "--all", help="Every repo, not just this one."),
    share: bool = typer.Option(False, "--share", help="Summarize this repo's session in a few lines to paste into Slack or a post."),
    session: Optional[str] = typer.Option(None, "--session", help="With --share: this session (an id from `brindle sessions`) instead of the current one."),
    stats: bool = typer.Option(False, "--stats", help="Show per-agent waiting, reminder, ceiling, hang and stall metrics."),
    days: Optional[float] = typer.Option(None, "--days", help="With --stats: window in days (e.g. 7)."),
    baseline_days: Optional[float] = typer.Option(None, "--baseline-days", help="With --stats and --days: prior baseline window in days (e.g. 14)."),
) -> None:
    """Durable history of worker results, reviews, merges and milestone checks."""
    db = DB()
    if share:
        root_id = session or _session_root(db)
        typer.echo(_run(history_mod.share_card, db, root_id))
        return
    repo_root = None
    if not all_repos:
        try:
            repo_root = git.main_repo_root(os.getcwd())
        except git.GitError:
            typer.echo("not in a git repo: showing all repos")
    if stats:
        typer.echo(history_mod.wait_stats_summary(db, repo_root, days=days, baseline_days=baseline_days))
        return
    rows = db.list_history(repo_root, kind, limit)
    if not rows:
        typer.echo("no history")
        return
    total = 0
    for r in rows:
        when = time.strftime("%m-%d %H:%M", time.localtime(r.ts))
        tokens = history_mod.tokens_summary(r.tokens)
        total += history_mod.tokens_total(r.tokens)
        branch = r.branch or "-"
        typer.echo(
            f"{when}  {r.kind:<13} {branch:<28} {tokens:<16} {history_mod.row_summary(r)}"
        )
    typer.echo(f"\ntotal tokens: {format_tokens(total)}")


# -- brindle cost (dollar spend from history; see brindle.cost) ------------------------------------

cost_app = typer.Typer(invoke_without_command=True,
                       help="Dollar spend at list prices: bare `brindle cost` is the last 30 days; "
                            "`brindle cost report` (brindle Pro) breaks it down.")
app.add_typer(cost_app, name="cost")


def _cost_repo(all_repos: bool) -> str | None:
    if all_repos:
        return None
    repo_root = _here_repo()
    if repo_root is None:
        typer.echo("not in a git repo: showing all repos")
    return repo_root


@cost_app.callback()
def cost_cmd(
    ctx: typer.Context,
    days: int = typer.Option(30, "--days", min=1, help="How many days back."),
    all_repos: bool = typer.Option(False, "--all", help="Every repo, not just this one."),
) -> None:
    """Spend over the last 30 days, by model."""
    if ctx.invoked_subcommand is not None:
        return
    from brindle import cost

    repo_root = _cost_repo(all_repos)
    typer.echo(cost.describe_summary(cost.summary(DB(), repo_root, days=days), repo_root))


@cost_app.command("report")
def cost_report(
    days: int = typer.Option(30, "--days", min=1, help="How many days back."),
    all_repos: bool = typer.Option(False, "--all", help="Every repo, not just this one."),
) -> None:
    """brindle Pro: spend by day, profile and goal, cost per merged branch, review pass rates."""
    from brindle import cost

    try:
        cost.require_entitled()
    except cost.NotEntitled as e:
        _fail(str(e))
    repo_root = _cost_repo(all_repos)
    typer.echo(cost.describe_report(cost.report(DB(), repo_root, days=days), repo_root))


@cost_app.command("request")
def cost_request_cmd(
    usd: float = typer.Option(..., "--usd", help="How many more dollars you need."),
    reason: str = typer.Option(..., "--reason", help="Why, for the admin who approves it."),
    goal: Optional[str] = typer.Option(None, "--goal", help="Raise this goal's budget (its first line) "
                                       "instead of this month's."),
) -> None:
    """brindle Enterprise: ask an admin to approve spend over your budget."""
    from brindle.pro import cost_centers

    repo_root = _here_repo()
    if repo_root is None:
        _fail("not in a git repo")
    first = (goal or "").strip().splitlines()[0] if (goal or "").strip() else None
    try:
        rec = cost_centers.request(usd, reason, repo_root, scope="goal" if first else "month", goal=first)
    except cost_centers.CostCenterError as e:
        _fail(str(e))
    typer.echo(f"Filed request {rec['id']} for ${rec['amount_usd']:.2f}. Once an admin approves it, "
               f"the {rec['scope']} limit goes up by that much; check with `brindle cost requests`.")


@cost_app.command("requests")
def cost_requests_cmd() -> None:
    """brindle Enterprise: your cost approval requests; checks the pending ones with the server."""
    from brindle.pro import cost_centers

    if not cost_centers.held():
        _fail('cost centers are an Enterprise feature ("cost_centers"); your plan doesn\'t include it. '
              "See `brindle account`.")
    for line in cost_centers.poll():
        typer.echo(line)
    typer.echo(cost_centers.describe(cost_centers.tracked()))


@cost_app.command("estimate")
def cost_estimate_cmd(
    tasks_n: Optional[int] = typer.Option(
        None, "--tasks", help="How many tasks. Default: the current goal's unverified milestones, else 1."),
    weight: Optional[str] = typer.Option(None, "--weight", help="light, medium or heavy."),
    profile: Optional[str] = typer.Option(None, "--profile", help="Worker profile (default: the repo's default_agent)."),
    reviewer: Optional[str] = typer.Option(None, "--reviewer", help="Reviewer profile (default: the repo's reviewer)."),
) -> None:
    """Estimate a goal's cost from this repo's history: a range, and a cheaper alternative."""
    from brindle import cost_estimate
    from brindle.config import WEIGHTS, load_repo_config

    if not cost_estimate.entitled():
        _fail("cost estimates are a brindle Pro feature (\"cost\"); your plan doesn't include it. "
              "See `brindle account`.")
    if weight is not None and weight not in WEIGHTS:
        _fail(f"--weight must be one of {', '.join(WEIGHTS)}")
    try:
        repo_root = git.main_repo_root(os.getcwd())
    except git.GitError:
        _fail("not in a git repo")
    db = DB()
    cfg = load_repo_config(repo_root)
    specs = []
    if tasks_n is None:
        try:
            live = agents.find_running(db, workspaces.adopt_root(db, os.getcwd()), "supervisor")
        except git.GitError:
            live = None
        root_id = live.id if live else None
        if root_id:
            specs = [cost_estimate.TaskSpec(profile or m.profile or cfg.default_agent, weight)
                     for m in db.milestones(root_id) if m.status != "passed"]
        if not specs:
            tasks_n = 1
    if tasks_n is not None:
        if tasks_n < 1:
            _fail("--tasks must be at least 1")
        specs = [cost_estimate.TaskSpec(profile or cfg.default_agent, weight)] * tasks_n
    typer.echo(cost_estimate.describe(specs, reviewer or cfg.reviewer, repo_root=repo_root, db=db))


@app.command()
def privacy(action: Annotated[str, typer.Argument(metavar="[on|off|status|forget|usage]")] = "status",
            usage: Annotated[Optional[str], typer.Argument(metavar="[on|off|status]",
                                                           help="With `usage`: the usage counts' switch.")] = None) -> None:
    """Set install activity pings (on or off), show their status, or ask the
    server to forget this install (forget). `privacy usage on|off` is
    `brindle usage-stats on|off`."""
    from brindle import active_ping

    if action == "usage":
        _usage_stats(usage or "status")
        return
    if action not in ("on", "off", "status", "forget") or usage is not None:
        raise typer.BadParameter("expected on, off, status, forget or usage [on|off|status]")
    if action == "off":
        # The sticky opt-out goes to disk before anything is read or waited
        # for: Ctrl-C from here on leaves it there.
        active_ping.mark_opt_outs(enabled=False, usage_stats=None)
    forgot = None
    # Whether a forget makes a new install ID: only when there is one to replace.
    from brindle import config as config_module

    try:
        had_id = bool(config_module._read_json(active_ping._state_path()).get("install"))
    except (OSError, ValueError):
        had_id = False
    if action == "on" and (why := _run_by_an_agent()):
        # An opt-out from an agent's call is kept; only the person turns it back on.
        _fail(f"brindle: {why}, so the activity ping was not turned on; "
              "the person can run `brindle privacy on` from their own terminal, or use the app's Settings")
    if action == "on":
        # On also clears an opt-out kept from DO_NOT_TRACK, BRINDLE_NO_ACTIVE_PING or an air gap.
        active_ping.update(enabled=True, clear_environment_opt_out=True)
    elif action in ("off", "forget"):
        # Off purges what waits to be sent, asks the server to forget this
        # install and gives it a new id; forget does the last two only.
        forgot = active_ping.forget(turn_off=action == "off")
    status = active_ping.status()
    typer.echo(f"Install activity ping is {'on' if status['enabled'] else 'off'}.")
    if status["active_ping"] and not status["enabled"] and status["off_reason"] in _OFF_REASONS:
        typer.echo(_OFF_REASONS[status["off_reason"]])
    if status["consent_required"]:
        typer.echo("Your region requires an opt-in: nothing is sent unless you turn it on "
                   "(`brindle privacy on`, or in the app's Settings)."
                   + (f" You turned it on on {status['consent_at']}." if status["consent"] else ""))
    if status["environment_opt_out"]:
        typer.echo("It was turned off by DO_NOT_TRACK, BRINDLE_NO_ACTIVE_PING or air-gap mode. "
                   + ("Unset it, then run `brindle privacy on`." if action == "on"
                      else "Run `brindle privacy on` to turn it back on."))
    new_id = " It has a new install ID." if had_id else ""
    if forgot == "forgotten":
        typer.echo("The server was asked to forget this install." + new_id)
    elif forgot == "pending":
        if active_ping._airgapped():
            typer.echo("The request to forget this install's earlier install ID is waiting and is never "
                       "sent while air-gap mode is on." + new_id)
        else:
            typer.echo("The request to forget this install's earlier install ID couldn't be sent now and "
                       "is still waiting." + new_id)
    elif forgot == "nothing":
        typer.echo("This install never sent a ping, so there was nothing to forget." + new_id)
    elif forgot == "busy":
        typer.echo("Another brindle process held the activity ping's files: the switch-off is written to your "
                   "settings and honoured by every send, and what it deletes, with the request to forget this "
                   "install, is carried out as soon as they are free. `brindle privacy forget` sends it now.")
    if forgot is None and status["forget_pending"]:
        typer.echo("A request to forget an earlier install ID is waiting to be sent"
                   + (": never from a CI job unless you run `brindle privacy forget` there." if active_ping.in_ci()
                      else " (`brindle privacy forget` sends it now)."))
    typer.echo(f"Usage counts are {'on' if status['usage_stats'] else 'off'} "
               "(`brindle usage-stats on|off`)."
               + (" In your region they need their own opt-in." if status["consent_required"]
                  else " They are on by default once the ping is."))
    typer.echo("The ping sends, up to once a day from the app and once from the command line, a random "
               "install ID with whether it came from the app or the command line, the brindle version, "
               "the operating system family, an age range for the install (first day, up to a week, up "
               "to a month, or older), whether you are signed in, and the days since the install's previous "
               "count (0 to 31 UTC days, for rolling 7- and 30-day counts). An install signed in to a brindle "
               "staff account also sends that it is staff. The app also sends each first-use step once "
               "(opened, sign-in shown, signed in, first session) with the same install ID. The app or the "
               "command line sends a request to forget an earlier install ID after `brindle privacy off` "
               "or `forget`, the app's Settings switch, or when the ID is replaced each year. No account, "
               "email, repository or code is sent.")
    typer.echo(f"Privacy policy: {status['policy_url']}")


def _run_by_an_agent() -> str | None:
    """Why this command counts as an agent's, so it may turn nothing on, or
    None: a brindle agent's (BRINDLE_AGENT_ID), a coding agent's marker in
    its environment (agent_marker), or an agent detected in the ancestry
    of the process that ran it (_coding_agent_ancestor). A person's
    TERM=dumb (Emacs's shell) or CODEX_HOME refuses nothing."""
    from brindle import active_ping

    if os.environ.get("BRINDLE_AGENT_ID"):
        return "running as a brindle agent"
    if (marker := active_ping.agent_marker(os.environ)) is not None:
        return f"running under a coding agent ({marker} is set)"
    why = _coding_agent_ancestor()
    return None if why is None else f"refused because {why}"


def _coding_agent_ancestor() -> str | None:
    """Why the process that ran this command may not turn anything on
    (peer.turn_on_refusal): a brindle or coding agent detected through its
    ancestry. The check is best effort. An agent that hides how it was
    started can still get around it."""
    from brindle.daemon import peer

    return peer.turn_on_refusal(os.getppid())


# Why the activity ping is off while the person's own switch is on
# (active_ping.OFF_REASONS a command can give; an environment opt-out has
# its own line).
_OFF_REASONS = {
    "ci": "It is off here because this is a CI job (CI or a CI service's variable is set).",
    "airgap": "It is off because air-gap mode is on.",
    "repo_config": "It is off in this folder: its repo's .brindle config sets an air gap or "
                   "active_ping: false.",
    "unreadable": "It is off because a config it checks (this repo's, or ~/.brindle/config.json) "
                  "couldn't be read.",
}


def _usage_stats(action: str) -> None:
    from brindle import active_ping, usage_events

    if action not in ("on", "off", "status"):
        raise typer.BadParameter("expected on, off or status")
    if action == "on" and (why := _run_by_an_agent()):
        _fail(f"brindle: {why}, so usage counts were not turned on; "
              "the person can run `brindle usage-stats on` from their own terminal, or use the app's Settings")
    if action != "status":
        usage_events.set_opt_in(action == "on")
    status = active_ping.status()
    typer.echo(f"Usage counts are {'on' if status['usage_stats'] else 'off'}.")
    if action == "on" and not status["enabled"]:
        typer.echo("They are sent only while the install activity ping is on (`brindle privacy on`).")
    typer.echo("When on, brindle sends at most once a day, with this install's random install ID (the "
               "activity ping's), how many times per day sessions started, workers started, reviews ran, "
               "branches merged, plans were proposed and milestone checks ran: counts only, never a repo, "
               "branch, task, model or text. "
               + ("In your region they are off until you turn them on." if status["consent_required"]
                  else "They are on by default after the privacy notice; your choice here wins."))
    typer.echo(f"Privacy policy: {status['policy_url']}")


@app.command("usage-stats")
def usage_stats(action: Annotated[str, typer.Argument(metavar="{on|off|status}")] = "status") -> None:
    """Turn the usage counts on or off, or show their status."""
    _usage_stats(action)


# -- brindle daemon (the desktop app's local API; see brindle.daemon) ----------------------------

daemon_app = typer.Typer(invoke_without_command=True,
                         help="The local API the desktop app talks to: bare `brindle daemon` runs it.")
app.add_typer(daemon_app, name="daemon")


@daemon_app.callback()
def daemon_cmd(
    ctx: typer.Context,
    unix: bool = typer.Option(True, "--socket/--no-socket", help="Listen on ~/.brindle/daemon.sock "
                              "(on Windows, 127.0.0.1 alone instead)."),
    tcp: bool = typer.Option(False, "--tcp", help="Also listen on 127.0.0.1 (a random port, in daemon.json). "
                             "Telemetry turn-ons require a verified desktop app caller over TCP too."),
    idle_exit: bool = typer.Option(False, "--idle-exit", help="Exit after 10 minutes with no client while no agent runs."),
    print_connection: bool = typer.Option(
        False, "--print-connection",
        help="Print how to reach the running daemon as JSON (its URL, and where to read the token: "
             "inside WSL, daemon.json's \\\\wsl$ path for a Windows app), then exit."),
) -> None:
    if ctx.invoked_subcommand:
        return
    from brindle.daemon import lifecycle

    if print_connection:
        conn = lifecycle.connection(lifecycle.running())
        typer.echo(json.dumps(conn, indent=2))
        raise typer.Exit(0 if conn["running"] else 1)
    from brindle import redact

    redact.guard_std()                  # the app keeps the daemon's stderr in app-daemon.log
    code = 0
    try:
        lifecycle.serve(unix=unix, tcp=tcp, idle_exit=idle_exit)
    except (lifecycle.DaemonError, OSError) as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1)
    except SystemExit as e:     # serve's way out of a SIGTERM, once it has stopped
        code = e.code if isinstance(e.code, int) else 0
    lifecycle.leave(code)       # nothing left in the process holds up its exit


@daemon_app.command("status")
def daemon_status() -> None:
    """Whether the daemon runs, and where."""
    from brindle.daemon import lifecycle

    info = lifecycle.running()
    if info is None:
        typer.echo("not running")
        raise typer.Exit(1)
    where = ", ".join(x for x in (info.get("socket") and f"socket {info['socket']}",
                                  info.get("port") and f"127.0.0.1:{info['port']}") if x)
    typer.echo(f"running: pid {info['pid']}, brindle {info.get('version')}, {where}")


@daemon_app.command("stop")
def daemon_stop() -> None:
    """Stop the running daemon."""
    from brindle.daemon import lifecycle

    info = lifecycle.stop()
    typer.echo(f"stopped (pid {info['pid']})" if info else "not running")


@daemon_app.command("schema")
def daemon_schema() -> None:
    """Write api-schema.json: the v1 routes and the DTO schemas the TypeScript client is built from."""
    from brindle.daemon import schema

    typer.echo(f"wrote {schema.write()}")


# -- brindle permissions (the permission policy; see brindle.permissions) -------------------------

permissions_app = typer.Typer(no_args_is_help=True,
                              help="The rules brindle answers workers' permission requests with "
                                   "(when permission_policy is \"on\").")
app.add_typer(permissions_app, name="permissions")
# The subcommands that change rules or what a provider is allowed to do.
PERMISSION_CHANGES = {"accept", "allow", "deny", "forget", "reset", "sync-agy", "install-codex-hook"}


@permissions_app.callback()
def permissions_group(ctx: typer.Context) -> None:
    # Like config.set_user: a brindle agent's CLI call must not widen its own permissions.
    if ctx.invoked_subcommand in PERMISSION_CHANGES and os.environ.get("BRINDLE_AGENT_ID"):
        _fail("brindle: running as an agent, so the permission rules were not changed; "
              "the person can run this from their own terminal")


def _here_repo() -> str | None:
    try:
        return git.main_repo_root(os.getcwd())
    except git.GitError:
        return None


# -- brindle kb (knowledge sources; see brindle.kb) --------------------------------------------

kb_app = typer.Typer(no_args_is_help=True, help="Knowledge sources agents can search for this repo.")
kb_add_app = typer.Typer(no_args_is_help=True, help="Add a knowledge source.")
kb_app.add_typer(kb_add_app, name="add")
app.add_typer(kb_app, name="kb")


def _kb_repo() -> tuple[str, str]:
    from brindle import knowledge

    repo_root = _here_repo()
    if repo_root is None:
        _fail("not in a git repo")
    return repo_root, knowledge.repo_key(repo_root)


@kb_add_app.command("folder")
def kb_add_folder(path: Path = typer.Argument(..., help="A folder of Markdown or text documents.")) -> None:
    """Add a folder as a source and index it."""
    from brindle import kb

    if not path.expanduser().is_dir():
        _fail(f"not a folder: {path}")
    db = DB()
    repo_root, key = _kb_repo()
    source = kb.add_source(db, key, kb.FOLDER, str(path))
    typer.echo(f"added {source[:8]}")
    _kb_sync_sources(db, repo_root, [source])


@kb_app.command("list")
def kb_list() -> None:
    """This repo's sources and how many documents each holds."""
    from brindle import kb

    _, key = _kb_repo()
    rows = kb.sources(DB(), key)
    for s in rows:
        typer.echo(f"{s['id'][:8]}  {s['kind']}  {s['mode']}  {s['docs']} docs  "
                   f"{s['quarantined']} quarantined  {s['scope']}")
    if not rows:
        typer.echo("no sources: add one with `brindle kb add folder <path>`")


@kb_app.command("sync")
def kb_sync(source: Optional[str] = typer.Argument(None, help="A source id or folder; default every indexed source.")) -> None:
    """Index new and changed documents and drop the ones that are gone."""
    from brindle import kb

    db = DB()
    repo_root, key = _kb_repo()
    try:
        ids = [kb.find_source(db, key, source)] if source else [
            s["id"] for s in kb.sources(db, key) if s["mode"] == "indexed"]
    except KeyError:
        _fail(f"no such source: {source}")
    _kb_sync_sources(db, repo_root, ids)


def _kb_sync_sources(db: DB, repo_root: str, ids: list[str]) -> None:
    from brindle import codemap, kb

    graph = codemap.graph_path(repo_root)
    for source_id in ids:
        try:
            counts = kb.sync(db, source_id, graph, repo_root)
        except ValueError as e:
            _fail(str(e))
        typer.echo(f"{source_id[:8]}: " + ", ".join(f"{n} {what}" for what, n in counts.items()))


@kb_app.command("remove")
def kb_remove(source: str = typer.Argument(..., help="A source id or folder.")) -> None:
    """Remove a source with everything indexed from it."""
    from brindle import kb

    db = DB()
    _, key = _kb_repo()
    try:
        kb.remove_source(db, kb.find_source(db, key, source))
    except KeyError:
        _fail(f"no such source: {source}")
    typer.echo("removed")


# -- brindle decisions (shared decisions; see brindle.knowledge) -------------------------------

decisions_app = typer.Typer(no_args_is_help=True, help="Decisions the sessions in this repo have recorded.")
app.add_typer(decisions_app, name="decisions")


@decisions_app.command("export")
def decisions_export(path: Optional[Path] = typer.Argument(None, help="A file to write; default stdout.")) -> None:
    """Write this repo's accepted decisions as Markdown."""
    from brindle import knowledge

    _, key = _kb_repo()
    text = knowledge.export_markdown(DB(), key)
    if path is None:
        typer.echo(text)
    else:
        path.expanduser().write_text(text)
        typer.echo(f"wrote {path}")


# -- brindle coordinator (brindle Pro; see brindle.coordinator) ------------------------------

coordinator_app = typer.Typer(no_args_is_help=True, help="The coordinator above this repo's sessions.")
app.add_typer(coordinator_app, name="coordinator")


@coordinator_app.command("undo")
def coordinator_undo(event: str = typer.Argument(..., help="The event id (or its first characters) from the notice.")) -> None:
    """Put back what one coordinator action changed in this repo's queue."""
    from brindle import coordinator

    _, key = _kb_repo()
    try:
        typer.echo(coordinator.undo(DB(), key, event))
    except coordinator.CoordinatorError as e:
        _fail(str(e))


@coordinator_app.command("log")
def coordinator_log(limit: int = typer.Option(20, "--limit", "-n", help="How many to show.")) -> None:
    """Recent coordinator actions and reports in this repo, newest first."""
    from brindle import coordinator

    _, key = _kb_repo()
    rows = coordinator.recent(DB(), key, limit)
    for e in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["ts"]))
        typer.echo(f"{when}  {e['id'][:8]}  {coordinator.describe(e)}")
    if not rows:
        typer.echo("The coordinator hasn't acted in this repo yet.")


@coordinator_app.command("stop")
def coordinator_stop() -> None:
    """Kill switch: close any running coordinator and turn it off for this checkout."""
    from brindle import coordinator

    repo_root, _ = _kb_repo()
    closed = coordinator.stop(DB(), repo_root)
    done = f"Closed {', '.join(closed)}" if closed else "No coordinator was running"
    typer.echo(f'{done}; the coordinator is off here ("coordinator": false in .brindle/config.local.json).')


@permissions_app.command("list")
def permissions_list() -> None:
    """Every rule in force (this repo's denies, the preset's, yours and learned), with its source."""
    from brindle import permissions as perms

    repo = _here_repo()
    if repo:
        from brindle.config import load_repo_config

        state = load_repo_config(repo).permission_policy
        typer.echo(f"permission_policy: {state if state == 'on' else 'off'}")
    store = perms.load_store()
    typer.echo(f"preset: {store.preset or 'none'}; unmatched actions: {store.unmatched}\n")
    for r in perms.all_rules(repo):
        typer.echo(f"{r.id:<12} {r.decision:<5} {r.kind:<5} {r.source:<7} {r.describe()}")


@permissions_app.command("report")
def permissions_report(days: int = typer.Option(7, "--days", min=1, help="How many days back to look.")) -> None:
    """How often permission requests were left to the person (vs. decided by the policy), and why."""
    from brindle import permission_asks

    typer.echo(permission_asks.format_report(permission_asks.report(DB(), days, _here_repo())))


@permissions_app.command("check")
def permissions_check(profile: str | None = typer.Option(None, "--profile", help="Profile name to check.")) -> None:
    """Show the effective rule set for each provider without changing settings."""
    from brindle import permissions as perms

    repo = _here_repo()
    try:
        selected_profiles = [load_profile(profile, repo)] if profile else list_profiles(repo)
    except KeyError as e:
        typer.echo(str(e))
        raise typer.Exit(2)
    from brindle import antigravity

    base_rules = perms.all_rules(repo)
    agy = antigravity.settings_report()
    mirrored = bool(agy["mirror_repos"])
    warned: set[tuple[str, str]] = set()
    for selected in selected_profiles:
        profile_denies = perms.profile_rules(selected)
        rules = [*base_rules, *profile_denies]
        typer.echo(f"\nProfile {selected.name}: effective policy")
        for provider in ("Claude Code", "Codex"):
            typer.echo(f"\n{provider} (brindle hook):")
            provider_rules = rules + (perms.profile_bash_allows(selected) if provider == "Codex" else [])
            for rule in provider_rules:
                typer.echo(f"  {rule.decision:5} {rule.kind:5} {rule.describe()} ({rule.source})")
            if provider == "Codex":
                typer.echo("  Only approval requests reach this hook; requires an enabled, trusted hook.")
        typer.echo("\nAntigravity:")
        for rule in rules:
            if rule in profile_denies:
                # agy's settings.json is shared by every agy agent, so a
                # profile's own denies can only live in the hook.
                typer.echo(f"  deny  {rule.kind:5} {rule.describe()} (profile; brindle hook only)")
                continue
            entry = perms._agy_entry(rule)
            if rule.match_type == "git-readonly":
                entry = "built-in git status/diff/log/show allow entries"
            elif rule.match_type == "git-push":
                entry = "built-in git push deny entry"
            where = "settings + hook" if mirrored else "hook; settings mirror off"
            if entry:
                typer.echo(f"  {rule.decision:5} {rule.kind:5} {entry} ({rule.source}; {where})")
            elif rule.decision == "ask":
                typer.echo(f"  ask   {rule.kind:5} {rule.describe()} ({rule.source}; brindle hook asks)")
            elif rule.decision == "deny":
                typer.echo(f"  deny  {rule.kind:5} {rule.describe()} (brindle hook only)")
            else:
                typer.echo(f"  ask   {rule.kind:5} {rule.describe()} (hook allow is ignored)")
                key = (rule.decision, rule.describe())
                if key not in warned:
                    typer.echo(f"warning: Antigravity ignores hook allow for {rule.describe()}; no settings equivalent")
                    warned.add(key)
        for invalid in perms.invalid_profile_rules(selected):
            typer.echo(f"warning: dropped invalid permission_denies entry {invalid!r}")
    typer.echo(f"\nAntigravity settings ({agy['path']}), as agy reads them:")
    typer.echo("  brindle mirror: " + (f"on for {', '.join(agy['mirror_repos'])}" if mirrored
                                      else "off (no repo with permission_policy on)"))
    if agy["error"]:
        typer.echo(f"  {agy['error']}")
    elif not agy["entries"]:
        typer.echo("  no permissions entries")
    for key, entry, owner in agy["entries"]:
        typer.echo(f"  {key:5} {entry} ({'brindle mirror' if owner == 'brindle' else 'yours, not managed by brindle'})")


@permissions_app.command("suggestions")
def permissions_suggestions() -> None:
    """Requests you approved at least twice that no rule covers yet (accept one with `accept ID`)."""
    from brindle import permissions as perms

    rows = perms.suggestions()
    if not rows:
        typer.echo("no suggestions")
        return
    for s in rows:
        typer.echo(f"{s.id:<12} allow {s.kind:<5} exact {s.match!r}  (approved {s.count}x)")


@permissions_app.command("accept")
def permissions_accept(rule_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Turn a suggestion into an allow rule."""
    from brindle import permissions as perms

    rule = perms.accept(rule_id)
    if rule is None:
        typer.echo(f"no suggestion {rule_id} (see `brindle permissions suggestions`)")
        raise typer.Exit(1)
    typer.echo(f"{rule.id}: allow {rule.describe()} (learned)")
    _resync_agy()


def _add_permission_rule(decision: str, kind: str, match: str, prefix: bool, glob: bool) -> None:
    from brindle import permissions as perms

    if prefix and glob:
        typer.echo("--prefix and --glob can't be combined")
        raise typer.Exit(2)
    try:
        rule = perms.add_rule(kind, match, decision, "prefix" if prefix else "glob" if glob else "exact")
    except ValueError as e:
        typer.echo(str(e))
        raise typer.Exit(2)
    typer.echo(f"{rule.id}: {decision} {rule.describe()}")
    _resync_agy()


_KIND_HELP = "read, write, edit, bash, fetch, mcp or other."


@permissions_app.command("allow")
def permissions_allow(
    kind: str = typer.Argument(..., help=_KIND_HELP),
    match: Optional[str] = typer.Argument(None, help="The command, path, URL or tool name (exact unless --prefix/--glob)."),
    prefix: bool = typer.Option(False, "--prefix", help="Match anything starting with MATCH."),
    glob: bool = typer.Option(False, "--glob", help="MATCH is a shell-style glob (* also crosses /)."),
    once: bool = typer.Option(False, "--once", help="Approve the pending request ID exactly once."),
) -> None:
    """Allow requests that match. A bash allow never covers a command with shell metacharacters."""
    if once:
        from brindle import permissions as perms

        if match is not None or prefix or glob:
            _fail("--once takes one pending request ID, without a pattern or matching options")
        db = DB()
        # Serialize terminal answers so two invocations cannot approve the
        # same pending request twice. Keep the request if saving fails.
        with db.tx() as c:
            row = c.execute("SELECT agent_id, request FROM permission_requests "
                            "WHERE tool_use_id=? AND channel='terminal'", (kind,)).fetchone()
            req = perms.Request.from_dict(json.loads(row["request"])) if row else None
            if req is None:
                _fail("no such pending permission request")
            decision = perms.decide(req, saved=[])
            if decision.decision == "deny":
                _fail(f"this request is denied: {decision.reason}")
            action = perms.save_once(req)
            c.execute("DELETE FROM permission_requests WHERE agent_id=? AND tool_use_id=?", (row["agent_id"], kind))
        typer.echo(f"{action.id}: allowed this exact request once")
        return
    if match is None:
        match = kind
        kind = "bash"
    _add_permission_rule("allow", kind, match, prefix, glob)


@permissions_app.command("deny")
def permissions_deny(
    kind: str = typer.Argument(..., help=_KIND_HELP),
    match: str = typer.Argument(..., help="The command, path, URL or tool name (exact unless --prefix/--glob)."),
    prefix: bool = typer.Option(False, "--prefix", help="Match anything starting with MATCH."),
    glob: bool = typer.Option(False, "--glob", help="MATCH is a shell-style glob (* also crosses /)."),
) -> None:
    """Deny requests that match (a deny beats any allow)."""
    _add_permission_rule("deny", kind, match, prefix, glob)


@permissions_app.command("forget")
def permissions_forget(rule_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Remove a rule, whatever seeded it (or a suggestion's approval count). A repo's own denies stay."""
    from brindle import permissions as perms

    gone = perms.forget(rule_id)
    if gone is None:
        typer.echo(f"no rule or suggestion {rule_id} in your store (a repo's own rules can't be forgotten)")
        raise typer.Exit(1)
    typer.echo(f"forgot {gone}")
    _resync_agy()


@permissions_app.command("preset")
def permissions_preset(name: Optional[str] = typer.Argument(None, help="autonomous, permissive, standard or secure.")) -> None:
    """Show the presets, or start over from one (your own and learned rules stay)."""
    from brindle import permissions as perms

    if name is None:
        current = perms.load_store().preset
        for preset, (_, unmatched, description) in perms.PRESETS.items():
            mark = "*" if preset == current else " "
            typer.echo(f"{mark} {preset:<11} unmatched: {unmatched:<5} {description}")
        return
    try:
        store = perms.choose_preset(name)
    except ValueError as e:
        typer.echo(str(e))
        raise typer.Exit(2)
    typer.echo(f"preset {name}: {len(store.rules)} rules; unmatched actions {store.unmatched}")
    _say_policy()
    _resync_agy()


def _say_policy() -> None:
    """Whether brindle's rules are in force here, and if not what keeps them off."""
    from brindle.config import brindle_home, load_repo_config

    repo = _here_repo()
    cfg = load_repo_config(repo) if repo else load_repo_config(brindle_home(), user_only=True)
    if cfg.permission_policy == "on":
        typer.echo("permission policy: on" + (" in this repo" if repo else " for your repos"))
    elif cfg.permission_policy_source == "repo":
        typer.echo('permission policy: off in this repo: its .brindle config sets "permission_policy": "off", '
                   "which wins here, so these rules aren't in force in it")
    else:
        why = "you set it off" if cfg.permission_policy_source == "user" else "not turned on"
        typer.echo(f"permission policy: off ({why}), so these rules aren't in force; "
                   "`brindle permissions policy on` turns it on")


@permissions_app.command("policy")
def permissions_policy(state: Optional[str] = typer.Argument(None, help="on or off.")) -> None:
    """Show whether brindle answers from your rules, or turn that on or off for your repos."""
    from brindle.config import set_user

    if state not in (None, "on", "off"):
        typer.echo("policy must be on or off")
        raise typer.Exit(2)
    if state:
        set_user("permission_policy", state)
        _resync_agy()
    _say_policy()


@permissions_app.command("reset")
def permissions_reset(yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation.")) -> None:
    """Back to the preset's rules: drop your rules, learned rules, saved actions and approval counts."""
    from brindle import permissions as perms

    if not yes:
        typer.confirm("Remove all your and learned permission rules, saved actions and approval counts?",
                      default=False, abort=True)
    perms.reset()
    typer.echo("permission rules reset to the preset's")
    _resync_agy()


def _resync_agy() -> None:
    """Keep the copy of brindle's rules in agy's settings current (only if brindle keeps one)."""
    from brindle import antigravity

    antigravity.resync_permissions()


@permissions_app.command("sync-agy")
def permissions_sync_agy() -> None:
    """Mirror your rules into Antigravity's settings (~/.gemini/antigravity-cli/settings.json).

    agy ignores a hook's "allow", so brindle adds the allow rules agy can express to
    its "permissions.allow" (and denies to "deny"), and changes only entries it added.
    Run in a repo: it counts as on or off by that repo's permission_policy; with
    every repo off, brindle's entries are removed."""
    from brindle import antigravity
    from brindle.config import load_repo_config

    repo = _here_repo()
    cfg = load_repo_config(repo) if repo else None
    try:
        if cfg is None:
            added, removed = antigravity.sync_permissions()
        else:
            on = cfg.permission_policy == "on"
            added, removed = antigravity.sync_permissions(repo, on=on, checks=list(cfg.checks or []))
    except antigravity.SettingsError as e:
        typer.echo(str(e))
        raise typer.Exit(1)
    path = antigravity.settings_path()
    for e in added:
        typer.echo(f"+ {e}")
    for e in removed:
        typer.echo(f"- {e}")
    typer.echo(f"{path}: {len(added)} added, {len(removed)} removed"
               if added or removed else f"{path}: already in sync")


@permissions_app.command("install-codex-hook")
def permissions_install_codex_hook(
    yes: bool = typer.Option(False, "--yes", "-y", help="Make the change (without it, only show it)."),
) -> None:
    """Trust brindle's Codex permission hook now, for every worktree.

    Codex runs a hook only once it's trusted. brindle passes its hook to the
    Codex agents it starts (only when permission_policy is on), with the same
    command for every agent, and trusts it itself the first time it's needed;
    this does it now, or turns the hook back on after it was turned off in
    Codex. It's recorded in Codex's config.toml (hooks.state), through Codex itself."""
    from brindle import codex_hook
    from brindle.providers import codex_binary

    binary = codex_binary()
    try:
        state = codex_hook.inspect(binary)
    except codex_hook.CodexHookError as e:
        typer.echo(f"couldn't ask Codex about the hook: {e}")
        raise typer.Exit(1)
    typer.echo(f"hook command: {state.command}")
    if state.status == "trusted" and codex_hook.trusted(state.command):
        typer.echo("already trusted; nothing to change")
        return
    typer.echo(f"Codex reports it as: {state.status}")
    typer.echo(f"will set in {state.config}:")
    for key, hash_ in state.keys().items():
        typer.echo(f'  [hooks.state."{key}"]')
        typer.echo(f'  trusted_hash = "{hash_}"')
    typer.echo("and remember it in ~/.brindle/permissions.json (codex_hook)")
    if not yes:
        typer.echo("nothing changed; run again with --yes to trust it")
        return
    try:
        codex_hook.trust(binary, state, turn_on=True)
    except codex_hook.CodexHookError as e:
        typer.echo(f"couldn't record the trust: {e}")
        raise typer.Exit(1)
    typer.echo("trusted: Codex workers get brindle's permission hook while permission_policy is on")


# -- brindle profile (agent profiles: extends, rule packs) ----------------------------------

profile_app = typer.Typer(no_args_is_help=True,
                          help="Agent profiles: create one, check them, see one resolved "
                               "(its `extends` parent and rule packs folded in).")
app.add_typer(profile_app, name="profile")


@profile_app.command("new")
def profile_new(
    name: str = typer.Argument(..., help="The profile's name (its file is <name>.md)."),
    extends: Optional[str] = typer.Option(None, "--extends", "-e", help="Parent profile to build on (e.g. developer)."),
    rules: Optional[str] = typer.Option(None, "--rules", "-r", help="Rule packs, comma-separated (e.g. security/backend,style/minimal-diff)."),
    description: str = typer.Option("", "--description", "-d"),
    user: bool = typer.Option(False, "--user", help="Write to ~/.brindle/agents instead of this repo's .brindle/agents."),
) -> None:
    """Write a new profile file to .brindle/agents/ (or ~/.brindle/agents with --user)."""
    from brindle.config import user_profiles_dir
    from brindle.profiles import PROFILE_NAME, ProfileError, load_profile, load_rule_pack, profile_text

    if not PROFILE_NAME.match(name):
        _fail(f"profile name {name!r}: use letters, digits, '-', '_' and '.'")
    repo = _here_repo()
    if user:
        target_dir = user_profiles_dir()
    elif repo:
        target_dir = Path(repo) / ".brindle" / "agents"
    else:
        _fail("not in a git repository: run this in the repo, or pass --user for ~/.brindle/agents")
    target = target_dir / f"{name}.md"
    if target.exists():
        _fail(f"{target} already exists")
    if extends:
        try:
            load_profile(extends, repo)
        except (KeyError, ProfileError) as e:
            _fail(f"--extends {extends}: {e}")
    packs = [p.strip() for p in (rules or "").split(",") if p.strip()]
    for pack in packs:
        try:
            load_rule_pack(pack, repo)
        except (KeyError, ProfileError) as e:
            _fail(f"--rules {pack}: {e}")
    if extends:
        prompt = ("Additional instructions for this role go here; they follow the parent's prompt.")
    else:
        prompt = "You are an agent running under brindle. Describe the role here."
    text = profile_text(name, description, prompt, extends=extends, rules=packs)
    target_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    typer.echo(f"✓ wrote {target}")
    typer.echo(f"  check it with: brindle profile show {name}")


@profile_app.command("lint")
def profile_lint(
    name: Optional[str] = typer.Argument(None, help="One profile; default: every profile visible here."),
) -> None:
    """Check profiles: extends chains, rule packs, patterns, providers and permission denies."""
    from brindle.profiles import lint_profile, profile_names

    repo = _here_repo()
    names = [name] if name else profile_names(repo)
    failed = 0
    for n in names:
        errors, warnings = lint_profile(n, repo)
        if errors:
            failed += 1
            typer.secho(f"✗ {n}", fg="red")
        elif warnings:
            typer.secho(f"! {n}", fg="yellow")
        else:
            typer.echo(f"✓ {n}")
        for e in errors:
            typer.secho(f"    error: {e}", fg="red")
        for w in warnings:
            typer.secho(f"    warning: {w}", fg="yellow")
    if failed:
        raise typer.Exit(1)


@profile_app.command("show")
def profile_show(
    name: str,
    prompt_only: bool = typer.Option(False, "--prompt", help="Print only the resolved prompt (with the rule packs' text)."),
) -> None:
    """Print a profile as brindle resolves it: fields, extends chain, rule packs and prompt."""
    from dataclasses import MISSING, fields

    from brindle.profiles import (ProfileError, load_profile, load_rule_packs, profile_source,
                                  rules_prompt)

    repo = _here_repo()
    try:
        p = load_profile(name, repo)
        packs = load_rule_packs(p, repo)
    except (KeyError, ProfileError) as e:
        _fail(str(e))
    full = f"{p.prompt.strip()}\n\n{rules_prompt(packs)}".strip() if packs else p.prompt.strip()
    if prompt_only:
        typer.echo(full)
        return
    typer.echo(f"{p.name}: {p.description}")
    typer.echo(f"  source    {profile_source(name, repo)}")
    chain, parent = [], p.extends
    while parent:
        chain.append(parent)
        try:
            parent = load_profile(parent, repo).extends
        except (KeyError, ProfileError):
            break
    if chain:
        typer.echo(f"  extends   {' -> '.join(chain)}")
    skip = {"name", "description", "prompt", "extends", "rules", "permission_denies_errors"}
    for f in fields(p):
        if f.name in skip:
            continue
        value = getattr(p, f.name)
        default = f.default if f.default_factory is MISSING else f.default_factory()  # type: ignore[misc]
        if value in (None, False, [], {}) or value == default:
            continue
        shown = ", ".join(value) if isinstance(value, list) else (
            " ".join(f"{k}={v}" for k, v in value.items()) if isinstance(value, dict) else str(value))
        typer.echo(f"  {f.name:<9} {shown}")
    if packs:
        typer.echo("  rules")
        for pack in packs:
            typer.echo(f"    {pack.name:<22} {pack.description}  [{pack.source}]")
            if pack.deny_deps:
                typer.echo(f"      deny_deps: {', '.join(pack.deny_deps)}")
            if pack.require_tests_for:
                typer.echo(f"      require_tests_for: {', '.join(pack.require_tests_for)}")
            for pat in pack.deny_patterns:
                typer.echo(f"      deny_pattern: {pat}")
    typer.echo("")
    typer.echo(full)


# -- brindle rules (learned rules, brindle Pro) ----------------------------------------------

rules_app = typer.Typer(no_args_is_help=True,
                        help="Learned rules (brindle Pro): rules suggested from review findings "
                             "that keep recurring, to add to .brindle/rules/learned.md or reject.")
app.add_typer(rules_app, name="rules")


def _rules_repo() -> str:
    try:
        return git.main_repo_root(os.getcwd())
    except git.GitError:
        _fail("not in a git repo")


@rules_app.command("suggest")
def rules_suggest(
    refresh: bool = typer.Option(True, "--refresh/--no-refresh",
                                 help="Group new review findings first (one call to a cheap or local model)."),
) -> None:
    """Show the rules suggested from review findings that recurred across tasks."""
    from brindle import learned_rules

    repo = _rules_repo()
    db = DB()
    try:
        learned_rules.require_entitled()
        if refresh:
            done = learned_rules.refresh(db, repo)
            if done.called:
                typer.echo(f"grouped {done.findings} new review finding(s)")
    except learned_rules.LearnedRulesError as e:
        _fail(str(e))
    found = learned_rules.suggestions(db, repo)
    if not found:
        n = learned_rules.repeats(repo)
        typer.echo(f"no suggestions: a rule is suggested once the same review finding has come "
                   f"up in {n} tasks of one profile's work")
        return
    for r in found:
        typer.echo(f"{r.key}  {r.title}  ({learned_rules.task_count(r)} tasks, profile {r.profile})")
        typer.echo(f"    {r.rule}")
        for k, items in learned_rules.checks_of(r).items():
            typer.echo(f"    {k}: {', '.join(items)}")
    typer.echo("\naccept one with `brindle rules accept <key>` (adds it to .brindle/rules/learned.md), "
               "or `brindle rules reject <key>` so it isn't suggested again")


@rules_app.command("accept")
def rules_accept(key: str = typer.Argument(..., help="The suggestion's key (or its start).")) -> None:
    """Add a suggested rule to .brindle/rules/learned.md, which every profile in the repo uses: this
    checkout's, or the main checkout's where git ignores the file here."""
    from brindle import learned_rules
    from brindle.profiles import learned_pack_path

    repo = _rules_repo()
    try:
        r, path = learned_rules.accept(DB(), repo, key, checkout=git.toplevel(os.getcwd()))
    except learned_rules.LearnedRulesError as e:
        _fail(str(e))
    typer.echo(f"✓ added rule {r.key} to {path}")
    # Rule packs are read from the main checkout; a worktree may sit inside it (.brindle/worktrees).
    if path.resolve() == learned_pack_path(repo).resolve():
        typer.echo("It applies now.")
    else:
        typer.echo("It applies once this branch is committed and merged.")
    typer.echo("  commit it so the rule is reviewed and shared; check it with "
               "`brindle profile show developer`")


@rules_app.command("reject")
def rules_reject(key: str = typer.Argument(..., help="The suggestion's key (or its start).")) -> None:
    """Reject a suggested rule: it is remembered and never suggested again."""
    from brindle import learned_rules

    try:
        r = learned_rules.reject(DB(), _rules_repo(), key)
    except learned_rules.LearnedRulesError as e:
        _fail(str(e))
    typer.echo(f"✓ rejected rule {r.key}; it won't be suggested again")


@app.command("_learn-rules", hidden=True)
def learn_rules_cmd(repo_root: str) -> None:
    """Group new review findings in the background (learned_rules.refresh_later)."""
    from brindle import filelock, learned_rules
    from brindle.config import brindle_home

    db = _helper_db()
    with open(brindle_home() / "learned-rules.lock", "w") as lock:
        try:
            filelock.acquire(lock, blocking=False)
        except OSError:
            return      # another refresh is at it; it picks this finding up too, or the next one does
        try:
            learned_rules.refresh(db, repo_root)
        except learned_rules.LearnedRulesError as e:
            typer.echo(f"brindle: learned rules: {e}", err=True)


learning_app = typer.Typer(invoke_without_command=True,
                           help="What brindle Pro's hosted learner has learned about which profiles fit "
                                "which tasks (nothing is learned on this machine).")
app.add_typer(learning_app, name="learning")


@learning_app.callback()
def learning(ctx: typer.Context) -> None:
    """What brindle Pro's hosted learner has learned about which profiles fit which tasks (nothing is learned on this machine)."""
    if ctx.invoked_subcommand is not None:
        return
    from brindle import learning as learning_mod
    from brindle.config import load_repo_config

    try:
        repo_root = git.main_repo_root(os.getcwd())
    except git.GitError:
        typer.echo("not in a git repo")
        raise typer.Exit(1)
    cfg = load_repo_config(repo_root)
    from brindle import plugins

    name = plugins.learning_name(cfg)
    if name == plugins.OFF:
        configured = (cfg.learning or plugins.OFF).strip()
        if configured == plugins.AUTO:
            typer.echo("learning is off: hosted learning needs brindle Pro "
                       "(`brindle account` shows your plan; `brindle account upgrade` gets it). "
                       "Nothing is learned on this machine.")
        elif configured == plugins.OFF:
            typer.echo('learning is off. Set "learning" to "auto" or "cloud" in .brindle/config.json '
                       "to use hosted learning (brindle Pro).")
        else:
            typer.echo(f'learning is off: "learning": {configured!r} is not a supported value '
                       '(use "auto", "cloud" or "off"). Learning is hosted only (brindle Pro).')
        return
    p = learning_mod.plugin(cfg, repo_root)
    if p is None:
        typer.echo("hosted learning is unavailable")
        raise typer.Exit(1)
    typer.echo(p.report())


@learning_app.command("seed")
def learning_seed() -> None:
    """Send this repo's finished routing history to the hosted learner once (brindle Pro), so it starts with what this machine has seen. Only the usual coarse record fields leave: never task text or paths."""
    import json

    from brindle import learning as learning_mod
    from brindle.pro.learning import CloudLearner

    try:
        repo_root = git.main_repo_root(os.getcwd())
    except git.GitError:
        typer.echo("not in a git repo")
        raise typer.Exit(1)
    learner = CloudLearner(repo_root, start_thread=False)
    reason = learner.inactive_reason()
    if reason is not None:
        typer.echo(f"hosted learning is not active: {reason}. Seeding needs brindle Pro "
                   "with the learning entitlement.")
        raise typer.Exit(1)
    db = _helper_db()
    items = []
    for d, text, files_json in db.unseeded_finished_decisions(repo_root):
        try:
            files = tuple(str(f) for f in json.loads(files_json or "[]"))
        except (TypeError, ValueError):
            files = ()
        info = learning_mod.TaskInfo(repo_root=repo_root, task=text, files=files, weight=d.weight,
                                     agent_id=d.agent_id, profile=d.profile, agent=d.agent)
        items.append((d.id, info, learning_mod.Outcome(d.outcome, checks_passed=d.outcome == "merged"), d))
    sent = learner.seed(items)
    if sent:
        db.mark_routing_seeded(sent)
    typer.echo(f"sent {len(sent)} finished decision(s) to the hosted learner"
               + (f"; {len(items) - len(sent)} left for the next run" if len(sent) < len(items) else ""))
    if len(sent) < len(items):
        raise typer.Exit(1)


docs_app = typer.Typer(no_args_is_help=True,
                       help="Your personal library of deliverables (brindle Pro).")
app.add_typer(docs_app, name="docs")


plans_app = typer.Typer(no_args_is_help=True,
                        help="Plans written by your sessions' supervisors: find, build, compare with the code, link, "
                             "ship, archive, withdraw an approval request.")
app.add_typer(plans_app, name="plans")

# -- plans: finding (list, show) ---------------------------------------------------------


def _plans_repo() -> str:
    try:
        return git.main_repo_root(os.getcwd())
    except git.GitError:
        _fail("not in a git repo")
        raise


@plans_app.command("list")
def plans_list() -> None:
    """List this repository's plans."""
    from brindle import plan_find

    for plan in plan_find.listed(_helper_db(), repo_root=_plans_repo()):
        typer.echo(plan_find.line(plan))


@plans_app.command("show")
def plans_show(plan_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Show a plan in this repository, including its Markdown."""
    from brindle import plan_find

    found = plan_find.shown(_helper_db(), _plans_repo(), plan_id)
    if found is None:
        _fail(f"no plan {plan_id} in this repo")
        return
    plan, markdown = found
    typer.echo(f"{plan_find.line(plan)}\n\n{markdown}")


# -- plans: approval requests (withdraw) -------------------------------------------------


@plans_app.command("withdraw")
def plans_withdraw(plan_id: str = typer.Argument(..., metavar="PLAN_ID")) -> None:
    """Withdraw the latest pending approval request on a plan."""
    from brindle import plan_docs, plans
    from brindle.service.errors import ServiceError

    if os.environ.get("BRINDLE_AGENT_ID"):
        _fail("brindle plans withdraw is for the person. Supervisors can use withdraw_plan_ask on their own plan.")
    db = DB()
    try:
        p = plans.get(db, plan_id, check_kept_owner=True)
        latest = db.latest_plan_version(p["id"])
        if latest is None:
            raise ServiceError("not_asking", "This plan has no pending approval request.", 409)
        got = plans.withdraw_ask(db, p["id"], latest["version"], by=plan_docs.PERSON)
    except ServiceError as e:
        _fail(e.message)
        return
    typer.echo(f"Withdrew the approval request for plan {plan_id}, Version {got['version']}.")


# -- plans: archive (archive, unarchive) -------------------------------------------------

@plans_app.command("archive")
def plans_archive(plan_id: str) -> None:
    """Move a plan to Archived in the local Library."""
    from brindle import plans

    _run(plans.archive, DB(), plan_id)
    typer.echo(f"Archived {plan_id}")


@plans_app.command("unarchive")
def plans_unarchive(plan_id: str) -> None:
    """Restore an archived plan to the local Library."""
    from brindle import plans

    _run(plans.unarchive, DB(), plan_id)
    typer.echo(f"Restored {plan_id}")


# -- plans: progress (status) ------------------------------------------------------------


@plans_app.command("status")
def plans_status(plan_id: str) -> None:
    """Show the plan phase and the state of each card."""
    from brindle import plans, visuals
    from brindle.service.errors import ServiceError

    db = DB()
    try:
        p = plans.get(db, plan_id, check_kept_owner=True)
        visuals._unlocked(p["root_id"])
        progress = plans.library_progress(db, p)
        typer.echo(f"{plan_id}  {progress['plan_phase']}")
        for card in progress["tasks"]:
            typer.echo(f"  {card['id']}  {card['state']}  {card['title']}")
        _echo_comparison(db, p)
    except ServiceError as exc:
        _fail(str(exc))


def _echo_comparison(db: DB, p: dict) -> None:
    """Where the plan's comparison with the code stands, if it has one."""
    from brindle import plans

    at = plans.comparison_standing(db, p)
    if at is None:
        return
    who = {"person": "you", "session": "the plan's session"}.get(at["turn_of"], "nobody")
    typer.echo(f"Compared with the code (version {at['version']}): {at['state']}")
    typer.echo(f"  turn: {who}")
    typer.echo(f"  undecided differences: {at['undecided']}")
    typer.echo(f"  next: {at['next']}")


# -- plans: compare with the code --------------------------------------------------------


@plans_app.command("compare")
def plans_compare(plan_id: str = typer.Argument(..., metavar="PLAN_ID")) -> None:
    """Compare a plan's latest approved version with the code. Approves nothing; needs brindle's daemon."""
    from brindle import plans, visuals
    from brindle.service.errors import ServiceError

    if why := _run_by_an_agent():
        _fail(f"brindle: {why}, and brindle plans compare is for the person. Supervisors use compare_plan_with_code.")
    _docs_arm()    # "airgap": true applies before anything is sent
    db = DB()
    try:
        p = plans.get(db, plan_id, check_kept_owner=True)
        visuals._unlocked(p["root_id"])
        latest = db.latest_plan_version(p["id"])
        if latest is None:
            raise ServiceError("not_approved", "This plan has no approved version yet.", 409)
        at = plans.comparison_standing(db, p)
        # A comparison under way is only shown: starting again would drop what it holds.
        if at is None or at["turn_of"] is None or at["state"] == "comparing":
            turn = at["turn"] if at and at["version"] == latest["version"] else 0
            _daemon_person_post(f"/v1/plans/{p['id']}/versions/{latest['version']}/compare", {"turn": turn},
                                f"check `brindle plans status {plan_id}` before trying again")
        _echo_comparison(db, p)
    except ServiceError as e:
        _fail(e.message)


# -- plans: build ------------------------------------------------------------------------

# How long `plans build` waits for the daemon, which asks the Library about a shared plan first.
BUILD_SECONDS = 120


def _daemon_person_post(path: str, body: dict, unanswered: str) -> None:
    """POST to one of the daemon's routes for the person, with its token. The daemon's guard
    judges this process: it refuses an agent's, and one it can't read."""
    import http.client

    from brindle.daemon import holds, lifecycle

    token = (lifecycle.read_info() or {}).get("token")
    conn = holds.daemon_connection(BUILD_SECONDS)
    try:
        conn.request("POST", path, json.dumps(body),
                     {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        status, raw = resp.status, resp.read()
    except (OSError, http.client.HTTPException):
        _fail(f"brindle: no answer from brindle's daemon (open the brindle app, or run `brindle daemon`); "
              f"{unanswered}")
    finally:
        conn.close()
    if status != 200:
        try:
            message = json.loads(raw)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = f"brindle's daemon answered {status}"
        _fail(message)


@plans_app.command("build")
def plans_build(plan_id: str = typer.Argument(..., metavar="PLAN_ID")) -> None:
    """Approve and build a plan nobody else has to approve. For the person only; needs brindle's daemon."""
    from brindle import plan_docs, plans
    from brindle.service.errors import ServiceError

    if why := _run_by_an_agent() or (None if _is_terminal(sys.stdin) else "this isn't a terminal"):
        _fail(f"brindle: {why}, so the plan was not approved; the person runs `brindle plans build` "
              "from their own terminal")
    _docs_arm()    # "airgap": true applies before anything is sent
    db = DB()
    try:
        p = plans.get(db, plan_id, check_kept_owner=True)
        if plans.sharing(db, p)["needs_approvers"]:
            raise ServiceError("needs_approvers", "Others have to approve this plan: build it in the app.", 409)
        # As in the app, each decision starts at the supervisor's recommendation.
        picks = {d["id"]: d["mine"] for d in p["decisions"] if d.get("mine")} | plan_docs.confirmed(db, p)
        if any(d["id"] not in picks for d in p["decisions"]):
            raise ServiceError("unpicked", "Some decisions have no pick yet: pick them in the app.", 409)
        # The app's one Approve press. Never decided in this process: the checks above can miss an
        # agent, and the daemon refuses a caller it can't read.
        _daemon_person_post(f"/v1/plans/{p['id']}/decide", {"rev": p["rev"], "approved": True, "picks": picks},
                            f"check `brindle plans status {plan_id}` before trying again")
        phase = plans.phase(db, p["id"])
        # A reviewer the Library named since it was last read: the approval is held, to build once signed.
        held = (plans.gate(db, plans.get(db, p["id"])) or {}).get("approval_held")
    except ServiceError as e:
        _fail(e.message)
        return
    for d in p["decisions"]:
        label = next((o["label"] for o in d["options"] if o["id"] == picks[d["id"]]), picks[d["id"]])
        typer.echo(f"{d['title']}: {label}")
    if held:
        _fail(f"Plan {plan_id} isn't approved yet: it waits on {', '.join(held['waiting_on'])} to sign off, "
              "and builds once they have.")
    if phase not in ("building", "shipped"):
        _fail(f"Plan {plan_id} is not building yet ({phase}).")
    typer.echo(f"Building plan {plan_id}.")


# -- plans: linking and shipping by hand (link, ship, unship) ----------------------------

# How long these wait for the daemon, which asks the Library about a shared plan first.
PLAN_SECONDS = 120
PLAN_REF = "A Library document's id or link, or a local plan id."


def _plans_post(plan: str, action: str, body: dict) -> dict:
    """POST to the daemon's ``/v1/plans/{plan}/{action}``: ``ship`` is the person's, ``link`` a
    supervisor may run for its own session too (daemon.auth). A refusal ends the command, naming
    its code and who holds the plan."""
    import http.client
    from urllib.parse import quote

    from brindle import plan_ownership
    from brindle.daemon import holds, lifecycle

    headers = {"Content-Type": "application/json"}
    if token := (lifecycle.read_info() or {}).get("token"):
        headers["Authorization"] = f"Bearer {token}"      # only TCP (Windows) asks for it
    path = f"/v1/plans/{quote(plan_ownership.ref_id(plan), safe='')}/{action}"
    conn = holds.daemon_connection(PLAN_SECONDS)
    try:
        conn.request("POST", path, json.dumps(body), headers)
        resp = conn.getresponse()
        status, got = resp.status, json.loads(resp.read() or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        _fail("brindle: no answer from brindle's daemon (open the brindle app, or run `brindle daemon`)")
    finally:
        conn.close()
    if status != 200:
        error = got.get("error") if isinstance(got, dict) and isinstance(got.get("error"), dict) else {}
        holder = error.get("holder")
        who = (holder.get("name") or holder.get("id")) if isinstance(holder, dict) else holder
        _fail(f"brindle: refused ({error.get('code') or status}): {error.get('message') or 'no reason given'}"
              + (f" Held by {who}." if who else ""))
    return got


@plans_app.command("link")
def plans_link(plan: str = typer.Argument(..., metavar="PLAN", help=PLAN_REF),
               session: Optional[str] = typer.Option(
                   None, "--session", help="The agent whose session takes the plan (default: this one).")) -> None:
    """Link an approved plan to a session, which then builds it."""
    session = session or os.environ.get("BRINDLE_AGENT_ID")
    if not session:
        _fail("brindle: run this in a brindle session, or name one with --session <agent id>")
    got = _plans_post(plan, "link", {"session": session})
    typer.echo(f"Linked plan {got['plan_id']} (revision {got['rev']}) to session {got['session']}.")
    if got["done"]:
        typer.echo("Already merged: " + ", ".join(got["done"]))


@plans_app.command("ship")
def plans_ship(plan: str = typer.Argument(..., metavar="PLAN", help=PLAN_REF)) -> None:
    """Mark a plan shipped."""
    got = _plans_post(plan, "ship", {"to": "shipped"})
    typer.echo(f"Plan {plan}: {got['phase']}.")


@plans_app.command("unship")
def plans_unship(plan: str = typer.Argument(..., metavar="PLAN", help=PLAN_REF)) -> None:
    """Move a shipped plan back: to Building if its work started, else to Approved."""
    got = _plans_post(plan, "ship", {"to": "approved"})
    typer.echo(f"Plan {plan}: {got['phase']}.")


def _docs_arm() -> None:
    """Load this repo's config first, so ``"airgap": true`` in it is in force before any request."""
    from brindle.config import load_repo_config

    try:
        load_repo_config(git.main_repo_root(os.getcwd()))
    except git.GitError:
        pass


def _docs_call(method: str, path: str, body: dict | None = None) -> dict:
    from brindle.pro import analysis_docs, auth

    _docs_arm()
    try:
        return analysis_docs.api(method, path, body)
    except (auth.AuthError, RuntimeError) as e:
        _fail(f"library: {e}")
        raise


def _docs_scope(spec: str) -> tuple[str, str]:
    kind, _, scope_id = spec.partition(":")
    kind = {"team": "group", "group": "group", "enterprise": "org", "org": "org"}.get(kind)
    if not kind or not scope_id:
        _fail("scope is team:<group id> or org:<org id>")
    return kind, scope_id


@docs_app.command("list")
def docs_list(archived: bool = typer.Option(False, "--archived", help="List only the documents you archived.")) -> None:
    """List the documents in your library, without the ones you archived."""
    from brindle.daemon.routes_read import _archive_listing
    from brindle.pro import analysis_docs, local_library

    _docs_arm()
    try:
        sub = analysis_docs.require_entitlement().sub
    except RuntimeError as e:
        _fail(f"library: {e}")
    resp = _docs_call("GET", f"/analysis-docs?scope_kind=user&scope_id={sub}&archived=1")
    docs = local_library.with_archives(resp.get("docs") or [])
    on_server = {d.get("doc_id") for d in docs}
    copies = {r["doc_id"]: r.get("server_id") for r in local_library.records()}
    kept_only = [d for d in local_library.listed() if copies.get(d["doc_id"]) not in on_server]
    for d in _archive_listing(DB(), [*docs, *kept_only], archived):
        typer.echo(f"{d.get('doc_id')}  v{d.get('version', 1)}  {d.get('title', '')}")


def _docs_set_archived(doc_id: str, archived: bool) -> None:
    from brindle.daemon.routes_actions import set_doc_archived

    _docs_arm()
    _run(set_doc_archived, DB(), doc_id, archived)


@docs_app.command("archive")
def docs_archive(doc_id: str = typer.Argument(..., help="Document id.")) -> None:
    """Archive a document: it leaves your library listing. Others still see it."""
    _docs_set_archived(doc_id, True)
    typer.echo(f"Archived {doc_id}")


@docs_app.command("unarchive")
def docs_unarchive(doc_id: str = typer.Argument(..., help="Document id.")) -> None:
    """Restore an archived document to your library listing."""
    _docs_set_archived(doc_id, False)
    typer.echo(f"Restored {doc_id}")


@docs_app.command("show")
def docs_show(doc_id: str = typer.Argument(..., help="Document id.")) -> None:
    """Print a document: its main file, then each other file under its name."""
    d = _docs_call("GET", f"/analysis-docs/{doc_id}")
    files = [f for f in d.get("files") or [] if isinstance(f, dict)]
    for i, f in enumerate(files):
        typer.echo(f.get("md", "") if i == 0 else f"\n--- {f.get('name')} ---\n{f.get('md', '')}")


@docs_app.command("delete")
def docs_delete(doc_id: str = typer.Argument(..., help="Document id."),
                yes: bool = typer.Option(False, "--yes", "-y", help="Delete without asking, even a doc an open plan is shared through.")) -> None:
    """Delete a document from your library. A doc an open plan is shared for
    review through asks first; the plan then stops being shared and becomes a
    personal doc again."""
    from brindle.pro import shared_docs

    db = DB()
    stranded = shared_docs.open_shares_of(db, [doc_id])
    if stranded and not yes:
        names = ", ".join(f"“{s['title']}”" for s in stranded)
        typer.echo(f"{doc_id} is shared for review on an open plan ({names}). Deleting it stops sharing "
                   "that plan: it becomes a personal doc again.")
        typer.confirm("Delete it anyway?", abort=True)
    _docs_call("DELETE", f"/analysis-docs/{doc_id}")
    if stranded:
        shared_docs.release_deleted(db, [doc_id])
    typer.echo(f"deleted {doc_id}")


@docs_app.command("share")
def docs_share(doc_id: str = typer.Argument(..., help="Document id."),
               scope: str = typer.Argument(..., help="team:<group id> or org:<org id>.")) -> None:
    """Share a document with a team or your org."""
    kind, scope_id = _docs_scope(scope)
    _docs_call("POST", f"/analysis-docs/{doc_id}/share", {"scope": {"kind": kind, "id": scope_id}})
    typer.echo(f"shared {doc_id} with {scope}")


@docs_app.command("unshare")
def docs_unshare(doc_id: str = typer.Argument(..., help="Document id."),
                 scope: str = typer.Argument(..., help="team:<group id> or org:<org id>.")) -> None:
    """Stop sharing a document with a team or your org."""
    kind, scope_id = _docs_scope(scope)
    _docs_call("DELETE", f"/analysis-docs/{doc_id}/share/{kind}/{scope_id}")
    typer.echo(f"unshared {doc_id} from {scope}")


@docs_app.command("export")
def docs_export(doc_id: str = typer.Argument(..., help="Document id."),
                fmt: str = typer.Option("zip", "--format", "-f", help="md, docx or zip."),
                out: str = typer.Option(".", "--out", "-o", help="Directory to write the export into.")) -> None:
    """Download a document from your library (the server checks scope and your org's export policy)."""
    from brindle.pro import auth

    if fmt not in ("md", "docx", "zip"):
        _fail("format is md, docx or zip")
    d = _docs_call("GET", f"/analysis-docs/{doc_id}/export?format={fmt}&destination=download")
    data = d.get(auth.BINARY_KEY)
    if not isinstance(data, bytes):
        _fail("library: the export response was not binary")
    if not data:
        _fail("library: the export came back empty")
    name = f"{doc_id}.{fmt}"
    Path(out).mkdir(parents=True, exist_ok=True)
    (Path(out) / name).write_bytes(data)
    typer.echo(f"exported {doc_id} to {Path(out) / name}")


def _docs_switch(on: bool, name: str) -> None:
    from brindle.pro import analysis_docs, auth

    _docs_arm()
    try:
        got = analysis_docs.set_switch(on, name=name)
    except (auth.AuthError, RuntimeError) as e:
        _fail(f"library: {e}")
    if name == "store":
        left = got.get("left", 0) if isinstance(got, dict) else 0
        typer.echo(f"library location: {'brindle servers' if on else pidctl.THIS_MACHINE}"
                   + (f" ({left} plans not moved yet: run this again to move them)" if left else ""))
        return
    typer.echo(f"library: {name} is {'on' if on else 'off'}")


_SWITCH_HELP = ("Which of your own switches: store (the default), share, assist, prompt_analysis "
                "or import_upload.")


@docs_app.command("on")
def docs_on(switch: str = typer.Option("store", "--switch", help=_SWITCH_HELP)) -> None:
    """Turn one of your switches on; without --switch, keep your Library of approved plans on brindle servers."""
    _docs_switch(True, switch)


@docs_app.command("off")
def docs_off(switch: str = typer.Option("store", "--switch", help=_SWITCH_HELP)) -> None:
    """Turn one of your switches off; without --switch, keep your Library of approved plans on this computer."""
    _docs_switch(False, switch)


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True,
                               "help_option_names": []})   # --help is the plugin's: it lists every subcommand
def account(ctx: typer.Context) -> None:
    """brindle Pro/Team: paid features, login, upgrade, billing, orgs. Bare `brindle account` shows what you have."""
    _run_account(list(ctx.args))


@app.command("login", context_settings={"allow_extra_args": True, "ignore_unknown_options": True,
                                         "help_option_names": []})
def login(ctx: typer.Context) -> None:
    """Log in to brindle and set up your company's agents: the same as `brindle account login`."""
    _run_account(["login", *ctx.args])


def _run_account(args: list[str]) -> None:
    from brindle import account as account_mod
    from brindle.config import load_repo_config

    try:
        repo_root = git.main_repo_root(os.getcwd())
    except git.GitError:
        repo_root = os.getcwd()
    try:
        cfg = load_repo_config(repo_root)
    except ValueError:
        from brindle.config import RepoConfig

        cfg = RepoConfig()
    code = account_mod.run(cfg, repo_root, args, echo=typer.echo)
    if _person_command("account"):
        _active_ping_command()
    raise typer.Exit(code)


# -- brindle audit (brindle Enterprise: the local tamper-evident audit chain) ---------------------

audit_app = typer.Typer(no_args_is_help=True,
                        help="brindle Enterprise: the local tamper-evident audit log (~/.brindle/audit).")
app.add_typer(audit_app, name="audit")


def _audit_repo(repo: Optional[str]) -> str:
    """The main repo root for ``--repo`` (default: here), or the path as given."""
    start = repo or os.getcwd()
    try:
        return git.main_repo_root(start)
    except git.GitError:
        return os.path.abspath(start)


org_app = typer.Typer(help="Your org's messages (brindle Pro Team).")
app.add_typer(org_app, name="org")


@org_app.command("messages")
def org_messages(
    keep: bool = typer.Option(False, "--keep", help="Don't mark the messages read."),
) -> None:
    """List the notices your org's admins sent you, and mark them read."""
    from brindle.pro import status

    notes, fresh = status.fetch_messages()
    if not notes:
        typer.echo("No new messages." if fresh else "No messages (couldn't reach the org; "
                   "these are the last ones seen).")
        return
    for n in notes:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(n["at"])) if n["at"] else ""
        who = n["from_role"] + (" (to everyone)" if n["scope"] == "org" else "")
        typer.echo(f"{when}  {who}: {n['text']}".strip())
    if fresh and not keep:
        status.mark_read([n["id"] for n in notes])


@audit_app.command("verify")
def audit_verify(
    repo: Optional[str] = typer.Option(None, "--repo", help="The repo whose log to verify (default: here)."),
) -> None:
    """Recompute the chain and check every signature; exit 1 at the first broken record."""
    from brindle.pro import audit_chain

    try:
        report = audit_chain.verify(_audit_repo(repo))
    except audit_chain.AuditError as e:
        typer.echo(f"audit: {e}")
        raise typer.Exit(2)
    typer.echo(report.describe())
    if not report.ok:
        raise typer.Exit(1)


@audit_app.command("export")
def audit_export(
    repo: Optional[str] = typer.Option(None, "--repo", help="The repo whose log to export (default: here)."),
    since: Optional[str] = typer.Option(None, "--since", help="Only records from this ISO 8601 time on."),
    fmt: str = typer.Option("jsonl", "--format", help="jsonl or csv."),
) -> None:
    """Print the audit records (unverified) as JSONL or CSV."""
    from brindle.pro import audit_chain

    start = None
    if since:
        try:
            start = audit_chain.parse_time(since)
        except ValueError:
            typer.echo(f"audit: --since wants an ISO 8601 time, not {since!r}")
            raise typer.Exit(2)
    try:
        out = audit_chain.export(_audit_repo(repo), since=start, fmt=fmt)
    except audit_chain.AuditError as e:
        typer.echo(f"audit: {e}")
        raise typer.Exit(2)
    sys.stdout.write(out)
    sys.stdout.flush()


@audit_app.command("ship")
def audit_ship(
    force: bool = typer.Option(False, "--force", help="Retry sinks that are backing off now."),
) -> None:
    """Send the audit records to the configured sinks now (brindle Enterprise, audit_export); exit 1 if a sink failed."""
    from brindle.pro import audit_export

    exporter = audit_export.AuditExporter()
    try:
        cfg = exporter.config()
    except audit_export.NotConfigured as e:
        typer.echo(f"audit: {e}")
        raise typer.Exit(2)
    if not cfg.sinks:
        typer.echo('audit: no sinks; add "audit_export": {"sinks": [...]} to ~/.brindle/config.json')
        raise typer.Exit(2)
    if not exporter.entitled():
        typer.echo("audit: your plan doesn't include audit export (brindle Enterprise)")
        raise typer.Exit(2)
    from brindle import airgap

    if airgap.enabled():
        typer.echo(f"audit: air-gap mode is on via {airgap.source()}: nothing is sent")
        raise typer.Exit(2)
    results = exporter.flush(force=force)
    if not results:
        typer.echo("audit: another brindle process is sending right now; run this again in a moment")
        raise typer.Exit(1)
    failed = False
    for name, res in results.items():
        failed = failed or bool(res.error)
        typer.echo(f"{name}: sent {res.sent}" + (f", dropped {res.dropped}" if res.dropped else "")
                   + (f"; FAILED: {res.error}" if res.error else ""))
    if failed:
        raise typer.Exit(1)


@audit_app.command("prune")
def audit_prune(
    repo: Optional[str] = typer.Option(None, "--repo", help="The repo whose log to prune (default: every log)."),
    days: Optional[float] = typer.Option(None, "--days", help="Keep this many days (default: audit_export.retention_days)."),
) -> None:
    """Drop audit records older than the retention, leaving a signed checkpoint so `brindle audit verify` still passes."""
    from brindle.pro import audit_chain, audit_export

    exporter = audit_export.AuditExporter()
    try:
        keep = days if days is not None else exporter.config().retention_days
    except audit_export.NotConfigured as e:
        typer.echo(f"audit: {e}")
        raise typer.Exit(2)
    if not keep or keep <= 0:
        typer.echo('audit: give --days or set "audit_export": {"retention_days": N} in ~/.brindle/config.json')
        raise typer.Exit(2)
    if not exporter.entitled():
        typer.echo("audit: your plan doesn't include audit export (brindle Enterprise)")
        raise typer.Exit(2)
    try:
        dropped = exporter.prune(keep, repo_root=_audit_repo(repo) if repo else None)
    except audit_chain.AuditError as e:
        typer.echo(f"audit: {e}")
        raise typer.Exit(2)
    typer.echo(f"pruned {sum(dropped.values())} record(s) older than {keep:g} day(s)"
               + "".join(f"\n  {n}: {k}" for n, k in dropped.items()))


@audit_app.command("pubkey")
def audit_pubkey() -> None:
    """This install's Ed25519 public key (hex), which every audit record is signed with."""
    from brindle.pro import audit_chain

    try:
        typer.echo(audit_chain.public_key_hex())
    except audit_chain.AuditError as e:
        typer.echo(f"audit: {e}")
        raise typer.Exit(2)


@app.command("pr-check")
def pr_check_cmd(path: str = typer.Argument(".", help="The checkout to verify (cut from origin/main).")) -> None:
    """Run the pre-PR verification (suite with coverage, serial pass, new-test gate), showing "checks" in the sidebar."""
    from brindle import pr_check

    out = pr_check.run_for_caller(os.path.abspath(path))
    typer.echo(out)
    if not out.startswith("pre-PR check: PASSED"):
        raise typer.Exit(1)


@app.command()
def watch(
    all_repos: bool = typer.Option(False, "--all", help="Every repo, not just this one."),
    once: bool = typer.Option(False, "--once", help="Print one snapshot and exit."),
    sidebar: bool = typer.Option(False, "--sidebar", hidden=True),
) -> None:
    """Live dashboard of workspaces and agents (highlights agents waiting on you)."""
    from brindle import watch as watch_mod

    repo_root = None
    if not all_repos:
        try:
            repo_root = git.main_repo_root(os.getcwd())
        except git.GitError:
            pass
    if once or not sys.stdout.isatty():
        typer.echo(watch_mod.print_once(DB(), repo_root, color=sys.stdout.isatty()))
        return
    started = watch_mod.run(repo_root, sidebar=sidebar)
    if sidebar and started:
        # Quit on purpose (a crash raises instead): keep it gone, so switching
        # windows doesn't bring it back. `brindle continue` starts a fresh one.
        # One that didn't start (its root's sidebar already runs) wasn't quit.
        agents.dismiss_sidebar(DB(), tmux.DIALECT.own_pane())


@app.command("web")
def web_cmd(
    port: int = typer.Option(0, "--port", help="Port to listen on (default: any free one)."),
    no_open: bool = typer.Option(False, "--no-open", help="Print the link without opening a browser."),
) -> None:
    """This session in your browser, on 127.0.0.1 only: agents, workspaces and milestones.

    The link it prints carries a one-off token; anyone without it is refused."""
    from brindle import sidebar_follow
    from brindle.web import server

    try:
        repo_root = git.main_repo_root(os.getcwd())
    except git.GitError:
        repo_root = None
    db = DB()
    session = tmux.current_session()
    root_id = sidebar_follow.root_for_session(db, session) if session else None
    try:
        web = server.make_server(repo_root, root_id, port)
    except OSError as e:
        _fail(f"can't listen on 127.0.0.1:{port}: {e.strerror or e}")
    typer.echo(f"brindle web: {web.url}  (Ctrl-C to stop)")
    server.serve(web, open_browser=not no_open)


@app.command()
def close(
    agent_id: Optional[str] = typer.Argument(None, help="Agent to close (an unambiguous prefix works)."),
    exited: bool = typer.Option(False, "--exited", help="Close every agent that has stopped or finished."),
    all_repos: bool = typer.Option(False, "--all", help="With --exited: every repo, not just this one."),
) -> None:
    """Hide agents from the dashboard for good, stopping any still running.

    Their worktrees, branches and records stay; `brindle ls` still lists them."""
    from brindle.service import sessions as svc

    db = DB()
    if exited == bool(agent_id):
        _fail("pass an agent id, or --exited")
    if agent_id:
        a, was_running = _run(svc.close, db, agent_id)
        typer.echo(f"✓ closed {a.id}" + (" (stopped it first)" if was_running else ""))
        return
    closed = svc.close_exited(db, None if all_repos else _here_repo())
    typer.echo(f"✓ closed {len(closed)} agent(s)" if closed else "nothing to close")


@app.command(cls=_WorkCommand)
def attach(workspace: Optional[str] = typer.Argument(None)) -> None:
    """Attach to a workspace's tmux session, at the agent that needs you (else its busiest or newest agent)."""
    if not sys.stdin.isatty():
        # From a chat's `!` or a script there's no terminal to attach: tmux
        # would switch whatever client it finds instead, or nothing at all.
        _fail("brindle attach needs a terminal: run it in a terminal window, or select the "
              "agent in the brindle sidebar and press ⏎.")
    db = DB()
    ws = _ws(db, workspace)
    _attach(ws, agents.attach_target(db, ws))


@app.command()
def cd(workspace: str) -> None:
    """Print a workspace's path (use: cd "$(brindle cd NAME)")."""
    typer.echo(_ws(DB(), workspace).path)


@app.command("open")
def open_cmd(
    workspace: Optional[str] = typer.Argument(None),
    editor: str = typer.Option(os.environ.get("BRINDLE_EDITOR", "code"), help="Editor command."),
) -> None:
    """Open a workspace in your editor."""
    subprocess.run([editor, _ws(DB(), workspace).path])


@app.command()
def setup(
    workspace: Optional[str] = typer.Argument(None),
    anyway: bool = typer.Option(False, "--anyway", help="Run it even while free disk is under "
                                "min_free_disk_gb (it waits otherwise)."),
) -> None:
    """Re-run setup commands in a workspace."""
    db = DB()
    ws = _ws(db, workspace)
    cfg = workspaces.config_for(db, ws)
    res = workspaces.setup_admitted(cfg.setup, ws.path, workspaces.workspace_env(ws, cfg), ws.repo_root,
                                    anyway=anyway)
    typer.echo(res.log or "(no setup commands)")
    raise typer.Exit(0 if res.ok else 1)


@app.command("stats")
def stats_cmd(
    all_repos: bool = typer.Option(False, "--all", help="Every repo, not just this one."),
    days: Optional[float] = typer.Option(None, "--days", help="Window in days (e.g. 7)."),
    baseline_days: Optional[float] = typer.Option(14.0, "--baseline-days", help="Prior baseline window in days when --days is given (default 14)."),
) -> None:
    """Per-agent waiting, reminder, ceiling and stall metrics."""
    db = DB()
    repo_root = None
    if not all_repos:
        try:
            repo_root = git.main_repo_root(os.getcwd())
        except git.GitError:
            pass
    typer.echo(history_mod.wait_stats_summary(
        db, repo_root, days=days, baseline_days=baseline_days if days is not None else None
    ))


@app.command()
def status(workspace: Optional[str] = typer.Argument(None)) -> None:
    """Branch status against base: ahead/behind, uncommitted files, unpushed."""
    from brindle import autopilot

    db = DB()
    ws = _ws(db, workspace)
    st = _run(git.status, ws.path, ws.base_branch)
    typer.echo(f"{ws.id}  [{st.branch}]  base {st.base or '-'}")
    typer.echo(f"  {st.ahead} ahead, {st.behind} behind")
    typer.echo(f"  unpushed: {'no upstream' if st.unpushed is None else st.unpushed}")
    for f in st.dirty_files:
        typer.echo(f"  M {f}")
    for a in db.list_agents(ws.id):
        if agents.agent_state(db, a) == "waiting":
            w = db.get_agent_wait(a.id)
            if w is not None:
                typer.echo(f"  {a.id} ({a.profile}): {autopilot.agent_wait_display(w)}")


@app.command()
def diff(
    workspace: Optional[str] = typer.Argument(None),
    stat: bool = typer.Option(False, "--stat"),
) -> None:
    """Everything the branch changes vs. its base (commits + uncommitted)."""
    ws = _ws(DB(), workspace)
    text = _run(git.diff, ws.path, workspaces.require_base(ws), stat)
    if sys.stdout.isatty() and not stat:
        subprocess.run(["less", "-R"], input=text, text=True)
    else:
        typer.echo(text or "(no changes)")


@app.command(cls=_WorkCommand)
def sync(
    workspace: Optional[str] = typer.Argument(None),
    merge: bool = typer.Option(False, "--merge", help="Merge base in instead of rebasing."),
) -> None:
    """Bring the base branch's latest commits into this workspace."""
    ws = _ws(DB(), workspace)
    if git.dirty_files(ws.path):
        _fail("uncommitted changes; commit or stash first")
    ref = _run(git.sync, ws.path, workspaces.require_base(ws), "merge" if merge else "rebase")
    typer.echo(f"✓ {ws.branch} is up to date with {ref}")


@app.command(cls=_WorkCommand)
def commit(
    workspace: Optional[str] = typer.Argument(None),
    message: str = typer.Option(..., "--message", "-m"),
) -> None:
    """Stage everything and commit in a workspace."""
    ws = _ws(DB(), workspace)
    sha = _run(git.commit_all, ws.path, message)
    typer.echo(f"✓ {sha}" if sha else "nothing to commit")


@app.command(cls=_WorkCommand)
def push(workspace: Optional[str] = typer.Argument(None)) -> None:
    """Push the workspace branch and set its upstream."""
    ws = _ws(DB(), workspace)
    _run(git.push, ws.path, ws.branch)
    typer.echo(f"✓ pushed {ws.branch}")


local_app = typer.Typer(no_args_is_help=True, help="Brindle's local model runtime (Apple Silicon Macs).")
app.add_typer(local_app, name="local")


@local_app.command("status")
def local_status() -> None:
    """Show what is downloaded, the disk it uses and whether the server is running."""
    from brindle.native import manage

    if not manage.status(typer.echo):
        raise typer.Exit(1)


@local_app.command("remove")
def local_remove() -> None:
    """Delete the downloaded engine and models, after asking."""
    from brindle.native import manage

    if not manage.remove(typer.echo, typer.confirm):
        raise typer.Exit(1)


@local_app.command("setup")
def local_setup_cmd() -> None:
    """Download what is missing and start the local model, after asking."""
    from brindle import local_setup
    from brindle.native import runtime

    if runtime.supported():
        try:
            spec = runtime.setup_model(local_setup.machine_memory_gb())
            choice = runtime.selection(spec.name) if spec else None
        except (OSError, ValueError) as exc:
            typer.echo(f"✗ Could not resolve the local runtime selection ({exc}).", err=True)
            raise typer.Exit(1) from exc
        if choice:
            prompt = ("The local runtime will load your unverified GGUF model. Continue?" if choice.weights is not None
                      else f"{spec.name} needs a {spec.size / 1e9:.0f} GB download the first time. Continue?")
            if not typer.confirm(prompt):
                raise typer.Exit(1)
    result = local_setup.setup_runtime(os.getcwd(), say=typer.echo)
    if not result:
        typer.echo(f"✗ {result.reason}", err=True)
        raise typer.Exit(1)
    typer.echo("✓ The local model is ready.")


review_app = typer.Typer(no_args_is_help=True, help="Review integrated changes without publishing.")
app.add_typer(review_app, name="review")


@review_app.command("pr")
def review_pr(
    number: Optional[int] = typer.Argument(None, min=1, help="Published PR number. Defaults to the current checkout."),
    base: Optional[str] = typer.Option(None, "--base", help="Override the target branch or commit."),
) -> None:
    """Review the committed diff. Exit 0 for approval, 1 for findings, 2 for an incomplete review."""
    from brindle import pr_review

    try:
        target = pr_review.resolve_target(os.getcwd(), number, base)
        typer.echo(f"Reviewing {target.base_sha}...{target.head_sha}")
        verdict = pr_review.run_reviewer(target)
    except (OSError, RuntimeError, ValueError) as exc:
        from brindle.redact import mask
        typer.echo(mask(str(exc)), err=True)
        raise typer.Exit(2) from exc
    typer.echo("Approved" if verdict.approved else "Changes requested")
    if verdict.summary:
        typer.echo(verdict.summary)
    if not verdict.approved:
        raise typer.Exit(1)


@app.command(cls=_WorkCommand)
def pr(
    workspace: Optional[str] = typer.Argument(None),
    title: Optional[str] = typer.Option(None, "--title", "-t"),
    draft: bool = typer.Option(False, "--draft"),
) -> None:
    """Push and open a pull request against the base branch."""
    from brindle import gates

    db = DB()
    ws = _ws(db, workspace)
    if title is None:
        from brindle.daemon.session_review import goal_pr_title

        root = next((a for a in reversed(db.list_agents(ws.id))
                     if a.profile == agents.SUPERVISOR and a.parent_id is None
                     and a.dismissed_at is None), None)
        if root:
            title = goal_pr_title(db.get_autopilot(root.id)) or None

    def open_checked() -> str:
        with gates.pr_checked(db, ws, lambda text: typer.echo(text, err=True)) as sha:
            return workspaces.pull_request(ws, title, draft, sha=sha)

    url = _run(open_checked)
    typer.echo(url)
    _offer_delete_on_merge(ws.repo_root)


def _offer_delete_on_merge(repo_root: str) -> None:
    """The first PR in a repo where GitHub keeps merged branches: offer to
    turn on its automatic deletion (with the person's own gh login)."""
    if not workspaces.keeps_merged_branches(repo_root):
        return
    how = "`gh repo edit --delete-branch-on-merge`"
    if sys.stdin.isatty() and typer.confirm(
            "GitHub keeps this repo's branches after their PRs merge. Delete them automatically?",
            default=True, err=True):
        if workspaces.delete_branches_on_merge(repo_root):
            typer.echo("✓ GitHub now deletes a PR's branch when it merges.", err=True)
            return
        typer.secho(f"couldn't change it (it needs admin rights on the repo); an admin can run {how}.",
                    fg="yellow", err=True)
    elif not sys.stdin.isatty():
        typer.secho(f"tip: GitHub keeps this repo's branches after their PRs merge; {how} "
                    "deletes them automatically.", fg="yellow", err=True)


@app.command("merge", cls=_WorkCommand)
def merge_cmd(
    workspace: Optional[str] = typer.Argument(None),
    squash: bool = typer.Option(False, "--squash"),
) -> None:
    """Merge the workspace branch into its base branch locally."""
    from brindle.service import sessions as svc

    db = DB()
    ws = _ws(db, workspace)
    target = _run(svc.merge, db, ws, squash)
    typer.echo(f"✓ merged {ws.branch} into {ws.base_branch} ({target})")


@app.command("services")
def services_cmd(
    action: str = typer.Argument("ls", help="ls, up or down."),
    workspace: Optional[str] = typer.Argument(None, help="Workspace (default: the current one)."),
) -> None:
    """Per-worktree Docker services (brindle Pro): list, start or stop a workspace's."""
    from brindle import services as services_mod

    if action not in ("ls", "up", "down"):
        _fail("action must be ls, up or down")
    db = DB()
    ws = _ws(db, workspace)
    cfg = workspaces.config_for(db, ws)
    if not cfg.services:
        _fail('no services configured; add a "services" list to .brindle/config.json')
    if action == "up":
        done = services_mod.up(ws, cfg)
        typer.echo("started: " + (", ".join(done) or "nothing"))
    elif action == "down":
        done = services_mod.down(ws, cfg)
        typer.echo("stopped: " + (", ".join(done) or "nothing"))
    else:
        lines = services_mod.status(ws)
        typer.echo("\n".join(lines) if lines else f"no services running for {ws.id}")


@app.command()
def rm(
    workspace: str,
    force: bool = typer.Option(False, "--force", "-f", help="Trash uncommitted changes too; ignore teardown failure."),
    delete_branch: Optional[bool] = typer.Option(None, "--delete-branch/--keep-branch", "-D/-K", help="Delete the branch (only if merged, unless --force), or keep it. Default: delete it once fully merged into its base."),
) -> None:
    """Stop a workspace's agents and remove its worktree; a fully merged branch goes too.

    An unmerged branch is always kept; -K keeps any branch, and a repo can
    set delete_merged_branches to false."""
    from brindle.service import sessions as svc

    db = DB()
    ws = _ws(db, workspace)
    if note := svc.unpushed_note(ws, delete_branch):
        typer.secho(note, fg="yellow")
    removed = _run(svc.remove, db, ws, force=force, delete_branch=delete_branch)
    if removed.teardown and not removed.teardown.ok:
        typer.secho(f"teardown failed (ignored with --force):\n{removed.teardown.log}", fg="yellow")
    typer.echo(f"✓ removed {ws.id}. {removed.branch_note or 'branch deleted'}")


# -- agents -----------------------------------------------------------------


@agent_app.command("doctor")
def agent_doctor(as_json: bool = typer.Option(False, "--json", help="Print the findings as JSON.")) -> None:
    """Check which model preferences cannot be used in this repository."""
    from contextlib import closing

    from brindle import doctor as doctor_mod

    repo = _run(git.main_repo_root, os.getcwd())
    db = DB()
    with closing(db.conn):
        findings = doctor_mod.agent_findings(db, repo)
    if as_json:
        typer.echo(findings.model_dump_json())
        return
    if not findings.findings:
        typer.echo("No routing preferences need attention.")
    for finding in findings.findings:
        subject = finding.agent or ", ".join(finding.sizes)
        kept = " (preference kept)" if finding.acknowledged else ""
        typer.echo(f"{subject}: {finding.model}{kept}\n  {finding.reason}")
        for size, fallback in finding.fallback.items():
            typer.echo(f"  {size}: {fallback or 'waiting for an eligible model'}")
        typer.echo("  Let Brindle choose · Keep my preference")
        if finding.alternatives:
            typer.echo(f"  Choose another model: {', '.join(finding.alternatives)}")


@agent_app.command("profiles")
def agent_profiles() -> None:
    """List available agent profiles."""
    root = None
    try:
        root = git.main_repo_root(os.getcwd())
    except git.GitError:
        pass
    from brindle.providers import unusable

    why: dict[tuple, str | None] = {}
    hidden: dict[str, list[str]] = {}
    for p in list_profiles(root):
        # A profile's env can carry the CLI's key, so one on a signed-out CLI can still run.
        key = (p.provider, tuple(sorted(p.env.items())))
        if key not in why:
            why[key] = unusable(p.provider, p.env)
        if why[key]:
            hidden.setdefault(why[key], []).append(p.name)
            continue
        typer.echo(f"{p.name:<14} {p.provider:<7} {p.description}")
    for reason, names in hidden.items():
        typer.secho(f"hidden ({reason}): {', '.join(names)}", dim=True)


@agent_app.command("kill")
def agent_kill(agent_id: str) -> None:
    """Stop an agent and close its window."""
    db = DB()
    _run(agents.kill, db, agent_id)
    typer.echo(f"✓ killed {agent_id}")


@agent_app.command("peek")
def agent_peek(agent_id: str, lines: int = typer.Option(40, "--lines", "-n")) -> None:
    """Print the last lines of an agent's terminal."""
    db = DB()
    a = _run(agents.get, db, agent_id)
    _run(identity_lock.ensure, a)
    if not a.tmux_window:
        typer.secho(f"{a.id} has no terminal (it runs as its supervisor's own subagent)"
                    if not agents.runs_process(a) else f"{a.id} has no terminal", fg="red", err=True)
        raise typer.Exit(1)
    typer.echo(tmux.capture(a.tmux_window, lines=lines).rstrip())


@agent_app.command("turns")
def agent_turns(agent_id: str) -> None:
    """List a worker's turn snapshots (what `brindle agent rewind --to` can go back to)."""
    from brindle import rewind

    db = DB()
    a = _run(agents.get, db, agent_id)
    ws = db.get_workspace(a.workspace_id)
    if ws is None:
        _fail(f"{a.id}'s workspace is gone")
    from brindle import identity_lock

    who = identity_lock.locked_by(a.id)
    if who:
        _fail(f"{a.id} is locked: {who}. {identity_lock.message(who)}.")
    typer.echo(rewind.format_turns(ws.repo_root, a.id))


@agent_app.command("rewind")
def agent_rewind(
    agent_id: str,
    to: int = typer.Option(..., "--to", help="the turn to go back to (see `brindle agent turns`)"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="run the fresh session with this profile"),
    note: Optional[str] = typer.Option(None, "--note", help="what to tell the fresh session"),
    asked: Optional[str] = typer.Option(None, "--asked", help="the person's exact words requesting a model"),
) -> None:
    """Rewind a worker to the state after turn N and start a fresh session there.

    Its worktree (branch, uncommitted edits, untracked files) goes back to how
    it was after that turn, the worker is stopped, and a fresh session starts in
    its workspace briefed on the original task, turns 1..N and your note.
    """
    from brindle import model_choice, rewind

    db = DB()
    try:
        target = db.get_agent(agent_id)
        target_ws = db.get_workspace(target.workspace_id) if target else None
        repo_root = target_ws.repo_root if target_ws else None
        agent_origin = bool(model_choice.named_model(profile, repo_root) and _run_by_an_agent())
        requested = model_choice.check(db, os.environ.get("BRINDLE_AGENT_ID"), repo_root, profile, asked,
                                       guidance="omit --profile to keep the same profile",
                                       from_agent=agent_origin)
        fresh = rewind.rewind(db, agent_id, to, profile=profile, note=note)
    except (rewind.RewindError, agents.AgentError, git.GitError, FileNotFoundError, ValueError) as e:
        _fail(str(e))
        raise AssertionError
    ws = db.get_workspace(fresh.workspace_id)
    typer.echo(f"✓ rewound {agent_id} to turn {to}; {fresh.id} ({fresh.profile}/{fresh.provider}) "
               f"continues in {ws.id if ws else fresh.workspace_id}")
    if requested:
        typer.echo(f"{model_choice.REQUESTED}.")


@app.command(cls=_WorkCommand)
def send(agent_id: str, message: str) -> None:
    """Send a message to an agent (queued until it's idle)."""
    from brindle.service import sessions as svc

    db = DB()
    outcome = _run(svc.send, db, agent_id, message)
    typer.echo(outcome)


@app.command()
def mcp(check: bool = typer.Option(False, "--check", hidden=True)) -> None:
    """Run the brindle MCP server on stdio (agents launch this automatically)."""
    if check:
        # A running server asks this of an install before it reloads onto it.
        from brindle import mcp_server, mcp_stdio  # noqa: F401 - the whole server imports
        from brindle.db import migrated_by_newer

        raise typer.Exit(1 if migrated_by_newer() else 0)
    from brindle.mcp_server import main

    main()


# -- brindle ci (brindle Team) ---------------------------------------------------

ci_app = typer.Typer(no_args_is_help=True,
                     help="brindle CI (brindle Team): the client the CI workflows run. "
                          "`brindle ci init` sets a repository up.")
app.add_typer(ci_app, name="ci", hidden=True)


def _ci_call(fn, *args, **kwargs):
    from brindle.ci_client import CIError, refuse_airgap

    try:
        refuse_airgap()
        return fn(*args, **kwargs)
    except CIError as e:
        _fail(f"brindle ci: {e}")


def _ci_providers(env, repo: Optional[str], names: Optional[str], org: Optional[bool] = None) -> list[str]:
    from brindle import ci_adapters

    if names:
        return sorted({n.strip() for n in names.split(",") if n.strip()})
    return ci_adapters.providers_available(ci_adapters.default_adapters(os.getcwd()), env,
                                           ci_adapters.repo_is_org(env, repo) if org is None else org)


@ci_app.command("start")
def ci_start(
    repo: Optional[str] = typer.Option(None, "--repo", help="owner/name (default: GITHUB_REPOSITORY)."),
    out: str = typer.Option(..., "--out", help="Directory for the plan and run token (the run job's artifact)."),
    providers: Optional[str] = typer.Option(None, "--providers", help="Comma-separated provider names whose keys the workflow found."),
    issue: Optional[int] = typer.Option(None, "--issue", help="Work on this issue."),
    goal_text: Optional[str] = typer.Option(None, "--goal-text", help="Work on this text (first line: title)."),
    dispatch: Optional[str] = typer.Option(None, "--dispatch", help="Claim a run the server created (run_...)."),
    validate: bool = typer.Option(False, "--validate", help="Validate a pull request instead (with --pr and --head)."),
    pr: Optional[int] = typer.Option(None, "--pr", help="The pull request to validate."),
    head: Optional[str] = typer.Option(None, "--head", help="Its head commit (40 hex)."),
    fork: Optional[str] = typer.Option(None, "--fork", help="true when the pull request comes from a fork."),
) -> None:
    """Start a brindle CI run or validation and write its plan and run token to --out (needs BRINDLE_PRO_TOKEN)."""
    from brindle import ci_client

    def go():
        from brindle import ci_hosts

        host = ci_hosts.get_host(env=os.environ)
        full = host.repo(os.environ, repo)
        is_fork = ci_client.parse_bool(fork)
        if validate and is_fork is None:
            is_fork = host.is_fork(os.environ, full)
        trigger = ci_client.trigger_for(issue, goal_text, dispatch, validate=validate, pr=pr, head=head,
                                        fork=is_fork)
        code = ci_client.start(full, trigger, out, client=host.client(os.environ),
                               token=ci_client.ci_token(os.environ),
                               providers=_ci_providers(os.environ, full, providers, host.org_hint), say=typer.echo)
        raise typer.Exit(code)

    _ci_call(go)


@ci_app.command("run")
def ci_run(
    plan: str = typer.Option(..., "--plan", help="The plan file written by `brindle ci start`."),
    run_token_file: str = typer.Option(..., "--run-token-file", help="The run token file (deleted once read)."),
) -> None:
    """Run a started brindle CI run or validation here, then upload the result or the evidence."""
    from brindle import ci_client

    def go():
        try:
            token = Path(plan).read_text("utf-8").strip()
        except OSError as e:
            raise ci_client.CIError(f"can't read the plan: {e.strerror or e}")
        from brindle import ci_hosts

        host = ci_hosts.get_host(env=os.environ)
        ci_client.run(token, run_token_file, cwd=os.getcwd(), env=os.environ, client=host.client(os.environ),
                      repo=host.repo(os.environ), org=host.org_hint,
                      texts=lambda: ci_client.read_plan_texts(plan), say=typer.echo)

    _ci_call(go)


@ci_app.command("report")
def ci_report(
    plan_dir: str = typer.Option(..., "--plan-dir", help="The directory `brindle ci start` wrote to."),
    start: Optional[str] = typer.Option(None, "--start", help="How the start job ended: success, failure or cancelled."),
    run: Optional[str] = typer.Option(None, "--run", help="How the run job ended: success, failure or cancelled."),
) -> None:
    """Report how the start and run jobs ended (needs BRINDLE_PRO_TOKEN)."""
    from brindle import ci_client

    def go():
        from brindle import ci_hosts

        host = ci_hosts.get_host(env=os.environ)
        ci_client.report(plan_dir, client=host.client(os.environ), token=ci_client.ci_token(os.environ),
                         start=start, run=run, say=typer.echo)

    _ci_call(go)


@ci_app.command("doctor")
def ci_doctor(
    repo: Optional[str] = typer.Option(None, "--repo", help="owner/name (default: GITHUB_REPOSITORY)."),
    models: bool = typer.Option(False, "--models", help="Also make one tiny call per pinned model and say why any is refused."),
) -> None:
    """Which provider CLIs and credential names are here, and which providers CI may use on this repository."""
    from brindle import ci_client, ci_hosts

    def go():
        env = os.environ
        if ci_hosts.GitLabHost.detect(env) and not ci_hosts.GitHubHost.detect(env):
            # the job's own project and the host's owner rule, not `gh`
            full, org = env.get("CI_PROJECT_PATH") or repo, ci_hosts.GitLabHost.org_hint
        else:
            full, org = env.get("GITHUB_REPOSITORY") or repo, None
        typer.echo(ci_client.doctor(env, full, os.getcwd(), org=org, models=models))

    _ci_call(go)


@ci_app.command("init")
def ci_init(
    repo: Optional[str] = typer.Option(None, "--repo", help="owner/name (default: the repository here)."),
    org: Optional[str] = typer.Option(None, "--org", help="The brindle Team org whose CI token to use."),
    providers: Optional[str] = typer.Option(None, "--providers", help="Comma-separated providers to set keys for (asked otherwise)."),
    credential: Optional[str] = typer.Option(None, "--credential", help="How Claude signs in: key (the ANTHROPIC_API_KEY secret), federation (workload identity federation), or bedrock, vertex, foundry (keyless GitHub OIDC; no cloud secret stored). Asked otherwise; on Enterprise defaults to the org policy's cloud."),
    host: str = typer.Option("github", "--host", help="github (default) or gitlab (brindle Enterprise: writes .gitlab-ci.yml)."),
    force: bool = typer.Option(False, "--force", help="With --host gitlab: replace an existing .gitlab-ci.yml."),
    workspace_id: Optional[str] = typer.Option(None, "--workspace-id", help="With an organization-level API key or identity federation: the workspace (wrkspc_...), stored as the ANTHROPIC_WORKSPACE_ID variable (asked otherwise, defaulting to $ANTHROPIC_WORKSPACE_ID)."),
    rule_id: Optional[str] = typer.Option(None, "--rule-id", help="Identity federation: the rule ID (fdrl_...; asked otherwise, defaulting to $ANTHROPIC_FEDERATION_RULE_ID)."),
    organization_id: Optional[str] = typer.Option(None, "--organization-id", help="Identity federation: the Anthropic organization ID (asked otherwise, defaulting to $ANTHROPIC_ORGANIZATION_ID)."),
    service_account_id: Optional[str] = typer.Option(None, "--service-account-id", help="Identity federation: the service account ID (svac_...; asked otherwise, defaulting to $ANTHROPIC_SERVICE_ACCOUNT_ID)."),
    cloud_var: Optional[list[str]] = typer.Option(None, "--cloud-var", metavar="NAME=VALUE", help="With --credential bedrock, vertex or foundry (keyless GitHub OIDC): a cloud variable such as AWS_ROLE_ARN, CLOUD_ML_REGION, ANTHROPIC_FOUNDRY_RESOURCE or ANTHROPIC_DEFAULT_SONNET_MODEL, stored as an Actions variable. Repeatable; asked otherwise, defaulting to the environment."),
    from_stack: Optional[str] = typer.Option(None, "--from-stack", metavar="NAME", help="Bedrock: read RoleArn (and the region) from this CloudFormation stack's outputs (aws cloudformation describe-stacks) instead of asking."),
    region: Optional[str] = typer.Option(None, "--region", help="With --from-stack: the stack's region (default: the AWS CLI's)."),
    from_terraform: Optional[str] = typer.Option(None, "--from-terraform", metavar="DIR", help="Vertex: read the workload identity provider and service account from this Terraform directory's outputs (terraform output -json) instead of asking."),
    from_deployment: Optional[str] = typer.Option(None, "--from-deployment", metavar="NAME", help="Foundry: read clientId and tenantId from this Azure resource group deployment's outputs (az deployment group show), with -g, instead of asking."),
    resource_group: Optional[str] = typer.Option(None, "--resource-group", "-g", metavar="RG", help="With --from-deployment: the resource group."),
    preview: bool = typer.Option(False, "--preview", help="Set up Vertex AI or Microsoft Foundry, which are in preview (also BRINDLE_CI_PREVIEW_CLOUDS=1)."),
    required_check: Optional[str] = typer.Option(None, "--required-check", metavar="NAME", help="When the default branch requires no status checks: make this check (a workflow job's name) required, without asking. brindle only fixes builds where a required check fails. Unattended (no terminal), this is the only way init makes a check required."),
    no_required_check: bool = typer.Option(False, "--no-required-check", help="When the default branch requires no status checks: only warn, don't offer to make a job required."),
) -> None:
    """Set a repository up for brindle CI: the GitHub App, the secrets, the issue label, a required check, the workflows (as a pull request), then doctor.

    Without a terminal on stdin nothing is asked: each question takes its default (the options, then the environment), and a yes/no question that would change the repository's settings is answered no."""
    from brindle import ci_client, ci_hosts

    host = host.strip().lower()
    if host == ci_hosts.GITLAB:
        cloud = (credential or "").strip().lower() or None
        if cloud and cloud not in ci_hosts.CLOUD_ID_TOKENS:
            _fail("brindle ci: on GitLab --credential is bedrock, vertex or foundry (or leave it out)")
        _ci_call(ci_hosts.init_gitlab, cwd=os.getcwd(), force=force, say=typer.echo, cloud=cloud, preview=preview)
        return
    if host != ci_hosts.GITHUB:
        _fail(f"brindle ci: host must be {' or '.join(ci_hosts.HOSTS)}")
    if force:
        _fail("brindle ci: --force only applies with --host gitlab")
    if required_check and no_required_check:
        _fail("--required-check and --no-required-check don't go together")
    names = [p.strip() for p in providers.split(",") if p.strip()] if providers else None

    def ask(question: str, default: str) -> str:
        if not sys.stdin.isatty():
            # a [Y/n] question changes the repository's settings: unattended, only an option says yes
            return "n" if question.endswith("[Y/n]") else default
        # a [Y/n] question shows its own default
        return typer.prompt(question, default=default, show_default=not question.endswith("[Y/n]"))

    cloud_vars = {}
    if region and not from_stack:
        _fail("brindle ci: --region only applies with --from-stack")
    if resource_group and not from_deployment:
        _fail("brindle ci: --resource-group only applies with --from-deployment")
    if from_stack or from_terraform or from_deployment:
        implied = "bedrock" if from_stack else "vertex" if from_terraform else "foundry"
        if credential and credential != implied:
            _fail(f"brindle ci: --from-{'stack' if from_stack else 'terraform' if from_terraform else 'deployment'}"
                  f" configures {implied}, not --credential {credential}")
        credential = implied
        try:
            cloud_vars = ci_client.template_vars(stack=from_stack, region=region, terraform_dir=from_terraform,
                                                 deployment=from_deployment, resource_group=resource_group)
        except ci_client.CIError as e:
            _fail(f"brindle ci: {e}")
        typer.echo(f"read {', '.join(cloud_vars)} from the {implied} template's outputs")
    for item in cloud_var or []:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            _fail(f"brindle ci: --cloud-var takes NAME=VALUE, not {item[:40]!r}")
        cloud_vars[name.strip()] = value

    _ci_call(ci_client.init, repo=repo, org=org, providers=names, cwd=os.getcwd(), env=os.environ,
             cloud_vars=cloud_vars or None, preview=preview,
             credential=credential, workspace_id=workspace_id, rule_id=rule_id, organization_id=organization_id,
             service_account_id=service_account_id, required_check=required_check,
             no_required_check=no_required_check, ask=ask, say=typer.echo)


# -- internal ----------------------------------------------------------------


@app.command("_hook", hidden=True)
def hook(event: str, agent: Optional[str] = typer.Option(None, "--agent"),
         payload: Optional[str] = typer.Argument(None), *,
         launch_token: Annotated[str | None, typer.Option(hidden=True)] = None) -> None:
    if event in ("agy-pre-tool", "agy-pre-tool-strict"):
        # agy reads no answer as deny, so this always prints one (ask on any
        # failure; deny under agy_approvals "brindle", where ask would run it).
        from brindle import antigravity

        try:
            text = sys.stdin.read()
        except Exception:  # noqa: BLE001
            text = ""
        typer.echo(antigravity.pre_tool_main(text, strict=event == "agy-pre-tool-strict"))
        return
    if event.startswith("agy-"):
        from brindle import antigravity

        typer.echo(antigravity.hook_main(DB(), event, sys.stdin.read()))
        return
    if event.startswith("opencode-"):
        from brindle import opencode

        out = opencode.hook_main(DB(), agent or os.environ.get("BRINDLE_AGENT_ID"), event, sys.stdin.read())
        if out:
            typer.echo(out)
        return
    # --agent is baked into the hook command at launch; the environment is
    # only a fallback for sessions launched by an older brindle (and may be stale).
    # Codex's permission hook is the same command for every agent (so one
    # trust covers them all): Codex passes the agent's environment through.
    agent_id = agent or os.environ.get("BRINDLE_AGENT_ID")
    if not agent_id and event in ("codex-permission-request", "codex-pre-tool"):
        try:
            from brindle import antigravity

            agent_id = antigravity.agent_from_parent()
        except Exception:  # noqa: BLE001
            agent_id = None
    if not agent_id and event != "pre-tool":
        if event in agents.PRE_TOOL_EVENTS:   # no output runs the call: brindle couldn't check it
            typer.echo(agents.pre_tool_failure(event))
        return
    # Codex's notify passes the JSON as an argument; Claude Code's hooks use stdin.
    text = payload if payload is not None else sys.stdin.read()
    if event == "await-mail":
        # An interactive chat's background waiter (brindle.wake): exit code 2
        # hands Claude Code what's queued, on stderr, and wakes the model.
        from brindle import wake

        if agent is None:
            return  # only a launch bakes the agent in; a stale environment never decides
        raise typer.Exit(wake.main(_helper_db(), agent_id, launch_token=launch_token))
    if event in agents.PERMISSION_EVENTS or event in agents.PRE_TOOL_EVENTS:
        # A permission request's failure means no output: the person is asked as
        # usual. Before a call, no output (or a failed hook) runs it: a deny.
        try:
            out = agents.hook_main(DB if event == "pre-tool" else DB(), agent_id, event, text, trusted=agent is not None,
                                   **({"launch_token": launch_token} if launch_token else {}))
        except Exception as e:  # noqa: BLE001
            if event in agents.PRE_TOOL_EVENTS:
                typer.echo(agents.pre_tool_failure(event, e))
            return
    else:
        out = agents.hook_main(DB(), agent_id, event, text, trusted=agent is not None,
                               **({"launch_token": launch_token} if launch_token else {}))
    if out:
        typer.echo(out)


def _helper_db() -> DB:
    """The DB for a detached helper (``_after-launch``, ``_cull``, ...). One
    can outlive whatever started it; if its brindle home is gone by then (a
    finished test run's temp dir), it stops rather than recreate the home
    and act on an empty DB."""
    from brindle.config import db_path

    if not db_path().exists():
        raise typer.Exit(0)
    return DB()


@app.command("_prefetch-intent", hidden=True)
def prefetch_intent_cmd(root: str, turn: int, kinds: str) -> None:
    import logging
    from concurrent.futures import wait

    from brindle import intent, redact

    db = _helper_db()
    handler = None
    try:
        try:
            handler = logging.FileHandler(Path(db.path).with_name("hooks.log"), encoding="utf-8")
        except OSError as exc:
            intent.log.warning("could not open the hook log: %s", type(exc).__name__)
        if handler is not None:
            handler.setFormatter(redact.MaskingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
            intent.log.addHandler(handler)
        try:
            answers = intent.prefetch_turn(db, root, turn, kinds.split(","))
        finally:
            db.conn.close()
        # Slot owners record their deadline failures themselves. Keep the helper alive until
        # those writes and warnings finish, even if an unresponsive model thread is still running.
        wait(answers)
    finally:
        if handler is not None:
            intent.log.removeHandler(handler)
            handler.close()


@app.command("_after-launch", hidden=True)
def after_launch_cmd(agent_id: str, token: Optional[str] = typer.Option(None)) -> None:
    from brindle.providers import get_provider
    from brindle import launch_health

    db = _helper_db()
    if not launch_health.current(db, agent_id, token):
        return
    a = db.get_agent(agent_id)
    if a and a.tmux_window and a.status not in ("paused", "done") and a.result is None:
        from brindle import prompt_answer

        prompt_answer.bind(db, a)
        accepted = get_provider(a.provider).after_launch(a.tmux_window)
        if not launch_health.current(db, agent_id, token):
            return
        if accepted:
            prompt_answer.settled(db, a)
            agents.ready(db, agent_id)
            # Carry the observed launch token into the delivery CAS.
            a._launch_health_token = token
            launch_health.verify_delivery(db, a)
        else:
            prompt_answer.report_blocked(db, a)
            launch_health.inspect(db, agent_id, wait=False, token=token)


@app.command("_launch-health", hidden=True)
def launch_health_cmd(agent_id: str, startup: bool = typer.Option(False),
                      token: Optional[str] = typer.Option(None), verify: bool = False) -> None:
    from brindle import launch_health

    db = _helper_db()
    if not launch_health.current(db, agent_id, token):
        return
    if verify:
        launch_health.verify_pending(db, agent_id, token)
        return
    if startup:
        time.sleep(launch_health.FOLLOWUP_SECONDS)
        row = db.conn.execute("SELECT delivered_at FROM launch_health WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None or row["delivered_at"] is not None:
            return  # the task-delivery helper owns the real five-second follow-up
    launch_health.inspect(db, agent_id, wait=not startup, token=token)


@app.command("_recover-reviewer", hidden=True)
def recover_reviewer_cmd(agent_id: str) -> None:
    from brindle import launch_health

    launch_health.recover_reviewer(_helper_db(), agent_id)


@app.command("_headless", hidden=True)
def headless_cmd(agent_id: str, resume: Optional[str] = typer.Option(None)) -> None:
    """A headless worker's pane: runs its `claude -p` turns (agents.run_headless)."""
    raise typer.Exit(agents.run_headless(DB(), agent_id, resume))


@app.command("_native", hidden=True)
def _native(agent_id: str, resume: Optional[str] = typer.Option(None, "--resume")):
    """A native worker's pane: brindle's own agent loop (brindle.native.runner)."""
    from brindle.native import runner

    raise typer.Exit(runner.run_native(DB(), agent_id, resume))


def _outlive_terminal() -> None:
    """Keep a helper alive when the terminal it was started from closes
    (Windows has no SIGHUP: spawn.detach gives it a console of its own)."""
    import signal

    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)


@app.command("_ended", hidden=True)
def ended_cmd(agent_id: str) -> None:
    from brindle import redact

    redact.guard_std()                  # its output is appended to hooks.log
    # Runs inside the window it's about to close; don't die with it.
    _outlive_terminal()
    # Each step's time in hooks.log, beside pane_run's: what makes a chat's close slow.
    import logging

    steps = logging.getLogger(agents.EXIT_STEPS)
    steps.addHandler(logging.StreamHandler(sys.stderr))
    steps.setLevel(logging.DEBUG)
    steps.propagate = False
    agents._exit_step(f"_ended started for {agent_id} (pid {os.getpid()})")
    try:
        agents.ended(DB(), agent_id)
    except BaseException as e:
        # Why the chat's session may be left open, with its traceback.
        steps.debug("brindle: exit step _ended failed (%s: %s) at monotonic %.3f",
                    type(e).__name__, str(e)[:200], time.monotonic(), exc_info=True)
        raise


@app.command("_quit", hidden=True)
def quit_cmd(root_id: str) -> None:
    # Runs detached from the sidebar it's about to close; don't die with it.
    _outlive_terminal()
    db = DB()
    root = db.get_agent(root_id)
    if root is not None and root.status not in ("paused", "done"):
        agents.pause(db, root_id)


@app.command("_switch-session", hidden=True)
def switch_session_cmd(root_id: str, provider: str, billing_revision: str) -> None:
    """Complete a supervisor's switch outside the pane the pause will close."""
    from brindle import session_switch
    from brindle.redact import mask

    _outlive_terminal()
    db = _helper_db()
    try:
        session_switch.switch(db, root_id, provider, time.time(), billing_revision=billing_revision)
    except Exception as exc:
        db.enqueue(root_id, f"Provider switch failed: {mask(str(exc))}", None)
    finally:
        db.conn.close()


@app.command("_close", hidden=True)
def close_cmd(agent_id: str, delay: float = typer.Option(0.0)) -> None:
    time.sleep(delay)
    agents.close_removed(_helper_db(), agent_id)


@app.command("_finish-review", hidden=True)
def finish_review_cmd(reviewer_id: str, workspace_id: str) -> None:
    # Started by the reviewer's submit_review, and must outlive its close.
    _outlive_terminal()
    agents.finish_review(_helper_db(), reviewer_id, workspace_id)


@app.command("_drain-ready", hidden=True)
def drain_ready_cmd(repo_root: str, base: Annotated[Optional[str], typer.Option("--base")] = None) -> None:
    """Merge a repo's approved branches. Started detached by a session's resume."""
    from brindle import pipeline

    pipeline.drain(_helper_db(), repo_root, base)


@app.command("_restart-supervisor", hidden=True)
def restart_supervisor_cmd(root_id: str, token: str,
                           transcript: Annotated[Optional[str], typer.Argument()] = None) -> None:
    """Carry out a supervisor's restart claim ``token``: a fresh session seeded
    from its goal state (detached by its Stop hook)."""
    from brindle import supervisor_state

    _outlive_terminal()
    supervisor_state.restart(_helper_db(), root_id, token, Path(transcript) if transcript else None)


@app.command("_start-when-room", hidden=True)
def start_when_room_cmd(task_id: str) -> None:
    """Start a task queued for room on the machine once there is (detached)."""
    from brindle import tasks

    _outlive_terminal()
    tasks.start_when_room(_helper_db(), task_id)


@app.command("_statusline", hidden=True)
def statusline_cmd() -> None:
    from brindle.providers import status_line

    out = status_line(sys.stdin.read())
    if out:
        typer.echo(out)


@app.command("sidebar")
def sidebar_cmd(session: Optional[str] = typer.Option(None, "--session", hidden=True)) -> None:
    """Bring this brindle session's sidebar into the tmux session you're in.

    The sidebar follows you between brindle windows and sessions, but it can be
    left behind in another session (say a worker's that has since been
    removed). Run this from the chat's tmux session to pull it back; if it was
    closed it is started again. In tmux, `prefix S` does the same when this
    window has no sidebar, and otherwise hides/shows it (not on Windows)."""
    from brindle.sidebar_follow import sidebar_here

    name = session or tmux.current_session()
    if not name:
        _fail("not inside a brindle tmux session: run this from the chat's window")
    try:
        typer.echo(sidebar_here(DB(), name))
    except (ValueError, tmux.TmuxError) as e:
        _fail(str(e))


@app.command("_sidebar-follow", hidden=True)
def sidebar_follow_cmd(session: str) -> None:
    """Run from the session-window-changed / client-session-changed hooks
    tmux.apply_theme sets on every brindle session: relocate the sidebar pane
    here (see agents.sidebar_follow). Never raises: this runs from a tmux
    hook, where an uncaught error would show as a message popup or a
    nonzero exit tmux might complain about."""
    try:
        agents.sidebar_follow(DB(), session)
    except Exception:
        pass


@app.command("_local-models", hidden=True)
def local_models_cmd(repo: Optional[str] = typer.Option(None, "--repo")) -> None:
    """Start local servers for the native profiles and load their models (detached
    from `brindle`; what happened goes to ~/.brindle/ollama.log)."""
    from brindle.config import RepoConfig, load_repo_config
    from brindle.native import serve

    try:
        cfg = load_repo_config(repo) if repo else RepoConfig()
        lines = serve.ensure(repo, cfg)
        with open(serve.log_path(), "a", encoding="utf-8") as f:
            for line in lines:
                f.write(f"== brindle: {line}\n")
    except Exception:  # noqa: BLE001 -- detached: nobody to report to
        pass


@app.command("cloud-credential", hidden=True)
def cloud_credential_cmd(cloud: str = typer.Argument(..., help="aws, gcp or azure"),
                         org: Optional[str] = typer.Option(None, "--org", help="The org id")) -> None:
    """The hook the clouds run for a federated org (`credential_process`, the GCP
    executable source): prints the credential the cloud's contract asks for."""
    from brindle import cloud_credential

    raise typer.Exit(cloud_credential.run(cloud, org))


github_app = typer.Typer(no_args_is_help=True,
                         help="Connect GitHub: brindle keeps its own sign-in, so git never asks the keychain.")


@github_app.command("status")
def github_status() -> None:
    """Whether brindle has its own GitHub sign-in, and of what kind."""
    from brindle import github_connect

    typer.echo(f"GitHub: {github_connect.describe(github_connect.status())}")


@github_app.command("connect")
def github_connect_cmd(
    gh: bool = typer.Option(False, "--gh", help="Copy your GitHub CLI sign-in (brindle gets the access gh has)."),
    token: bool = typer.Option(False, "--token", help="Paste a fine-grained token (asked for, or read from stdin)."),
    device: bool = typer.Option(False, "--device", help="Sign in on github.com with a code brindle shows you."),
    file: bool = typer.Option(False, "--file", help="Keep it in a 0600 file under brindle's home, not the keychain: "
                                                    "no dialog ever, and readable by anything running as you."),
) -> None:
    """Give brindle its own GitHub sign-in: GitHub's sign-in, a copy of the GitHub CLI's, or a token."""
    import getpass
    import webbrowser

    from brindle import github_connect

    if not gh and not token and not device:
        gh = github_connect.gh_available() and sys.stdin.isatty() and typer.confirm(
            "Copy your GitHub CLI sign-in? brindle then has the same access to GitHub that gh has: "
            "every repository you can reach. (No: sign in another way)", default=True)
        device = not gh and bool(github_connect.client_id()) and sys.stdin.isatty()
    try:
        if gh:
            state = github_connect.connect_gh(file=file)
        elif device:
            flow = github_connect.device_start(file=file)["device"]
            typer.echo(f"Enter the code {flow['user_code']} at {flow['verification_uri']}")
            webbrowser.open(flow["verification_uri"])
            state = github_connect.device_wait(flow, file=file)
        else:
            if sys.stdin.isatty():
                typer.echo("Make a fine-grained token with this filled-in form:\n"
                           "https://github.com/settings/personal-access-tokens/new?name=brindle&expires_in=90"
                           "&contents=write&pull_requests=write&workflows=write\n"
                           "For an organization's repositories, set Resource owner to the organization. "
                           "Choose the repositories, then paste the token here.")
            pasted = getpass.getpass("Token: ") if sys.stdin.isatty() else sys.stdin.readline()
            state = github_connect.connect_token(pasted, file=file)
    except github_connect.ConnectError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"GitHub: {github_connect.describe(state)}")


@github_app.command("disconnect")
def github_disconnect() -> None:
    """Forget brindle's GitHub sign-in. Nothing is revoked on GitHub."""
    from brindle import github_connect

    try:
        github_connect.disconnect()
    except github_connect.ConnectError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from None
    typer.echo("GitHub: disconnected. A pasted token still exists on GitHub until you delete it there.")


app.add_typer(github_app, name="github")


@app.command("_github-credential", hidden=True)
def github_credential_cmd(action: str = typer.Argument("")) -> None:
    """git's credential helper for github.com, answering from brindle's GitHub connection."""
    from brindle import github_connect

    raise typer.Exit(github_connect.main([action]))


@app.command("_sync-settings", hidden=True)
def sync_settings_cmd() -> None:
    """Pull synced settings (brindle Pro); detached from `brindle`."""
    from brindle.pro import settings_sync

    settings_sync.pull()


@app.command("_cull", hidden=True)
def cull_cmd(repo: Optional[str] = typer.Option(None, "--repo")) -> None:
    from brindle import cull, model_feed, sessions
    from brindle.config import brindle_home

    db = _helper_db()
    if repo:
        try:
            sessions.enforce(db, repo)
        except Exception:  # noqa: BLE001 -- detached: nobody to report to
            pass
    cull.sweep_quietly(db)
    # Here rather than in the start that launched this, which can exit before the reply.
    model_feed.refresh(brindle_home())


@app.command("_flush", hidden=True)
def flush_cmd(agent_id: str, delay: float = typer.Option(0.0)) -> None:
    time.sleep(delay)
    agents.flush(_helper_db(), agent_id)


@app.command("_chat-turn-end", hidden=True)
def chat_turn_end_cmd(agent_id: str, turn_id: str) -> None:
    """Started by the Stop hook that ended a turn: types the agent's next queued chat message."""
    from brindle import chat

    chat.on_turn_end(_helper_db(), agent_id, turn_id)


@app.command("_review-after-checks", hidden=True)
def review_after_checks_cmd(workspace_id: str, caller: Optional[str] = typer.Option(None, "--caller"),
                            profile: Optional[str] = typer.Option(None, "--profile"),
                            focus: Optional[str] = typer.Option(None, "--focus"),
                            request_id: Annotated[Optional[str], typer.Option("--request-id")] = None,
                            second: Annotated[bool, typer.Option("--second-review")] = False,
                            slot: Annotated[Optional[str], typer.Option("--review-slot")] = None,
                            report: Annotated[Optional[float], typer.Option("--report")] = None,
                            auto_profile: Annotated[bool, typer.Option("--auto-profile")] = False,
                            app_launch: Annotated[bool, typer.Option("--app-launch")] = False) -> None:
    """Run a repo's checks, then start the reviewer with their results in its
    prompt (or, when a check fails, send the worker the failing output and
    start none). Started detached from start_review, so the review still starts
    even if the MCP server that asked for it has exited."""
    from brindle import active_ping, gates, model_choice, pipeline

    db = _helper_db()
    ws = db.get_workspace(workspace_id)
    if ws is None:
        return
    if model_choice.named_model(profile, ws.repo_root):
        try:
            if (not agents.review_request_matches_model(ws, profile, request_id, second, slot, auto_profile)
                    and _run_by_an_agent()):
                model_choice.check(db, os.environ.get("BRINDLE_AGENT_ID"), ws.repo_root, profile, None,
                                   guidance="omit --profile to use the repo's reviewer routing",
                                   from_agent=True)
        except model_choice.ModelChoiceError as e:
            _fail(str(e))
    # Older or explicit helpers may omit --report. Bind before doing any
    # checks, never to whichever report happens to own the branch on failure.
    if report is None:
        with agents.review_dispatch_lock(ws.id):
            report = pipeline.review_claim(db, ws)
    try:
        with active_ping.app_session_launch(app_launch):
            agents.review_after_checks(db, caller, ws, profile, focus, workspaces.config_for(db, ws),
                                       request_id=request_id, second=second, slot=slot, report=report,
                                       **({"auto_profile": True} if auto_profile else {}))
    except (agents.AgentError, ValueError) as e:
        if report is not None:
            pipeline.review_start_failed(db, ws, report, str(e))
        elif db.get_agent(caller) if caller else None:
            gates.tell(db, caller, f"[brindle] No reviewer could start on `{ws.branch}` after its "
                                   f"checks ({e}). Review it yourself with workspace_diff, then "
                                   "merge_workspace.")


@app.command("_session-sync-checks", hidden=True)
def session_sync_checks_cmd(workspace_id: str, new_sha: str, claim: str) -> None:
    """Run a session checkout's checks on the files a sync with origin's
    default branch brought in, and tell its supervisor. Started detached by
    brindle.session_sync."""
    from brindle import session_sync

    session_sync.run_checks(_helper_db(), workspace_id, new_sha, claim)


@app.command("_check-milestones", hidden=True)
def check_milestones_cmd(root_id: str, workspace_id: str,
                         position: Optional[int] = typer.Option(None, "--position"),
                         claim: Annotated[Optional[float], typer.Option("--claim")] = None,
                         automatic: Annotated[bool, typer.Option("--automatic")] = False,
                         merge_diff: Annotated[Optional[str], typer.Option("--merge-diff")] = None) -> None:
    """Run a session's milestone checks and deliver the result to its
    supervisor's inbox. Started detached from check_milestone."""
    from brindle import autopilot
    from brindle.mcp_server import record_milestone_changes

    db = _helper_db()
    ws = db.get_workspace(workspace_id)
    root = db.get_agent(root_id)
    if ws is None or root is None:
        return
    before = {m.id: m.status for m in db.milestones(root_id)}
    try:
        if automatic:
            text = autopilot.check_milestones(db, root_id, ws, position, automatic=True)
        elif merge_diff is None:
            text = autopilot.check_milestones(db, root_id, ws, position)
        else:
            text = autopilot.check_milestones(db, root_id, ws, merge=json.loads(merge_diff))
        record_milestone_changes(db, root_id, ws, before, root, position, text)
        head = autopilot.check_summary(db, root_id, position, text)
    except Exception as e:  # noqa: BLE001 - the supervisor must hear about it either way
        text = f"The milestone check failed to run: {e}"
        head = agents.first_line(text)
    try:
        autopilot.start_audit(db, root_id, ws)
    except Exception as e:  # noqa: BLE001
        text += (f"\n\nThe completion audit couldn't start: {e}. Fix that and call check_milestone "
                 "again, or ask the user whether to turn it off (\"goal_audit\": false in "
                 ".brindle/config.json).")
    finally:
        released = autopilot.release_check(db, root_id, claim)   # False: a newer check took the session over
        try:   # a merge that completed a milestone while this ran queued its check
            if released:
                autopilot.run_queued_checks(db, root_id, ws)
        except Exception as e:  # noqa: BLE001 - the result below must still be delivered
            text += f"\n\nA queued milestone check couldn't start ({e}): call check_milestone."
    if db.get_agent(root_id) is None:
        return
    body = agents.condense(f"[brindle] {head}", text + "\n\n(The same progress, any time: get_progress.)")
    try:
        agents.send_message(db, root_id, body)
    except (agents.AgentError, tmux.TmuxError):
        # Not running (or unreachable): it stays queued; the next Stop hook hands it over.
        db.enqueue(root_id, body, None)


@app.command("_warm-checks", hidden=True)
def warm_checks_cmd(workspace_id: str) -> None:
    """Run and cache a branch's checks right after its worker reports, so the
    review and the merge gate find the result ready instead of each running
    the suite. Started detached from report_result."""
    from brindle import gates
    from brindle.config import load_repo_config

    db = _helper_db()
    ws = db.get_workspace(workspace_id)
    if ws is None:
        return
    sha = gates.head(ws)
    try:
        # A new commit makes this run's result useless (the review and the
        # gate want the new head), so give up and free the check slot.
        gates.check_summary(db, ws, workspaces.config_for(db, ws),
                            cancel=lambda: gates.head(ws) != sha, kind="warm")
    except gates.Abandoned:
        pass


@app.command("_pool-fill", hidden=True)
def pool_fill_cmd(repo_root: str) -> None:
    """Top the worktree pool back up to `pool_size`. Started detached, after a
    claim and at supervisor start (see `workspaces.create`, `start`)."""
    from brindle import pool

    pool.fill_locked(_helper_db(), repo_root)
