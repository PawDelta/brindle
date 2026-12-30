"""An install with a newer release out says so when brindle starts, whether or not it updates itself."""

import pytest

from brindle import __version__, cli, updates


@pytest.mark.parametrize("latest, said", [
    pytest.param("99.0.0", f"  brindle {__version__} → 99.0.0 available: uv tool upgrade brindle\n",
                 marks=pytest.mark.variant("an install that does not update itself must be told")),
    pytest.param(None, "", marks=pytest.mark.variant("an up-to-date install must stay quiet")),
])
def test_start_says_when_a_newer_brindle_is_out(tmp_path, brindle_home, monkeypatch, capsys, latest, said):
    monkeypatch.setattr(updates, "newer_version", lambda *, refresh=True: latest)
    monkeypatch.setattr(cli.subprocess, "Popen", lambda *a, **k: pytest.fail("nobody asked to auto-update"))
    cli._check_updates(str(tmp_path))
    assert capsys.readouterr().out == said
