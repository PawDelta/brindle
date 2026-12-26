"""The launch gate (tmux.gated, open_gate) on a real tmux server: a lock the pane waits on, so opening it
again, before or after the pane waits, never leaves the pane held (a ``wait-for -S`` signal sent twice
with no waiter cancels itself, which is why an interrupted launch is finished by opening the gate again)."""

from __future__ import annotations

import shlex
import sys

import pytest

from brindle import tmux


@pytest.mark.variant("An interrupted launch's gate is opened again before its pane waits: the pane must still run")
@pytest.mark.skipif(sys.platform == "win32", reason="the gate is a tmux channel lock; psmux's is a file")
def test_a_gate_opened_twice_before_its_pane_waits_still_lets_it_through(tmp_path):
    tmux.ensure_session("gate", str(tmp_path), {})
    ran = tmp_path / "ran"
    done = shlex.join([*tmux._base(), "wait-for", "-S", "gate-done"])
    command, channel = tmux.gated(["/bin/sh", "-c", f"echo ran > {shlex.quote(str(ran))}; {done}"])
    tmux.open_gate(channel)
    tmux.open_gate(channel, again=True)        # the channel is gone already: not a failure when repeating
    with pytest.raises(tmux.TmuxError):        # but opening a gate that never was is
        tmux.open_gate(channel)
    tmux.new_window("gate", "w", str(tmp_path), command, {})
    tmux._tmux("wait-for", "gate-done")
    assert ran.read_text() == "ran\n"
