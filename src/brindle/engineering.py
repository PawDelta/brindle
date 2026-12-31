"""Shared engineering guidance: reuse, simplicity and scope control.

One short block per role, joined to every agent of that role by the code
that builds its brief, so it reaches each provider and every custom profile
without being copied into profile files: workers (``agents._WORKER_STEPS``
and the subagent footer), reviewers (``agents._REVIEW_STEPS``, which branch reviews and
completion audits share, and the report-only steps an ad hoc reviewer gets), supervisors
(``autopilot.SUPERVISOR_RULES``), and a worker's later review fix rounds
(``pipeline._send_back``). The optional ``style/minimal-diff`` rule pack
narrows the implementation block further; it never permits an incomplete
fix."""

IMPLEMENTATION = """\
- Before adding a helper, state, cache or code path, look for an existing one
  that does the job (or almost does) and extend it. Fix the root cause there
  rather than patching each symptom.
- Make the smallest diff that fully and safely does the task. Add no
  speculative abstractions, parallel implementations, duplicate state or
  dependencies the task doesn't need. New persistence, caches, locks or
  alternative execution paths need a reason the existing ones can't serve;
  say it in your report.
- Remove the logic your change supersedes when compatibility allows, and keep
  the guarantees (and their tests) the old code established, unless the task
  is to change them."""

WORKER = f"""\
Keep the change simple and complete:
{IMPLEMENTATION}
- If the complete fix turns out much larger, riskier or broader than the task
  implies, don't silently expand scope or leave the root cause unfixed to keep
  the diff small. Before finishing a reduced fix or widening it, ask your
  supervisor and wait for its answer before you report (a subagent ends with
  the question instead): both options, what each fixes and leaves open, files
  touched, risks and how you'd verify, with your recommendation."""

REVIEW = """\
Also look for avoidable complexity: logic that duplicates an existing
helper, a second owner for state something already owns, a recovery or
fallback path that diverges from the existing one, and new caches, locks or
persistence with no stated need. Rank each by the concrete risk you can show
(a bug, a security exposure, a broken guarantee, or code that will drift out
of step); a simplification that is a matter of taste is advisory (`minor`)."""

DESIGN = """\
Keeping changes simple:
- Before designing or delegating, find the existing implementations,
  abstractions and state owners the work touches; prefer extending them, and
  name them in the brief.
- Group fixes that share a behaviour or root cause into one task. Split work
  only into genuinely independent parts; don't break one change into many
  tiny workers or invent interfaces just to split it.
- When the complete fix outgrows the request (much larger, riskier or more
  cross-cutting), choose between the smaller diff and the broader one
  yourself, and report what you chose, why, and what it leaves unresolved.
  Never pick an incomplete fix silently to keep a diff small. Put the choice
  to the user, with your recommendation, only when the broader fix changes
  the outcome they asked for or is hard to undo.
- When successive review rounds find related defects, stop patching: reassess
  the design and its shared invariants, and prefer consolidating or
  simplifying when that lowers the regression risk, keeping the earlier
  fixes' tests."""

SUPERVISOR = f"""\
{DESIGN}
When you change code yourself:
{IMPLEMENTATION}"""

REPEAT_FINDINGS = """\
An earlier review of this branch also asked for changes. If these findings
relate to those (the same state, path or invariant), fix the shared cause or
simplify the design rather than adding another patch, keep the tests earlier
rounds added, and if that means a larger change than the task, tell your
supervisor first."""
