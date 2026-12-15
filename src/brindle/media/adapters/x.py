"""X API v2 posts, replies and direct messages."""

from datetime import datetime
from typing import Any

from brindle.media.adapters import PublishError, PublishingAdapter
from brindle.media.types import Account, Draft, DraftKind, Platform


class XAdapter(PublishingAdapter):
    platform = Platform.X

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
