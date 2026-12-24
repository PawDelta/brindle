"""YouTube video uploads via the Data API's resumable upload.

Step one sends the title, description and visibility and gets an upload URL;
step two streams the video there through the transport's ``put_media``.
Projects that have not passed YouTube's API audit can only upload private
videos, so visibility defaults to private.
"""

from datetime import datetime
from urllib.parse import urlencode

from brindle.media.adapters import HttpClient, PublishError, PublishingAdapter, count, parse_stamp
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Draft, Platform

_API = "https://www.googleapis.com/youtube/v3"
_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
VISIBILITIES = ("private", "unlisted", "public")


class YouTubeAdapter(PublishingAdapter):
    platform = Platform.YOUTUBE

    def __init__(self, client: HttpClient | None = None, *, visibility: str = "private",
                 dry_run: bool = True, account: Account | None = None) -> None:
        super().__init__(client, dry_run=dry_run, account=account)
        if visibility not in VISIBILITIES:
            raise ValueError("Unknown YouTube visibility")
        self.visibility = visibility

    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        stats = []
        for start in range(0, len(post_ids), 50):
            ids = post_ids[start:start + 50]
            query = urlencode({"part": "snippet,statistics", "id": ",".join(ids)})
            for video in self._stats_body(f"{_API}/videos?{query}", account=self.account).get("items", []):
                try:
                    video_id = video["id"]
                    posted_at = parse_stamp(video["snippet"]["publishedAt"])
                    counts = video["statistics"]
                except (KeyError, TypeError):
                    continue
                if video_id in ids and posted_at is not None:
                    # YouTube reports views, not impressions: views is the closest figure.
                    stats.append(PostStats(
                        video_id, self.platform, posted_at, impressions=count(counts.get("viewCount")),
                        likes=count(counts.get("likeCount")), replies=count(counts.get("commentCount")),
                    ))
        return stats

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        if len(draft.media) != 1 or not draft.title:
            raise PublishError("blocked")
        init = self._request(
            account, "POST", f"{_UPLOAD}?{urlencode({'uploadType': 'resumable', 'part': 'snippet,status'})}",
            body={
                "snippet": {"title": draft.title, "description": draft.text},
                "status": {"privacyStatus": self.visibility, "selfDeclaredMadeForKids": False},
            },
            headers={"X-Upload-Content-Type": "video/*"},
        )
        upload_url = next((value for key, value in init.headers.items() if key.lower() == "location"), "")
        if not upload_url.startswith(_UPLOAD):
            raise PublishError("blocked")
        remote_id = self._upload(account, upload_url, draft.media[0].url, "video/*").body["id"]
        return remote_id, f"https://www.youtube.com/watch?v={remote_id}"
