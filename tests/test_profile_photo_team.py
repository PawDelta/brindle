import asyncio

import pytest

from brindle import chat_cache, profile_photo
from brindle.daemon.routes_chat import chat_person_photo, chat_state
from brindle.daemon.routes_profile import delete_photo, get_photo, put_photo
from brindle.pro import analysis_docs, auth, chat_link, session_log
from brindle.service.errors import ServiceError
from test_chat_link import FakeApi, FakeConnection, FakeTransport
from test_daemon_api import PHOTO_PNG, _data_url


IMAGE = _data_url(PHOTO_PNG, "image/png")


class PhotoApi(FakeApi):
    set_photo = chat_link.ChatApi.set_photo
    photo = chat_link.ChatApi.photo

    def __init__(self):
        super().__init__()
        self.version = None
        self.teammate = 1
        self.teammate_exists = True
        self.failure = None

    def bootstrap(self):
        boot = super().bootstrap()
        boot["me"]["photo"] = self.version
        return boot

    def people(self, q, conv):
        return {"people": [{"sub": "maya", "photo": self.teammate}, {"sub": "jon", "photo": None}]}

    def _call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/me/photo":
            if self.failure:
                raise self.failure
            self.version = 1 if method == "PUT" else None
            return {"photo": self.version}
        if path == "/people/usr_me/photo" and self.version is not None:
            if self.failure:
                raise self.failure
            return {auth.BINARY_KEY: PHOTO_PNG}
        if path in ("/people/maya/photo", "/people/far/photo") and self.teammate_exists:
            if self.failure:
                raise self.failure
            return {auth.BINARY_KEY: PHOTO_PNG}
        raise chat_link.ChatError(404, "not_found")


@pytest.fixture
def team(db, monkeypatch):
    api = PhotoApi()
    link = chat_link.ChatLink(api, FakeTransport(FakeConnection([])))
    link.expected_sub = api.sub
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (api.org, api.sub))
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub, "photo": None})
    return api, link


def test_an_existing_photo_stays_local_until_saved_explicitly(db, team):
    api, link = team
    params = {"expected_org": api.org, "expected_sub": api.sub}
    profile_photo.save(IMAGE)

    async def connect():
        try:
            await link.resume()
            assert api.version is None
            assert get_photo(db, params, {}) == {"photo": None}
            put_photo(db, {}, {"image": IMAGE})
            assert api.version is None
            put_photo(db, params, {"image": IMAGE})
            assert api.version == 1
            delete_photo(db, params, {})
            assert api.version is None
            assert get_photo(db, {}, {}) == {"photo": None}
        finally:
            await link.stop()

    asyncio.run(connect())


def test_signed_in_photo_read_comes_from_the_account_not_this_computers_file(db, team):
    api, _ = team
    params = {"expected_org": api.org, "expected_sub": api.sub}
    profile_photo.remove()
    api.version = 1
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub, "photo": 1})

    assert get_photo(db, params, {}) == {"photo": IMAGE}
    assert get_photo(db, params, {}) == {"photo": IMAGE}
    assert chat_person_photo(db, {"sub": api.sub}, {}) == {"photo": IMAGE}
    assert api.calls.count(("GET", f"/people/{api.sub}/photo", None)) == 1

    profile_photo.save(IMAGE)
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub, "photo": None})
    assert get_photo(db, params, {}) == {"photo": None}


def test_signed_in_photo_edits_do_not_replace_the_signed_out_local_photo(db, team):
    api, _ = team
    params = {"expected_org": api.org, "expected_sub": api.sub}
    profile_photo.remove()

    assert put_photo(db, params, {"image": IMAGE}) == {"photo": IMAGE}
    assert api.version == 1
    assert profile_photo.load() is None
    assert get_photo(db, params, {}) == {"photo": IMAGE}
    assert get_photo(db, {}, {}) == {"photo": None}


@pytest.mark.parametrize("failure, code", [
    (auth.TransportError("offline"), "chat_connecting"),
    pytest.param(chat_link.ChatError(503, "unavailable"), "unavailable",
                 marks=pytest.mark.variant("HTTP refusals must propagate as service errors")),
])
def test_failed_signed_in_photo_read_is_unknown_not_an_empty_photo(db, team, failure, code):
    api, _ = team
    params = {"expected_org": api.org, "expected_sub": api.sub}
    api.version = 1
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub, "photo": 1})
    api.failure = failure

    with pytest.raises(ServiceError) as error:
        get_photo(db, params, {})
    assert error.value.code == code

    api.failure = None
    assert get_photo(db, params, {}) == {"photo": IMAGE}


@pytest.mark.variant("the teammate route has its own cache: a failed read there must not be kept as no photo")
def test_failed_teammate_photo_read_is_not_cached_as_absent(db, team):
    api, _ = team
    api.failure = auth.TransportError("offline")
    with pytest.raises(ServiceError, match="still connecting"):
        chat_person_photo(db, {"sub": "maya"}, {})

    api.failure = None
    assert chat_person_photo(db, {"sub": "maya"}, {}) == {"photo": IMAGE}


@pytest.mark.parametrize("connection", [
    pytest.param("offline", marks=pytest.mark.variant("A photo whose upload failed must be sent again on connect")),
    "unknown_sign_in",
    pytest.param("live", marks=pytest.mark.variant("The live upload pass sends a photo edit left waiting after HTTP 503")),
])
def test_photo_saved_offline_is_sent_when_the_link_connects(db, team, monkeypatch, connection):
    api, link = team
    params = {"expected_org": api.org, "expected_sub": api.sub}

    def unconfirmed():
        raise analysis_docs.SignInBusy("offline")

    if connection == "live":
        async def end_pass(_):
            link.live = False

        monkeypatch.setattr(link, "_wait", end_pass)
        monkeypatch.setattr(session_log, "on_queued", None)

        async def upload():
            await link.refresh()
            link.live = True
            try:
                api.failure = chat_link.ChatError(503, "unavailable")
                assert put_photo(db, params, {"image": IMAGE})["team_pending"]
                assert api.version is None
                api.failure = None
                await link.upload_sessions()
            finally:
                await link.stop()

        asyncio.run(upload())
        assert api.version == 1
        assert get_photo(db, params, {}) == {"photo": IMAGE}
        return

    with monkeypatch.context() as signed_in:
        if connection == "unknown_sign_in":
            signed_in.setattr(chat_link, "signed_in_account", unconfirmed)
        else:
            api.failure = auth.TransportError("offline")
        assert put_photo(db, params, {"image": IMAGE}) == {"photo": IMAGE, "team_pending": True}
        assert get_photo(db, params, {}) == {"photo": IMAGE, "team_pending": True}
    assert profile_photo.load() is None
    assert api.version is None
    api.failure = None

    async def connect():
        try:
            await link.resume()
            await link.refresh()
        finally:
            await link.stop()

    asyncio.run(connect())
    assert api.version == 1
    assert api.calls.count(("PUT", "/me/photo", {"image": IMAGE})) == (2 if connection == "offline" else 1)
    assert chat_cache.person(db, api.org, "me")["photo"] == 1
    assert get_photo(db, params, {}) == {"photo": IMAGE}


@pytest.mark.variant("A signed-out local change must not cancel a separately authorized account upload")
def test_local_photo_changes_do_not_cancel_the_account_photo_upload(db, team):
    api, link = team
    params = {"expected_org": api.org, "expected_sub": api.sub}
    api.failure = auth.TransportError("offline")
    assert put_photo(db, params, {"image": IMAGE})["team_pending"]
    assert delete_photo(db, {}, {}) == {"photo": None}
    # Even when the bytes match again, a local save gives no permission to share.
    assert put_photo(db, {}, {"image": IMAGE}) == {"photo": IMAGE}
    api.failure = None

    async def connect():
        try:
            await link.resume()
        finally:
            await link.stop()

    asyncio.run(connect())
    assert api.version == 1
    assert profile_photo.load() == IMAGE


def test_photo_reads_follow_the_directory_version_and_drop_with_the_account(db, team):
    api, link = team
    maya = {"sub": "maya"}
    assert chat_person_photo(db, maya, {}) == {"photo": IMAGE}
    assert chat_person_photo(db, maya, {}) == {"photo": IMAGE}
    assert api.calls.count(("GET", "/people/maya/photo", None)) == 1
    assert chat_person_photo(db, {"sub": "jon"}, {}) == {"photo": None}
    # The directory is capped: someone it leaves out is asked for directly, and not kept, their version unknown.
    far = {"sub": "far"}
    assert chat_person_photo(db, far, {}) == {"photo": IMAGE}

    api.teammate = 2
    api.teammate_exists = False
    link.forget_directory()
    assert chat_person_photo(db, maya, {}) == {"photo": None}
    assert chat_person_photo(db, far, {}) == {"photo": None}
    chat_link._forget_org(db, api.org, api.sub)
    assert not link.photos


@pytest.mark.parametrize("code, warned", [pytest.param("http_404", {"team_unshared": True}, marks=pytest.mark.variant(
    "An older server without photo routes must report that account sharing is unavailable")), pytest.param("not_found", {"team_unshared": True},
    marks=pytest.mark.variant("a server with the routes refused the photo, and the person is told"))])
def test_server_without_photo_routes_reports_the_account_edit_unshared(db, team, code, warned):
    api, _ = team
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub})
    api.failure = chat_link.ChatError(404, code)
    assert "photo" not in chat_state(db, {}, {})["me"]
    params = {"expected_org": api.org, "expected_sub": api.sub}
    assert put_photo(db, params, {"image": IMAGE}) == {"photo": IMAGE, **warned}
    assert get_photo(db, {}, {}) == {"photo": None}
    assert get_photo(db, params, {}) == {"photo": IMAGE, "team_unshared": True}


@pytest.mark.variant("A refused removal must stop masking the account photo after a version change and stay expired")
def test_refused_removal_yields_to_a_new_account_photo(db, team):
    api, _ = team
    params = {"expected_org": api.org, "expected_sub": api.sub}
    api.version = 1
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub, "photo": api.version})
    api.failure = chat_link.ChatError(415, "unsupported_image")
    assert delete_photo(db, params, {}) == {"photo": None, "team_unshared": True}
    assert get_photo(db, params, {}) == {"photo": None, "team_unshared": True}

    api.failure = None
    api.version = 2
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub, "photo": api.version})
    assert get_photo(db, params, {}) == {"photo": IMAGE}

    # Returning to a previous version must not revive the refusal.
    api.version = 1
    chat_cache.set_person(db, api.org, "me", {"sub": api.sub, "photo": api.version})
    assert get_photo(db, params, {}) == {"photo": IMAGE}


@pytest.mark.parametrize("changed_account", [False, True])
def test_unshareable_photo_stays_local_without_a_queued_send(db, team, changed_account):
    api, _ = team
    params = {"expected_org": api.org, "expected_sub": "previous" if changed_account else api.sub}
    if not changed_account:
        api.failure = chat_link.ChatError(415, "unsupported_image")
    if changed_account:
        profile_photo.save(IMAGE)
        with pytest.raises(ServiceError, match="another account"):
            put_photo(db, params, {"image": IMAGE})
        with pytest.raises(ServiceError, match="another account"):
            delete_photo(db, params, {})
        with pytest.raises(ServiceError, match="another account"):
            get_photo(db, params, {})
    else:
        assert put_photo(db, params, {"image": IMAGE}) == {"photo": IMAGE, "team_unshared": True}
    assert profile_photo.load() == (IMAGE if changed_account else None)
    assert api.version is None
    assert chat_cache.person(db, api.org, "photo_pending") is None
    if not changed_account:
        assert get_photo(db, params, {}) == {"photo": IMAGE, "team_unshared": True}
