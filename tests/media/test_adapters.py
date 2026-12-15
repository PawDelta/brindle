from datetime import datetime, timezone

import pytest

from brindle.media.adapters import HttpResponse
from brindle.media.adapters.bluesky import BlueskyAdapter
from brindle.media.adapters.linkedin import LinkedInAdapter
from brindle.media.adapters.x import XAdapter
from brindle.media.types import Account, Draft, DraftKind, DraftState


class FakeClock:
    def now(self):
        return datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


class FakeHttp:
    def __init__(self, response=None):
        self.response = response
        self.requests = []

    def request(self, method, url, *, account, json, headers):
        self.requests.append((method, url, json))
        return self.response


def example(adapter, kind=DraftKind.POST, *, dry_run=False):
    account = Account("team", adapter.platform, "team", dry_run=dry_run)
    return account, Draft("draft", account.id, adapter.platform, kind, "Hello",
                          state=DraftState.APPROVED, target="123")


@pytest.mark.parametrize("adapter_type", [
    XAdapter,
    pytest.param(BlueskyAdapter, marks=pytest.mark.variant("Bluesky must also default to dry-run")),
    pytest.param(LinkedInAdapter, marks=pytest.mark.variant("LinkedIn must also default to dry-run")),
])
def test_default_dry_run_records_preview_without_http(adapter_type):
    client = FakeHttp()
    adapter = adapter_type(client)
    account, draft = example(adapter)

    receipt = adapter.send(account, draft, FakeClock())

    assert receipt.dry_run and receipt.remote_id is None
    assert not receipt.problems
    assert [preview.text for preview in adapter.previews] == [draft.text]
    assert adapter.read_stats(["123"]) == []
    assert client.requests == []


@pytest.mark.parametrize(("adapter_type", "kind"), [
    (XAdapter, DraftKind.REPLY),
    pytest.param(XAdapter, DraftKind.DM, marks=pytest.mark.variant("cold X DMs are handed off")),
    pytest.param(BlueskyAdapter, DraftKind.DM, marks=pytest.mark.variant("cold Bluesky DMs are handed off")),
    (LinkedInAdapter, DraftKind.DM),
])
def test_manual_handoffs_do_not_use_live_transport(adapter_type, kind):
    client = FakeHttp()
    adapter = adapter_type(client, dry_run=False)
    account, draft = example(adapter, kind)
    if adapter_type is LinkedInAdapter:
        draft.warm = True

    receipt = adapter.send(account, draft, FakeClock())

    assert receipt.problems == ("you_send",)
    assert client.requests == []
    assert adapter.previews == []


@pytest.mark.parametrize(("adapter_type", "config", "response", "remote_id", "permalink"), [
    (XAdapter, {}, HttpResponse(201, {"data": {"id": "123"}}), "123",
     "https://x.com/i/web/status/123"),
    (BlueskyAdapter, {"did": "did:plc:team"},
     HttpResponse(200, {"uri": "at://did:plc:team/app.bsky.feed.post/abc"}),
     "at://did:plc:team/app.bsky.feed.post/abc", "https://bsky.app/profile/did:plc:team/post/abc"),
    (LinkedInAdapter, {"author": "urn:li:organization:123", "api_version": "202612"},
     HttpResponse(201, headers={"X-RestLi-Id": "urn:li:share:123"}),
     "urn:li:share:123", "https://www.linkedin.com/feed/update/urn:li:share:123/"),
])
def test_live_post_returns_platform_receipt_through_fake_http(
    adapter_type, config, response, remote_id, permalink,
):
    client = FakeHttp(response)
    adapter = adapter_type(client, dry_run=False, **config)
    account, draft = example(adapter)

    receipt = adapter.send(account, draft, FakeClock())

    assert not receipt.dry_run and not receipt.problems
    assert receipt.remote_id == remote_id
    assert receipt.permalink == permalink
