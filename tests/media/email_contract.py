"""The shared fake transport and the contract every email provider adapter must pass.

An adapter's test gives ``run_contract`` a ``Case``: the provider class, a fake key, and the tool's documented answers
for each call the happy path makes. The helper then holds the adapter to what the rest of Media relies on: dry run
touches nothing, a key stays in the provider's documented authentication field, every failure becomes a ProviderError
whose message carries no secret, capabilities are honoured, and stats come back as fractions.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from brindle.media.adapters import HttpResponse
from brindle.media.email.providers import REGISTRY
from brindle.media.email.providers.base import (
    Audience, CampaignContent, CampaignRef, CampaignStats, Credentials, Delivery, EmailProvider, ProviderError, Sender,
)

Reply = HttpResponse | Callable[[dict], HttpResponse]


def ok(body: dict | list | None = None, status: int = 200) -> HttpResponse:
    if isinstance(body, list):
        return HttpResponse(status, items=body)
    return HttpResponse(status, body or {}, {})


@dataclass
class FakeTransport:
    """Answers each call from ``routes`` (method, a regex found in the URL, the reply), first match wins, and records
    every request. A call no route answers is recorded in ``unmatched`` and gets a 404, so the test can fail on it."""

    routes: list[tuple[str, str, Reply]] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    explode: Exception | None = None
    explode_methods: set[str] | None = None

    def request(self, method: str, url: str, *, headers: dict[str, str], json: dict[str, Any] | None) -> HttpResponse:
        entry = {"method": method, "url": url, "headers": dict(headers), "json": json}
        self.requests.append(entry)
        if self.explode is not None and (self.explode_methods is None or method in self.explode_methods):
            raise self.explode
        for want, pattern, reply in self.routes:
            if want == method and re.search(pattern, url):
                return reply(entry) if callable(reply) else reply
        self.unmatched.append(f"{method} {url}")
        return HttpResponse(404, {"detail": "no such thing"}, {})

    def calls(self, method: str, pattern: str) -> list[dict]:
        return [r for r in self.requests if r["method"] == method and re.search(pattern, r["url"])]


@dataclass
class Case:
    cls: type[EmailProvider]
    secret: str
    routes: list[tuple[str, str, Reply]]
    audience: str                       # an id the happy path sends to
    audience_ids: list[str]             # what list_audiences should return, by id
    fail_with: Callable[[int, str], dict] = lambda status, text: {"detail": text}   # an error body for the tool
    credential_in_header: bool = True     # signing schemes transmit a proof instead of the raw credential
    reads_before_create: bool = False
    auth_key: str | None = None
    auth_query: str | None = None
    discard_supported: bool = True
    base_url: str | None = None
    discarded: Callable[[CampaignRef], bool] | None = None
    wire_secret: str | None = None       # when a credential also carries account settings


CONTENT = CampaignContent(
    name="Weekly update", subject="What shipped this week", preview_text="Three things worth a look",
    html="<p>Hello</p>", text="Hello", sender=Sender("Acme", "news@acme.test", "hello@acme.test"),
)
AT = datetime(2026, 12, 20, 9, 7, tzinfo=timezone.utc)


def _provider(case: Case, transport, *, dry_run: bool) -> EmailProvider:
    return case.cls(transport, Credentials(case.secret, base_url=case.base_url), dry_run=dry_run)


def run_contract(case: Case) -> FakeTransport:
    cls, info = case.cls, case.cls.info
    assert REGISTRY[info.key] is cls
    assert info.name and info.icon and info.setup_help

    # dry run: nothing is created, scheduled or sent, and nothing leaves the machine
    quiet = FakeTransport()
    dry = _provider(case, quiet, dry_run=True)
    ref = dry.create_campaign(CONTENT, case.audience)
    assert ref.dry_run and ref.provider == info.key
    assert dry.send_now(ref).status == "previewed"
    if cls.capabilities.can_schedule:
        assert dry.schedule(ref, AT).dry_run
    else:
        with pytest.raises(ProviderError) as refused:
            dry.schedule(ref, AT)
        assert refused.value.code == "unsupported"
    with pytest.raises(ProviderError) as nobody:
        dry.create_campaign(CONTENT, "")
    assert nobody.value.code == "invalid"
    assert quiet.requests == []
    assert [p.action for p in dry.previews][:2] == ["create", "send"]
    # a preview never reached the tool, so there is nothing to finish, delete or ask about
    assert dry.finish_content(ref, CONTENT) is ref and dry.read_status(ref) is None
    dry.discard(ref)
    assert quiet.requests == []

    # live: the documented calls, answered as documented
    live_transport = FakeTransport(list(case.routes))
    live = _provider(case, live_transport, dry_run=False)
    assert not live.host_ok("evil.example.com") and not live.host_ok("")
    audiences = live.list_audiences()
    assert [a.id for a in audiences] == case.audience_ids and all(isinstance(a, Audience) for a in audiences)
    made = live.create_campaign(CONTENT, case.audience)
    assert not made.dry_run and made.campaign_id
    # a campaign that has not gone out says so, takes its content (as often as asked, onto the same campaign), and
    # can be deleted
    assert live.read_status(made).state == "draft"
    assert live.finish_content(made, CONTENT).campaign_id == made.campaign_id
    assert live.finish_content(made, CONTENT).campaign_id == made.campaign_id
    spare = live.create_campaign(CONTENT, case.audience)
    if case.discard_supported:
        live.discard(spare)
        if case.discarded:
            assert case.discarded(spare)
        else:
            [deleted] = live_transport.calls("DELETE", ".")
            assert spare.campaign_id in unquote(urlsplit(deleted["url"]).path)
    else:
        with pytest.raises(ProviderError) as refused:
            live.discard(spare)
        assert refused.value.code == "unsupported"
        assert not live_transport.calls("DELETE", ".")
    # an id means something only in the account that made it: another account's campaign is never read, changed,
    # sent or deleted through this key, and nothing is asked of the tool
    asked = len(live_transport.requests)
    foreign = CampaignRef(made.provider, made.campaign_id, False, {**made.extra, "connection": "someone-else"})
    assert not live.owns(foreign) and live.owns(made)
    touches = [lambda: live.read_status(foreign), lambda: live.discard(foreign), lambda: live.send_now(foreign),
               lambda: live.finish_content(foreign, CONTENT), lambda: live.schedule(foreign, AT)]
    if cls.capabilities.stats:
        touches.append(lambda: live.read_stats(foreign))
    for touch in touches:
        with pytest.raises(ProviderError) as refused:
            touch()
        assert refused.value.code in ("other_account", "unsupported")
    assert len(live_transport.requests) == asked
    sent = live.send_now(live.finish_content(made, CONTENT))
    assert isinstance(sent, Delivery) and sent.status == "sent" and not sent.dry_run
    if cls.capabilities.can_schedule:
        later = live.finish_content(live.create_campaign(CONTENT, case.audience), CONTENT)
        planned = live.schedule(later, AT)
        assert planned.status == "scheduled" and planned.at is not None and planned.at >= AT
        assert live.read_status(later).state == "scheduled"
    stats = live.read_stats(made)
    if cls.capabilities.stats:
        assert isinstance(stats, CampaignStats)
        assert 0 <= stats.open_rate <= 1 and 0 <= stats.click_rate <= 1 and stats.delivered <= stats.sent
    else:
        assert stats is None
    assert live_transport.unmatched == []
    key = case.auth_key or case.wire_secret or case.secret
    for request in live_transport.requests:
        parts = urlsplit(request["url"])
        assert parts.scheme == "https" and live.request_host_ok(parts.hostname or "")
        assert key not in repr(request["json"])
        if case.auth_query:
            assert parse_qs(parts.query)[case.auth_query] == [key] and key not in parts.path
        else:
            assert key not in request["url"]
            raw_key = any(key in value or value.startswith("Basic ") for value in request["headers"].values())
            assert raw_key == case.credential_in_header
            if not case.credential_in_header:
                assert request["headers"].get("Authorization")

    # a segment is refused up front by a tool that has none
    if not cls.capabilities.segments:
        with pytest.raises(ProviderError) as refused:
            live.create_campaign(CONTENT, case.audience, "5")
        assert refused.value.code == "unsupported"

    # failures: a code the app can act on, and never the secret
    for status, code_write, code_read in ((401, "auth", "auth"), (403, "auth", "auth"), (429, "rate_limited",
                                          "rate_limited"), (500, "unconfirmed", "unavailable"), (400, "invalid", "invalid")):
        reply = HttpResponse(status, case.fail_with(status, f"nope {key}"), {})
        write = _provider(case, FakeTransport([(m, ".", reply) for m in ("GET", "POST", "PUT", "PATCH")]), dry_run=False)
        with pytest.raises(ProviderError) as failed:
            write.send_now(made)
        assert failed.value.code in (code_write, "not_ready", "unavailable")
        assert key not in failed.value.message
        read = _provider(case, FakeTransport([(m, ".", reply) for m in ("GET", "POST")]), dry_run=False)
        for ask in (read.list_audiences, lambda: read.read_status(made)):
            with pytest.raises(ProviderError) as failed:
                ask()
            assert failed.value.code == code_read and key not in failed.value.message
            if status == 400:
                assert ("nope" in failed.value.message) == (cls.show_error_details and not info.requires_url)
    reset = ConnectionError(f"reset {key}")
    dropped = _provider(case, FakeTransport(list(case.routes), explode=reset, explode_methods={"POST", "PUT", "PATCH"}),
                        dry_run=False)
    with pytest.raises(ProviderError) as failed:
        dropped.create_campaign(CONTENT, case.audience)
    assert failed.value.code == "unconfirmed" and key not in failed.value.message
    dropped_read = _provider(case, FakeTransport(explode=reset), dry_run=False)
    if case.reads_before_create:
        with pytest.raises(ProviderError) as failed:
            dropped_read.create_campaign(CONTENT, case.audience)
        assert failed.value.code == "unavailable" and key not in failed.value.message
    with pytest.raises(ProviderError) as failed:
        dropped_read.list_audiences()
    assert failed.value.code == "unavailable"

    assert case.secret not in repr(Credentials(case.secret)) and case.secret not in str(live._credentials)
    return live_transport
