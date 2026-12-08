# Plan ownership contract

The contract lives in [specs/plan-ownership.md](specs/plan-ownership.md):

| What | Where |
|---|---|
| Routes, fields, status codes (`409 taken`, `claimed`, `stale`, ...) | section 2 |
| Data shapes: ownership block, `plan_shares.review` keys, `plans.origin`, state `taken` | section 3 |
| Findings on the design's "Not checked" items, with file:line and their effect on w6-w9 | section 7 |
| Stubs and the task that replaces each | section 8 |

Canonical fixtures, one file per message: `tests/fixtures/plan_ownership/<route>.<request|reply|refusal code>.json` (server hop) and `tests/fixtures/plan_ownership/local/` (daemon to app). Brindle side: `src/brindle/plan_ownership.py`, `service.dto.PlanOwnershipDTO`, `tests/test_plan_ownership_contract.py`.

The brief's "ask" routes are gone: the approved plan (revision 10) replaced asking with Jira-style assignment.
