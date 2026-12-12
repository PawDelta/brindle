/* The threads-attachments journey in a real browser over real daemons: the thread panel, search and its
   filters, direct messages, attachments; channels, their members and the house style. Its use cases are this
   journey's in journeys.json; run it with `scripts/team_chat_browser_journey.py --journey threads-attachments`.

   Each step is a test whose title, a string literal, is "<UC ids> [<mock-up screens>] <what is checked>"
   (as in team-chat.real.ts): the script finds the steps by their titles, statically, for the coverage check.
   A step that fails on a known finding ends its title with "(F-threads-attachments-<n>)", the finding's id
   in docs/design/team-chat/findings/threads-attachments.md (see findings/README.md). In a serial describe a
   failed step skips the rest, so keep steps independent where they can be. */

import { test } from "@playwright/test";

test.describe("threads-attachments", () => {});
