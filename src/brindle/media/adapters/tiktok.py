"""TikTok video posts via the Content Posting API (Direct Post, pulled from a URL).

TikTok only accepts the video from a URL on a domain the app has verified,
and an app that has not passed TikTok's audit can only post as "only me".
The privacy level is chosen per draft at approval (``Draft.privacy``, SELF_ONLY
when none) and checked against the creator's allowed levels at send time. TikTok downloads the video after accepting
the request, so a post stays pending until its status says PUBLISH_COMPLETE or
FAILED. For SELF_ONLY posts TikTok never reports a public video id, so those
posts have no stats: ``read_stats`` finds no video and returns nothing for them.
"""

import math
from datetime import datetime
from typing import Any

from brindle.media import files, networks
from brindle.media.adapters import HttpClient, PendingPublish, PublishError, PublishingAdapter, SignInRequired, Unresolved, count, parse_stamp
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, Platform

_API = "https://open.tiktokapis.com/v2"
_MAX_CHECKS = 288  # passes before an unfinished post is given up on
_WHOLE, _CHUNK = 64 * 1024**2, 32 * 1024**2  # the largest upload sent as one part, and the part size above it
_FIELDS = "id,create_time,like_count,comment_count,share_count,view_count"
PRIVACY_LEVELS = networks.TIKTOK_PRIVACY_LEVELS


def _ok(body: dict[str, Any]) -> bool:
    """TikTok answers 200 with an error object; "ok" means it went through."""
    return (body.get("error") or {}).get("code", "ok") == "ok"


class TikTokAdapter(PublishingAdapter):
    platform = Platform.TIKTOK


    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        # A publish id stands for the video until TikTok reports the video's own id.
        videos: dict[str, str] = {}
        for publish_id in post_ids:
            if not publish_id.startswith("v_pub"):
                videos[publish_id] = publish_id
                continue
            status = self._stats_body(f"{_API}/post/publish/status/fetch/", account=self.account,
                                      method="POST", body={"publish_id": publish_id})
            if _ok(status):
                for video_id in (status.get("data") or {}).get("publicaly_available_post_id") or []:
                    videos[str(video_id)] = publish_id
        stats = []
        ids = list(videos)
        for start in range(0, len(ids), 20):
            batch = ids[start:start + 20]
            body = self._stats_body(
                f"{_API}/video/query/?fields={_FIELDS}", account=self.account, method="POST",
                body={"filters": {"video_ids": batch}},
            )
            if not _ok(body):
                continue
            for video in (body.get("data") or {}).get("videos") or []:
                try:
                    video_id = str(video["id"])
                except (KeyError, TypeError):
                    continue
                posted_at = parse_stamp(video.get("create_time"))
                if video_id in batch and posted_at is not None:
                    stats.append(PostStats(
                        videos[video_id], self.platform, posted_at, impressions=count(video.get("view_count")),
                        likes=count(video.get("like_count")), reposts=count(video.get("share_count")),
                        replies=count(video.get("comment_count")),
                    ))
        return stats

    def _creator_info(self, account: Account) -> dict[str, Any]:
        """The creator's allowed privacy levels and longest video, as TikTok requires before every post."""
        try:
            body = self._request(account, "POST", f"{_API}/post/publish/creator_info/query/",
                                 headers={"Content-Type": "application/json; charset=UTF-8"}).body
        except SignInRequired:
            raise
        except PublishError:
            raise PublishError("blocked") from None  # nothing has been posted yet
        data = body.get("data")
        if not _ok(body) or not isinstance(data, dict):
            raise PublishError("blocked")
        return data

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        if len(draft.media) != 1:
            raise PublishError("blocked")
        creator = self._creator_info(account)
        options = creator.get("privacy_level_options")
        longest = creator.get("max_video_post_duration_sec")
        # The level approved for this revision; the safest one until the person picks another.
        privacy = draft.privacy or "SELF_ONLY"
        if privacy not in PRIVACY_LEVELS or not isinstance(options, list) or privacy not in options:
            raise PublishError("blocked")
        seconds = draft.media[0].seconds
        if (isinstance(longest, bool) or not isinstance(longest, int) or longest <= 0
                or not math.isfinite(seconds) or seconds <= 0 or seconds > longest):
            raise PublishError("blocked")
        url = draft.media[0].url
        parts: list[tuple[int, int]] = []
        if files.is_local(url):
            size = files.path_of(url).stat().st_size
            # TikTok takes up to 64 MB whole; more goes in 32 MB parts, the last one carrying the remainder.
            chunk = size if size <= _WHOLE else _CHUNK
            parts = [(n * chunk, size - 1 if n == size // chunk - 1 else (n + 1) * chunk - 1)
                     for n in range(size // chunk)]
            source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk,
                      "total_chunk_count": len(parts)}
        else:
            source = {"source": "PULL_FROM_URL", "video_url": url}
        response = self._request(
            account, "POST", f"{_API}/post/publish/video/init/",
            body={"post_info": {"title": draft.text, "privacy_level": privacy}, "source_info": source},
        )
        if not _ok(response.body):
            raise PublishError("blocked")
        data = response.body["data"]
        for first, last in parts:
            self._put_range(account, data["upload_url"], url, first, last)
        # The video is processed after this answer: wait for the status to confirm it.
        raise PendingPublish({"publish_id": data["publish_id"], "checks": 0})

    def _resume(self, account: Account, draft: Draft, state: dict[str, Any], now: datetime) -> tuple[str, str | None]:
        publish_id = state.get("publish_id")
        checks = state.get("checks")
        if not isinstance(publish_id, str) or not publish_id or not isinstance(checks, int):
            raise PublishError("reconcile_required")
        try:
            body = self._request(account, "POST", f"{_API}/post/publish/status/fetch/",
                                 body={"publish_id": publish_id}).body
            data = body.get("data") if _ok(body) else None
            status = data.get("status") if isinstance(data, dict) else None
        except SignInRequired:
            raise
        except (PublishError, AttributeError, TypeError):
            status = None  # a failed status read says nothing about the post
        if status == "PUBLISH_COMPLETE":
            return publish_id, None
        if status == "FAILED":
            raise PublishError("blocked")
        if checks >= _MAX_CHECKS:
            raise Unresolved({"publish_id": publish_id, "checks": checks})
        raise PendingPublish({"publish_id": publish_id, "checks": checks + 1})
