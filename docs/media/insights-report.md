Media insights report contract, v1 (shared by brindle and pawdelta-web)

Route: POST /media-insights. It sits next to the other telemetry routes (/active, /usage) and uses the same request-header check, rate limit style and own-network handling as /usage.

Sent by: the brindle engine, once a day per Media team, from staff installs or from customer installs where the team has turned on `share_anonymous_results` in Media settings. Customer sharing is off by default. The existing usage telemetry controls also apply.

Body (JSON):
{
  "v": 1,
  "install": "<the same anonymous install id /usage sends>",
  "team": "<sha256 of the local Media team id, salted with the install id; never the raw id>",
  "day": "YYYY-MM-DD (UTC)",
  "suggestions": {"shown": int, "accepted": int, "dismissed": int, "posted": int},
  "sources": {"company": int, "hn": int, "gdelt": int, "bluesky": int},
  "visibility": [{"network": "x|bluesky|linkedin|instagram|facebook|youtube|tiktok", "posts": int, "median_ratio": float}],
  "choices": [{"feature": "topic_kind|weekday|hour|format|length|hashtags|platform", "bucket": "<the insights bucket name>", "wins": int, "losses": int}],
  "results": [{"network": "...", "format": "...", "topic_kind": "...", "hour": int, "from_suggestion": bool, "ratio": float|null}]
}

Never sent: post text, topic titles, links, handles, account names, team names, emails or any free text. The server rejects unknown keys and any string outside the enums or bucket names.

Server: stores the body keyed by (team hash, day); a re-send for the same pair replaces the earlier one. Rows are kept 400 days.

Each row covers one UTC day. Source and suggestion activity count on the day they occurred. Posted suggestions, visibility, choice wins and losses, and results belong to the publication day, including when a reward arrives later. The Media pass rebuilds today and the preceding three UTC days and sends only rows whose bodies differ from the last acknowledged version.
