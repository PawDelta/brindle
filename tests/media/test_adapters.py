from datetime import datetime, timezone
import re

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


@pytest.mark.variant("a preview adapter must never post or ask for post numbers, even on a live account")
def test_dry_run_records_preview_without_http():
    client = FakeHttp()
    adapter = XAdapter(client, dry_run=True)
    account, draft = example(adapter)

    receipt = adapter.send(account, draft, FakeClock())

    assert receipt.dry_run and receipt.remote_id is None
    assert not receipt.problems
    assert [preview.text for preview in adapter.previews] == [draft.text]
    assert adapter.read_stats(["123"]) == []
    assert client.requests == []


@pytest.mark.parametrize(("adapter_type", "kind"), [
    pytest.param(XAdapter, DraftKind.REPLY, marks=pytest.mark.variant(
        "A reply with a target tweet must stay a manual handoff even on a live X account.")),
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
    pytest.param(XAdapter, {}, HttpResponse(201, {"data": {"id": "123"}}), "123",
                 "https://x.com/i/web/status/123", marks=pytest.mark.variant(
                     "X receipts must read the nested tweet id and turn it into a status permalink.")),
    pytest.param(BlueskyAdapter, {"did": "did:plc:team"},
                 HttpResponse(200, {"uri": "at://did:plc:team/app.bsky.feed.post/abc"}),
                 "at://did:plc:team/app.bsky.feed.post/abc", "https://bsky.app/profile/did:plc:team/post/abc",
                 marks=pytest.mark.variant("Bluesky receipts must convert the AT URI into a web permalink.")),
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


def test_a_link_in_a_bluesky_post_is_marked_as_one_by_its_bytes():
    client = FakeHttp(HttpResponse(200, {"uri": "at://did:plc:team/app.bsky.feed.post/abc"}))
    adapter = BlueskyAdapter(client, did="did:plc:team", dry_run=False)
    account, draft = example(adapter)
    # the address's own parentheses are part of it; the sentence's, and its full stop, are not
    draft.text = "Café is open ☕\n\n(https://example.com/wiki/Latte_(art))."

    adapter.send(account, draft, FakeClock())

    record = client.requests[-1][2]["record"]
    [facet] = record["facets"]
    at = facet["index"]
    assert record["text"].encode()[at["byteStart"]:at["byteEnd"]] == b"https://example.com/wiki/Latte_(art)"
    assert facet["features"][0]["uri"] == "https://example.com/wiki/Latte_(art)"


def test_bluesky_uses_one_record_key_per_hosted_item():
    class Repository:
        def __init__(self):
            self.records = set()

        def request(self, method, url, *, account, json, headers):
            key = json.get("rkey")
            if key is None:
                key = f"generated-{len(self.records)}"
            if key in self.records:
                return HttpResponse(409)
            self.records.add(key)
            return HttpResponse(200, {"uri": f"at://did:plc:team/app.bsky.feed.post/{key}"})

    repo = Repository()
    adapter = BlueskyAdapter(repo, did="did:plc:team", dry_run=False)
    account, draft = example(adapter)
    draft.item_id = "approved item 1"
    first = adapter.send(account, draft, FakeClock())
    repeated = adapter.send(account, draft, FakeClock())
    draft.item_id = "approved item 2"
    other = adapter.send(account, draft, FakeClock())
    assert first.remote_id and other.remote_id and first.remote_id != other.remote_id
    assert repeated.remote_id is None
    assert len(repo.records) == 2
    assert all(re.fullmatch(r"[234567ab][234567abcdefghijklmnopqrstuvwxyz]{12}", key) for key in repo.records)
