"""Instagram posts for business and creator accounts via the Instagram Graph API.

Publishing is two calls: create a media container from a public image or
video URL, then publish it. An image or video is required (see networks.py).
"""

from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode

from brindle.media import files
from brindle.media.adapters import HttpClient, PendingPublish, PublishError, PublishingAdapter, SignInRequired, Unresolved, count, parse_stamp
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, MediaKind, Platform

_GRAPH = "https://graph.facebook.com"
_MAX_CHECKS = 288  # passes before an unfinished video is given up on


class InstagramAdapter(PublishingAdapter):
    platform = Platform.INSTAGRAM

    def __init__(self, client: HttpClient | None = None, *, ig_user_id: str = "",
                 api_version: str = "v26.0", dry_run: bool = True, account: Account | None = None) -> None:
        super().__init__(client, dry_run=dry_run, account=account)
        self.ig_user_id = ig_user_id
        self.base = f"{_GRAPH}/{api_version}"

    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        stats = []
        for post_id in post_ids:
            node = quote(post_id, safe="")
            query = urlencode({"fields": "timestamp,like_count,comments_count"})
            post = self._stats_body(f"{self.base}/{node}?{query}", account=self.account)
            posted_at = parse_stamp(post.get("timestamp"))
            if post.get("id") != post_id or posted_at is None:
                continue
            insights = self._stats_body(
                f"{self.base}/{node}/insights?{urlencode({'metric': 'views,shares'})}", account=self.account,
            )
            values = {}
            for metric in insights.get("data", []):
                try:
                    values[metric["name"]] = count(metric["values"][0]["value"])
                except (KeyError, IndexError, TypeError):
                    continue
            stats.append(PostStats(
                post_id, self.platform, posted_at, impressions=values.get("views"),
                likes=count(post.get("like_count")), reposts=values.get("shares"),
                replies=count(post.get("comments_count")),
            ))
        return stats

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        if not self.ig_user_id.isdigit() or len(draft.media) != 1:
            raise PublishError("blocked")
        media = draft.media[0]
        if files.is_local(media.url):
            raise PublishError("blocked")   # Instagram only fetches from a public address (files.NEEDS_HOSTING)
        node = f"{self.base}/{self.ig_user_id}"
        body = {"caption": draft.text}
        if media.kind is MediaKind.VIDEO:
            body.update({"media_type": "REELS", "video_url": media.url})
        else:
            body["image_url"] = media.url
            if media.alt:
                body["alt_text"] = media.alt
        container = self._request(account, "POST", f"{node}/media", body=body).body["id"]
        if media.kind is MediaKind.VIDEO:
            # A video container processes after upload: keep its id and resume it on a later pass.
            raise PendingPublish({"container": container, "checks": 0})
        return self._publish_container(account, container)

    def _resume(self, account: Account, draft: Draft, state: dict[str, Any], now: datetime) -> tuple[str, str | None]:
        container = state.get("container")
        checks = state.get("checks")
        if not isinstance(container, str) or not container or not isinstance(checks, int):
            raise PublishError("reconcile_required")
        try:
            status = self._request(
                account, "GET", f"{self.base}/{quote(container, safe='')}?fields=status_code",
            ).body.get("status_code")
        except SignInRequired:
            raise
        except PublishError:
            status = "IN_PROGRESS"  # a failed status read says nothing about the container
        if status == "FINISHED":
            return self._publish_container(account, container)
        if status in ("ERROR", "EXPIRED"):
            raise PublishError("blocked")
        if checks >= _MAX_CHECKS:
            raise Unresolved({"container": container, "checks": checks})
        raise PendingPublish({"container": container, "checks": checks + 1})

    def _publish_container(self, account: Account, container: str) -> tuple[str, str | None]:
        node = f"{self.base}/{self.ig_user_id}"
        remote_id = self._request(account, "POST", f"{node}/media_publish", body={"creation_id": container}).body["id"]
        permalink = self._stats_body(
            f"{self.base}/{quote(remote_id, safe='')}?fields=permalink", account=account,
        ).get("permalink")
        return remote_id, permalink if isinstance(permalink, str) else None
