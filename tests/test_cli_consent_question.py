"""The opt-in a command asks for with the privacy notice, where the region
requires one: one key press, y or n, asked only of a person at a terminal."""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from brindle import active_ping, cli, config, keypress, login_shell_env, telemetry_region

OLDER = "2026-01-01"
NEWER = "2027-01-15"


def _persons_environment(monkeypatch):
    """Outside CI and any coding agent, with no opt-out."""
    for name in ("BRINDLE_NO_ACTIVE_PING", "DO_NOT_TRACK", "BRINDLE_AIRGAP", "BRINDLE_SIDEBAR_ROOT", "BRINDLE_PROBE",
                 *active_ping.CI_ENV, *active_ping.AGENT_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")


@pytest.fixture
def person(monkeypatch, tmp_path):
    """A person at a terminal in a region that requires the opt-in. ``answer``
    is their key at the question (True y, False n, None the input ended; a
    callable runs as they read); ``asked`` counts the questions."""
    monkeypatch.chdir(tmp_path)
    _persons_environment(monkeypatch)
    monkeypatch.setattr(login_shell_env, "_opt_outs_read", True)
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    for check in ("_stdin_is_terminal", "_stdout_is_terminal", "_stderr_is_terminal"):
        monkeypatch.setattr(cli, check, lambda: True)
    monkeypatch.setattr(cli, "_coding_agent_ancestor", lambda: None)
    if os.name == "posix":
        monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp())
    monkeypatch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: None)
    it = SimpleNamespace(answer=True, asked=0)

    def yes_no(ask):
        ask()
        it.asked += 1
        return it.answer() if callable(it.answer) else it.answer

    monkeypatch.setattr(keypress, "yes_no", yes_no)
    return it


def _command(*args):
    """A command that doesn't take the screen; what it wrote to stderr."""
    result = CliRunner().invoke(cli.app, args or ("--version",))
    assert result.exit_code == 0, result.exception
    return result.stderr


def _state():
    return config._read_json(active_ping._state_path())


def _seen_and_granted():
    return active_ping._notice_current(_state()), _state().get("consent") == "granted"


@pytest.mark.variant("y left the count off, turned the usage counts on too, or sent steps kept from before the opt-in")
def test_yes_grants_what_privacy_on_grants_and_nothing_more(person, monkeypatch, tmp_path):
    def given(home, *args):
        (tmp_path / home).mkdir()
        monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / home))
        # A first-use step kept from before the opt-in: dropped, never sent.
        config._replace_json(active_ping._state_path(), {"funnel": {"opened": {"day": None, "sent": False}}})
        _command(*args)
        status, state = active_ping.status(), _state()
        return (config.user_settings(), status["enabled"], status["usage_stats"], state["consent"],
                state["consent_at"], active_ping._unsent_steps(state))

    asked = given("asked")
    assert (person.asked, _seen_and_granted()) == (1, (True, True))
    assert asked[1:3] == (True, False)      # the count is on, the usage counts still need their own opt-in
    assert given("switched", "privacy", "on") == asked


@pytest.mark.variant("n gave the opt-in, was asked again by the next command, or silenced the next policy version")
def test_no_is_asked_again_only_for_a_new_policy_version(person, monkeypatch):
    person.answer = False
    assert active_ping.NOTICE in _command()
    assert _seen_and_granted() == (True, False)
    assert active_ping.POLICY_URL not in _command()
    assert person.asked == 1

    monkeypatch.setattr(active_ping, "POLICY_VERSION", NEWER)
    assert active_ping.NOTICE_CHANGED in _command()
    assert person.asked == 2


@pytest.mark.parametrize("where", [
    pytest.param("os-user", marks=pytest.mark.variant(
        "an older version seen on another install of this OS user was shown as a first notice")),
    pytest.param("account", marks=pytest.mark.variant(
        "an older version the signed-in account saw on another machine was shown as a first notice")),
])
def test_an_older_policy_seen_on_another_install_counts_as_changed(person, monkeypatch, where):
    if where == "account":
        monkeypatch.setattr(active_ping, "_current_account", lambda state: "ann")
    active_ping._note_person_seen(OLDER, account="ann" if where == "account" else None)
    assert active_ping.NOTICE_CHANGED in _command()


@pytest.mark.variant("a person who opted in already was asked again, or left without the changed policy's notice")
def test_after_the_opt_in_a_changed_policy_is_shown_without_the_question(person, monkeypatch):
    _command()
    monkeypatch.setattr(active_ping, "POLICY_VERSION", NEWER)
    assert active_ping.NOTICE_CHANGED in _command()
    assert person.asked == 1
    assert _seen_and_granted() == (True, True)


@pytest.mark.variant("bare brindle waited for Enter in an opt-in region instead of asking, or asked after its start")
def test_a_command_that_takes_the_screen_asks_before_it_starts(person, monkeypatch):
    monkeypatch.setattr(cli, "_read_answer", lambda: pytest.fail("waited for Enter"))
    started = []
    monkeypatch.setattr(cli, "start", lambda **kwargs: started.append(_seen_and_granted()))
    assert CliRunner().invoke(cli.app, []).exit_code == 0
    assert (person.asked, started) == (1, [(True, True)])


@pytest.mark.parametrize("setting", [
    pytest.param("ci", marks=pytest.mark.variant("a CI job's log can be a terminal")),
    pytest.param("agent", marks=pytest.mark.variant("a coding agent's marker in the environment")),
    pytest.param("wrapper", marks=pytest.mark.variant("a terminal wrapper that says TERM=dumb")),
    pytest.param("ancestor", marks=pytest.mark.variant(
        "an agent with no marker, which `brindle privacy on` refuses, could press y")),
    pytest.param("stdin", marks=pytest.mark.variant("piped stdin has no key to press")),
    pytest.param("stdout", marks=pytest.mark.variant("a pager or a script reads the output")),
    pytest.param("stderr", marks=pytest.mark.variant("the question would go to a file")),
    pytest.param("background", marks=[
        pytest.mark.variant("a background job reading the terminal is stopped"),
        pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")]),
])
def test_with_nobody_to_ask_nothing_is_recorded_and_the_person_is_asked_later(person, monkeypatch, setting):
    with monkeypatch.context() as here:
        if setting in ("ci", "agent", "wrapper"):
            here.setenv(*{"ci": ("CI", "true"), "agent": ("CLAUDECODE", "1"), "wrapper": ("TERM", "dumb")}[setting])
        elif setting == "ancestor":
            here.setattr(cli, "_coding_agent_ancestor", lambda: "it runs under a coding agent")
        elif setting == "background":
            here.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp() + 1)  # posix-only: this row is skipped on Windows
        else:
            here.setattr(cli, f"_{setting}_is_terminal", lambda: False)
        assert active_ping.POLICY_URL not in _command()
    assert (person.asked, _seen_and_granted()) == (0, (False, False))
    _command()
    assert (person.asked, _seen_and_granted()) == (1, (True, True))


@pytest.mark.parametrize("change", [
    pytest.param("environment", marks=pytest.mark.variant("DO_NOT_TRACK seen while the question was up")),
    pytest.param("switch", marks=pytest.mark.variant("`brindle privacy off` run while the question was up")),
    pytest.param("signin", marks=pytest.mark.variant("another account signed in while the question was up")),
    pytest.param("region", marks=pytest.mark.variant("the region needs no opt-in now: the question no longer applies")),
    pytest.param("answered", marks=pytest.mark.variant("n pressed in another terminal was overridden by a later y")),
])
def test_a_yes_counts_only_while_what_was_shown_still_holds(person, monkeypatch, change):
    signin = SimpleNamespace(mark="signin-a")
    monkeypatch.setattr(active_ping, "_signin_mark", lambda: signin.mark)

    def changed_then_yes():
        if change == "environment":
            monkeypatch.setenv("DO_NOT_TRACK", "1")
        elif change == "switch":
            active_ping.update(enabled=False)
        elif change == "signin":
            signin.mark = "signin-b"
        elif change == "region":
            monkeypatch.setattr(telemetry_region, "consent_required", lambda: False)
        else:
            active_ping.update(notice_seen=True)
        return True

    person.answer = changed_then_yes
    _command()
    assert (person.asked, _seen_and_granted()) == (1, (change == "answered", False))
    assert config.user_settings().get("active_ping") is not True


@pytest.mark.variant("y cleared an opt-out made after its last check, as an explicit `brindle privacy on` would")
def test_an_opt_out_made_as_the_yes_is_recorded_stands(person, monkeypatch):
    acknowledge = active_ping._acknowledge

    def opted_out_meanwhile(state):
        config.mark_opted_out("active_ping")
        acknowledge(state)

    monkeypatch.setattr(active_ping, "_acknowledge", opted_out_meanwhile)
    _command()
    assert person.asked == 1
    assert config.active_ping_setting() is False


@pytest.mark.parametrize("failing", [
    pytest.param("state", marks=pytest.mark.variant("the notice was shared as seen though the state wasn't written")),
    pytest.param("settings", marks=pytest.mark.variant("... though the switch wasn't written")),
    pytest.param("app", marks=pytest.mark.variant("... by the app's turn-on, whose state wasn't written")),
])
def test_an_answer_that_could_not_be_saved_is_asked_for_again(person, monkeypatch, failing):
    replace = config._replace_json
    unwritable = config.user_config_path() if failing == "settings" else active_ping._state_path()

    def full_disk(path, data):
        if path == unwritable:
            raise OSError("no space left")
        replace(path, data)

    def yes_as_the_disk_fills():
        monkeypatch.setattr(config, "_replace_json", full_disk)
        return True

    if failing == "app":
        yes_as_the_disk_fills()
        with pytest.raises(OSError):
            active_ping.update(notice_seen=True, enabled=True, caller_checked=True)
    else:
        person.answer = yes_as_the_disk_fills
        _command()
    assert _seen_and_granted() == (False, False)

    monkeypatch.setattr(config, "_replace_json", replace)
    person.answer, asked = True, person.asked
    _command()
    assert (person.asked, _seen_and_granted()) == (asked + 1, (True, True))


@pytest.fixture
def terminal():  # posix-only: only tests skipped on Windows use it
    """This process's stdin is a real terminal; yields the end a person types into."""
    import pty

    master, slave = pty.openpty()
    stdin = os.dup(0)
    os.dup2(slave, 0)
    os.close(slave)
    yield master
    os.dup2(stdin, 0)
    os.close(stdin)
    os.close(master)


@pytest.mark.skipif(sys.platform == "win32", reason="a pty: Windows has none")
@pytest.mark.parametrize("reads, answer", [
    pytest.param([b"\x1bO", b"y", b"n"], False, id="keypad-y", marks=pytest.mark.variant(
        "a keypad key whose last byte came in a read of its own gave consent")),
    pytest.param([b"\x1b", b"[", b"1;2", b"n", b"y"], True, id="csi-n", marks=pytest.mark.variant(
        "a sequence split at every byte counted as no")),
    pytest.param([b"\x1b[200~yes y", b"\x1b[A y\x1b[20", b"1~", b"n"], False, id="paste", marks=pytest.mark.variant(
        "a y in pasted text gave consent")),
    pytest.param([b"\x1bP>|kitty", b"y\x1b", b"\\", b"n"], False, id="reply", marks=pytest.mark.variant(
        "the terminal's own late reply, naming itself, gave consent")),
    pytest.param([b"\x1b", b"y", b"y"], True, id="escape-then-y", marks=pytest.mark.variant(
        "a y that may be a split Alt-y gave consent, or the y pressed after it didn't")),
    pytest.param([b"\x1b", b"n"], False, id="split-alt-n", marks=pytest.mark.variant(
        "an n after Escape, or a split Alt-n, was ignored as a y there is")),
    pytest.param([b"\x1b", b"\x04"], None, id="escape-then-ctrl-d", marks=pytest.mark.variant(
        "Escape swallowed the end of the input after it")),
    pytest.param([b"\x1by", b"n"], False, id="alt-y", marks=pytest.mark.variant("Alt-y gave consent")),
])
def test_only_a_key_of_its_own_answers_however_the_input_is_split(monkeypatch, terminal, reads, answer):
    read = os.read

    def next_read(fd, size):
        os.write(terminal, reads.pop(0))    # out of input: fails, never waits
        return read(fd, size)

    monkeypatch.setattr(os, "read", next_read)
    assert keypress.yes_no(lambda: None) is answer
    assert reads == []


@pytest.mark.skipif(sys.platform == "win32", reason="a pty: Windows has none")
@pytest.mark.variant("Ctrl-C came as a signal, lost until the next key when it landed just before the read")
def test_ctrl_c_is_read_as_a_key_even_inside_a_sequence(terminal):
    with pytest.raises(KeyboardInterrupt):
        keypress.yes_no(lambda: os.write(terminal, b"\x1b[\x03y"))


@pytest.mark.skipif(sys.platform == "win32", reason="a pty: Windows has none")
@pytest.mark.variant("an error while the question was up left the terminal without echo")
def test_an_error_at_the_question_restores_the_terminal(terminal):
    import termios

    before = termios.tcgetattr(0)

    def broken_question():
        assert termios.tcgetattr(0) != before     # one key at a time by now
        raise RuntimeError("stderr is gone")

    with pytest.raises(RuntimeError):
        keypress.yes_no(broken_question)
    assert termios.tcgetattr(0) == before


# Runs one command as a terminal's foreground job, and reports the terminal's mode before and after it.
IN_A_TERMINAL = """
import fcntl, json, sys, termios
from pathlib import Path
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from brindle import cli, telemetry_region
from brindle.pro import auth
auth._user_home = lambda: Path(sys.argv[1])
telemetry_region.consent_required = lambda: True
cli._coding_agent_ancestor = lambda: None
cli._launch_active_ping = lambda owned, **kwargs: None
before, code = termios.tcgetattr(0), None
try:
    cli.app(["--version"])
except SystemExit as e:
    code = e.code
Path(sys.argv[2]).write_text(json.dumps({"code": code, "restored": termios.tcgetattr(0) == before}))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="a pty: Windows has none")
@pytest.mark.parametrize("keys, code, recorded", [
    pytest.param(b"y", 0, (True, True), id="y", marks=pytest.mark.variant(
        "y waited for Enter, or an n typed before the question answered it")),
    pytest.param(b"n", 0, (True, False), id="n", marks=pytest.mark.variant("n was taken as an answer to ask again")),
    pytest.param(b"\rn", 0, (True, False), id="enter-n", marks=pytest.mark.variant("Enter counted as yes")),
    pytest.param(b"\r\x1bOn\x1b[AqY", 0, (True, True), id="other-keys-Y", marks=pytest.mark.variant(
        "Enter, or the keypad key that sends ESC O n, counted as no")),
    pytest.param(b"\x04", 0, (False, False), id="ctrl-d", marks=pytest.mark.variant(
        "Ctrl-D, a plain key in this mode, was ignored instead of ending the input")),
    pytest.param(b"\x03", 130, (False, False), id="ctrl-c", marks=pytest.mark.variant(
        "Ctrl-C left the terminal without echo, or recorded the notice")),
])
def test_one_key_answers_in_a_real_terminal_and_its_mode_is_restored(monkeypatch, tmp_path, keys, code, recorded):
    import pty

    _persons_environment(monkeypatch)
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    report = tmp_path / "report.json"
    master, slave = pty.openpty()
    # Typed before the question: the opposite of an answer that would hide it, dropped.
    os.write(master, b"n" if recorded[1] else b"y")
    child = subprocess.Popen([sys.executable, "-c", IN_A_TERMINAL, str(tmp_path / "user-home"), str(report)],
                             stdin=slave, stdout=slave, stderr=slave, cwd=tmp_path, start_new_session=True)
    os.close(slave)
    screen = b""
    try:
        while select.select([master], [], [], 9)[0]:
            try:
                read = os.read(master, 4096)
            except OSError:     # Linux: the child closed the terminal
                break
            if not read:
                break
            if b"(y/n)" not in screen and b"(y/n)" in screen + read:
                os.write(master, keys)
            screen += read
        assert report.exists(), screen
    finally:
        child.kill()
        child.wait()
        os.close(master)
    assert json.loads(report.read_text()) == {"code": code, "restored": True}
    assert _seen_and_granted() == recorded
    assert (b"brindle 0" in screen) is (code == 0)      # the command went on, or was aborted


@pytest.mark.parametrize("keys, answer", [
    # Typed before the question; then an F-key whose code is "n", an arrow, Enter and Y.
    ("n|\x00n\xe0H\rY", True),
    pytest.param("|\x1a", None, id="ctrl-z", marks=pytest.mark.variant("Ctrl-Z ends a Windows console's input")),
    pytest.param("|\x03", KeyboardInterrupt, id="ctrl-c", marks=pytest.mark.variant(
        "Ctrl-C reaches getwch as a key, and was ignored")),
])
def test_one_key_answers_in_a_windows_console(monkeypatch, keys, answer):
    before, after = keys.split("|")
    typed = list(before)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(kbhit=lambda: bool(typed),
                                                               getwch=lambda: typed.pop(0)))
    if answer is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            keypress._yes_no_windows(lambda: typed.extend(after))
    else:
        assert keypress._yes_no_windows(lambda: typed.extend(after)) is answer
