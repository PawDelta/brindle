"""AT Protocol writes via the connected account's PDS."""

import re
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any
from urllib.parse import urlencode

from brindle.media.adapters import HttpClient, PublishError, PublishingAdapter
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, DraftKind, Media, MediaKind, Platform

_POST = "app.bsky.feed.post"
_GET_POSTS = "https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts"
_TID_ALPHABET = "234567abcdefghijklmnopqrstuvwxyz"
_URL = re.compile(r"https?://[^\s<>]+", re.I)


def _link_facets(text: str) -> list[dict[str, Any]]:
    """Bluesky shows an address as a link only where a facet marks its UTF-8 bytes."""
    facets = []
    for match in _URL.finditer(text):
        url = match[0].rstrip(".,!?;:")
        # a closing parenthesis is the address's own only where the address opened one
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1].rstrip(".,!?;:")
        start = len(text[:match.start()].encode())
        facets.append({"index": {"byteStart": start, "byteEnd": start + len(url.encode())},
                       "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}]})
    return facets


def record_key(item_id: str) -> str:
    value = int.from_bytes(sha256(item_id.encode("utf-8")).digest()[:8], "big") >> 1
    return "".join(_TID_ALPHABET[(value >> shift) & 31] for shift in range(60, -1, -5))


class BlueskyAdapter(PublishingAdapter):
    platform = Platform.BLUESKY

    def __init__(self, client: HttpClient | None = None, *, did: str = "",
                 pds: str = "https://bsky.social", dry_run: bool = True,
                 account: Account | None = None) -> None:
        super().__init__(client, dry_run=dry_run, account=account)
        self.did = did
        self.xrpc = f"{pds.rstrip('/')}/xrpc"

    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        stats = []
        for start in range(0, len(post_ids), 25):
            uris = post_ids[start:start + 25]
            query = urlencode({"uris": uris}, doseq=True)
            body = self._stats_body(f"{_GET_POSTS}?{query}")
            for post in body.get("posts", []):
                try:
                    uri = post["uri"]
                    posted_at = datetime.fromisoformat(post["record"]["createdAt"])
                    if uri in uris and posted_at.tzinfo is not None:
                        stats.append(PostStats(
                            uri, self.platform, posted_at, likes=post.get("likeCount"),
                            reposts=post.get("repostCount"), replies=post.get("replyCount"),
                        ))
                except (KeyError, TypeError, ValueError):
                    continue
        return stats

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        if draft.kind is DraftKind.DM:
            if not draft.target:
                raise PublishError("blocked")
            # Warm DM targets are IDs of established conversations.
            response = self._request(
                account, "POST", f"{self.xrpc}/chat.bsky.convo.sendMessage",
                body={"convoId": draft.target, "message": {"text": draft.text}},
                headers={"atproto-proxy": "did:web:api.bsky.chat#bsky_chat"},
            )
            return response.body["id"], None
        if not self.did.startswith("did:"):
            raise PublishError("blocked")
        record: dict[str, Any] = {
            "$type": _POST,
            "text": draft.text,
            "createdAt": now.astimezone(timezone.utc).isoformat(),
        }
        if facets := _link_facets(draft.text):
            record["facets"] = facets
        with self._preparing_media():
            if draft.kind is DraftKind.REPLY:
                record["reply"] = self._reply_ref(draft.target)
            if draft.media:
                record["embed"] = self._embed(account, draft.media)
        create = {"repo": self.did, "collection": _POST, "record": record}
        if draft.item_id:
            create["rkey"] = record_key(draft.item_id)
        response = self._request(
            account, "POST", f"{self.xrpc}/com.atproto.repo.createRecord",
            body=create,
        )
        remote_id = response.body["uri"]
        actor, collection, key = remote_id.removeprefix("at://").split("/")
        if not remote_id.startswith("at://") or collection != _POST or not actor or not key:
            raise PublishError("reconcile_required")
        return remote_id, f"https://bsky.app/profile/{actor}/post/{key}"

    def _embed(self, account: Account, media: tuple[Media, ...]) -> dict[str, Any]:
        if media[0].kind is MediaKind.VIDEO:
            return {"$type": "app.bsky.embed.video", **self._blob(account, media[0], "video")}
        return {"$type": "app.bsky.embed.images", "images": [
            self._blob(account, item, "image") for item in media
        ]}

    def _blob(self, account: Account, item: Media, key: str) -> dict[str, Any]:
        with self._media_file(item) as (stream, size, content_type):
            response = self._send_media(account, "POST", f"{self.xrpc}/com.atproto.repo.uploadBlob",
                                        stream, size, content_type)
        blob = {key: response.body["blob"], "alt": item.alt}
        if item.width and item.height:
            blob["aspectRatio"] = {"width": item.width, "height": item.height}
        return blob

    def _reply_ref(self, target: str | None) -> dict[str, Any]:
        if not target or not target.startswith("at://"):
            raise PublishError("blocked")
        query = urlencode({"uris": target})
        response = self._request(
            None, "GET", f"{_GET_POSTS}?{query}",
        )
        posts = response.body.get("posts", [])
        if not posts or posts[0].get("uri") != target:
            raise PublishError("blocked")
        post = posts[0]
        parent = {"uri": post["uri"], "cid": post["cid"]}
        root = post["record"].get("reply", {}).get("root", parent)
        return {"parent": parent, "root": root}
