"""The opt-in a command asks for with the privacy notice, where the region
requires one: a whole line, yes or no, asked only of a person at a terminal."""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from brindle import active_ping, cli, config, filelock, login_shell_env, telemetry_region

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
    """A person at a terminal in a region that requires the opt-in.
    ``answers`` are the lines they type at the question, the last one over and
    over ("" ends the input; a callable runs as they read); ``asked`` counts
    the reads."""
    monkeypatch.chdir(tmp_path)
    _persons_environment(monkeypatch)
    monkeypatch.setattr(login_shell_env, "_opt_outs_read", True)
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    for check in ("_stdin_is_terminal", "_stdout_is_terminal", "_stderr_is_terminal"):
        monkeypatch.setattr(cli, check, lambda: True)
    monkeypatch.setattr(cli, "_coding_agent_ancestor", lambda: None)
    monkeypatch.setattr(cli, "_drop_typeahead", lambda: True)
    if os.name == "posix":
        monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp())
    monkeypatch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: None)
    it = SimpleNamespace(answers=["y\n"], asked=0)

    def read():
        it.asked += 1
        answer = it.answers.pop(0) if len(it.answers) > 1 else it.answers[0]
        return answer() if callable(answer) else answer

    monkeypatch.setattr(cli, "_read_answer", read)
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


@pytest.mark.parametrize("lines, asked, answer", [
    pytest.param(["python main.py\n", "history\n", "\n", " YES \n"], 4, True, id="typing-then-yes",
                 marks=pytest.mark.variant("a y in ordinary typing, or Enter alone, was an answer")),
    pytest.param(["not now\n", "No\n"], 2, False, id="typing-then-no", marks=pytest.mark.variant(
        "a line that only starts with n was a refusal")),
    pytest.param(["ye\n", ""], 2, None, id="end-of-input", marks=pytest.mark.variant(
        "the end of the input was asked again for ever, or was an answer")),
    pytest.param(["y"], 1, None, id="unfinished", marks=pytest.mark.variant(
        "a y the input ended on, with no Enter, gave consent")),
])
def test_only_a_whole_line_that_says_so_is_an_answer(person, lines, asked, answer):
    person.answers = lines
    _command()
    assert (person.asked, _seen_and_granted()) == (asked, (answer is True, answer is True))
    assert config.active_ping_setting() is (answer is not False)


@pytest.mark.variant("a no was kept as a notice seen: the count went on by itself in another region or policy version")
def test_a_refusal_holds_whatever_the_region_or_policy_until_turned_on(person, monkeypatch):
    person.answers = ["n\n"]
    assert active_ping.NOTICE in _command()
    assert active_ping.POLICY_URL not in _command()
    for required in (False, True):
        monkeypatch.setattr(telemetry_region, "consent_required", lambda: required)
        monkeypatch.setattr(active_ping, "POLICY_VERSION", NEWER)
        assert active_ping.POLICY_URL not in _command()
        assert active_ping.enabled() is False
    assert person.asked == 1

    _command("privacy", "on")
    assert active_ping.enabled() is True


@pytest.mark.parametrize("required", [
    pytest.param(True, marks=pytest.mark.variant("another install that must ask took this one's no as its notice seen")),
    pytest.param(False, marks=pytest.mark.variant("another install counted, with no notice of its own, after a no here")),
])
def test_a_refusal_is_not_told_to_the_persons_other_installs(person, monkeypatch, tmp_path, required):
    monkeypatch.setattr(active_ping, "_current_account", lambda state: "ann")
    person.answers = ["n\n"]
    _command()
    _command()      # one that would share a notice seen here with the person's record
    assert active_ping.ACCOUNT_SYNC not in _state()

    (tmp_path / "other").mkdir()
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "other"))
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: required)
    assert active_ping.NOTICE in _command()
    assert person.asked == (2 if required else 1)


@pytest.mark.parametrize("where, yes", [
    pytest.param("os-user", True, marks=pytest.mark.variant(
        "an older version seen on another install of this OS user was shown as a first notice, or kept this install from asking")),
    pytest.param("account", False, marks=pytest.mark.variant(
        "an older version the signed-in account saw on another machine was shown as a first notice, or kept this install from asking")),
])
def test_an_older_policy_seen_on_another_install_counts_as_changed(person, monkeypatch, where, yes):
    if where == "account":
        monkeypatch.setattr(active_ping, "_current_account", lambda state: "ann")
    active_ping._note_person_seen(OLDER, account="ann" if where == "account" else None)
    person.answers = ["y\n" if yes else "n\n"]
    assert active_ping.NOTICE_CHANGED in _command()
    assert (person.asked, config.active_ping_setting(), active_ping.consented()) == (1, yes, yes)
    assert _state().get("notice_seen") == (active_ping.POLICY_VERSION if yes else None)


@pytest.mark.variant("a person who opted in already was asked again, or left without the changed policy's notice")
def test_after_the_opt_in_a_changed_policy_is_shown_without_the_question(person, monkeypatch):
    _command()
    monkeypatch.setattr(active_ping, "POLICY_VERSION", NEWER)
    assert active_ping.NOTICE_CHANGED in _command()
    assert person.asked == 1
    assert _seen_and_granted() == (True, True)


@pytest.mark.variant("bare brindle took Enter as its notice seen in an opt-in region, or asked after its start")
def test_a_command_that_takes_the_screen_asks_before_it_starts(person, monkeypatch):
    person.answers = ["\n", "y\n"]
    started = []
    monkeypatch.setattr(cli, "start", lambda **kwargs: started.append(_seen_and_granted()))
    assert CliRunner().invoke(cli.app, []).exit_code == 0
    assert (person.asked, started) == (2, [(True, True)])


@pytest.mark.parametrize("setting", [
    pytest.param("ci", marks=pytest.mark.variant("a CI job's log can be a terminal")),
    pytest.param("agent", marks=pytest.mark.variant("a coding agent's marker in the environment")),
    pytest.param("wrapper", marks=pytest.mark.variant("a terminal wrapper that says TERM=dumb")),
    pytest.param("ancestor", marks=pytest.mark.variant(
        "an agent with no marker, which `brindle privacy on` refuses, could answer y")),
    pytest.param("stdin", marks=pytest.mark.variant("piped stdin has nobody to answer")),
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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal job control")
@pytest.mark.variant("a background job's line, in a region with no opt-in, was recorded as seen by the person")
def test_a_background_job_records_no_notice_for_the_person(person, monkeypatch):
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: False)
    with monkeypatch.context() as background:
        background.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp() + 1)
        assert active_ping.POLICY_URL not in _command()
    assert _seen_and_granted() == (False, False)
    with monkeypatch.context() as piped:        # a foreground job whose stdin is a pipe still shows it
        piped.setattr(cli, "_stdin_is_terminal", lambda: False)
        assert active_ping.NOTICE in _command()
    assert _seen_and_granted() == (True, False)


@pytest.mark.parametrize("change", [
    pytest.param("environment", marks=pytest.mark.variant("DO_NOT_TRACK seen while the question was up")),
    pytest.param("switch", marks=pytest.mark.variant("a no in another terminal was overridden by a later y")),
    pytest.param("signin", marks=pytest.mark.variant("another account signed in while the question was up")),
    pytest.param("region", marks=pytest.mark.variant("the region needs no opt-in now: the question no longer applies")),
    pytest.param("seen", marks=pytest.mark.variant("the app's notice was seen, and not accepted, meanwhile")),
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
        return "y\n"

    person.answers = [changed_then_yes]
    assert "brindle privacy on" in _command()       # it says the yes wasn't kept
    assert (person.asked, _seen_and_granted()) == (1, (change == "seen", False))
    assert config.user_settings().get("active_ping") is not True


@pytest.mark.variant("a no after `brindle privacy on` in another terminal, the question still up, left the consent given")
def test_a_no_withdraws_a_yes_given_in_another_terminal_meanwhile(person):
    def yes_elsewhere_then_no():
        _command("privacy", "on")
        assert active_ping.enabled() is True
        return "n\n"

    person.answers = [yes_elsewhere_then_no]
    _command()
    assert person.asked == 1
    assert "consent" not in _state()
    assert (active_ping.enabled(), config.active_ping_setting()) == (False, False)


@pytest.mark.variant("y cleared an opt-out made after its last check, as an explicit `brindle privacy on` would")
def test_an_opt_out_made_as_the_yes_is_recorded_stands(person, monkeypatch, tmp_path):
    acknowledge = active_ping._acknowledge

    def opted_out_meanwhile(state):
        config.mark_opted_out("active_ping")
        acknowledge(state)

    monkeypatch.setattr(active_ping, "_acknowledge", opted_out_meanwhile)
    _command()
    assert person.asked == 1
    assert config.active_ping_setting() is False
    assert _state()["notice_seen"] == active_ping.POLICY_VERSION
    assert active_ping.CONSENT_NOTICE not in _state()
    assert active_ping._person()["policy_version"] == active_ping.POLICY_VERSION
    assert not active_ping._person_answered()

    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("BRINDLE_HOME", str(other))
    monkeypatch.setattr(active_ping, "_acknowledge", acknowledge)
    _command()
    assert person.asked == 2
    assert active_ping.enabled() is True


@pytest.mark.parametrize("answer, let_go", [
    pytest.param("y\n", True, id="yes-lock-let-go", marks=pytest.mark.variant(
        "a yes was dropped because another brindle held the state for a moment")),
    pytest.param("y\n", False, id="yes-lock-kept", marks=pytest.mark.variant("a yes that couldn't be kept was dropped unsaid")),
    pytest.param("n\n", False, id="no-lock-kept", marks=pytest.mark.variant("a no was dropped because the state was held")),
])
def test_an_answer_given_while_another_brindle_holds_the_state(person, monkeypatch, answer, let_go):
    held = []
    waiting = filelock.acquire_within

    def answered_while_held():
        path = active_ping._state_path().with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        held.append(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        filelock.acquire(held[0])
        return answer

    def waited_for(fd, seconds):
        # The deadline passes at once, or the holder lets go while this one waits.
        if let_go and held:
            os.close(held.pop())
        return waiting(fd, seconds if let_go else 0)

    monkeypatch.setattr(filelock, "acquire_within", waited_for)
    person.answers = [answered_while_held]
    said = _command()
    for fd in held:
        os.close(fd)
    assert ("brindle privacy on" in said) is (answer == "y\n" and not let_go)
    assert active_ping.enabled() is let_go
    assert config.active_ping_setting() is (answer == "y\n")


@pytest.mark.variant("a no held the command up behind a forget request being sent, or sent one itself")
def test_a_no_leaves_the_forget_requests_to_the_background_helper(person, monkeypatch):
    base, old, current = "https://pro.example", "a" * 32, "b" * 32
    config.brindle_home().mkdir(parents=True, exist_ok=True)
    config._replace_json(active_ping._state_path(), {
        "install": current, active_ping.SENT_TO: {"install": current, "bases": [base]},
        active_ping.FORGET_PENDING: [{"install": old, "base": base}]})
    launched, waits = [], []
    monkeypatch.setattr(cli, "_launch_active_ping", lambda owned, **kwargs: launched.append(_state()))
    acquire, within = filelock.acquire, filelock.acquire_within

    def acquired(fd, *, blocking=True, **kwargs):
        try:
            acquire(fd, blocking=False, **kwargs)
        except BlockingIOError:
            if blocking:        # it would wait for as long as the lock is held
                waits.append(float("inf"))
            raise

    def acquired_within(fd, seconds):
        waits.append(seconds)
        return within(fd, seconds)

    # Another brindle is sending a forget request.
    sending = os.open(active_ping._forget_dispatch_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    acquire(sending)
    monkeypatch.setattr(filelock, "acquire", acquired)
    monkeypatch.setattr(filelock, "acquire_within", acquired_within)
    person.answers = ["n\n"]
    try:
        _command()
    finally:
        os.close(sending)
    assert max(waits) <= active_ping.LOCK_WAIT
    assert config.active_ping_setting() is False
    [state] = launched
    assert [entry["install"] for entry in active_ping._pending_forgets(state)] == [old, current]


@pytest.mark.parametrize("failing", [
    pytest.param("state",marks=pytest.mark.variant("the notice was shared as seen though the state wasn't written")),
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
        return "y\n"

    if failing == "app":
        yes_as_the_disk_fills()
        with pytest.raises(OSError):
            active_ping.update(notice_seen=True, enabled=True, caller_checked=True)
    else:
        person.answers = [yes_as_the_disk_fills]
        assert "brindle privacy on" in _command()
    assert _seen_and_granted() == (False, False)

    monkeypatch.setattr(config, "_replace_json", replace)
    person.answers, asked = ["y\n"], person.asked
    _command()
    assert (person.asked, _seen_and_granted()) == (asked + 1, (True, True))


# Runs one command as a terminal's foreground job, and reports the terminal's mode before and after it.
IN_A_TERMINAL = """
import faulthandler, fcntl, json, signal, sys, termios
from pathlib import Path
faulthandler.dump_traceback_later(45, file=open(sys.argv[3], "w"))     # where it is, should the test give up on it
# As a person's shell starts it: tests run from a script's background job inherit an ignored Ctrl-C.
signal.signal(signal.SIGINT, signal.default_int_handler)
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
Path(sys.argv[2]).write_text(json.dumps({"code": code, "same_mode": termios.tcgetattr(0) == before}))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="a pty: Windows has none")
@pytest.mark.slow("starts the real command in a terminal: under a second, but waits up to a minute on a loaded machine")
@pytest.mark.parametrize("typed, code, granted, on", [
    pytest.param([b"y\r"], 0, True, True, id="y", marks=pytest.mark.variant(
        "a no typed before the question was up was taken as its answer")),
    pytest.param([b"\r", b"python main.py\r", b"n\r"], 0, False, False, id="enter-typing-n", marks=pytest.mark.variant(
        "Enter alone or a y inside a command line was an answer, or the question wasn't asked again")),
    pytest.param([b"\x04"], 0, False, True, id="ctrl-d", marks=pytest.mark.variant(
        "the end of the input stopped the command, or was an answer")),
    pytest.param([b"y\x04"], 0, False, True, id="y-ctrl-d", marks=pytest.mark.variant(
        "a line ended by one Ctrl-D was waited on until another key, or its y gave consent")),
    pytest.param([b"\x03"], 130, False, True, id="ctrl-c", marks=pytest.mark.variant(
        "Ctrl-C went on with the command, or recorded an answer")),
])
def test_a_line_answers_in_a_real_terminal(monkeypatch, tmp_path, typed, code, granted, on):
    import pty

    _persons_environment(monkeypatch)
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    report, stack = tmp_path / "report.json", tmp_path / "stack"
    master, slave = pty.openpty()
    # Typed before the question: the opposite of an answer that would hide it, dropped.
    os.write(master, b"n\r" if granted else b"y\r")
    child = subprocess.Popen([sys.executable, "-c", IN_A_TERMINAL, str(tmp_path / "user-home"), str(report),
                              str(stack)], stdin=slave, stdout=slave, stderr=slave, cwd=tmp_path,
                             start_new_session=True)
    os.close(slave)
    question = active_ping.OPT_IN_QUESTION.encode()
    screen, asked, give_up = b"", 0, time.monotonic() + 60
    try:
        while True:
            left = give_up - time.monotonic()
            if left <= 0 or not select.select([master], [], [], left)[0]:
                where = stack.read_text() if stack.exists() else ""
                pytest.fail(f"not over after a minute: {screen!r}\n{where or 'no stack: it had barely started'}")
            try:
                read = os.read(master, 4096)
            except OSError:     # Linux: the child closed the terminal
                break
            if not read:
                break
            screen += read
            while asked < min(screen.count(question), len(typed)):
                os.write(master, typed[asked])
                asked += 1
        assert report.exists(), screen
    finally:
        child.kill()
        child.wait()
        os.close(master)
    assert json.loads(report.read_text()) == {"code": code, "same_mode": True}
    assert screen.count(question) == len(typed)
    assert _seen_and_granted() == (granted, granted)
    assert config.active_ping_setting() is on
    assert (b"brindle 0" in screen) is (code == 0)      # the command went on, or was aborted


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.variant("a Ctrl-C that landed just before the read slept did nothing until another key came")
def test_ctrl_c_is_noticed_though_it_does_not_interrupt_the_read(monkeypatch):
    # The signal is handled in another thread, once this one has let go of the
    # interpreter in a system call: as when it lands just before the read, no
    # call here is interrupted by it.
    keyboard, typing = os.pipe()
    reading, done, enter_needed = threading.Lock(), threading.Event(), []

    def press_ctrl_c():
        with reading:
            signal.pthread_kill(threading.get_ident(), signal.SIGINT)  # posix-only: skipped on Windows
        if not done.wait(5):
            enter_needed.append(True)
            os.write(typing, b"\n")

    handler, interval = signal.signal(signal.SIGINT, signal.default_int_handler), sys.getswitchinterval()
    sys.setswitchinterval(1000)     # the other thread runs only while this one is in a system call
    presser = threading.Thread(target=press_ctrl_c)
    try:
        with open(keyboard, encoding="utf-8") as stdin, monkeypatch.context() as terminal:
            terminal.setattr(sys, "stdin", stdin)
            reading.acquire()
            presser.start()
            with pytest.raises(KeyboardInterrupt):
                reading.release()
                cli._read_answer()
            done.set()
            presser.join()
    finally:
        sys.setswitchinterval(interval)
        signal.signal(signal.SIGINT, handler)
        os.close(typing)
    assert not enter_needed


def test_typeahead_is_dropped_in_a_windows_console(monkeypatch):
    typed = list("y\r")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(kbhit=lambda: bool(typed),
                                                               getwch=lambda: typed.pop(0)))
    assert cli._drop_typeahead() is True
    assert typed == []
