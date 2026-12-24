"""Email campaigns contract.

Media writes the email and the customer's own email tool sends it; brindle never sends mail and never keeps the list.

GET /email/providers lists the tools Media can connect (the registry: name, icon key, one setup line, whether it takes
a pasted key or a sign-in, and what it can do). GET /email returns the providers and the connections made. POST
/email/accounts takes {provider, key} and baseUrl when the tool needs it, checks the key and keeps it in the keystore (never the
database, never a log); PUT /email/accounts/{id} sets the audience, sender, paused and live (a new connection is a dry
run until live is set); DELETE removes the key. GET /email/accounts/{id}/audiences reads the tool's lists and segments.
POST /email/providers/{key}/oauth/start answers 501 until a provider signs in that way.

POST /email/drafts writes a newsletter from the stories not yet in one (or itemIds) and returns it or null.
POST /email/versions writes an email for one saved post or review story, given its parentId, revision, kind and accountId.
GET /email/drafts/{id} reads one. POST /email/drafts/{id}/decision takes revision and action: edit (subject,
previewText, blocks), plan (at, audienceId, audienceName, segmentId, segmentName), approve or skip. Approve is the
only decision that can send. For linked versions it queues the email for the Media pass instead. A stale revision
is a 409. POST /email/drafts/{id}/stats asks the tool how a sent email did.

Emails also appear in GET /calendar (kind "email") and in GET /review (emails). Off-state reads are empty without
opening SQLite, and writes while off are refused.
"""

from __future__ import annotations

from starlette.routing import Route

from brindle.daemon.routes_media_support import media_endpoint
from brindle.media import voice
from brindle.media.batch import DraftConflict
from brindle.media.clock import Clock
from brindle.media.email import accounts, delivery, drafting, versions
from brindle.media.email.model import get
from brindle.media.email.providers import REGISTRY, registry_listing
from brindle.media.email.providers.base import AuthKind
from brindle.media.email.writer import ModelNewsletterWriter
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError


def get_providers(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return {"providers": registry_listing()}


def get_email(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return accounts.list_accounts(store)


def post_account(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return accounts.connect(store, body.get("provider"), body.get("key"), clock, base_url=body.get("baseUrl"))


def put_account(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return accounts.update(store, params["id"], body, clock)


def delete_account(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return accounts.disconnect(store, params["id"])


def get_audiences(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return accounts.audiences(store, params["id"])


def start_oauth(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    found = REGISTRY.get(params["id"])
    if found is None:
        raise ServiceError("not_found", "no such email tool", 404)
    if found.capabilities.auth is not AuthKind.OAUTH:
        raise ServiceError("invalid", f"{found.info.name} connects with a key, not a sign-in", 400)
    return {"url": found(None, None).authorize_url(str(body.get("redirectUri", "")), str(body.get("state", "")))}


def _writer(store: MediaStore) -> drafting.NewsletterWriter:
    return ModelNewsletterWriter(store)


def post_draft(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict | None:
    account_id, items = body.get("accountId"), body.get("itemIds")
    if not isinstance(account_id, str) or (items is not None and (
            not isinstance(items, list) or not all(isinstance(i, str) for i in items))):
        raise ServiceError("invalid", "Give an accountId and, optionally, itemIds", 400)
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    row = accounts.provider_for(store, account_id)
    draft = drafting.draft_newsletter(
        store, account_id=account_id, voice=voice.load(store), writer=_writer(store), clock=clock,
        item_ids=tuple(items) if items is not None else None,
        from_name=row[1]["sender_name"] if row else "")
    return delivery.project(store, draft) if draft else None


def get_draft(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    if get(store, params["id"]) is None:
        raise ServiceError("not_found", "no such email", 404)
    return delivery.view(store, params["id"], clock)


def post_version(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    account, parent, revision, kind = (body.get(key) for key in ("accountId", "parentId", "revision", "kind"))
    if not isinstance(account, str) or not isinstance(parent, str) or type(revision) is not int or kind not in ("post", "story"):
        raise ValueError("Give the email account and the post or story revision")
    try:
        return versions.create(store, clock, _writer(store), account_id=account, parent_id=parent, revision=revision,
                               in_review=kind == "story")
    except DraftConflict as exc:
        raise ServiceError("conflict", str(exc), 409) from None


def post_decision(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    revision, action = body.get("revision"), body.get("action")
    if type(revision) is not int or revision < 1 or action not in ("edit", "plan", "approve", "skip"):
        raise ServiceError("invalid", "Give a revision and a review action", 400)
    try:
        return delivery.decide(store, params["id"], body, clock)
    except DraftConflict as exc:
        raise ServiceError("conflict", str(exc), 409) from None


def post_stats(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    if get(store, params["id"]) is None:
        raise ServiceError("not_found", "no such email", 404)
    return {"stats": delivery.refresh_stats(store, clock, params["id"])}


ROUTES = [
    Route("/v1/media/email/providers", media_endpoint(get_providers), methods=["GET"]),
    Route("/v1/media/email", media_endpoint(get_email), methods=["GET"]),
    Route("/v1/media/email/accounts", media_endpoint(post_account), methods=["POST"]),
    Route("/v1/media/email/accounts/{id}", media_endpoint(put_account), methods=["PUT"]),
    Route("/v1/media/email/accounts/{id}", media_endpoint(delete_account), methods=["DELETE"]),
    Route("/v1/media/email/accounts/{id}/audiences", media_endpoint(get_audiences), methods=["GET"]),
    Route("/v1/media/email/providers/{id}/oauth/start", media_endpoint(start_oauth), methods=["POST"]),
    Route("/v1/media/email/drafts", media_endpoint(post_draft), methods=["POST"]),
    Route("/v1/media/email/versions", media_endpoint(post_version), methods=["POST"]),
    Route("/v1/media/email/drafts/{id}", media_endpoint(get_draft), methods=["GET"]),
    Route("/v1/media/email/drafts/{id}/decision", media_endpoint(post_decision), methods=["POST"]),
    Route("/v1/media/email/drafts/{id}/stats", media_endpoint(post_stats), methods=["POST"]),
]
