from dataclasses import replace
from datetime import date

import pytest

from brindle import pidctl, preflight, providers, providers_install
from brindle.coding_tools.gemini import GEMINI
from brindle.coding_tools.provider import CodingProvider, ComplianceError, Terms, ToolSpec
from brindle.profiles import Profile


def test_a_chat_is_refused_because_mail_could_not_reach_it(monkeypatch):
    terms = Terms("yes", frozenset({"key"}), frozenset(), "https://example.com/terms", date(2026, 12, 29))
    tool = CodingProvider(ToolSpec("example", "example", "install", terms, title="Example"))
    monkeypatch.setattr(tool, "user_setup", lambda: ("key", False))
    ctx = providers.LaunchContext("agent", Profile("test", "", "example", ""), None,
                                  mode="interactive", coding_mode="attended")
    with pytest.raises(ComplianceError, match="worker only"):
        tool.command(ctx)


def test_a_task_too_long_for_windows_is_refused_with_the_reason(monkeypatch):
    terms = Terms("yes", frozenset({"key"}), frozenset(), "https://example.com/terms", date(2026, 12, 29))
    tool = CodingProvider(ToolSpec("example", "example", "install", terms, title="Example",
                                   prepare=lambda ctx, auth: ({}, [ctx.initial_prompt])))
    monkeypatch.setattr(tool, "user_setup", lambda: ("key", False))
    monkeypatch.setattr(providers_install, "turned_off", lambda _: False)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/example")
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(providers, "brindle_invocation", lambda: ["brindle"])
    ctx = providers.LaunchContext("agent", Profile("test", "", "example", ""),
                                  "x" * providers.WINDOWS_COMMAND_LINE, coding_mode="unattended")
    with pytest.raises(ComplianceError, match="too long for Windows"):
        tool.command(ctx)


def test_a_removed_tool_says_it_is_turned_off(monkeypatch):
    monkeypatch.setattr(providers_install, "turned_off", lambda _: True)
    assert preflight.turned_off("gemini").provider == "gemini"


def test_terms_and_auth_are_fail_closed():
    terms = Terms("limits", frozenset({"key", "plan"}), frozenset({"plan"}),
                  "https://example.com/terms", date(2026, 12, 29))
    spec = ToolSpec("example", "example", "install", terms)
    for invalid in (None, replace(terms, verdict="unclear"), replace(terms, source_url="https://")):
        with pytest.raises(ComplianceError):
            CodingProvider(replace(spec, terms=invalid)).authorize("key", "attended")
    provider = CodingProvider(spec)
    for auth, mode in ((None, "attended"), ("other", "attended"), ("key", None),
                       ("plan", "unattended"), ("plan", "headless")):
        with pytest.raises(ComplianceError):
            provider.authorize(auth, mode)
    provider.authorize("key", "headless")
    provider.authorize("plan", "attended")
    with pytest.raises(ComplianceError):
        CodingProvider(GEMINI).authorize("subscription", "attended")
