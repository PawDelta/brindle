"""An agent's CLI in its pane on native Windows, which has neither the /bin/sh
that pauses a chat once its CLI exits (agents._pause_when_done) nor the ``env
-u`` that keeps the launcher's inbox from it (inbox.without_launcher_inbox).
``brindle _run-agent <agent id, or "-"> -- <command>`` does both."""

from __future__ import annotations

import os
import sys

NO_PAUSE = "-"


def argv(agent_id: str | None, command: list[str]) -> list[str]:
    """``command`` as a pane runs it; ``agent_id``: the chat to pause when it exits."""
    from brindle.providers import brindle_invocation

    return [*brindle_invocation(), "_run-agent", agent_id or NO_PAUSE, "--", *command]


def main(agent_id: str, command: list[str]) -> int:
    from brindle import inbox, spawn

    for name in (inbox.SOCKET_VAR, inbox.TOKEN_VAR):
        os.environ.pop(name, None)
    code = spawn.in_console(command)
    from brindle.providers import remove_task_files

    remove_task_files(command)   # the session has ended: a task too long for its command line goes
    if agent_id != NO_PAUSE:
        from brindle.config import brindle_home
        from brindle.providers import brindle_invocation

        # Nobody's child, and not waited for: pausing closes the pane this runs in.
        try:
            with open(brindle_home() / "hooks.log", "ab") as log:
                spawn.orphan([*brindle_invocation(), "_ended", agent_id], output=log)
        except OSError as e:
            print(f"brindle: couldn't pause this session: {e.strerror}", file=sys.stderr)
    return code
