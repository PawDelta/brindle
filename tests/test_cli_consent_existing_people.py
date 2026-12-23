"""People who saw the privacy notice before commands asked for the opt-in: where
the region requires one, the next command asks them, once."""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from typer.testing import CliRunner

from brindle import active_ping, cli, config, telemetry_region
from test_cli_consent_question import NEWER, _command, _state, person  # noqa: F401 - person is a fixture


def _saw_the_notice(monkeypatch, where="install"):
    """The records a release without the question left: on this install (and so
    for the OS user), on another install of the OS user, or the account's."""
    seen = {"policy_version": active_ping.POLICY_VERSION}
    if where == "account":
        monkeypatch.setattr(active_ping, "_current_account", lambda state: "ann")
        seen = {"accounts": {"ann": active_ping.POLICY_VERSION}}
    _write(active_ping._person_path(), seen)
    if where == "install":
        _write(active_ping._state_path(), {"notice_seen": active_ping.POLICY_VERSION, "notice_kind": "opt_in",
                                           "notice_seen_at": 1.0})


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    config._replace_json(path, data)


def _another_install(monkeypatch, tmp_path):
    (tmp_path / "other").mkdir()
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "other"))


@pytest.mark.parametrize("where", [
    pytest.param("install", marks=pytest.mark.variant("a notice seen here before the question was taken as its answer")),
    pytest.param("os-user", marks=pytest.mark.variant("... one seen on another install of this OS user")),
    pytest.param("account", marks=pytest.mark.variant("... one the signed-in account saw on another machine")),
])
def test_a_yes_is_asked_for_once_on_all_of_the_persons_installs(person, monkeypatch, tmp_path, where):  # noqa: F811
    _saw_the_notice(monkeypatch, where)
    assert active_ping.NOTICE in _command()     # the policy they saw hasn't changed
    assert (person.asked, active_ping.enabled()) == (1, True)

    assert active_ping.POLICY_URL not in _command()
    _another_install(monkeypatch, tmp_path)
    assert active_ping.POLICY_URL not in _command()
    assert (person.asked, active_ping.enabled()) == (1, False)      # not asked there, and no consent there


@pytest.mark.variant("a no was asked about again, in another region or policy version")
def test_a_no_is_asked_for_once_on_this_install(person, monkeypatch):  # noqa: F811
    _saw_the_notice(monkeypatch)
    person.answers = ["n\n"]
    _command()
    for required in (True, False, True):
        monkeypatch.setattr(telemetry_region, "consent_required", lambda: required)
        assert active_ping.POLICY_URL not in _command()
        assert active_ping.enabled() is False
        monkeypatch.setattr(active_ping, "POLICY_VERSION", NEWER)
    assert person.asked == 1
    assert "install" not in _state()


@pytest.mark.parametrize("ends, code", [
    pytest.param("eof", 0, marks=pytest.mark.variant("the end of the input was kept as an answer: never asked again")),
    pytest.param("ctrl-c", 130, marks=pytest.mark.variant("Ctrl-C was kept as an answer: never asked again")),
])
def test_no_answer_records_nothing_and_is_asked_again(person, monkeypatch, ends, code):  # noqa: F811
    _saw_the_notice(monkeypatch)
    records = [active_ping._state_path(), active_ping._person_path()]
    before = [path.read_bytes() for path in records]

    def interrupted():
        raise KeyboardInterrupt

    person.answers = ["" if ends == "eof" else interrupted]
    assert CliRunner().invoke(cli.app, ["--version"]).exit_code == code
    assert [path.read_bytes() for path in records] == before
    assert config.user_settings().get("active_ping") is None

    person.answers = ["y\n"]
    _command()
    assert (person.asked, active_ping.enabled()) == (2, True)


@pytest.mark.parametrize("no", [
    pytest.param("command", marks=pytest.mark.variant("`brindle privacy off` was asked about again")),
    pytest.param("app-switch", marks=pytest.mark.variant("the Settings switch, off, was asked about again")),
    pytest.param("app-notice", marks=pytest.mark.variant("No thanks in an older app, moved to the engine, was asked again")),
    pytest.param("environment", marks=pytest.mark.variant("asked with DO_NOT_TRACK set")),
    pytest.param("environment-kept", marks=pytest.mark.variant("asked in a shell without the DO_NOT_TRACK seen before")),
    pytest.param("airgap", marks=pytest.mark.variant("asked in air-gap mode")),
])
def test_an_earlier_no_is_not_asked_about(person, monkeypatch, no):  # noqa: F811
    _saw_the_notice(monkeypatch)
    if no == "command":
        _command("privacy", "off")
    elif no.startswith("app"):
        active_ping.forget(turn_off=True, app=True, unless_consent_granted=no == "app-notice")
    else:
        monkeypatch.setenv("BRINDLE_AIRGAP" if no == "airgap" else "DO_NOT_TRACK", "1")
    if no == "environment-kept":
        _command()
        monkeypatch.delenv("DO_NOT_TRACK")
    assert active_ping.POLICY_URL not in _command()
    assert (person.asked, active_ping.enabled()) == (0, False)


@pytest.mark.parametrize("answer", [
    pytest.param("y\n", marks=pytest.mark.variant("asked from a state read before another terminal's yes")),
    pytest.param("n\n", marks=pytest.mark.variant("asked from a switch read before another terminal's no")),
])
def test_an_answer_in_another_terminal_as_this_one_checks_is_not_asked_for_again(person, monkeypatch,  # noqa: F811
                                                                                 answer):
    _saw_the_notice(monkeypatch)
    # The person's shared record can't be written: this install's own must do.
    monkeypatch.setattr(active_ping, "_note_person_seen", lambda *args, **kwargs: None)
    person.answers = [answer]
    switched_on, checks = active_ping._switched_on, []

    def answered_elsewhere_meanwhile(**kwargs):
        on = switched_on(**kwargs)
        checks.append(on)
        if len(checks) == 1:
            _command()
        return on

    monkeypatch.setattr(active_ping, "_switched_on", answered_elsewhere_meanwhile)
    _command()
    assert person.asked == 1
    assert active_ping.enabled() is (answer == "y\n")


@pytest.mark.parametrize("saw_it, ends", [
    pytest.param(True, "y", marks=pytest.mark.variant(
        "two terminals had the question up at once: the person answered twice")),
    pytest.param(False, "y", marks=pytest.mark.variant("... a person who never saw the notice")),
    pytest.param(True, "eof", marks=pytest.mark.variant(
        "the end of the input kept the question from every later command")),
    pytest.param(True, "ctrl-c", marks=pytest.mark.variant("Ctrl-C kept the question from every later command")),
])
def test_while_one_terminal_asks_no_other_does(person, monkeypatch, tmp_path, saw_it, ends):  # noqa: F811
    if saw_it:
        _saw_the_notice(monkeypatch)
    said = []

    def commands_elsewhere_meanwhile():
        said.append(_command())
        with monkeypatch.context() as elsewhere:
            _another_install(elsewhere, tmp_path)
            said.append(_command())
        if ends == "ctrl-c":
            raise KeyboardInterrupt
        return "y\n" if ends == "y" else ""

    person.answers = [commands_elsewhere_meanwhile, "y\n"]
    CliRunner().invoke(cli.app, ["--version"])
    assert (person.asked, len(said)) == (1, 2)
    assert not any(active_ping.POLICY_URL in shown for shown in said)
    assert active_ping.enabled() is (ends == "y")

    _command()
    assert (person.asked, active_ping.enabled()) == (1 if ends == "y" else 2, True)


@pytest.mark.variant("asked with no reservation when its lock couldn't be opened: two terminals could ask at once")
def test_a_question_that_cannot_be_reserved_is_left_to_a_later_command(person, monkeypatch):  # noqa: F811
    _saw_the_notice(monkeypatch)
    lock = active_ping._person_path().with_name("privacy-question.lock")
    lock.mkdir()        # can't be opened as a file
    assert active_ping.POLICY_URL not in _command()
    assert (person.asked, active_ping.enabled()) == (0, False)
    lock.rmdir()
    _command()
    assert (person.asked, active_ping.enabled()) == (1, True)


@pytest.mark.variant("another install asked a person who had turned the count on at the app's notice")
def test_a_yes_to_the_apps_notice_is_an_answer(person, monkeypatch, tmp_path):  # noqa: F811
    _saw_the_notice(monkeypatch, "os-user")
    active_ping.update(notice_seen=True, enabled=True, caller_checked=True)
    _another_install(monkeypatch, tmp_path)
    assert active_ping.POLICY_URL not in _command()
    assert person.asked == 0


@contextmanager
def _unwritable_person_record(monkeypatch):
    replace = config._replace_json

    def write(path, data):
        if path == active_ping._person_path():
            raise OSError("no space left")
        replace(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(config, "_replace_json", write)
        yield


@pytest.mark.parametrize("surface", [
    pytest.param("cli", marks=pytest.mark.variant("a CLI yes failed to reach the shared record after the local grant")),
    pytest.param("app", marks=pytest.mark.variant("an app yes can be recorded without a local notice when seen elsewhere")),
])
def test_a_locally_saved_notice_answer_is_shared_on_the_next_run(person, monkeypatch, tmp_path, surface):  # noqa: F811
    if surface == "app":
        _saw_the_notice(monkeypatch, "os-user")
    with _unwritable_person_record(monkeypatch):
        if surface == "app":
            active_ping.update(notice_seen=True, enabled=True, caller_checked=True)
        else:
            _command()
    assert active_ping.enabled()
    assert not active_ping._person_answered()

    def trigger():
        if surface == "app":
            active_ping.app_trigger(count_activity=False)
        else:
            _command()

    with monkeypatch.context() as blocked:
        blocked.setenv("DO_NOT_TRACK" if surface == "app" else "BRINDLE_AIRGAP", "1")
        trigger()
        assert not active_ping._person_answered()

    active_ping.update(enabled=True, clear_environment_opt_out=True)
    trigger()
    asked = person.asked
    _another_install(monkeypatch, tmp_path)
    _command()
    assert (person.asked, active_ping.consented()) == (asked, False)


@pytest.mark.variant("a pending yes at the app notice was shared after a no in the terminal withdrew it")
def test_a_no_withdraws_a_pending_shared_answer(person, monkeypatch, tmp_path):  # noqa: F811
    saved = []

    def app_yes_then_cli_no():
        with _unwritable_person_record(monkeypatch):
            active_ping.update(notice_seen=True, enabled=True, caller_checked=True)
        saved.append(_state().get("consent_notice"))
        return "n\n"

    person.answers = [app_yes_then_cli_no]
    _command()
    assert saved == [active_ping.POLICY_VERSION]
    assert not active_ping.consented()
    _command("privacy", "on")
    _command()
    _another_install(monkeypatch, tmp_path)
    person.answers = ["n\n"]
    _command()
    assert (person.asked, config.active_ping_setting(), active_ping._person_answered()) == (2, False, False)


@pytest.mark.parametrize("meanwhile", [
    pytest.param("off", marks=pytest.mark.variant("shown from a switch read before another terminal turned it off")),
    pytest.param("seen", marks=pytest.mark.variant("shown again from a state read before another terminal's notice")),
])
def test_a_default_notice_settled_in_another_terminal_is_not_shown(person, monkeypatch, meanwhile):  # noqa: F811
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: False)
    monkeypatch.setattr(active_ping, "_note_person_seen", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "start", lambda **kwargs: None)
    switched_on, checks = active_ping._switched_on, []

    def settled_elsewhere_meanwhile(**kwargs):
        on = switched_on(**kwargs)
        checks.append(on)
        if len(checks) == 1:
            _command(*(["privacy", "off"] if meanwhile == "off" else []))
        return on

    monkeypatch.setattr(active_ping, "_switched_on", settled_elsewhere_meanwhile)
    result = CliRunner().invoke(cli.app, [])        # takes the screen: shows it and waits for Enter
    assert (result.exit_code, person.asked) == (0, 0)
    assert active_ping.POLICY_URL not in result.stderr


@pytest.mark.variant("a person in a region that needs no opt-in was asked, or shown the notice again")
def test_where_no_opt_in_is_needed_nothing_changes(person, monkeypatch):  # noqa: F811
    _saw_the_notice(monkeypatch)
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: False)
    before = _state()
    assert active_ping.POLICY_URL not in _command()
    assert (person.asked, _state(), active_ping.enabled()) == (0, before, True)
