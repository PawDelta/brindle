"""Shared behavior for automatically discovered coding tools."""

import sys
from dataclasses import replace
from datetime import date
from importlib.util import module_from_spec
from types import ModuleType

import pytest

from brindle import coding_tools, providers, providers_install
from brindle.coding_tools.provider import ComplianceError, Terms, ToolSpec


@pytest.fixture
def extra_tool(tmp_path, monkeypatch):
    (tmp_path / "example.py").touch()
    monkeypatch.setattr(coding_tools, "__path__", [*coding_tools.__path__, str(tmp_path)])
    module = ModuleType("brindle.coding_tools.example")
    terms = Terms("limits", frozenset({"oauth"}), frozenset(), "https://example.com/terms", date(2026, 12, 29))
    module.SPEC = ToolSpec("example", "example-cli", "install", terms, title="Example")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def test_discovery_rejects_invalid_terms(extra_tool):
    typo = replace(extra_tool.SPEC.terms, attended_only=frozenset({"oath"}))
    for invalid in (None, typo):
        extra_tool.SPEC = replace(extra_tool.SPEC, terms=invalid)
        with pytest.raises(ComplianceError):
            coding_tools._discover()


def test_detected_tools_reach_installed_provider_list(extra_tool, monkeypatch, tmp_path):
    expected = (*coding_tools.SPECS, extra_tool.SPEC)
    monkeypatch.setattr(coding_tools, "SPECS", coding_tools._discover())
    # Initialize the installer against the extended registry without changing the live module.
    installer = module_from_spec(providers_install.__spec__)
    providers_install.__spec__.loader.exec_module(installer)
    paths = {spec.binary: str(tmp_path / spec.binary) for spec in expected}
    monkeypatch.setattr(providers, "which_cli", paths.get)
    monkeypatch.setattr(installer, "STANDARD", dict.fromkeys(installer.PROVIDERS, ()))
    monkeypatch.setattr(installer, "_load", lambda: {})
    monkeypatch.setattr(installer, "probe_version", lambda _: None)
    rows = {row["provider"]: row for row in installer.statuses()}
    for spec in expected:
        row = rows[spec.name]
        assert row["state"] == "installed" and row["path"] == paths[spec.binary]
