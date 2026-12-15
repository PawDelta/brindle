"""X API v2 posts, replies and direct messages."""

from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from brindle.media.adapters import PublishError, PublishingAdapter
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, DraftKind, Platform


class XAdapter(PublishingAdapter):
    platform = Platform.X

    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        stats = []
        for start in range(0, len(post_ids), 100):
            ids = post_ids[start:start + 100]
            query = urlencode({"ids": ",".join(ids), "tweet.fields": "created_at,public_metrics"})
            body = self._stats_body(f"https://api.x.com/2/tweets?{query}", account=self.account)
            for post in body.get("data", []):
                try:
                    post_id = post["id"]
                    posted_at = datetime.fromisoformat(post["created_at"])
                    counts = post["public_metrics"]
                    if post_id in ids and posted_at.tzinfo is not None:
                        stats.append(PostStats(
                            post_id, self.platform, posted_at,
                            impressions=counts.get("impression_count"), likes=counts.get("like_count"),
                            reposts=counts.get("repost_count", counts.get("retweet_count")),
                            replies=counts.get("reply_count"),
                        ))
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
        return stats

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        body: dict[str, Any] = {"text": draft.text}
        if draft.kind in (DraftKind.REPLY, DraftKind.DM):
            if not draft.target or not (draft.target.isascii() and draft.target.isdecimal()):
                raise PublishError("blocked")
        if draft.kind is DraftKind.DM:
            url = f"https://api.x.com/2/dm_conversations/with/{draft.target}/messages"
            response = self._request(account, "POST", url, body=body)
            return response.body["data"]["dm_event_id"], None
        if draft.kind is DraftKind.REPLY:
            body["reply"] = {"in_reply_to_tweet_id": draft.target}
        response = self._request(account, "POST", "https://api.x.com/2/tweets", body=body)
        remote_id = response.body["data"]["id"]
        return remote_id, f"https://x.com/i/web/status/{remote_id}"
