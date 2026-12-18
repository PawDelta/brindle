from brindle import cli, codex_hook, provider_homes, providers
from test_permission_providers import FakeAppServer, INSTALLED_CODEX, turn_on, ws  # noqa: F401 - ws fixture
from workspace_template import workspace_template  # noqa: F401 - ws dependency


def test_throwaway_home_leaves_real_codex_config(ws, monkeypatch, tmp_path):
    monkeypatch.setattr(provider_homes, "root", lambda: tmp_path / "provider-config")
    monkeypatch.setattr("brindle.providers.codex_binary", lambda: INSTALLED_CODEX)
    monkeypatch.setattr(codex_hook, "_AppServer", FakeAppServer)
    monkeypatch.delenv("BRINDLE_CODEX_CONFIG_HOME")
    shared_home = tmp_path / "provider-config" / "codex"
    shared_home.mkdir(parents=True)
    (shared_home / provider_homes.SIGNED_IN).touch()
    config = shared_home / "config.toml"
    original = b'model = "gpt-5"\n'
    config.write_bytes(original)
    turn_on(ws)

    cli._trust_codex_hook(ws.repo_root)

    assert config.read_bytes() == original


def test_throwaway_home_no_project_trust(monkeypatch, tmp_path):
    monkeypatch.delenv("BRINDLE_CODEX_CONFIG_HOME")
    monkeypatch.setattr(provider_homes, "root", lambda: tmp_path / "provider-config")
    shared_home = tmp_path / "provider-config" / "codex"
    shared_home.mkdir(parents=True)
    (shared_home / provider_homes.SIGNED_IN).touch()
    config = shared_home / "config.toml"
    original = b'model = "gpt-5"\n'
    config.write_bytes(original)

    providers.trust_codex_project(str(tmp_path / "repo"))

    assert config.read_bytes() == original
