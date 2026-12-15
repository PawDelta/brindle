"""AT Protocol writes via the connected account's PDS."""

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from brindle.media.adapters import HttpClient, PublishError, PublishingAdapter
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, DraftKind, Platform

_POST = "app.bsky.feed.post"
_GET_POSTS = "https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts"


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
        if draft.kind is DraftKind.REPLY:
            record["reply"] = self._reply_ref(draft.target)
        response = self._request(
            account, "POST", f"{self.xrpc}/com.atproto.repo.createRecord",
            body={"repo": self.did, "collection": _POST, "record": record},
        )
        remote_id = response.body["uri"]
        actor, collection, key = remote_id.removeprefix("at://").split("/")
        if not remote_id.startswith("at://") or collection != _POST or not actor or not key:
            raise PublishError("reconcile_required")
        return remote_id, f"https://bsky.app/profile/{actor}/post/{key}"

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
