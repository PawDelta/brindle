/* The inbox-supervisors journey in a real browser over real daemons: the Inbox, mentions, supervisor posts,
   questions and work requests, permission cards. Its use cases are this journey's in journeys.json; run it
   with `scripts/team_chat_browser_journey.py --journey inbox-supervisors`.

   Each step is a test whose title, a string literal, is "<UC ids> [<mock-up screens>] <what is checked>"
   (as in team-chat.real.ts): the script finds the steps by their titles, statically, for the coverage check.
   A step that fails on a known finding ends its title with "(F-inbox-supervisors-<n>)", the finding's id in
   docs/design/team-chat/findings/inbox-supervisors.md (see findings/README.md). In a serial describe a failed
   step skips the rest, so keep steps independent where they can be. */

import { test } from "@playwright/test";

test.describe("inbox-supervisors", () => {});
