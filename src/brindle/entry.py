"""The ``brindle`` entry point, shared by the console script and ``python -m
brindle``. Claude Code's PreToolUse hook runs before every tool call it
matches, so ``_hook pre-tool --agent <id>`` is handled here, the same work as
cli.hook without typer building every command first. Every rule source is
still read on each call (agents.pre_tool_decision). So is ``_launch-env <agent>
-- <command>``, the shim an agent's pane starts its command through
(brindle.login_shell_env): it becomes the command, so it loads as little as
it can first. So are the helpers the engine starts of itself, through the
macOS app's launcher (providers.own_invocation), which runs only ``-m
brindle``: ``_graphify-refresh`` (codemap), ``_discover-models``
(model_availability), ``_active-ping`` (cli._launch_active_ping) and
``_cloud-login`` (cloud_login). Anything else is cli:app."""
import sys


def main() -> None:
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


    if len(sys.argv) > 4 and sys.argv[1] == "_launch-env" and sys.argv[3] == "--":
        from brindle import login_shell_env

        login_shell_env.start_pane(sys.argv[2], sys.argv[4:])   # becomes the command: never returns
        raise SystemExit(1)

    if len(sys.argv) == 5 and sys.argv[1:3] == ["_hook", "pre-tool"] and sys.argv[3] == "--agent":
        from brindle import agents, tmux
        from brindle.db import DB

        try:
            out = agents.hook_main(DB(), sys.argv[4], "pre-tool", sys.stdin.read())
        except tmux.TmuxTimeout as e:  # as cli._App reports it
            print(e, file=sys.stderr)
            raise SystemExit(1)
        if out:
            print(out)
        raise SystemExit(0)

    from brindle.cli import app

    app()
