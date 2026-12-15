"""LinkedIn organic posts via its versioned REST API."""

from datetime import datetime

from brindle.media.adapters import HttpClient, PublishError, PublishingAdapter
from brindle.media.types import Account, Draft, Platform


class LinkedInAdapter(PublishingAdapter):
    platform = Platform.LINKEDIN

    def __init__(self, client: HttpClient | None = None, *, author: str = "",
                 api_version: str = "", dry_run: bool = True) -> None:
        super().__init__(client, dry_run=dry_run)
        self.author = author
        self.api_version = api_version

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        if not self.author.startswith(("urn:li:person:", "urn:li:organization:")) or not self.api_version:
            raise PublishError("blocked")
        response = self._request(
            account, "POST", "https://api.linkedin.com/rest/posts",
            headers={"LinkedIn-Version": self.api_version, "X-Restli-Protocol-Version": "2.0.0"},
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
