# Team chat foundation: investigation

Date: 2026-12-04. Covers the shared path under team chat, MCP access, A2A work requests and mobile control.

## Decision

Hosted chat first. Self-hosting is a later project covering the whole service (chat, Library, Inbox, sign-in, licensing), because self-hosting chat alone has limited value while orgs still depend on our Library and Inbox.

Slack is a small, separate app that bridges to the chat service. It cannot approve anything.

A customer-managed AWS KMS key is important, and must cover the Library and Inbox as well as chat. No end-to-end encryption is recommended for the first release (not yet confirmed). Not sized: the hosted code has not been seen.

## Recommendation

Build the foundation on the AWS service brindle already runs. Do not add Centrifugo, NATS or a chat framework. Spike AppSync Events first, with API Gateway WebSocket as the fallback. Nothing here is prototyped.

## What exists today

| Fact | Evidence | Confidence |
|---|---|---|
| Hosted service runs on AWS us-east-1, sign-in is Amazon Cognito | `app/src/content/privacyPolicy.ts` | Stated |
| Stored data is encrypted under an AWS KMS key; tables have point-in-time recovery; records are kept per organization | same | Stated |
| The tables are DynamoDB, the compute is serverless | inferred from the wording | **Unverified** |
| Desktop daemon listens on 127.0.0.1 only, local bearer token | `src/brindle/daemon/` | Read |
| Server-backed team Inbox feed with per-account read state, polled | `src/brindle/inbox_team.py` | Read |
| Uses Python `mcp>=2.2,<3` and `cryptography` | `pyproject.toml` | Read |
| Air-gap mode and org policy turn network features off | privacy policy | Stated |
| Client can be pointed at another server (`BRINDLE_PRO_BASE_URL`, https only) | `src/brindle/pro/auth.py` | Read |
| Entitlements must be signed by a key pinned in the client | `src/brindle/pro/license.py` | Read in part |
| Hosted service source | not in this repo | Not seen |

## Findings from the hosted repo (`pawdelta-web`)

These supersede the inferences and recommendations elsewhere in this document where they differ. File headers and searches were read, not the full code, and nothing was run.

- **Stack:** a FastAPI app on ECS behind an Application Load Balancer, with DynamoDB (`infra/setup.sh`, `backend/pro_api/dynamo_store.py`). Not serverless.
- **Live delivery already exists:** a WebSocket relay for co-editing (`analysis_live.py`). It runs as a single task, one relay at a time. Extend this pattern before considering AppSync; chat needs a decision on single-instance availability and scale.
- **Customer-managed keys already exist** for Library documents (`analysis_docs.py`): Enterprise orgs name `byok_key_arn`, used for org and group scopes. Documents and search indexes are sealed, and revocation returns 503 `key_unavailable`. Personal (user) scopes use the service key.
- **Inbox:** rows hold only ids, counts and times; titles and comment text are read from the sealed document (`analysis_inbox.py`).
- **Not checked:** whether other customer content (settings, policies, profile library, learning data, telemetry, logs) needs the customer key.
- **A threat model exists** (`docs/THREAT_MODEL.md`); chat should extend it. It says source, diffs, task prompts, file paths, branch names and transcripts never leave the machine, which relay summaries, status and work requests would change.
- **Outside the customer key today:** personal documents, plan titles in notification emails, the org profile and rule-pack library, CI repo knowledge, Jira ticket text, learning state, secrets for SSO and webhooks, settings, names and the audit log.
- **Personal access tokens:** recommended not in the first release. Use browser sign-in for a person's MCP client and admin-registered credentials for agents. Plan revision 8 has the detail and supersedes this document where they differ.

## Foundation design

```
phone / web ─┐
desktop ─────┼─ outbound WebSocket ─ realtime ─ API ─ log + mailbox (per org)
outside agent ─ MCP / A2A (HTTPS) ───────────────┘          │
Slack ─ Slack app (events) ──────────────────────┘          └─ push (APNs / FCM / Web Push)
```

1. **Principals.** Person, device (desktop, phone), outside agent. Each registered, scoped, revocable. Cognito covers people; device and agent registration is new.
2. **Log and mailbox.** The server's store is the truth. Every message has an id, a per-recipient sequence, an expiry and an acknowledgement. The socket only says "there is more"; the client fetches from its cursor. A dropped socket then loses nothing.
3. **Typed envelopes.** `chat`, `status`, `command`, `approval`, `work-request`, each authorized separately, with a version number.
4. **Desktop is final.** It checks every command and approval itself.
5. **Signed commands.** Approvals and commands are signed by a registered device key over the exact request, expire quickly and are used once. A compromised service can then delay or drop, but not forge.
6. **Key enrolment.** The desktop must learn a phone's public key from something the server cannot substitute: a QR code or matching code shown on both screens. Without this, item 5 is worthless.
7. **Presence.** Online, offline, last seen, per device.
8. **Org controls.** Chat and remote control are separate switches, off under air-gap, retention set per org.

## Keeping self-hosting possible

Cheap choices now that reduce, but do not remove, the later work:

- keep chat logic separate from AWS-specific code
- put message storage and live delivery behind narrow interfaces
- make sign-in assumptions standard OpenID Connect
- keep the server address configurable

For the later project, the wanted shape is a versioned container image deployable with Terraform. It would likely use PostgreSQL, and would need its own sign-in, licensing, push relay and upgrade support. Not sized: the hosted code has not been seen.

## Options for live delivery

| Option | Findings | Verdict |
|---|---|---|
| AppSync Events | Connections up to 24 h, 240 KB per event, billed per 5 KB. Whether it stores or replays messages was not found; the design does not rely on it | Spike first |
| API Gateway WebSocket | 2 h maximum connection, 10 min idle limit, 128 KB message, 32 KB frame | Sound fallback; desktop must ping and reconnect |
| Centrifugo | Apache 2.0; history, recovery and presence are free; push notifications are in the paid PRO edition | A new always-on server; revisit for self-hosting |
| NATS JetStream | Apache 2.0 after a 2025 licence dispute; status in 2026 not confirmed | More than needed |
| Matrix | Not researched further; framework already ruled out | No |

## Protocols

**MCP.** The current spec is 2026-07-28. It is stateless (no handshake or sessions), replaces the old notification stream with an opt-in `subscriptions/listen` stream, and moves Tasks into an extension polled with `tasks/get`. These come mostly from secondary write-ups; check the official changelog.
- Design chat tools around a cursor, with no server-side session.
- Which clients support `subscriptions/listen` is unchecked, so keep polling as the baseline.
- Check that the installed Python SDK supports this revision.

**A2A.** Spec 1.0 is released. `a2a-sdk` 1.4.0 on PyPI implements it, with a 0.3 compatibility mode. Push is a webhook to a caller-supplied URL, gated by a capability flag. States include submitted, working, input-required, auth-required, completed, failed, canceled and rejected (full list from a secondary source).
- Webhook push needs URL restrictions against server-side request forgery.

## Risks

- **Remote code execution.** The new path ends at agents that run code. It needs a threat model and an outside security review before commands or work requests ship.
- **Privacy promise.** Chat, relays and session status are new data held by us. The privacy policy and org settings must change first.
- **Data location.** US only today; chat may raise EU requests sooner.
- **Cost.** Always-connected desktops bill for connection time. Not estimated.
- **Offline desktop.** Commands must expire, so a day-old "stop" or "approve" never runs.

## Build order

1. Confirm the hosted stack; spike AppSync Events with one desktop (reconnect, cursor catch-up, sleep and wake).
2. Threat model.
3. Device and agent registration.
4. Mailbox and delivery.
5. Chat, history, MCP.
6. Status and mobile web (read only).
7. Signed approvals and commands.
8. A2A work requests.

## Decisions needed

- Is the hosted-service repo available to attach?
- Relays: upload summaries only (recommended) or full transcripts?
- Is end-to-end encryption required for chat? It would remove server search, Slack mirroring and server-side reading of mentions.

## Sources

- [AppSync Events WebSocket protocol](https://docs.aws.amazon.com/appsync/latest/eventapi/event-api-websocket-protocol.html)
- [API Gateway WebSocket quotas](https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-execution-service-websocket-limits-table.html)
- [Centrifugo PRO overview](https://centrifugal.dev/docs/pro/overview)
- [CNCF and Synadia agreement on NATS](https://www.cncf.io/announcements/2025/05/01/cncf-and-synadia-align-on-securing-the-future-of-the-nats-io-project/)
- [MCP 2026-07-28 specification post](https://blog.modelcontextprotocol.io/posts/2026-07-28/)
- [A2A specification](https://a2a-protocol.org/latest/specification/)
- [a2a-sdk on PyPI](https://pypi.org/project/a2a-sdk/)
