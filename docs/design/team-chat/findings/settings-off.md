# Findings: settings-off

The settings-off journey's findings (`app/e2e/real/settings-off.real.ts`), in the format of README.md.

## F-settings-off-1: the member's create form still offers Private after the owner switched private channels off

- UC: UC-34
- journey: settings-off
- browser: chromium, webkit
- step: UC-34 [org-settings, channel-policy] with private channels switched off by the owner, the member's create form offers no Private
- evidence: trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-34-995be-o-Private-F-settings-off-1--chromium/trace.zip, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-4fn2zjet; webkit: the same folder name under app/e2e/out-real/webkit-settings-off/ ending -webkit, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-rl8tfzof
- suspected cause: the member's daemon learns the organization's settings only from its link's bootstrap (`chat_cache.save_bootstrap`, `chat_person.settings`; spec.md: `ChatApi.settings` is "not cached beyond the bootstrap's `settings`"), and nothing reads them again when an admin changes them: no person-log event names a settings change (`ChatLink.on_person_event` handles member, read, inbox, request and profile only), so the app's `chat.settings` (Sidebar.tsx `canPrivate`) keeps the old value until the link reconnects. Reloading the page reads the same stale cache. F-settings-off-2 is the same gap for the Team chat switch.
- repo: both
- state: fixed (the server writes a `settings` person event on a change; `ChatLink.settings_changed` reads the bootstrap again; tests/test_chat_link.py)

### Steps to reproduce

`uv run python scripts/team_chat_browser_journey.py --journey settings-off --browser chromium --keep`: the step above. By hand: as an admin, Settings › Organization › Private channels › Change › Off › Save for everyone; on a member's machine, reload the app and open Create a channel.

### Expected

spec.md UC-34: the admin's channel limits are "saved for everyone". With private channels off, the member's Create a channel offers Open only (spec.md section "Create a channel; a private one": per the settings `create_channels` and `private_channels`; mock.html `channel-policy`).

### Actual

```text
Error: expect(locator).toHaveCount(expected) failed
Locator:  getByTestId('create-channel').getByRole('radio', { name: /Private/ })
Expected: 0
Received: 1
```

The member's form still offers "Private: only its members", 30 seconds after the change and after a reload. The server itself enforces the limit: in the step before, a member's create while channels are admins-only is refused.

### Log

The kept run folder's daemon-member.log: no bootstrap after the change.

## F-settings-off-2: with Team chat switched off, the member's sidebar keeps Channels and Direct messages

- UC: UC-92
- journey: settings-off
- browser: chromium, webkit
- step: UC-92 [org-settings] the owner switches Team chat off: the member's sidebar loses Channels and Direct messages and the member's daemon refuses chat; switched on again, they come back
- evidence: trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-92-4bbe1-come-back-F-settings-off-2--chromium/trace.zip, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-4fn2zjet; webkit: the same folder name under app/e2e/out-real/webkit-settings-off/ ending -webkit, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-rl8tfzof
- suspected cause: the member's link marks Team chat off (`ChatLink.off`, which `routes_chat._account` refuses with `chat_off`) only when a bootstrap answers `chat_off`, and nothing makes the member's link read the bootstrap again when an admin switches Team chat off (see F-settings-off-1). The member's app keeps `chat.on` and its chat groups, and the daemon keeps serving chat routes.
- repo: both
- state: fixed (the server keeps the person's subscription open for `settings` events while Team chat is off (pawdelta-web `chat.person_gate`); the `settings` event, or the person log's `chat_off`, makes `ChatLink.settings_changed` read the bootstrap, which switches the link off and, on the next one, on again; an ended person subscription closes the connection; tests/test_chat_link.py. UC-92 passed in Chromium and WebKit against session-4.)

### Steps to reproduce

`uv run python scripts/team_chat_browser_journey.py --journey settings-off --browser chromium --keep`: the step above. By hand: as an admin, Settings › Organization › Team chat › Change › Off › Save for everyone; watch a member's sidebar.

### Expected

spec.md UC-92: with Team chat switched off for the org, the sidebar's Channels and Direct messages groups are gone and the daemon's chat routes refuse. The mock-up's sidebar shows "Team chat is off. Channels and direct messages are hidden for everyone."

### Actual

```text
Error: expect(locator).toHaveCount(expected) failed
Locator:  getByTestId('chat-groups')
Expected: 0
Received: 1
```

### Log

The kept run folder's daemon-member.log: no bootstrap after the switch.

## F-settings-off-3: the sidebar has no Settings gear

- UC: UC-33
- journey: settings-off
- browser: chromium, webkit
- step: UC-33 [notifications, sidebar] the sidebar has the Settings gear, which opens Notifications
- evidence: trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-33-a834a-fications-F-settings-off-3--chromium/trace.zip, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-4fn2zjet; webkit: the same folder name under app/e2e/out-real/webkit-settings-off/ ending -webkit, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-rl8tfzof
- suspected cause: the sidebar foot (Sidebar.tsx) has the profile pill ("Open Account › Usage"), Library and Terminal, and no gear; Notifications is reached only through the pill and then the Settings rail.
- repo: brindle
- state: fixed

### Steps to reproduce

Open the app with Team chat on and look at the sidebar's foot.

### Expected

spec.md UC-33: "Notification settings, behind the gear". mock.html's sidebar foot: the person's name, then a gear button titled Settings that opens Settings › Notifications.

### Actual

```text
Error: expect(locator).toBeVisible() failed
Locator: getByRole('complementary', { name: 'Sidebar' }).getByRole('button', { name: 'Settings', exact: true })
Error: element(s) not found
```

### Log

None needed: the button is not rendered.

## F-settings-off-4: no Paused marker beside the person's name while notifications are paused

- UC: UC-62
- journey: settings-off
- browser: chromium, webkit
- step: UC-62 [notifications, sidebar] while notifications are paused, a Paused marker shows beside the member's name
- evidence: trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-62-d8923-er-s-name-F-settings-off-4--chromium/trace.zip, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-4fn2zjet; webkit: the same folder name under app/e2e/out-real/webkit-settings-off/ ending -webkit, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-rl8tfzof
- suspected cause: only Settings › Notifications reads `pause_until` (Notifications.tsx `pause-state`); the sidebar foot draws nothing for it.
- repo: brindle
- state: fixed

### Steps to reproduce

Settings › Notifications › Pause › For an hour, then look at the sidebar's foot.

### Expected

mock.html's Pause switch: "Nothing notifies you until you turn this off. The Inbox still fills. A “Paused” marker shows beside your name." The sidebar foot's `[data-paused]` marker (title "Notifications are paused") shows "Paused" beside the person's name.

### Actual

```text
Error: expect(locator).toBeVisible() failed
Locator: getByRole('complementary', { name: 'Sidebar' }).getByText('Paused', { exact: true })
Error: element(s) not found
```

### Log

None needed: Settings shows the pause (`pause-state` reads `paused`); the sidebar does not.

## F-settings-off-5: a supervisor's message has no chip: it reaches the app without the session's tag or goal

- UC: UC-71
- journey: settings-off
- browser: chromium, webkit
- step: UC-71 [channel] a supervisor's update shows its chip with tag, owner and goal on the member's screen and on the owner's
- evidence: trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-71-ee45a-e-owner-s-F-settings-off-5--chromium/trace.zip, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-4fn2zjet; webkit: the same folder name under app/e2e/out-real/webkit-settings-off/ ending -webkit, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-rl8tfzof
- suspected cause: the session's `team_post_message` sends `as: {session, kind}` (chat_verbs.py), and the message the member's daemon holds is `by: {kind: "supervisor", sub: "owner", session, handle: null, name: null}, session: {id}`: no tag, no goal, no handle. MessageRow.tsx draws the SupervisorChip only when `message.session.tag` is set, so it never shows, and the sender's name falls back to the sub. The server stores or answers the session by id only, without the tag and goal its session status (Active work) has; neither the server nor the daemon's cache fills them in.
- repo: both
- state: fixed
- fix: the server sends the session's tag, goal and owner (pawdelta-web session-4). The step still failed on
  the owner's screen, which an earlier step had left in Settings, where the sidebar lists no conversation; it
  now leaves Settings first. The step passed in Chromium and WebKit

### Steps to reproduce

`uv run python scripts/team_chat_browser_journey.py --journey settings-off --browser chromium --keep`: the step above (the driver's local-session and supervisor-post: an offered session on the owner's machine posts an update with `team_post_message`). Open the channel on either screen.

### Expected

spec.md UC-71: a supervisor's name in a message shows its chip (owner, tag, goal). mock.html `channel`: the update is headed by the session's chip, `@owner.cache · Cache the search index`.

### Actual

```text
the chip on member's screen; the daemon holds {"by":{"kind":"supervisor","sub":"owner","device":"…","session":"journey-d67fb1840b","handle":null,"name":null},"session":{"id":"journey-d67fb1840b"}}
Locator: … getByTestId('message-row').filter({ hasText: 'cache warmed on staging …' }).getByTestId('supervisor-chip')
Error: element(s) not found
```

The row shows "owner" (the sub) as the sender, with no chip, on both screens. The member's Active work lists the same session with its tag and goal.

### Log

The kept run folder's server.log and daemon-owner.log.

## F-settings-off-6: a person's name on a message opens no person card

- UC: UC-71
- journey: settings-off
- browser: chromium, webkit
- step: UC-71 [channel] a person's name on a message opens the person card, with their handle and Message
- evidence: trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-71-edb9b-d-Message-F-settings-off-6--chromium/trace.zip, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-4fn2zjet; webkit: the same folder name under app/e2e/out-real/webkit-settings-off/ ending -webkit, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-rl8tfzof
- suspected cause: MessageRow.tsx renders the sender's name as plain `<b>` text; no person card exists in the app.
- repo: brindle
- state: fixed

### Steps to reproduce

Open a channel with a message from a teammate and click their name.

### Expected

spec.md UC-71: a person's name shows the person card. mock.html: the name is a button (`data-act="person"`) that opens a card with the name, @handle, role and a Message button.

### Actual

```text
Error: expect(locator).toBeVisible() failed
Locator: … getByTestId('message-row').filter({ hasText: 'who wrote this …' }).getByRole('button', { name: /owner/i }).first()
Error: element(s) not found
```

### Log

None needed: the name is not a button.

## F-settings-off-7: the session's chat tag shows "set" instead of the tag the channel uses

- UC: UC-30
- journey: settings-off
- browser: chromium, webkit
- step: UC-30 [session-tag] the session's tag shows in the sidebar's Sessions list before it is renamed
- evidence: trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-30-ded72-s-renamed-F-settings-off-7--chromium/trace.zip, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-4fn2zjet; webkit: the same folder name under app/e2e/out-real/webkit-settings-off/ ending -webkit, run folder /var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-rl8tfzof
- suspected cause: SessionContext.tsx `ChatTag` starts with `tag` null and never reads the session's current tag; it learns a tag only from its own rename. An offered session that the server tagged (here `cache2`, from its branch) shows "set ✎".
- repo: brindle
- state: fixed

### Steps to reproduce

Offer a session in a channel (its repository linked), select it in the sidebar's Sessions list, and read the chat tag in its context.

### Expected

spec.md UC-30: rename a session's tag from the sidebar's Sessions list. mock.html: the Sessions row shows the session's tag (`.stag`), and the "Session tag" dialog starts from it. Teammates' Active work already calls the session `@owner.cache2`.

### Actual

```text
Locator: getByTestId('chat-tag').getByRole('button', { name: 'Rename chat tag' })
Expected substring: "cache2"
Received string:    "set ✎"
```

### Log

None needed: the member's Active work row for the same session reads `owner.cache2`. Renaming from that field works (the next step passes): the new tag reaches teammates' Active work, and an earlier Tell keeps the old.

## F-settings-off-10: the chat tag stays "set" when the session gets its tag after its context opened

- UC: UC-30
- journey: settings-off
- browser: chromium, webkit
- step: UC-30 [session-tag] the session's tag shows in the sidebar's Sessions list before it is renamed
- evidence: the daemon answered `GET /v1/chat/sessions/{root}` with `"tag": null, "private": true` both times the context read it, and never again; the channel's Active work had the tag
- suspected cause: SessionContext.tsx `ChatTag` reads the session once, and `session_log.send_row` kept the tag the server answered without telling the app, so a context opened before the session was offered and tagged stays "set ✎".
- repo: brindle
- state: fixed
- fix: the daemon publishes `chat.changed` (`what: session`) when a status reply gives the session a tag, and the chat tag reads the session again on it

### Steps to reproduce

Select a session in the sidebar's Sessions list before it is offered in a channel, then offer it and read the chat tag in its context.

### Expected

spec.md UC-30 and mock.html: the session shows the tag teammates see, without reopening it.

### Actual

`chat-tag` reads "set ✎" after 30s.

### Log

None.

## F-settings-off-11: a work request reaches the member's Inbox only at the next poll

- UC: UC-91
- journey: settings-off
- browser: chromium
- step: UC-91 [org-settings, inbox] with Agent work requests off an outside agent's request is refused and nothing reaches the member's Inbox; the owner turns it on and the next request arrives
- evidence: intermittent (failed once in three Chromium runs); trace app/e2e/out-real/chromium-settings-off/settings-off.real.ts-UC-91-7ac93-nd-the-next-request-arrives-chromium/trace.zip. The member's daemon held the request's message at once and published `inbox.changed` only 30s later, at its periodic poll
- suspected cause: pawdelta-web backend/pro_api/chat_requests.py `_tell` writes the assignee's Inbox row (`analysis_inbox.chat_item`, after the reply) and appends no `inbox` person event, unlike chat.py `_after_send`, so nothing tells the member's device to read its Inbox
- repo: pawdelta-web
- state: fixed (pawdelta-web session-4 7e2b7af sends the assignee the inbox person event; UC-91 passed in chromium and webkit on 2026-12-14)

### Steps to reproduce

With Agent work requests on, an outside agent sends a work request to a member of a channel it is granted; the member opens the Inbox.

### Expected

spec.md UC-91: the request arrives in the member's Inbox.

### Actual

`chat-row` of kind `chat_work_request` with the request's title: 0 after 30s.

### Log

None in the server or daemon logs.
