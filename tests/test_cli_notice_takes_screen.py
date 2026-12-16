"""The privacy notice before a command takes the screen over (bare `brindle`).

Such a command (tmux attaching, a live dashboard) would hide a notice the
moment it is written, so it shows it first and records it only once the
person presses Enter.
"""
from __future__ import annotations

import os

import pytest
from typer.testing import CliRunner

from brindle import active_ping, cli, login_shell_env, telemetry_region

PROMPT = "Press Enter to continue."


@pytest.fixture
def person(monkeypatch, tmp_path):
    """A person at a terminal (stdin, stdout and stderr), outside CI and any
    coding agent, in a region with no opt-in to give. Bare `brindle` records
    whether the notice was seen by the time it would take the screen."""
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
    seen_at_start = []
    monkeypatch.setattr(cli, "start", lambda **kwargs: seen_at_start.append(active_ping.status()["notice_seen"]))
    return seen_at_start


def _bare(stdin: str):
    result = CliRunner().invoke(cli.app, [], input=stdin)
    assert result.exit_code == 0, result.exception
    return result


@pytest.mark.parametrize("stdin, shown, recorded", [
    pytest.param("\n", True, True, id="enter"),
    # The input ended (Ctrl-D): goes on, shown again next time.
    pytest.param("", True, False, id="eof", marks=pytest.mark.variant(
        "readline returns '' at EOF instead of raising: it must not count as Enter")),
])
def test_bare_brindle_shows_the_notice_and_records_it_after_enter(person, stdin, shown, recorded):
    result = _bare(stdin)
    assert (active_ping.NOTICE in result.stderr, PROMPT in result.stderr) == (shown, shown)
    # Recorded (or not) before the screen was taken.
    assert person == [recorded]
    assert active_ping.status()["notice_seen"] is recorded


@pytest.mark.parametrize("setting", [
    pytest.param("no-tty", marks=pytest.mark.variant("stdin not a terminal must neither prompt nor read it")),
    pytest.param("agent", marks=pytest.mark.variant(
        "the screen path must keep the agent-terminal check, not only the plain command's")),
    pytest.param("ci", marks=pytest.mark.variant("the screen path must not prompt or wait in a CI job")),
])
def test_no_person_at_the_keyboard_is_never_shown_or_waited_for(person, monkeypatch, setting):
    if setting == "no-tty":
        monkeypatch.setattr(cli, "_stdin_is_terminal", lambda: False)
    else:
        monkeypatch.setenv(*{"agent": ("CLAUDECODE", "1"), "ci": ("CI", "true")}[setting])
    result = _bare("\n")
    assert active_ping.NOTICE not in result.stderr and PROMPT not in result.stderr
    assert person == [False]
    assert active_ping.status()["notice_seen"] is False


@pytest.mark.variant("the wait runs outside the lock: it must still check the notice is unseen first")
def test_a_notice_already_seen_asks_nothing(person):
    cli._active_ping_command()      # seen at a plain command
    assert active_ping.status()["notice_seen"] is True
    result = _bare("")
    assert active_ping.NOTICE not in result.stderr and PROMPT not in result.stderr
    assert person == [True]


def test_ctrl_c_at_the_prompt_goes_on_without_recording(person, monkeypatch):
    class Interrupted:
        def readline(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.sys, "stdin", Interrupted())
    assert cli._show_privacy_notice_and_wait(active_ping.NOTICE) is False
