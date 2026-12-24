"""Facebook Page posts via the Pages API: text with a link, or a photo."""

import re
from datetime import datetime
from urllib.parse import quote, urlencode

from brindle.media import files
from brindle.media.adapters import HttpClient, PublishError, PublishingAdapter, count, parse_stamp
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, Platform

_GRAPH = "https://graph.facebook.com"
_URL = re.compile(r"https?://[^\s<>]+", re.I)
_FIELDS = "created_time,shares,reactions.summary(true).limit(0),comments.summary(true).limit(0)"


class FacebookAdapter(PublishingAdapter):
    platform = Platform.FACEBOOK

    def __init__(self, client: HttpClient | None = None, *, page_id: str = "",
                 api_version: str = "v26.0", dry_run: bool = True, account: Account | None = None) -> None:
        super().__init__(client, dry_run=dry_run, account=account)
        self.page_id = page_id
        self.base = f"{_GRAPH}/{api_version}"

    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        stats = []
        for post_id in post_ids:
            node = quote(post_id, safe="")
            post = self._stats_body(f"{self.base}/{node}?{urlencode({'fields': _FIELDS})}", account=self.account)
            posted_at = parse_stamp(post.get("created_time"))
            if post.get("id") != post_id or posted_at is None:
                continue
            insights = self._stats_body(
                f"{self.base}/{node}/insights?{urlencode({'metric': 'post_impressions'})}", account=self.account,
            )
            try:
                impressions = count(insights["data"][0]["values"][0]["value"])
            except (KeyError, IndexError, TypeError):
                impressions = None
            stats.append(PostStats(
                post_id, self.platform, posted_at, impressions=impressions,
                likes=count(post.get("reactions", {}).get("summary", {}).get("total_count")),
                reposts=count(post.get("shares", {}).get("count")),
                replies=count(post.get("comments", {}).get("summary", {}).get("total_count")),
            ))
        return stats

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        if not self.page_id.isdigit():
            raise PublishError("blocked")
        node = f"{self.base}/{self.page_id}"
        if draft.media:
            if len(draft.media) != 1:
                raise PublishError("blocked")
            photo = {"url": draft.media[0].url, "caption": draft.text, "published": True}
            if draft.media[0].alt:
                photo["alt_text_custom"] = draft.media[0].alt
            if files.is_local(draft.media[0].url):
                # a file added here goes as the multipart "source" instead of an address Facebook fetches
                fields = {key: "true" if value is True else value for key, value in photo.items() if key != "url"}
                body = self._post_file(account, f"{node}/photos", fields, draft.media[0].url).body
            else:
                body = self._request(account, "POST", f"{node}/photos", body=photo).body
            remote_id = body.get("post_id") or body["id"]
        else:
            body = {"message": draft.text}
            link = _URL.search(draft.text)
            if link:
                body["link"] = link[0].rstrip(".,!?;:)")
            remote_id = self._request(account, "POST", f"{node}/feed", body=body).body["id"]
        return remote_id, f"https://www.facebook.com/{remote_id}"
