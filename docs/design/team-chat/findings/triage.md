# Phase 1 findings: triage

This covers the 32 findings merged so far (fake-daemon, threads-attachments, settings-off, library-rules). Each one was checked against the code and spec.md. Findings from inbox-supervisors come later.

Verdict: 31 are real and 1 needs a decision (threads-attachments-3). Of the real ones, fake-daemon-2 to -12 are gaps in the test fake, not product bugs.

## Fix batches

| Batch | Findings | Repos | Shared root and notes |
|---|---|---|---|
| sidebar-settings | settings-off-1, -2, -3, -4 | both (1, 2), brindle (3, 4) | A settings change reaches members only on a new bootstrap, so the server needs a person event for it and brindle needs to fetch the bootstrap again. This needs a server.md entry. |
| chips-people | settings-off-5, -6, -7 | both (5), brindle | The message body stores the session id only. The tag, goal and owner's handle must be filled in from chat_sessions. The person card is new. |
| library-board | library-rules-1 to -5, fake-daemon-1 | brindle | No route carries `conv` or `plan`. Fix in this order: plan in status_body (3), then the header entry and route conv (2, 5), then builders (4). The board is the default layout (1). fake-daemon-1 is a real daemon 500: json_extract runs over a deleted row. |
| rate-limit-fanout | library-rules-6 | brindle | Fewer reads per Library open, a cached scope listing in the daemon, and no local Drafts when a listing fails. |
| rules | library-rules-8 | brindle | `pro/_files.write_private` uses a temp name per process, not per write. TeamRules reads twice on one open. |
| threads-notify | threads-attachments-1, -3 | server (1), brindle (3) | `bump()` writes the Inbox row with no `inbox` person event (thread replies and DMs). threads-attachments-3 waits on the spec decision below. |
| search | threads-attachments-2 | brindle | The filters for channel, sender, date and thread are missing from the UI and the daemon route. |
| attachments | threads-attachments-4, -5 | brindle (maybe server for 4) | The masked note is missing on a person's send. The supervisor's file hold must be registered in-process, because the daemon's own thread fails the process-ancestry check. |
| server | library-rules-7 | server, brindle | request_access opens the doc with read access, which the requester doesn't have yet, so it answers 404. |
| fake-daemon | fake-daemon-2 to -12 | brindle (app/src/test/fakeDaemon.ts) | Two changes: add the missing route branches (2 to 6), and fill real-daemon defaults into seeded rows (7 to 12). |

## Open decision

threads-attachments-3: spec.md (Inbox, "Level, mute and pause are applied in the app") says the level drops Inbox rows. UC-14 and the mock say "Threads you follow" shows in the Inbox at the default level. Proposed reading: the level applies to notifications, not to the Inbox listing.
