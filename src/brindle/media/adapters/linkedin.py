"""LinkedIn organic posts via its versioned REST API."""

from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from brindle.media.adapters import HttpClient, PendingPublish, PublishError, PublishingAdapter
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, Media, MediaKind, Platform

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
        asset = None
        if draft.media:
            item = draft.media[0]
            if item.kind is MediaKind.VIDEO:
                with self._preparing_media():
                    video = self._upload_video(account, item)
                return self._video_post(account, draft, video, 0)
            with self._preparing_media():
                asset = self._upload_image(account, item)
        return self._post(account, draft, asset)

    def _post(self, account: Account, draft: Draft, asset: str | None) -> tuple[str, str]:
        body: dict[str, Any] = {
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
        }
        if asset:
            media = {"id": asset}
            if draft.media[0].kind is MediaKind.IMAGE and draft.media[0].alt:
                media["altText"] = draft.media[0].alt
            body["content"] = {"media": media}
        response = self._request(
            account, "POST", f"{_REST}/posts", headers=self._headers(), body=body,
        )
        remote_id = next((value for key, value in response.headers.items()
                          if key.lower() == "x-restli-id"), "")
        return remote_id, f"https://www.linkedin.com/feed/update/{remote_id}/"

    def _upload_image(self, account: Account, item: Media) -> str:
        with self._media_file(item) as (stream, size, content_type):
            initialized = self._request(
                account, "POST", f"{_REST}/images?action=initializeUpload", headers=self._headers(),
                body={"initializeUploadRequest": {"owner": self.author}},
            ).body["value"]
            self._send_media(account, "PUT", initialized["uploadUrl"], stream, size, content_type)
        image = initialized["image"]
        if not isinstance(image, str) or not image.startswith("urn:li:image:"):
            raise PublishError("blocked")
        return image

    def _upload_video(self, account: Account, item: Media) -> str:
        with self._media_file(item) as (stream, size, _):
            initialized = self._request(
                account, "POST", f"{_REST}/videos?action=initializeUpload", headers=self._headers(),
                body={"initializeUploadRequest": {"owner": self.author, "fileSizeBytes": size,
                                                  "uploadCaptions": False, "uploadThumbnail": False}},
            ).body["value"]
            part_ids = []
            for part in initialized["uploadInstructions"]:
                first, last = part["firstByte"], part["lastByte"]
                if not (stream.tell() == first <= last < size):
                    raise PublishError("blocked")
                uploaded = self._send_media(account, "PUT", part["uploadUrl"], stream, last - first + 1,
                                            "application/octet-stream")
                etag = next((v for k, v in uploaded.headers.items() if k.lower() == "etag"), "").strip('"')
                if not etag:
                    raise PublishError("blocked")
                part_ids.append(etag)
            if stream.tell() != size:
                raise PublishError("blocked")
        video = initialized["video"]
        self._request(
            account, "POST", f"{_REST}/videos?action=finalizeUpload", headers=self._headers(),
            body={"finalizeUploadRequest": {"video": video, "uploadToken": initialized["uploadToken"],
                                            "uploadedPartIds": part_ids}},
        )
        return video

    def _video_post(self, account: Account, draft: Draft, video: str, checks: int) -> tuple[str, str]:
        with self._preparing_media():
            status = self._request(
                account, "GET", f"{_REST}/videos/{quote(video, safe='')}", headers=self._headers(),
            ).body["status"]
        if status == "AVAILABLE":
            return self._post(account, draft, video)
        if status in ("PROCESSING", "WAITING_UPLOAD") and checks < 24:
            raise PendingPublish({"video": video, "checks": checks + 1})
        raise PublishError("blocked")

    def _resume(self, account: Account, draft: Draft, state: dict[str, Any], now: datetime) -> tuple[str, str]:
        return self._video_post(account, draft, state["video"], state["checks"])
