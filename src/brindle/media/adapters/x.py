"""X API v2 posts, replies and direct messages."""

from base64 import b64encode
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from brindle.media.adapters import PendingPublish, PublishError, PublishingAdapter
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, DraftKind, Media, MediaKind, Platform

_UPLOAD = "https://api.x.com/2/media/upload"
_METADATA = "https://api.x.com/2/media/metadata"
_SEGMENT = 4_000_000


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
        with self._preparing_media():
            media_ids = [self._upload_attachment(account, item) for item in draft.media]
        return self._post(account, draft, media_ids)

    def _post(self, account: Account, draft: Draft, media_ids: list[str]) -> tuple[str, str]:
        body: dict[str, Any] = {"text": draft.text}
        if draft.kind is DraftKind.REPLY:
            body["reply"] = {"in_reply_to_tweet_id": draft.target}
        if media_ids:
            body["media"] = {"media_ids": media_ids}
        response = self._request(account, "POST", "https://api.x.com/2/tweets", body=body)
        remote_id = response.body["data"]["id"]
        return remote_id, f"https://x.com/i/web/status/{remote_id}"

    def _upload_attachment(self, account: Account, item: Media) -> str:
        with self._media_file(item) as (stream, size, content_type):
            if item.kind is MediaKind.IMAGE:
                response = self._request(account, "POST", _UPLOAD, body={
                    "media_category": "tweet_image", "media": b64encode(stream.read()).decode("ascii"),
                })
                media_id = response.body["data"]["id"]
                if item.alt:
                    self._request(account, "POST", _METADATA, body={
                        "id": media_id, "metadata": {"alt_text": {"text": item.alt}},
                    })
                return media_id
            response = self._request(account, "POST", f"{_UPLOAD}/initialize", body={
                "media_category": "tweet_video", "media_type": content_type, "total_bytes": size,
            })
            media_id = response.body["data"]["id"]
            if not isinstance(media_id, str) or not (media_id.isascii() and media_id.isdecimal()):
                raise PublishError("blocked")
            for index, segment in enumerate(iter(lambda: stream.read(_SEGMENT), b"")):
                self._request(account, "POST", f"{_UPLOAD}/{media_id}/append", body={
                    "segment_index": index, "media": b64encode(segment).decode("ascii"),
                })
        response = self._request(account, "POST", f"{_UPLOAD}/{media_id}/finalize")
        self._check_processing(media_id, response.body["data"], 0)
        return media_id

    def _check_processing(self, media_id: str, data: dict, checks: int) -> None:
        info = data.get("processing_info")
        if info is None or info["state"] == "succeeded":
            return
        if info["state"] in ("pending", "in_progress") and checks < 24:
            raise PendingPublish({"media_id": media_id, "checks": checks + 1})
        raise PublishError("blocked")

    def _resume(self, account: Account, draft: Draft, state: dict[str, Any], now: datetime) -> tuple[str, str]:
        with self._preparing_media():
            media_id = state["media_id"]
            query = urlencode({"media_id": media_id, "command": "STATUS"})
            response = self._request(account, "GET", f"{_UPLOAD}?{query}")
            self._check_processing(media_id, response.body["data"], state["checks"])
        return self._post(account, draft, [media_id])
