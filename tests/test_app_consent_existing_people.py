"""The desktop notice asks for the opt-in missing from the original notice."""

import pytest

from brindle import active_ping, config
from test_active_ping import ping, seen  # noqa: F401 - ping is a fixture
from test_cli_consent_existing_people import _saw_the_notice
from test_cli_consent_question import _command, _state, person  # noqa: F401 - person is a fixture

ROUTE = "/v1/active-ping"


def _asked_in_the_app(ping, monkeypatch):  # noqa: F811
    _saw_the_notice(monkeypatch)
    status = ping.app.get(ROUTE).json()
    assert (status["notice_seen"], status["notice_due"], status["enabled"]) == (True, True, False)


@pytest.mark.parametrize("elsewhere", [
    pytest.param(False, marks=pytest.mark.variant(
        "a yes in the app by someone who saw the notice before sent with no random delay, or was asked for again")),
    pytest.param(True, marks=pytest.mark.variant(
        "a yes on another install, given while this one's notice was up, took this one's delay away")),
])
def test_a_first_yes_in_the_app_waits_before_the_first_send(ping, person, monkeypatch, elsewhere):  # noqa: F811
    _asked_in_the_app(ping, monkeypatch)
    if elsewhere:
        config._replace_json(active_ping._person_path(), {**active_ping._person(), active_ping.PERSON_ANSWERED: True})
        assert ping.app.get(ROUTE).json()["notice_due"] is False
    assert ping.app.post(ROUTE + "/send", json={"surface": "app"}).is_success
    assert ping.app.post(ROUTE + "/funnel", json={"step": "opened"}).json() == {"recorded": False}
    ping.drain()
    assert ping.requests == [] and "install" not in _state()

    yes, said_at, sent_at = {"enabled": True, **seen()}, ping.clock.now(), []
    ping.hooks["request"] = lambda: sent_at.append(ping.clock.now())
    assert ping.app.post(ROUTE, json=yes).is_success
    assert ping.app.get(ROUTE).json()["notice_due"] is False
    _command()
    assert person.asked == 0
    active_ping.send_if_due(app=True)       # waits on the fake clock
    assert sent_at and sent_at[0] >= said_at + active_ping.APP_DELAY[0]

    # Turned off, which withdraws the yes, and on again: the next send goes no earlier for it.
    first = _state()["first_send_after"]
    for update in ({"enabled": False}, yes):
        assert ping.app.post(ROUTE, json=update).is_success
    assert active_ping.consented() and _state()["first_send_after"]["app"] >= first["app"]


@pytest.mark.variant("the app or a command asked again after No thanks in the app's notice")
def test_a_no_in_the_app_is_not_asked_about_again(ping, person, monkeypatch):  # noqa: F811
    _asked_in_the_app(ping, monkeypatch)
    assert ping.app.post(ROUTE, json={"enabled": False}).is_success
    assert ping.app.get(ROUTE).json()["notice_due"] is False
    _command()
    assert (person.asked, active_ping.consented(), "install" in _state()) == (0, False, False)


@pytest.mark.parametrize("name", [
    pytest.param("DO_NOT_TRACK", marks=pytest.mark.variant("the app asked with DO_NOT_TRACK set")),
    pytest.param("BRINDLE_AIRGAP", marks=pytest.mark.variant("the app asked in air-gap mode")),
    pytest.param("CI", marks=pytest.mark.variant("the app asked in CI")),
])
def test_no_notice_is_due_where_nothing_may_be_sent(ping, person, monkeypatch, name):  # noqa: F811
    _asked_in_the_app(ping, monkeypatch)
    monkeypatch.setenv(name, "1")
    status = ping.app.get(ROUTE).json()
    assert (status["notice_seen"], status["notice_due"]) == (True, False)
