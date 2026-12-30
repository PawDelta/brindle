"""An agent's CLI in its pane on native Windows, which has neither the /bin/sh
that pauses a chat once its CLI exits (agents._pause_when_done) nor the ``env
-u`` that keeps the launcher's inbox from it (inbox.without_launcher_inbox).
It also sets what a command puts in its environment with a leading ``env NAME=value``
(OpenCode's). ``brindle _run-agent <agent id, or "-"> -- <command>`` does it all."""

from __future__ import annotations

import os
import sys
import time
import traceback

NO_PAUSE = "-"


def argv(agent_id: str | None, command: list[str]) -> list[str]:
    """``command`` as a pane runs it; ``agent_id``: the chat to pause when it exits."""
    from brindle.providers import brindle_invocation

    return [*brindle_invocation(), "_run-agent", agent_id or NO_PAUSE, "--", *command]


def _step(log, step: str) -> None:
    """A step of the chat's exit, timed in hooks.log as `brindle _ended` times its own (agents._exit_step)."""
    log.write(f"brindle: exit step {step} at monotonic {time.monotonic():.3f}\n".encode())
    log.flush()


def main(agent_id: str, command: list[str]) -> int:
    from brindle import inbox, spawn

    for name in (inbox.SOCKET_VAR, inbox.TOKEN_VAR):
        os.environ.pop(name, None)
    empty = {}
    if command[:1] == ["env"]:
        command = command[1:]
        while command and "=" in command[0]:
            name, _, value = command[0].partition("=")
            if value:
                empty.pop(name, None)
                os.environ[name] = value
            else:
                empty[name] = ""
            command = command[1:]
    # Windows' CRT can erase a variable when setting it to an empty string.
    # An explicit child environment preserves the empty values.
    code = spawn.in_console(command, env={**os.environ, **empty}) if empty else spawn.in_console(command)
    if agent_id != NO_PAUSE:
        from brindle.config import brindle_home
        from brindle.providers import brindle_invocation

        # Nobody's child, and not waited for: pausing closes the pane this runs in.
        try:
            with open(brindle_home() / "hooks.log", "ab") as log:
                _step(log, f"pane_run.cli_exited (status {code})")
                try:
                    started = spawn.orphan([*brindle_invocation(), "_ended", agent_id], output=log)
                except BaseException as e:
                    # Why the chat's session may be left open: nothing paused it.
                    _step(log, f"pane_run.ended_failed ({type(e).__name__}: {e})")
                    log.write(traceback.format_exc().encode())
                    log.flush()
                    raise
                _step(log, f"pane_run.ended_started (its starter exited {started})")
        except OSError as e:
            print(f"brindle: couldn't pause this session: {e.strerror}", file=sys.stderr)
    return code
