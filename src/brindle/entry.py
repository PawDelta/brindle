"""The ``brindle`` entry point, shared by the console script and ``python -m
brindle``. Claude Code's common hooks and status line skip CLI command parsing here.
PreToolUse still reads every rule source on each call (agents.pre_tool_decision).
The ``_launch-env <agent> -- <command>`` shim (brindle.login_shell_env)
becomes the pane's command, so it loads as little as it can first.
This entry point also handles the helpers the engine starts through the
macOS app's launcher (providers.own_invocation), which runs only ``-m
brindle``: ``_graphify-refresh`` (codemap), ``_discover-models``
(model_availability), ``_active-ping`` (cli._launch_active_ping), ``_cloud-login``
(cloud_login) and ``_provider-login`` (picker). Anything else is cli:app.

``_with-env [NAME=value ...] [--or-block] -- <brindle arguments>`` is a hook's
or status line's command where no shell can be counted on (Windows:
providers.ClaudeCode._hook): the settings a POSIX command line would put before the
command, and with ``--or-block`` its ``|| exit 2``, so that whatever goes
wrong here blocks the tool call the hook was to check."""
import os
import sys

WITH_ENV, OR_BLOCK = "_with-env", "--or-block"
HEX = "hex:"      # hex:NAME:<the value's bytes in hex>, for a line some shell reads


def record_environment_opt_out(command: str) -> None:
    """Keep an environment opt-out. A detached helper never recreates a gone home."""
    if not any(os.environ.get(var) for var in ("DO_NOT_TRACK", "BRINDLE_NO_ACTIVE_PING", "BRINDLE_AIRGAP")):
        return
    if command.startswith("_"):
        from brindle.config import brindle_home

        if not brindle_home().exists():
            return
    from brindle.active_ping import note_environment_opt_out

    note_environment_opt_out(queue_only=command == "db")


def configure_stdio(platform: str = sys.platform, streams=(sys.stdout, sys.stderr)) -> None:
    """On Windows, Python writes text to a pipe or legacy console in the ANSI code
    page (cp1252), so printing "✓" raises UnicodeEncodeError. Reconfigure stdout
    and stderr to UTF-8, replacing what still cannot be encoded. POSIX is left as is."""
    if platform != "win32":
        return
    for stream in streams:
        if stream is not None:
            stream.reconfigure(encoding="utf-8", errors="replace")


def main() -> None:
    if sys.argv[1:2] != [WITH_ENV]:
        return run()
    block = OR_BLOCK in sys.argv
    try:
        split = sys.argv.index("--")
        for arg in sys.argv[2:split]:
            if arg.startswith(HEX):
                name, _, value = arg[len(HEX):].partition(":")
                os.environ[name] = bytes.fromhex(value).decode()
            elif arg != OR_BLOCK:
                name, _, value = arg.partition("=")
                os.environ[name] = value
        sys.argv[1:split + 1] = []
        run()
    except BaseException as e:  # noqa: BLE001 - with --or-block nothing but success may let the call run
        if not block or isinstance(e, SystemExit) and e.code in (0, None):
            raise
        if not isinstance(e, SystemExit):
            print(f"brindle: the check failed ({type(e).__name__})", file=sys.stderr)
        raise SystemExit(2) from None


def run() -> None:
    configure_stdio()
    if len(sys.argv) == 5 and sys.argv[1] == "_graphify-refresh":
        from brindle import redact

        redact.guard_std()
        from brindle.codemap import _run_refresh

        # <checkout> <repo root or ""> <the inherited lock's fd>
        _run_refresh(sys.argv[2], sys.argv[3] or None, int(sys.argv[4]))
        raise SystemExit(0)

    if sys.argv[1:] == ["_discover-models"]:
        from brindle import model_availability

        model_availability._worker()
        raise SystemExit(0)

    if len(sys.argv) >= 3 and sys.argv[1] == "_active-ping" and sys.argv[2].isdigit():
        from brindle import active_ping

        # The inherited reservation's fd, then --prompt-day <day> or --privacy-only.
        active_ping._main(sys.argv[2:])
        raise SystemExit(0)

    if sys.argv[1:] == ["_cloud-login"]:
        from brindle import cloud_login

        raise SystemExit(cloud_login.interactive_sign_in())

    if len(sys.argv) in (3, 4) and sys.argv[1] == "_provider-login":
        from brindle import picker

        raise SystemExit(picker.run_provider_login(*sys.argv[2:], limit=None))

    if len(sys.argv) > 4 and sys.argv[1] == "_launch-env" and sys.argv[3] == "--":
        from brindle import login_shell_env

        login_shell_env.start_pane(sys.argv[2], sys.argv[4:])   # becomes the command: never returns
        raise SystemExit(1)

    if len(sys.argv) > 4 and sys.argv[1] == "_run-agent" and sys.argv[3] == "--":
        from brindle import pane_run

        raise SystemExit(pane_run.main(sys.argv[2], sys.argv[4:]))

    if sys.argv[1:] == ["_statusline"]:
        from brindle.statusline import status_line

        record_environment_opt_out("_statusline")
        out = status_line(sys.stdin.read())
        if out:
            from typer import echo

            echo(out)
        raise SystemExit(0)

    args = sys.argv[1:]
    if (len(args) in (4, 6) and args[0] == "_hook" and args[2] == "--agent"
            and args[1] in ("pre-tool", "tool-done", "await-mail")
            and (args[1] == "pre-tool" or args[3])
            and (len(args) == 4 or args[4] == "--launch-token")):
        from brindle.db import DB

        event, agent_id = args[1], args[3]
        launch_token = args[5] if len(args) == 6 else None
        if event != "pre-tool":
            record_environment_opt_out("_hook")
        if event == "await-mail":
            from brindle import wake
            from brindle.config import db_path

            sys.stdin.read()
            raise SystemExit(wake.main(DB(), agent_id, launch_token=launch_token) if db_path().exists() else 0)

        from brindle import agents

        if event == "pre-tool":
            try:
                kwargs = {"launch_token": launch_token} if launch_token is not None else {}
                out = agents.hook_main(DB, agent_id, event, sys.stdin.read(), **kwargs)
            except Exception as e:  # noqa: BLE001 - Claude Code runs the call past a failed hook: refuse it
                out = agents.pre_tool_failure(event, e)
        else:
            text = sys.stdin.read()
            out = agents.hook_main(DB(), agent_id, event, text, launch_token=launch_token or None)
        if out:
            print(out)
        raise SystemExit(0)

    from brindle.cli import app

    app()
