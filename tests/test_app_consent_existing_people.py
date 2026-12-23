"""The desktop notice asks for the opt-in missing from the original notice."""

import pytest

from brindle import active_ping
from test_active_ping import ping  # noqa: F401 - ping is a fixture
from test_cli_consent_existing_people import _saw_the_notice
from test_cli_consent_question import _command, _state, person  # noqa: F401 - person is a fixture


@pytest.mark.parametrize("answer", [
    pytest.param("app-yes", marks=pytest.mark.variant("the app's later yes did not settle the terminal's question")),
    pytest.param("app-no", marks=pytest.mark.variant("the app's later refusal did not settle the question")),
    pytest.param("terminal-yes", marks=pytest.mark.variant("the terminal's later grant did not settle the app's question")),
])
def test_seen_notice_still_needs_an_answer_from_either_surface(ping, person, monkeypatch, answer):  # noqa: F811
    _saw_the_notice(monkeypatch)
    route = "/v1/active-ping"
    status = ping.app.get(route).json()
    assert (status["notice_seen"], status["notice_due"], status["enabled"]) == (True, True, False)
    assert ping.app.post(route + "/send", json={"surface": "app"}).is_success
    assert ping.app.post(route + "/funnel", json={"step": "opened"}).json() == {"recorded": False}
    ping.drain()
    assert ping.requests == [] and "install" not in _state()

    if answer == "terminal-yes":
        _command()
    else:
        update = ({"enabled": True, "notice_seen": True, "policy_version": active_ping.POLICY_VERSION}
                  if answer == "app-yes" else {"enabled": False})
        assert ping.app.post(route, json=update).is_success
    assert ping.app.get(route).json()["notice_due"] is False
    assert active_ping.consented() is (answer != "app-no")
    _command()
    assert person.asked == (1 if answer == "terminal-yes" else 0)
