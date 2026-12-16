"""The privacy notice before a command takes the screen over (bare `brindle`).

Such a command (tmux attaching, a live dashboard) would hide a notice the
moment it is written, so it shows it first and records it only once the
person presses Enter.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from brindle import active_ping, cli, login_shell_env, telemetry_region


@pytest.fixture
def person(monkeypatch, tmp_path):
    """A person at a terminal (stdin, stdout and stderr), outside CI and any
    coding agent, in a region with no opt-in to give. ``answer`` is what they
    type at the prompt (a callable runs as they read); ``reads`` holds, per
    read of the terminal, whether the notice was already on stderr; ``started``,
    per start of bare `brindle`, whether the notice was recorded by then."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRINDLE_NO_ACTIVE_PING", raising=False)
    for name in ("DO_NOT_TRACK", "BRINDLE_AIRGAP", "BRINDLE_SIDEBAR_ROOT", "BRINDLE_PROBE", *active_ping.CI_ENV):
        monkeypatch.delenv(name, raising=False)
    for name in [n for n in os.environ if n in active_ping.AGENT_ENV or n.startswith("CODEX_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(login_shell_env, "_opt_outs_read", True)
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: False)
    for check in ("_stdin_is_terminal", "_stdout_is_terminal", "_stderr_is_terminal"):
        monkeypatch.setattr(cli, check, lambda: True)
    monkeypatch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: None)
    it = SimpleNamespace(answer="\n", reads=[], started=[])

    def read():
        it.reads.append(active_ping.NOTICE.encode() in sys.stderr.buffer.getvalue())
        return it.answer() if callable(it.answer) else it.answer

    monkeypatch.setattr(cli, "_read_answer", read)
    monkeypatch.setattr(cli, "start", lambda **kwargs: it.started.append(active_ping.status()["notice_seen"]))
    return it


def _bare():
    result = CliRunner().invoke(cli.app, [])
    assert result.exit_code == 0, result.exception
    return result


@pytest.mark.parametrize("answer, recorded", [
    pytest.param("\n", True, id="enter", marks=pytest.mark.variant(
        "the main path: Enter records the notice before bare brindle takes the screen")),
    # The input ended (Ctrl-D, or Ctrl-C: _read_answer): goes on, shown again next time.
    pytest.param("", False, id="eof", marks=pytest.mark.variant(
        "readline returns '' at EOF instead of raising: it must not count as Enter")),
])
def test_bare_brindle_shows_the_notice_and_records_it_after_enter(person, answer, recorded):
    person.answer = answer
    _bare()
    assert person.reads == [True]               # read once, the notice written first
    assert person.started == [recorded]         # recorded (or not) before the screen was taken
    assert active_ping.status()["notice_seen"] is recorded


@pytest.mark.parametrize("setting", [
    pytest.param("no-tty", marks=pytest.mark.variant("redirected stdin must never be read: it would block")),
    pytest.param("agent", marks=pytest.mark.variant(
        "the screen path must keep the agent-terminal check, not only the plain command's")),
    pytest.param("ci", marks=pytest.mark.variant("the screen path must not prompt or wait in a CI job")),
    pytest.param("seen", marks=pytest.mark.variant(
        "the wait runs outside the lock: it must still check the notice is unseen first")),
])
def test_no_person_to_ask_is_never_shown_or_waited_for(person, monkeypatch, setting):
    if setting == "no-tty":
        monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: False)
    elif setting == "seen":
        cli._active_ping_command()      # seen at a plain command
        assert active_ping.status()["notice_seen"] is True
    else:
        monkeypatch.setenv(*{"agent": ("CLAUDECODE", "1"), "ci": ("CI", "true")}[setting])
    result = _bare()
    assert person.reads == []
    assert active_ping.NOTICE not in result.stderr
    assert person.started == [setting == "seen"]


@pytest.mark.parametrize("change", [
    pytest.param("opt_out", marks=pytest.mark.variant("switched off (DO_NOT_TRACK) while the person read the notice")),
    pytest.param("signin", marks=pytest.mark.variant("another sign-in stored while the person read the notice")),
    pytest.param("region", marks=pytest.mark.variant("the opt-in notice applies now, not the one shown")),
])
def test_a_change_while_the_person_reads_leaves_the_notice_unrecorded(person, monkeypatch, change):
    signin = SimpleNamespace(mark="signin-a")
    monkeypatch.setattr(active_ping, "_signin_mark", lambda: signin.mark)

    def changed_then_enter():
        if change == "signin":
            signin.mark = "signin-b"
        elif change == "opt_out":
            monkeypatch.setenv("DO_NOT_TRACK", "1")
        elif change == "region":
            monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
        return "\n"

    person.answer = changed_then_enter
    _bare()
    assert person.reads == [True]
    assert active_ping._notice_current(active_ping.config._read_json(active_ping._state_path())) is False


def test_ctrl_c_at_the_prompt_reads_as_no_answer(monkeypatch):
    class Interrupted:
        def readline(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(sys, "stdin", Interrupted())
    assert cli._read_answer() == ""
