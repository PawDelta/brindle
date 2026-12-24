from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from brindle.media.adapters import HttpResponse
from brindle.media.adapters.bluesky import BlueskyAdapter
from brindle.media.adapters.linkedin import LinkedInAdapter
from brindle.media.adapters.x import XAdapter
from brindle.media.metrics import PostStats
from brindle.media.types import Account, Platform


class RecordedHttp:
    def __init__(self, responses):
        self.responses = responses

    def request(self, method, url, *, account, json, headers):
        parts = urlsplit(url)
        metric = parse_qs(parts.query).get("queryType", [None])[0]
        key = (parts.hostname, parts.path, metric)
        if method == "GET" and key in self.responses:
            return HttpResponse(200, self.responses[key])
        return HttpResponse(404)


@pytest.mark.variant("An X batch lookup can return a missing-id error beside a valid tweet with zero replies.")
def test_x_reads_public_metrics_from_v2_lookup():
    posted_at = datetime(2026, 12, 12, 10, 30, tzinfo=timezone.utc)
    post_id = "1867872065457332230"
    missing_id = "1867872065457332231"
    http = RecordedHttp({("api.x.com", "/2/tweets", None): {
        "data": [{
            "id": post_id, "text": "Release notes", "created_at": "2026-12-12T10:30:00.000Z",
            "public_metrics": {
                "retweet_count": 7, "reply_count": 0, "like_count": 15, "quote_count": 2,
                "bookmark_count": 1, "impression_count": 412,
            },
        }],
        "errors": [{"resource_id": missing_id, "title": "Not Found Error"}],
    }})
    adapter = XAdapter(http, dry_run=False, account=Account("x", Platform.X, "team", dry_run=False))

    assert adapter.read_stats([post_id, missing_id]) == [
        PostStats(post_id, Platform.X, posted_at, impressions=412, likes=15, reposts=7, replies=0),
    ]


def test_bluesky_reads_engagement_with_missing_impressions():
    uri = "at://did:plc:team/app.bsky.feed.post/3lbx2l7mrxs2g"
    posted_at = datetime(2026, 12, 12, 10, 30, tzinfo=timezone.utc)
    http = RecordedHttp({("public.api.bsky.app", "/xrpc/app.bsky.feed.getPosts", None): {
        "posts": [{
            "uri": uri, "cid": "bafyreibexample", "author": {"did": "did:plc:team", "handle": "team.example"},
            "record": {"$type": "app.bsky.feed.post", "text": "Release notes", "createdAt": "2026-12-12T10:30:00Z"},
            "indexedAt": "2026-12-12T10:30:09Z", "likeCount": 8, "repostCount": 0, "replyCount": 3,
        }],
    }})

    assert BlueskyAdapter(http, dry_run=False).read_stats([uri]) == [
        PostStats(uri, Platform.BLUESKY, posted_at, impressions=None, likes=8, reposts=0, replies=3),
    ]


def test_linkedin_reads_organization_share_statistics():
    post_id = "urn:li:share:7132564752928563200"
    author = "urn:li:organization:2414183"
    http = RecordedHttp({
        ("api.linkedin.com", f"/rest/posts/{quote(post_id, safe='')}", None): {
            "id": post_id, "author": author, "publishedAt": 1634790968774, "lifecycleState": "PUBLISHED",
        },
        ("api.linkedin.com", "/rest/organizationalEntityShareStatistics", None): {
            "elements": [{
                "organizationalEntity": author, "share": post_id,
                "totalShareStatistics": {
                    "clickCount": 78, "commentCount": 24, "engagement": 0.022886324947985624,
                    "impressionCount": 5287, "likeCount": 14, "shareCount": 5,
                },
            }],
            "paging": {"count": 10, "links": [], "start": 0},
        },
    })
    account = Account("linkedin", Platform.LINKEDIN, "team", dry_run=False)
    adapter = LinkedInAdapter(http, author=author, api_version="202609", account=account, dry_run=False)
    posted_at = datetime(2021, 10, 21, 4, 36, 8, 774000, tzinfo=timezone.utc)

    assert adapter.read_stats([post_id]) == [
        PostStats(post_id, Platform.LINKEDIN, posted_at, impressions=5287, likes=14, reposts=5, replies=24, clicks=78),
    ]


def test_linkedin_reads_individual_member_analytics():
    post_id = "urn:li:ugcPost:7325786486870552578"
    author = "urn:li:person:team"
    metric_path = "/rest/memberCreatorPostAnalytics"
    counts = {"IMPRESSION": 310, "REACTION": 12, "RESHARE": 2, "COMMENT": 0,
              "LINK_CLICKS": 5, "PROFILE_VIEW_FROM_CONTENT": 1}
    http = RecordedHttp({
        ("api.linkedin.com", f"/rest/posts/{quote(post_id, safe='')}", None): {
            "id": post_id, "author": author, "publishedAt": 1634790968774, "lifecycleState": "PUBLISHED",
        },
        **{
            ("api.linkedin.com", metric_path, metric): {
                "elements": [{
                    "count": count,
                    "metricType": {"com.linkedin.adsexternalapi.memberanalytics.v1.CreatorPostAnalyticsMetricTypeV1": metric},
                    "targetEntity": {"ugcPost": post_id},
                }],
            }
            for metric, count in counts.items()
        },
    })
    account = Account("linkedin", Platform.LINKEDIN, "team", dry_run=False)
    adapter = LinkedInAdapter(http, author=author, api_version="202609", account=account, dry_run=False)
    posted_at = datetime(2021, 10, 21, 4, 36, 8, 774000, tzinfo=timezone.utc)

    assert adapter.read_stats([post_id]) == [
        PostStats(post_id, Platform.LINKEDIN, posted_at, impressions=310, likes=12, reposts=2, replies=0,
                  clicks=5, profile_visits=1),
    ]
