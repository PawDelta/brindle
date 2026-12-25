# brindle:// links

The desktop app registers the `brindle://` URL scheme on macOS, Windows and
Linux. The **Open in brindle** banner on a shared plan or Library document
opens its desktop reader. The website's welcome page can also link to an org
after someone joins a team.

## Org links

`brindle://org/{org_id}` opens Settings › Account for that org. `{org_id}` is
an org id (letters, digits, `-` and `_`, at most 64 characters); anything else
opens the "Couldn't open this link" page. The app asks the daemon
(`POST /v1/account/org-link`), which applies the same rule as after joining a
team: it switches to that team only when the person is on their personal org,
never explicitly chose personal, is in exactly one team, has no paid personal
plan and has no session running. Otherwise the Account tab offers the switch.
An org the account isn't in changes nothing and says so. Following a link
while signed out waits until sign-in.

## Plan links

| Plan | Web link | App link |
| --- | --- | --- |
| A Pro account's own | `https://plans.pawdelta.com/b/{token}` | `brindle://plan/b/{token}` |
| One an org holds | `https://plans.pawdelta.com/{org}/{plan}/{token}` | `brindle://plan/{org}/{plan}/{token}` |
| One whose link is kept to a team | `https://plans.pawdelta.com/{org}/{team}/{plan}/{token}` | `brindle://plan/{org}/{team}/{plan}/{token}` |

The app link is `brindle://plan/` followed by the web link's path, unchanged.

- **`{token}`** is the share link's token: `dsl_` and 43 URL-safe characters
  (`A-Z a-z 0-9 _ -`). It alone opens the plan.
- **`{org}`, `{team}`, `{plan}`** are slugs for people to read: letters,
  digits, `-` and `_`, at most 100 characters each. The app never sends them
  anywhere, and a wrong or old slug still opens the plan.
- Nothing else is accepted: no query, no fragment, no escaped character, no
  empty, `.` or `..` segment, and no more than four segments after `plan/`. One
  trailing `/` is ignored. Plan links over 512 characters are dropped by the app's
  shell before the page sees them.

## Library document links

| Document | Web path | App link |
| --- | --- | --- |
| A shared plan or design in the Library | `/account/docs/{doc_id}` | `brindle://doc/{doc_id}` or `brindle://doc/{doc_id}?org={org_id}` |

A document id is 1 to 128 characters and an org id is 1 to 64 characters.
Both accept letters, digits, `-` and `_`. The only query allowed is one
`org` parameter. Fragments, escapes and extra path segments are refused.

The link waits for sign-in, then opens the same reader as the Library, with
the signed-in account's Library permissions. If the link names a different
org, the app waits for the person to confirm the switch before opening
the document.

## Inbox and notification links (Windows notifications)

`brindle://inbox` opens the Inbox. `brindle://inbox?session={root_id}` opens
it showing only that session's items; `{root_id}` is letters, digits, `-` and
`_`, at most 64 characters, and anything else opens the "Couldn't open this
link" page.

On Windows the app shows its own notifications
(`app/src-tauri/src/notifications.rs`). Clicking one, on screen or in the
notification centre, launches `brindle://notification/{token}`. The shell
handles that link itself and never queues it for the page. It brings the main
window forward, restoring it if it was minimised, then:

- for a pull request notification, opens the pull request in the browser;
- for a Team chat message, hands the page its `brindle://chat` link (below);
- for any other notification, opens the Inbox for that item's session, or the
  whole Inbox if the item has no session.

A token the running app never issued, such as one from a notification an
earlier run left in the notification centre, only brings the window forward.

## Team chat message links (notification clicks)

`brindle://chat/{org_id}/{conv}` opens a conversation. `?seq={n}` brings the
message `n` into view; `&root={r}` opens the thread on message `r`, and `seq`
then numbers a reply in it. Ids are letters, digits, `-` and `_`, at most 64
characters; numbers are positive integers.

A click on a chat notification opens one (on macOS and Linux inside the page,
on Windows through the shell as above). The page only navigates: a malformed
link, or one naming an organization other than the signed-in one, does
nothing, and a conversation this account doesn't hold opens the Inbox.

## Network sign-in links

`brindle://media/connect?state={state}&code={code}` completes the pending
network sign-in in Encore. The network may return `error` instead of `code`.
Encore accepts only the state it received when it opened the sign-in. The
shell allows these links up to 6400 characters, including a percent-encoded
authorization code and the Bluesky issuer prefix.

## What the app does with one

1. The shell (`app/src-tauri/src/deep_links.rs`) receives the original link
   text from a macOS Apple event or a Windows or Linux launch argument. On
   Windows and Linux a second launch forwards the argument to the running
   app and exits. The shell checks document links before URL normalization
   can remove path segments and queues the result for the page.
2. The page (`app/src/lib/deeplink.ts`) takes them and checks each one against
   the format above. Invalid navigation links open the "Couldn't open this
   link" page. Unmatched network sign-in callbacks are ignored.
3. A plan link opens the plan's reader. The daemon reads the plan through the
   link (`POST /v1/share-links/design` with the token in the body, so it never
   lands in a request path or log), from the Library's
   `GET /share-links/{token}/design`, as the account signed in. The Library
   runs the link's own checks (revoked or replaced, the org's link policy, an
   org or team scope), the same as for the web page, so the app opens nothing
   the browser wouldn't. The plan is read only in the app, as on the web, and
   nothing of it is kept on the machine.
4. Signed out, the app shows its sign-in first; the link waits in the shell
   and opens once the person has signed in. If the sign-in has expired when
   the plan is read, the reader asks the person to sign in and then opens it.

The Library's side of share links (tokens, policy, scopes, the web page) is
`docs/share-links-api.md` in pawdelta-web.
