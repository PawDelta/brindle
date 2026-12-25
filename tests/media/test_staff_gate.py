import pytest
from typer.testing import CliRunner

from brindle import debuglog, keystore
from brindle.media import cli, server_client, settings
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError
from brindle.service.inbox import _media_items

from .test_api import api  # noqa: F401


@pytest.mark.parametrize("staff", [
    pytest.param(False, marks=pytest.mark.variant(
        "A confirmed non-staff account cannot reuse an existing enabled marker through the CLI or API.")),
    pytest.param(None, marks=pytest.mark.variant("An unknown staff answer must fail closed.")),
])
def test_unconfirmed_staff_cannot_use_media(api, media_staff, staff):
    store = MediaStore()
    store.set_switch(True)
    media_staff(staff)

    assert api("PUT", "/v1/media/switch", json={"enabled": True}).status_code == 403
    assert api("PUT", "/v1/media/switch", json={"enabled": False}).status_code == 403
    assert api("GET", "/v1/media/switch").json() == {"enabled": False, "available": False}
    assert not settings.is_enabled(store)
    assert CliRunner().invoke(cli.app, ["on"]).exit_code == 1
    for path in ("today", "networks", "files/example.png", "server/session", "release-link"):
        assert api("GET", f"/v1/media/{path}", params={"_media_source": "server-if-connected"}).status_code == 403
    assert api("POST", "/v1/media/connect/x").json()["error"]["code"] == "forbidden"


@pytest.mark.variant("Turning Media off for staff persists across requests and subsequent store instances.")
def test_staff_media_defaults_on_and_remembers_off(api):
    assert not MediaStore().switch_path.exists()
    assert api("GET", "/v1/media/switch").json() == {"enabled": True, "available": True}
    assert api("PUT", "/v1/media/switch", json={"enabled": False}).status_code == 200
    assert api("GET", "/v1/media/switch").json() == {"enabled": False, "available": True}
    assert not settings.is_enabled(MediaStore())


@pytest.mark.variant("Windows writes the enable marker with CRLF.")
def test_staff_media_reads_existing_on_marker(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    store.switch_path.write_bytes(b"on\r\n")
    assert settings.is_enabled(store)


@pytest.mark.parametrize("staff", [
    pytest.param(False, marks=pytest.mark.variant(
        "Refreshing the inbox for a cached non-staff account must not contact the staff endpoint.")),
    pytest.param(None, marks=pytest.mark.variant("An uncached sign-in must leave the staff lookup to explicit Media requests.")),
])
def test_background_media_leaves_staff_lookup_to_explicit_requests(monkeypatch, media_staff, staff):
    media_staff(staff)

    def unexpected_staff_lookup():
        pytest.fail("Background Media must not look up an unconfirmed account")

    monkeypatch.setattr(debuglog, "staff", unexpected_staff_lookup)

    assert not MediaStore().switched_on()
    assert _media_items(set()) == []


@pytest.mark.variant("A legacy server marker keeps the local engine off even without a local switch file.")
def test_legacy_media_server_session_keeps_local_media_off(api):
    marker = settings.server_session_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("legacy-session")
    assert not MediaStore().switch_path.exists()
    assert not MediaStore().switched_on()
    assert api("GET", "/v1/media/switch").json() == {"enabled": False, "available": True}


def test_failed_media_server_connection_preserves_preference(monkeypatch, media_staff):
    def switch_response(self, method, path, query, body, content_type, output, **kwargs):
        output.write(b'{"enabled": true}')
        output.seek(0)
        media_staff(None)
        return 200, "application/json"

    class UnavailableVault:
        def save(self, record):
            raise keystore.CredentialError("The keychain is unavailable")

    monkeypatch.setattr(server_client.MediaServerClient, "request", switch_response)
    monkeypatch.setattr(server_client, "_vault", UnavailableVault)
    store = MediaStore()
    store.set_switch(True)

    with pytest.raises(ServiceError) as error:
        server_client.set_session("test-session")
    assert error.value.http_status == 503
    assert not settings.server_session_path().exists()
    media_staff(True)
    assert store.switched_on()
