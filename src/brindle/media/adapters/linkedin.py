"""LinkedIn organic posts via its versioned REST API."""

from datetime import datetime, timezone
from urllib.parse import quote

from brindle.media.adapters import HttpClient, PublishError, PublishingAdapter
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, Platform

_REST = "https://api.linkedin.com/rest"
_SHARE_METRICS = {
    "impressions": "impressionCount", "likes": "likeCount", "reposts": "shareCount",
    "replies": "commentCount", "clicks": "clickCount",
}
_MEMBER_METRICS = {
    "impressions": "IMPRESSION", "likes": "REACTION", "reposts": "RESHARE",
    "replies": "COMMENT", "clicks": "LINK_CLICKS", "profile_visits": "PROFILE_VIEW_FROM_CONTENT",
}


class LinkedInAdapter(PublishingAdapter):
    platform = Platform.LINKEDIN

    def __init__(self, client: HttpClient | None = None, *, author: str = "",
                 api_version: str = "", dry_run: bool = True, account: Account | None = None) -> None:
        super().__init__(client, dry_run=dry_run, account=account)
        self.author = author
        self.api_version = api_version

    def _headers(self) -> dict[str, str]:
        return {"LinkedIn-Version": self.api_version, "X-Restli-Protocol-Version": "2.0.0"}

    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        if not self.author.startswith(("urn:li:person:", "urn:li:organization:")) or not self.api_version:
            return []
        stats = []
        for post_id in post_ids:
            if not post_id.startswith(("urn:li:share:", "urn:li:ugcPost:")):
                continue
            kind = post_id.split(":")[2]
            encoded = quote(post_id, safe="")
            post = self._stats_body(f"{_REST}/posts/{encoded}", account=self.account, headers=self._headers())
            if post.get("id") != post_id or post.get("author") != self.author:
                continue
            try:
                posted_at = datetime.fromtimestamp(post["publishedAt"] / 1000, timezone.utc)
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
            values = (self._organization_stats(post_id, kind, encoded)
                      if self.author.startswith("urn:li:organization:") else self._member_stats(kind, encoded))
            if values:
                stats.append(PostStats(post_id, self.platform, posted_at, **values))
        return stats

    def _organization_stats(self, post_id: str, kind: str, encoded: str) -> dict[str, int | None]:
        author = quote(self.author, safe="")
        posts = f"shares=List({encoded})" if kind == "share" else f"ugcPosts[0]={encoded}"
        url = f"{_REST}/organizationalEntityShareStatistics?q=organizationalEntity&organizationalEntity={author}&{posts}"
        elements = self._stats_body(url, account=self.account, headers=self._headers()).get("elements")
        if not isinstance(elements, list):
            return {}
        for entry in elements:
            if entry.get(kind) == post_id:
                counts = entry.get("totalShareStatistics", {})
                return {name: counts.get(field) for name, field in _SHARE_METRICS.items()}
        # LinkedIn omits shares with no actions or impressions.
        return dict.fromkeys(_SHARE_METRICS, 0) if not elements else {}

    def _member_stats(self, kind: str, encoded: str) -> dict[str, int | None]:
        url = f"{_REST}/memberCreatorPostAnalytics?q=entity&entity=({kind}:{encoded})&aggregation=TOTAL"
        values = {}
        for name, metric in _MEMBER_METRICS.items():
            elements = self._stats_body(
                f"{url}&queryType={metric}", account=self.account, headers=self._headers(),
            ).get("elements", [])
            if elements and isinstance(elements[0].get("count"), int):
                values[name] = elements[0]["count"]
        return values

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        if not self.author.startswith(("urn:li:person:", "urn:li:organization:")) or not self.api_version:
            raise PublishError("blocked")
        response = self._request(
            account, "POST", f"{_REST}/posts",
            headers=self._headers(),
            body={
                "author": self.author,
                "commentary": draft.text,
                "visibility": "PUBLIC",
                "distribution": {
                    "feedDistribution": "MAIN_FEED",
                    "targetEntities": [],
                    "thirdPartyDistributionChannels": [],
                },
                "lifecycleState": "PUBLISHED",
                "isReshareDisabledByAuthor": False,
            },
        )
        remote_id = next((value for key, value in response.headers.items()
                          if key.lower() == "x-restli-id"), "")
        return remote_id, f"https://www.linkedin.com/feed/update/{remote_id}/"
