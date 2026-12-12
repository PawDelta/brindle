# Findings: fake-daemon

Where the app's fake daemon (`app/src/test/fakeDaemon.ts`) answers a Team chat route differently from the real
daemon, in the format of README.md. `tests/test_fake_daemon_contract.py` compares the real daemon's answers
(`tests/fixtures/fake_daemon_contract/<route>.json`, recorded by `scripts/record_daemon_contract.py` against the
real server code) with the fake's (`tests/fixtures/fake_daemon_contract/fake.json`, written by
`app/src/test/fakeDaemonContract.test.ts`). Each difference it finds must be a line of an open entry's
`### Actual` list, written `` `<route>: <difference>` ``, with the route named as `ROUTES` in the recorder names
it (the client method of `app/src/api/client.ts`). A listed difference that no longer happens fails the test
too: set the entry `fixed` once none of its lines happens, or take the line out.

The differences are of four kinds: `status: real <n>, fake <n>` (the fake answers another status, 404 where it
has no such route); `missing in fake: <field>` (the real daemon sends it, the fake never does); `only in fake:
<field>` (the fake sends a field the real daemon never did, as it did a work request's `request`); `optional in
fake: <field>` (the real daemon always sends it, the fake sometimes leaves it out); and `type of <field>: real
<types>, fake <types>` (the fake sends a type there the real daemon never did). A field is written as a path,
`[]` for an array's elements.

The fake's rows come from the seed `fakeDaemonContract.test.ts` gives it, which copies the rows the chat
screens' tests give it (`Chat.test.tsx`'s `message()`, `channelRow()` and `PEOPLE`): a field the fake answers
straight from its seed is missing there because the screens' tests leave it out.

## F-fake-daemon-1: GET /chat/proposals fails in a channel where a message was deleted

- UC: UC-84
- journey: fake-daemon
- browser: none
- step: recording chatProposals in a channel with a deleted message
- evidence: `uv run python scripts/record_daemon_contract.py --keep` before the recorder moved its edit and delete
  into a side channel; the member's daemon log in the kept run folder
- suspected cause: src/brindle/daemon/routes_chat.py chat_proposals: `json_extract(message, '$.rule.proposal')`
  over every cached row of the channel, where a deleted message's row keeps `message` as `''`, which is not JSON
- repo: brindle
- state: fixed
- fix: routes_chat `_rule_field` reads `rule.<field>` only from a live row whose message is JSON, for both
  chat_proposals and `_suggestion_rule`; tests/test_routes_chat.py
  test_uc84_a_channel_with_a_deleted_message_still_lists_its_library_proposals

### Steps to reproduce

1. In a channel, send a message and delete it (`DELETE /v1/chat/conversations/{conv}/messages/{seq}`), and let
   the delete come back to the device's cache.
2. `GET /v1/chat/proposals?conv={conv}` on that device (or with no `conv`, which reads every channel).

### Expected

200 with the channel's open Library proposals (`{"proposals": [...]}`), as in a channel with no deleted message
(`tests/fixtures/fake_daemon_contract/chatProposals.json`).

### Actual

500 `{"error": {"code": "internal", "message": "unexpected error"}}`. The cached row of the deleted message has
`deleted = 1` and an empty `message` column.

### Log

```
daemon action /v1/chat/proposals failed
  File "src/brindle/daemon/routes_chat.py", line 1002, in chat_proposals
    rows = db.conn.execute(
sqlite3.OperationalError: malformed JSON
```

## F-fake-daemon-2: the fake has no outside-agent or work-request routes

- UC: UC-31, UC-42, UC-43, UC-44, UC-49, UC-68, UC-81, UC-91
- journey: fake-daemon
- browser: none
- step: a3 routes (agents and requests)
- evidence: tests/fixtures/fake_daemon_contract/chatAgents.json and the other routes below, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute: no `/chat/agents` or `/chat/requests`
  branch, so the screens' tests stub these client methods with `vi.fn` instead
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

The fake answers each route with the real daemon's status and shape (the route's fixture).

### Actual

- `chatAct: status: real 200, fake 404`
- `chatAgents: status: real 200, fake 404`
- `chatCreateAgent: status: real 200, fake 404`
- `chatPatchAgent: status: real 200, fake 404`
- `chatRevokeAgent: status: real 200, fake 404`
- `chatRotateAgent: status: real 200, fake 404`
- `chatRequest: status: real 200, fake 404`
- `chatRequests: status: real 200, fake 404`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-3: the fake has no file, Library-link or ask-a-teammate routes

- UC: UC-36, UC-37, UC-48
- journey: fake-daemon
- browser: none
- step: l2 routes (files, Library links, ask a teammate)
- evidence: tests/fixtures/fake_daemon_contract/chatUpload.json and the other routes below, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute: no `files`, `/chat/files`, `/chat/library` or
  `ask-teammate` branch
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

The fake answers each route with the real daemon's status and shape (the route's fixture); a file's bytes as
bytes.

### Actual

- `chatUpload: status: real 200, fake 404`
- `chatFileBytes: status: real 200, fake 404`
- `chatLibraryLinks: status: real 200, fake 404`
- `chatAskTeammate: status: real 202, fake 404`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-4: the fake has no board-order, suggestion, proposal or team-rule routes

- UC: UC-46, UC-55, UC-84, UC-85
- journey: fake-daemon
- browser: none
- step: r2 routes (board order, suggestions, proposals, team rules)
- evidence: tests/fixtures/fake_daemon_contract/chatOrder.json and the other routes below, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute: no `order`, `/chat/suggestions`,
  `/chat/proposals` or `/chat/rules` branch
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

The fake answers each route with the real daemon's status and shape (the route's fixture).

### Actual

- `chatOrder: status: real 200, fake 404`
- `chatPutOrder: status: real 200, fake 404`
- `chatDecide: status: real 200, fake 404`
- `chatProposals: status: real 200, fake 404`
- `chatRules: status: real 200, fake 404`
- `chatPutRule: status: real 200, fake 404`
- `chatDeleteRule: status: real 200, fake 404`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-5: the fake has no routes for the person's own session in chat

- UC: UC-19, UC-30
- journey: fake-daemon
- browser: none
- step: s3 routes (a session's tag, private switch and tell)
- evidence: tests/fixtures/fake_daemon_contract/chatSessionTag.json and the other routes below, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute: only `/chat/sessions/.../log` is served
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

The fake answers each route with the real daemon's status and shape (the route's fixture), for a root agent of
the person's on this machine.

### Actual

- `chatSessionTag: status: real 200, fake 404`
- `chatSessionPrivate: status: real 200, fake 404`
- `chatSessionTell: status: real 200, fake 404`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-6: the fake has no Slack routes

- UC: UC-63, UC-64
- journey: fake-daemon
- browser: none
- step: b2 routes (Slack)
- evidence: tests/fixtures/fake_daemon_contract/chatSlack.json and the other routes below, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute: no `/chat/slack` or conversation `slack` branch
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

The fake answers each route with the real daemon's status and shape (the route's fixture).

### Actual

- `chatSlack: status: real 200, fake 404`
- `chatSlackConnect: status: real 200, fake 404`
- `chatSlackDisconnect: status: real 200, fake 404`
- `chatSlackLink: status: real 200, fake 404`
- `chatSlackUnlink: status: real 200, fake 404`
- `chatSlackLinkUser: status: real 200, fake 404`
- `chatSlackUnlinkUser: status: real 200, fake 404`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-7: the fake's conversation rows lack fields the real daemon sends, and type two of them otherwise

- UC: UC-10, UC-11, UC-35, UC-60, UC-61, UC-63, UC-70
- journey: fake-daemon
- browser: none
- step: c1 and c2 conversation rows (ChatConvDTO)
- evidence: tests/fixtures/fake_daemon_contract/chatCreate.json, chatPatch.json, chatLinks.json, chatRead.json,
  chatPrefs.json and chatState.json, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute (its create and links rows; read and prefs
  add `mentions`, `unread` and `muted` only when they change them) and the screens' `channelRow()`, which the
  fake answers as it is
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

Every conversation row carries the fields the real daemon's does, with its types: `behind`, `ended_at`,
`floor`, `joined_at`, `slack`, `slack_channel`, `topic`, `mentions`, `muted` and `unread` always; a link's
`repo_root` null; `version` a number once the conversation is cached, in the answer to a read marker or a
preference (the real daemon answers it so once the device has the conversation, with or without a team).

### Actual

- `chatCreate: missing in fake: behind`
- `chatCreate: missing in fake: ended_at`
- `chatCreate: missing in fake: floor`
- `chatCreate: missing in fake: joined_at`
- `chatCreate: missing in fake: mentions`
- `chatCreate: missing in fake: muted`
- `chatCreate: missing in fake: slack`
- `chatCreate: missing in fake: slack_channel`
- `chatCreate: missing in fake: topic`
- `chatCreate: missing in fake: unread`
- `chatPatch: missing in fake: behind`
- `chatPatch: missing in fake: ended_at`
- `chatPatch: missing in fake: floor`
- `chatPatch: missing in fake: joined_at`
- `chatPatch: missing in fake: mentions`
- `chatPatch: missing in fake: muted`
- `chatPatch: missing in fake: slack`
- `chatPatch: missing in fake: slack_channel`
- `chatPatch: missing in fake: unread`
- `chatLinks: missing in fake: behind`
- `chatLinks: missing in fake: ended_at`
- `chatLinks: missing in fake: floor`
- `chatLinks: missing in fake: joined_at`
- `chatLinks: missing in fake: mentions`
- `chatLinks: missing in fake: muted`
- `chatLinks: missing in fake: slack`
- `chatLinks: missing in fake: slack_channel`
- `chatLinks: missing in fake: topic`
- `chatLinks: missing in fake: unread`
- `chatLinks: type of links[].repo_root: real null, fake string`
- `chatRead: missing in fake: behind`
- `chatRead: missing in fake: ended_at`
- `chatRead: missing in fake: floor`
- `chatRead: missing in fake: joined_at`
- `chatRead: missing in fake: muted`
- `chatRead: missing in fake: slack`
- `chatRead: missing in fake: slack_channel`
- `chatRead: missing in fake: topic`
- `chatRead: type of links[].repo_root: real null, fake string`
- `chatRead: type of version: real null, fake number`
- `chatPrefs: missing in fake: behind`
- `chatPrefs: missing in fake: ended_at`
- `chatPrefs: missing in fake: floor`
- `chatPrefs: missing in fake: joined_at`
- `chatPrefs: missing in fake: slack`
- `chatPrefs: missing in fake: slack_channel`
- `chatPrefs: missing in fake: topic`
- `chatPrefs: type of links[].repo_root: real null, fake string`
- `chatPrefs: type of version: real null, fake number`
- `chatState: missing in fake: conversations[].behind`
- `chatState: missing in fake: conversations[].ended_at`
- `chatState: missing in fake: conversations[].floor`
- `chatState: missing in fake: conversations[].joined_at`
- `chatState: missing in fake: conversations[].slack`
- `chatState: missing in fake: conversations[].slack_channel`
- `chatState: optional in fake: conversations[].mentions`
- `chatState: optional in fake: conversations[].muted`
- `chatState: optional in fake: conversations[].topic`
- `chatState: optional in fake: conversations[].unread`
- `chatState: optional in fake: conversations[].visibility`

History, not checked now that the entry is fixed: the list above is what the fake answered when this entry was
open. The version lines changed with the recording: the real daemon answers a number once the device has the
conversation cached, and the fake now holds its version (the member's channel seed keeps it).

### Log

None: a fixture comparison, no run.

## F-fake-daemon-8: the fake's chat state and profile lack the settings, why_off, name and told_notify

- UC: UC-33, UC-62, UC-92
- journey: fake-daemon
- browser: none
- step: c2 chat state and profile (ChatStateDTO, ChatMeDTO)
- evidence: tests/fixtures/fake_daemon_contract/chatState.json and chatMe.json, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute answers `data.chat.state` and the profile as
  the tests seed them, and the screens' tests seed neither `settings` nor `why_off`
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

The state carries `settings` and `why_off` (null when on), and the profile `name` and `told_notify`, as the real
daemon's do.

### Actual

- `chatState: missing in fake: settings`
- `chatState: missing in fake: why_off`
- `chatState: missing in fake: me.name`
- `chatState: missing in fake: me.told_notify`
- `chatMe: missing in fake: name`
- `chatMe: missing in fake: told_notify`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-9: the fake's message rows lack most of the real daemon's fields

- UC: UC-13, UC-19, UC-22, UC-26, UC-36, UC-37, UC-38, UC-48, UC-63, UC-85
- journey: fake-daemon
- browser: none
- step: c1 message rows (ChatPostDTO, ChatHitDTO)
- evidence: tests/fixtures/fake_daemon_contract/chatMessages.json, chatThread.json and chatSearch.json, against
  fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute answers the seeded rows as they are, and the
  screens' `message()` gives only `id`, `seq`, `at`, `by`, `text` and `kind`; the real daemon sends every field,
  null when unset, and `by` with `handle`, `name` and `session` null (`by.device` set)
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

Every message row carries the real daemon's fields with its types, `request` among them (null, or the work
request's id on an ask-a-teammate card); in `by`, `device` and null `handle`, `name` and `session`; a thread
reply's `kind` null.

### Actual

- `chatMessages: missing in fake: messages[].by.device`
- `chatMessages: missing in fake: messages[].by.name`
- `chatMessages: missing in fake: messages[].by.session`
- `chatMessages: missing in fake: messages[].client_id`
- `chatMessages: missing in fake: messages[].deleted`
- `chatMessages: missing in fake: messages[].edited_at`
- `chatMessages: missing in fake: messages[].files`
- `chatMessages: missing in fake: messages[].last_reply_at`
- `chatMessages: missing in fake: messages[].library`
- `chatMessages: missing in fake: messages[].mentions`
- `chatMessages: missing in fake: messages[].mine`
- `chatMessages: missing in fake: messages[].notices`
- `chatMessages: missing in fake: messages[].request`
- `chatMessages: missing in fake: messages[].root`
- `chatMessages: missing in fake: messages[].rule`
- `chatMessages: missing in fake: messages[].session`
- `chatMessages: missing in fake: messages[].to`
- `chatMessages: missing in fake: messages[].via`
- `chatMessages: optional in fake: messages[].replies`
- `chatMessages: type of messages[].by.handle: real null, fake string`
- `chatThread: missing in fake: messages[].by.device`
- `chatThread: missing in fake: messages[].by.name`
- `chatThread: missing in fake: messages[].by.session`
- `chatThread: missing in fake: messages[].client_id`
- `chatThread: missing in fake: messages[].deleted`
- `chatThread: missing in fake: messages[].edited_at`
- `chatThread: missing in fake: messages[].files`
- `chatThread: missing in fake: messages[].last_reply_at`
- `chatThread: missing in fake: messages[].library`
- `chatThread: missing in fake: messages[].mentions`
- `chatThread: missing in fake: messages[].mine`
- `chatThread: missing in fake: messages[].notices`
- `chatThread: missing in fake: messages[].replies`
- `chatThread: missing in fake: messages[].request`
- `chatThread: missing in fake: messages[].rule`
- `chatThread: missing in fake: messages[].session`
- `chatThread: missing in fake: messages[].to`
- `chatThread: missing in fake: messages[].via`
- `chatThread: type of messages[].by.handle: real null, fake string`
- `chatThread: type of messages[].kind: real null, fake string`
- `chatSearch: missing in fake: hits[].by.device`
- `chatSearch: missing in fake: hits[].by.name`
- `chatSearch: missing in fake: hits[].by.session`
- `chatSearch: type of hits[].by.handle: real null, fake string`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-10: the fake's outbox rows have no `at`

- UC: UC-03, UC-35
- journey: fake-daemon
- browser: none
- step: c1 outbox rows (ChatPendingDTO)
- evidence: tests/fixtures/fake_daemon_contract/chatPost.json, chatEdit.json and chatDelete.json, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute's `queued` rows
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

A send, an edit and a delete answer 202 with the pending row and its `at`, as the real daemon's do.

### Actual

- `chatPost: missing in fake: at`
- `chatEdit: missing in fake: at`
- `chatDelete: missing in fake: at`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-11: the fake's member and people rows lack the session fields, and a person's name

- UC: UC-12, UC-21, UC-22
- journey: fake-daemon
- browser: none
- step: c1 member and picker rows (ChatMemberDTO, ChatPrincipalDTO)
- evidence: tests/fixtures/fake_daemon_contract/chatMembers.json, chatAddMembers.json, chatRemoveMember.json and
  chatPeople.json, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute answers its seeded `members` and `people` as
  they are; the real daemon sends `goal`, `owner`, `size` and `tag` on every row (null where they don't apply),
  and `member` on a picker row. The real recording's picker had no team, so its `size` was only ever null
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

Every member and picker row carries the real daemon's fields: `goal`, `owner`, `size`, `tag` and `name` always,
`handle` on every picker row, and `member` on a picker row.

### Actual

- `chatMembers: missing in fake: members[].goal`
- `chatMembers: missing in fake: members[].name`
- `chatMembers: missing in fake: members[].owner`
- `chatMembers: missing in fake: members[].size`
- `chatMembers: missing in fake: members[].tag`
- `chatAddMembers: missing in fake: members[].goal`
- `chatAddMembers: missing in fake: members[].owner`
- `chatAddMembers: missing in fake: members[].size`
- `chatAddMembers: missing in fake: members[].tag`
- `chatAddMembers: optional in fake: members[].name`
- `chatRemoveMember: missing in fake: members[].goal`
- `chatRemoveMember: missing in fake: members[].owner`
- `chatRemoveMember: missing in fake: members[].size`
- `chatRemoveMember: missing in fake: members[].tag`
- `chatRemoveMember: optional in fake: members[].name`
- `chatPeople: missing in fake: people[].goal`
- `chatPeople: missing in fake: people[].member`
- `chatPeople: missing in fake: people[].owner`
- `chatPeople: missing in fake: people[].tag`
- `chatPeople: optional in fake: people[].handle`
- `chatPeople: optional in fake: people[].size`
- `chatPeople: type of people[].size: real null, fake number`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-12: the fake's Active work rows and session log events lack fields the real daemon sends

- UC: UC-16, UC-18, UC-25, UC-32, UC-86
- journey: fake-daemon
- browser: none
- step: s3 Active work and session log (ChatWorkDTO, ChatLogDTO)
- evidence: tests/fixtures/fake_daemon_contract/chatWork.json and chatSessionLog.json, against fake.json
- suspected cause: app/src/test/fakeDaemon.ts FakeDaemon.chatRoute answers its seeded `work` and `logs` as they
  are; the real daemon's session rows always carry `blocked_on`, `milestone`, `plan` and `root_id`, and the log's
  events are the uploader's, with `v`, `masked`, `ts` and an assistant turn's `stop_reason`
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run pytest tests/test_fake_daemon_contract.py -q` with this entry's `state` set to `draft`.

### Expected

Active work's session rows and the log's events with the real daemon's fields.

### Actual

- `chatWork: missing in fake: people[].sessions[].blocked_on`
- `chatWork: missing in fake: people[].sessions[].milestone`
- `chatWork: missing in fake: people[].sessions[].plan`
- `chatWork: missing in fake: people[].sessions[].root_id`
- `chatSessionLog: missing in fake: events[].masked`
- `chatSessionLog: missing in fake: events[].stop_reason`
- `chatSessionLog: missing in fake: events[].ts`
- `chatSessionLog: missing in fake: events[].v`

### Log

None: a fixture comparison, no run.

## F-fake-daemon-13: a person's messages are shown under their sub, not their name

- UC: UC-12, UC-21
- journey: fake-daemon
- browser: none
- step: c1 message rows and search hits (ChatPostDTO `by`, ChatHitDTO `by`)
- evidence: tests/fixtures/fake_daemon_contract/chatMessages.json, chatThread.json and chatSearch.json (every
  person's `by` has `handle` and `name` null, `sub` and `device` set); app/src/screens/Chat/MessageRow.tsx
  `byName`, used by MessageRow, SearchBar.tsx and ReplyBox.tsx
- suspected cause: the real daemon sends a person's `by` without their handle or name, and nothing resolves the
  sub to the name the members and people rows carry: src/brindle/daemon/routes_chat.py `_post` answers `by` as
  the server sent it, and MessageRow.tsx `byName` falls back to `by.sub`. The fake hid it: the screens' tests
  seed `by.handle`, so `byName` shows `@maya` there
- repo: brindle
- state: fixed

### Steps to reproduce

1. Two people in a channel; one sends a message.
2. The other opens the channel, its thread, or searches for the message.

### Expected

The message, its thread replies and its search hit are shown under the sender's name (or `@handle`), as the
channel's members and the people picker name them.

### Actual

The real daemon answers the sender as `{"kind": "person", "sub": "<sub>", "device": "<device>", "handle": null,
"name": null, "session": null}`, so the app shows the opaque sub (`u_…`) as the author's name and avatar
label. fakeDaemonContract.test.ts now seeds `by` as the real daemon sends it; Chat.test.tsx still seeds
`by.handle`, and the fix of this finding changes that seed with it.

### Log

None: a fixture comparison, no run.

## F-fake-daemon-14: the contract has no recorded team row

- UC: UC-21, UC-22
- journey: fake-daemon
- browser: none
- step: c1 picker rows (ChatPrincipalDTO with kind team)
- evidence: tests/fixtures/fake_daemon_contract/chatPeople.json (persons only; `size` only ever null)
- suspected cause: scripts/record_daemon_contract.py records against an org with no team, so the real daemon's
  team row (its `size`, `handle`, `member`) was never recorded and the contract cannot check the fake's
- repo: brindle
- state: fixed

### Steps to reproduce

1. `uv run python scripts/record_daemon_contract.py`, then read `chatPeople.json`.

### Expected

The recording holds a team row from the picker, so the contract test compares the fake's team rows with it.

### Actual

Fixed: the recorder now creates a team in the org with the member in it (`team()` in
scripts/record_daemon_contract.py), so the recorded picker has a team row (`size` a number, `handle` and `member`
null). fakeDaemonContract.test.ts seeds the team row again, and fake.json was written with it.

### Log

None: a fixture comparison, no run.
