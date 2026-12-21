#!/usr/bin/env python3
"""Team chat's phase gates: what is left to build, card by card (docs/design/team-chat/spec.md, section 8).

    uv run python scripts/team_chat_check.py --list          # the card table
    uv run python scripts/team_chat_check.py --phase 1       # f3's gate
    uv run python scripts/team_chat_check.py --final         # every phase, no stub left, every use case covered, then z1

--final also fails on each numbered use case of the spec that no journey step and no test covers, by the
mapping the end-to-end report is built from (scripts/team_chat_e2e.py).

For each card of a phase: every file in its list exists; no ``NotBuilt("<card>"`` remains in any
file; its one test and its checks-also carry no Team chat, skip or xfail marker and pass with
nothing skipped. Each pytest test runs in a child process with TEAM_CHAT_CHECK=1 and each vitest
test with ``npx vitest run <file> -t <title>`` in app/; the outcome is read from the runner's
report, so a test that was deselected or skipped is a failure.

Exit status: 0 when every check passes, 1 when one fails (one line per failure: the card, the
check, the file), 2 for wrong arguments. Not part of the normal checks: the supervisor runs it at
each phase's gate. The card table below is the one sections 3 and 7 of the spec give; a card that
changes its file list changes its own entry (tests/test_team_chat_check.py holds them together).
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

E2E = "scripts/team_chat_e2e.py"
Z1_TEST = f"{E2E}::test_z1_every_use_case_runs_against_the_real_server_code_with_no_skip"

# phase: when the card's gate runs. files: section 3's list (deleted: files the card removes).
# test: section 7's one failing test. also: its checks-also.
CARDS: dict[str, dict] = {
    "d2c": {
        "phase": "0",
        "files": ["src/brindle/chat_stub.py", "app/src/chatStub.ts", "app/src/test/teamChat.ts",
                  "scripts/team_chat_check.py", "tests/test_team_chat_check.py", "pyproject.toml",
                  "tests/conftest.py"],
        "test": "tests/test_team_chat_check.py",
        "also": [f"{E2E} --card f3"],
    },
    "f3": {
        "phase": "1",
        "files": ["src/brindle/pro/chat_link.py", "src/brindle/chat_cache.py", "src/brindle/pro/live_docs.py",
                  "src/brindle/plan_outbox.py", "src/brindle/pro/shared_reader.py", "src/brindle/db.py",
                  "src/brindle/daemon/lifecycle.py", "src/brindle/pro/auth.py", "tests/test_chat_link.py",
                  "tests/test_plan_outbox.py", E2E],
        "test": "tests/test_chat_link.py::test_f3_offline_device_resumes_from_its_last_sequence_once_in_order",
        "also": ["tests/test_plan_outbox.py::test_f3_a_chat_send_goes_through_the_plan_outbox",
                 "tests/test_plan_outbox.py::test_f3_the_plan_sync_pass_leaves_chat_rows_alone",
                 "tests/test_chat_link.py::test_f3_a_removed_member_fetches_nothing_and_the_cache_is_deleted",
                 "tests/test_chat_link.py::test_f3_a_session_type_conversation_is_cached_with_no_schema_change",
                 f"{E2E} --card f3"],
    },
    "c1": {
        "phase": "2",
        "files": ["src/brindle/daemon/routes_chat.py", "src/brindle/daemon/app.py", "src/brindle/service/dto.py",
                  "src/brindle/chat_cache.py", "src/brindle/pro/chat_link.py", "src/brindle/kb.py",
                  "src/brindle/db.py", "app/src/api/client.ts", "app/src/api/events.ts", "app/src/store/store.ts",
                  "app/src/store/chat.ts", "app/src/routes.ts", "app/src/App.tsx", "app/src/components/Sidebar.tsx",
                  "app/src/components/PersonAvatar.tsx", "app/src/components/PrincipalPicker.tsx",
                  "app/src/components/SettingsRail.tsx", "app/src/screens/Session/Chat/ChatBox.tsx",
                  "app/src/screens/Session/Chat/Composer.tsx", "app/src/screens/Session/Native/Conversation.tsx",
                  "app/src/screens/Session/Native/ReportCard.tsx", "app/src/screens/Session/Visuals/ReviewRail.tsx",
                  "app/src/screens/Session/Visuals/DocReview.tsx", "app/src/screens/Session/Visuals/PlanCards.tsx",
                  "app/src/screens/Session/Visuals/SharePanel.tsx", "app/src/screens/Library/parts.tsx",
                  "app/src/screens/Settings/ReviewPolicies.tsx", "app/src/screens/Inbox/InboxQueue.tsx",
                  "app/src/screens/Chat/ChannelView.tsx", "app/src/screens/Chat/ChannelHeader.tsx",
                  "app/src/screens/Chat/MessageList.tsx", "app/src/screens/Chat/MessageRow.tsx",
                  "app/src/screens/Chat/ReplyBox.tsx", "app/src/screens/Chat/ThreadPanel.tsx",
                  "app/src/screens/Chat/CreateChannel.tsx", "app/src/screens/Chat/Members.tsx",
                  "app/src/screens/Chat/SearchBar.tsx", "app/src/screens/Chat/SuggestedChannel.tsx",
                  "app/src/screens/Chat/Chat.test.tsx", "app/src/test/fakeDaemon.ts", "tests/test_routes_chat.py",
                  "tests/test_kb.py"],
        "test": "tests/test_routes_chat.py::test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced",
        "also": ["app/src/screens/Chat/Chat.test.tsx::c1 a message arriving by event shows in the open channel without a reload",
                 "app/src/screens/Chat/Chat.test.tsx::c1 a reply opens in the thread panel",
                 "tests/test_kb.py"],
    },
    "c2": {
        "phase": "2",
        "files": ["app/src/screens/Inbox/InboxQueue.tsx", "app/src/screens/Inbox/ChatRows.tsx",
                  "app/src/screens/Inbox/queue.ts", "app/src/screens/Inbox/items.ts", "app/src/screens/Inbox/notify.ts",
                  "app/src/screens/Session/Visuals/Mentions.tsx", "app/src/screens/Chat/ChannelHeader.tsx",
                  "app/src/screens/Chat/MessageRow.tsx", "app/src/store/chat.ts", "app/src/store/store.ts",
                  "app/src/store/storage.ts",
                  "app/src/components/Sidebar.tsx", "app/src/routes.ts", "app/src/screens/Settings/SettingsScreen.tsx",
                  "app/src/screens/Settings/Notifications.tsx", "app/src-tauri/src/lib.rs", "app/src/api/client.ts",
                  "src/brindle/inbox_team.py", "src/brindle/service/inbox.py", "src/brindle/service/dto.py",
                  "src/brindle/daemon/routes_chat.py", "src/brindle/pro/chat_link.py",
                  "app/src/screens/Inbox/InboxQueue.test.tsx", "app/src/screens/Inbox/notify.test.ts",
                  "app/src/screens/Chat/ChatMarks.test.tsx", "tests/test_inbox_team.py", "app/e2e/chat.e2e.ts", E2E],
        "test": "app/src/screens/Chat/ChatMarks.test.tsx::c2 a mention raises the Inbox number, marks the channel and "
                "notifies; an ordinary message, a muted channel, a non-member mention and pause each behave as specified",
        "also": ["app/src/screens/Inbox/InboxQueue.test.tsx::c2 each chat Inbox kind renders from its shape",
                 "tests/test_inbox_team.py::test_c2_chat_rows_come_through_the_existing_inbox_feed",
                 "app/src/screens/Inbox/notify.test.ts::c2 pause holds a notification and raises it when the pause ends",
                 "app/e2e/chat.e2e.ts"],
    },
    "s2": {
        "phase": "3",
        "files": ["src/brindle/native/supervisor.py", "src/brindle/native/loop.py", "src/brindle/native/runner.py",
                  "src/brindle/native/tools.py", "src/brindle/agents.py", "src/brindle/wake.py", "src/brindle/gates.py",
                  "src/brindle/mcp_server.py", "src/brindle/daemon/holds.py", "src/brindle/sessions.py",
                  "src/brindle/db.py", "src/brindle/web/chat.py", "src/brindle/pro/team_events.py",
                  "src/brindle/pro/session_log.py", "src/brindle/chat_verbs.py", "src/brindle/plan_outbox.py",
                  "src/brindle/daemon/routes_chat.py", "src/brindle/service/dto.py", "src/brindle/pro/chat_link.py",
                  "tests/test_native_supervisor.py", "tests/test_mcp_server.py", "tests/test_session_log.py"],
        "test": "tests/test_native_supervisor.py::test_s2_a_teammates_message_is_a_data_notice_that_unblocks_nothing_"
                "and_a_private_session_uploads_nothing",
        "also": ["tests/test_mcp_server.py::test_s2_each_of_the_seven_verbs_is_in_the_mcp_server_and_the_native_tool_list",
                 "tests/test_session_log.py::test_s2_permission_request_is_published_and_the_answer_path_is_reserved",
                 "tests/test_session_log.py::test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame"],
    },
    "s3": {
        "phase": "3",
        "files": ["app/src/screens/Chat/ActiveWork.tsx", "app/src/screens/Chat/SupervisorChip.tsx",
                  "app/src/screens/Chat/ChannelHeader.tsx", "app/src/components/Sheet.tsx",
                  "app/src/components/SessionContext.tsx", "app/src/screens/Session/Native/Conversation.tsx",
                  "app/src/screens/Session/Native/turns.ts", "app/src/screens/Session/Native/notes.ts",
                  "app/src/screens/Session/Native/steps.ts", "app/src/screens/Session/Native/NativeSurface.tsx",
                  "app/src/screens/Session/Native/permission.ts", "app/src/screens/Inbox/PermissionAsks.tsx",
                  "app/src/screens/Session/Visuals/Mentions.tsx", "app/src/routes.ts", "app/src/App.tsx",
                  "app/src/api/client.ts", "app/src/screens/Session/Native/turns.test.ts",
                  "app/src/screens/Session/Native/Conversation.test.tsx", "app/src/screens/Chat/ActiveWork.test.tsx",
                  E2E],
        "test": "app/src/screens/Session/Native/Conversation.test.tsx::s3 a Told-by card stays in view when its turn "
                "folds and a teammate reading sees no answer buttons",
        "also": ["app/src/screens/Chat/ActiveWork.test.tsx::s3 Active work lists a teammate's session",
                 "app/src/screens/Chat/ActiveWork.test.tsx::s3 Tell and Check status work from a row",
                 "app/src/screens/Chat/ActiveWork.test.tsx::s3 the chip shows the tag and the goal",
                 "app/src/screens/Chat/ActiveWork.test.tsx::s3 a tag rename leaves earlier messages unchanged",
                 "app/src/screens/Session/Native/turns.test.ts::s3 a told card is not folded with its turn"],
    },
    "l2": {
        "phase": "4",
        "files": ["app/src/screens/Chat/MessageRow.tsx", "app/src/screens/Chat/LibraryCard.tsx",
                  "app/src/screens/Session/Chat/Composer.tsx", "app/src/screens/Library/LibraryBoard.tsx",
                  "app/src/screens/Library/libraryStages.ts", "app/src/components/ReasonForm.tsx",
                  "app/src/screens/Library/PlanOwnership.tsx", "app/src/api/attachments.ts", "app/src/api/client.ts",
                  "src/brindle/redact.py", "src/brindle/org_permissions.py", "src/brindle/permissions.py",
                  "src/brindle/native/tools.py", "src/brindle/plan_outbox.py", "src/brindle/knowledge.py",
                  "src/brindle/daemon/routes_chat.py", "src/brindle/service/dto.py", "src/brindle/chat_verbs.py",
                  "src/brindle/pro/chat_link.py", "tests/test_redact.py", "tests/test_knowledge.py",
                  "tests/test_chat_library.py", E2E],
        "test": "tests/test_chat_library.py::test_l2_a_member_without_access_gets_title_and_kind_only_and_a_"
                "supervisors_attachment_waits_for_its_owner_or_the_policy",
        "also": ["tests/test_knowledge.py::test_l2_a_recorded_decision_is_queued_for_the_library",
                 "tests/test_redact.py::test_l2_a_text_attachment_is_masked_before_upload",
                 f"{E2E} --card l2"],
    },
    "r2": {
        "phase": "5",
        "files": ["app/src/screens/Knowledge/KnowledgeScreen.tsx", "app/src/screens/Knowledge/TeamRules.tsx",
                  "app/src/components/LibraryRail.tsx", "app/src/routes.ts", "app/src/screens/Settings/Organization.tsx",
                  "app/src/screens/Library/LibraryBoard.tsx", "app/src/screens/Library/libraryStages.ts",
                  "app/src/screens/Chat/MessageRow.tsx", "app/src/screens/Chat/RuleSuggestion.tsx",
                  "app/src/api/client.ts", "src/brindle/profiles.py", "src/brindle/pro/org_profiles.py",
                  "src/brindle/learned_rules.py", "src/brindle/daemon/org_settings.py",
                  "src/brindle/daemon/routes_chat.py", "src/brindle/service/dto.py",
                  "src/brindle/pro/chat_link.py", "src/brindle/chat_verbs.py",
                  "app/src/screens/Knowledge/KnowledgeScreen.test.tsx", "app/src/screens/Library/libraryStages.test.ts",
                  "app/src/screens/Settings/Organization.test.tsx", "tests/test_learned_rules.py", E2E],
        "test": "app/src/screens/Library/libraryStages.test.ts::r2 a card moved within its column keeps its place "
                "after reload and a drop on another column is refused",
        "also": ["app/src/screens/Knowledge/KnowledgeScreen.test.tsx::r2 a suggestion card adds a team rule with a scope",
                 "app/src/screens/Settings/Organization.test.tsx::r2 the chat switches save",
                 "tests/test_learned_rules.py::test_r2_a_rule_change_pushes_the_index",
                 "tests/test_learned_rules.py::test_r2_findings_upload_with_a_stable_key",
                 "tests/test_learned_rules.py::test_r2_team_rules_enter_only_through_load_rule_packs",
                 "app/src/screens/Library/libraryStages.test.ts::r2 the board and Active work link both ways"],
    },
    "a3": {
        "phase": "A",
        "files": ["app/src/screens/Settings/Organization.tsx", "app/src/screens/Settings/OutsideAgents.tsx",
                  "app/src/screens/Inbox/InboxQueue.tsx", "app/src/screens/Inbox/WorkRequestRow.tsx",
                  "app/src/screens/Chat/WorkRequest.tsx", "app/src/screens/Chat/MessageRow.tsx", "app/src/routes.ts",
                  "app/src/App.tsx", "app/src/api/client.ts", "src/brindle/permissions.py",
                  "src/brindle/permission_groups.py", "src/brindle/service/sessions.py", "src/brindle/pro/session_log.py",
                  "src/brindle/daemon/routes_chat.py", "src/brindle/service/dto.py", "src/brindle/pro/chat_link.py",
                  "tests/test_permissions.py", "tests/test_work_requests.py", E2E],
        "test": "tests/test_work_requests.py::test_a3_accepting_starts_a_session_under_the_restricted_preset_and_"
                "rejecting_sends_the_reason",
        "also": ["tests/test_permissions.py::test_a3_the_restricted_preset_decides_as_its_table_says",
                 "tests/test_work_requests.py::test_a3_a_second_accept_starts_nothing",
                 "tests/test_work_requests.py::test_a3_a_missing_preset_entry_stops_the_session"],
    },
    "b2": {
        "phase": "B",
        "files": ["app/src/screens/Settings/Integrations.tsx", "app/src/screens/Settings/Integrations.test.tsx",
                  "app/src/screens/Chat/Slack.test.tsx", "app/src/screens/Chat/ChannelHeader.tsx",
                  "app/src/screens/Chat/MessageRow.tsx", "app/src/api/client.ts", "src/brindle/daemon/routes_chat.py",
                  "src/brindle/service/dto.py", "src/brindle/pro/chat_link.py", E2E, "src/brindle/chat_cache.py",
                  "app/src/store/chat.ts", "tests/test_chat_link.py", "tests/test_routes_chat.py"],
        "test": "app/src/screens/Chat/Slack.test.tsx::b2 linking a channel marks its header and a message from Slack "
                "shows under the person's name tagged via Slack",
        "also": ["app/src/screens/Settings/Integrations.test.tsx::b2 the Slack card connects and disconnects",
                 "app/src/screens/Chat/Slack.test.tsx::b2 unlinking a channel clears its mark"],
    },
    "z1": {
        "phase": "final",
        "files": [E2E, "app/e2e/chat.e2e.ts", "tests/conftest.py",
                  "pyproject.toml", "tests/test_team_chat_check.py", "tests/test_routes_chat.py"],
        "deleted": ["src/brindle/chat_stub.py", "app/src/chatStub.ts", "app/src/test/teamChat.ts"],
        "test": Z1_TEST,
        "also": ["tests/test_team_chat_check.py::test_z1_no_stub_and_no_marker_remain",
                 "tests/test_routes_chat.py::test_z1_with_team_chat_off_no_chat_route_or_verb_is_reachable"],
    },
}

PHASES = ("0", "1", "2", "3", "4", "5", "A", "B")
STUB_MODULES = ("src/brindle/chat_stub.py", "app/src/chatStub.ts")
SCANNED = ("src", "app/src", "app/e2e", "scripts", "tests")
SOURCE = (".py", ".ts", ".tsx")
SKIPPED_DIRS = {"node_modules", "dist", "build", "__pycache__", ".venv", "target"}
SELF = ("scripts/team_chat_check.py", "tests/test_team_chat_check.py")   # name the markers they look for

PY_MARKS = re.compile(r"mark\.(team_chat|skip|skipif|xfail)\b|pytest\.(skip|xfail|importorskip)\(|importorskip\(")
TS_MARKS = re.compile(r"\bteamChat\(|\.(skip|todo|runIf)\b")
OUTCOME = re.compile(r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", re.M)
IMPORTS_STUB = re.compile(r"\b(from\s+brindle(\.chat_stub|\s+import\s+[^\n]*\bchat_stub\b)|import\s+brindle\.chat_stub)"
                          r"|from\s+[\"'][^\"']*chatStub[\"']")


@dataclass(frozen=True)
class Failure:
    card: str
    check: str
    file: str

    def line(self) -> str:
        return f"{self.card}, {self.check}, {self.file}"


Runner = Callable[[list[str], Path, dict], subprocess.CompletedProcess]


def run_child(cmd: list[str], cwd: Path, env: dict) -> subprocess.CompletedProcess:
    if cmd[0] == "npx":
        cmd = [shutil.which("npx") or "npx", *cmd[1:]]
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, check=False)


def kind(entry: str) -> str:
    """What a test name in the table is: a pytest or vitest test, a whole pytest file, a command,
    or a Playwright journey. A test's name may have spaces (a vitest title); only an entry that names
    no test (no "::") and has arguments is a command."""
    path = entry.split("::", 1)[0]
    if "::" in entry:
        return "pytest" if path.endswith(".py") else "vitest"
    if " " in entry:
        return "command"
    if path.endswith(".e2e.ts"):
        return "playwright"
    return "pytest" if path.endswith(".py") else "vitest-file"


def _sources(root: Path):
    for top in SCANNED:
        base = root / top
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in SKIPPED_DIRS]
            for name in filenames:
                if name.endswith(SOURCE):
                    path = Path(dirpath) / name
                    yield path.relative_to(root).as_posix(), path


def _lines(root: Path, pattern: re.Pattern, skip: tuple[str, ...] = ()) -> list[str]:
    """``path:line`` of every line matching ``pattern`` in the scanned source."""
    found = []
    for rel, path in _sources(root):
        if rel in skip:
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                found.append(f"{rel}:{n}")
    return found


def not_built(root: Path, card: str) -> list[str]:
    return _lines(root, re.compile(r"NotBuilt\(\s*[\"']" + re.escape(card) + r"[\"']"), SELF)


def _test_source(root: Path, entry: str) -> str | None:
    """The source a test's markers live in: a pytest function with its decorators (and its class's,
    and the module's ``pytestmark``), a whole test file, or None when the test is not there."""
    path, _, name = entry.partition("::")
    file = root / path
    if not file.is_file():
        return None
    text = file.read_text(errors="replace")
    if not name or not path.endswith(".py"):
        return text
    tree = ast.parse(text)
    lines = text.splitlines()
    *outer, func = name.split("[", 1)[0].split("::")
    body, parts = tree.body, []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "pytestmark" for t in node.targets):
            parts.append(ast.get_source_segment(text, node) or "")
    for cls in outer:
        found = next((n for n in body if isinstance(n, ast.ClassDef) and n.name == cls), None)
        if found is None:
            return None
        parts += [ast.get_source_segment(text, d) or "" for d in found.decorator_list]
        body = found.body
    fn = next((n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func), None)
    if fn is None:
        return None
    first = min([fn.lineno, *(d.lineno for d in fn.decorator_list)])
    parts.append("\n".join(lines[first - 1:fn.end_lineno]))
    return "\n".join(parts)


def marker_problems(root: Path, entry: str) -> list[str]:
    """Why a test can't count as passing before it runs: missing, or marked to skip."""
    k = kind(entry)
    if k == "command":
        script = root / shlex.split(entry)[0]
        return [] if script.is_file() else ["missing"]
    source = _test_source(root, entry)
    if source is None:
        return ["missing"]
    if k == "vitest" and entry.split("::", 1)[1] not in source:
        return ["missing"]
    marks = PY_MARKS if entry.split("::", 1)[0].endswith(".py") else TS_MARKS
    return ["marked"] if any(marks.search(line) for line in source.splitlines()
                             if "import" not in line.split("(")[0]) else []


def _child_env() -> dict:
    return {**os.environ, "TEAM_CHAT_CHECK": "1"}


def _js_pattern(text: str) -> str:
    return re.sub(r"([\\^$.*+?()\[\]{}|/-])", r"\\\1", text)


def run_test(root: Path, entry: str, runner: Runner) -> str | None:
    """Run one table entry; None when it passed with nothing skipped, else what went wrong."""
    k = kind(entry)
    env = _child_env()
    if k == "command":
        got = runner([sys.executable, *shlex.split(entry)], root, env)
        return None if got.returncode == 0 else f"exit {got.returncode}"
    if k == "pytest":
        got = runner([sys.executable, "-m", "pytest", entry, "-q", "-p", "no:cacheprovider", "-rA"], root, env)
        if got.returncode != 0:
            return f"exit {got.returncode}"
        outcomes = OUTCOME.findall(got.stdout)
        if not outcomes:
            return "no test ran (deselected or not collected)"
        bad = sorted({o for o in outcomes if o != "PASSED"})
        return f"{', '.join(bad).lower()}" if bad else None
    app = root / "app"
    with tempfile.TemporaryDirectory(prefix="team-chat-check-") as tmp:
        out = Path(tmp) / "report.json"
        if k == "playwright":
            got = runner(["npx", "playwright", "test", entry.removeprefix("app/"), "--reporter=json"], app,
                         {**env, "PLAYWRIGHT_JSON_OUTPUT_NAME": str(out)})
            try:
                report = json.loads(out.read_text())
                stats = report["stats"]
            except (OSError, ValueError, KeyError):
                return f"no report (exit {got.returncode})"
            if got.returncode != 0 or report.get("errors"):
                return f"playwright failed (exit {got.returncode}, report errors: {bool(report.get('errors'))})"
            if stats.get("unexpected") or stats.get("skipped") or stats.get("flaky") or not stats.get("expected"):
                return f"playwright: {stats}"
            return None
        file, _, title = entry.partition("::")
        cmd = ["npx", "vitest", "run", file.removeprefix("app/"), "--reporter=json", f"--outputFile={out}"]
        if title:
            cmd += ["-t", _js_pattern(title)]
        got = runner(cmd, app, env)
        if got.returncode != 0:
            return f"exit {got.returncode}"
        try:
            report = json.loads(out.read_text())
        except (OSError, ValueError):
            return f"no report (exit {got.returncode})"
    suites = report.get("testResults", [])
    if (report.get("success") is False or report.get("errors") or report.get("numFailedTests")
            or report.get("numFailedTestSuites") or any(t.get("status") == "failed" for t in suites)):
        return "vitest reported a failure"
    results = [a for t in suites for a in t.get("assertionResults", [])
               if not title or a.get("title") == title]
    if not results:
        return "no test ran"
    bad = sorted({a.get("status") for a in results} - {"passed"})
    return ", ".join(bad) if bad else None


def vitest_collected(root: Path, runner: Runner) -> list[Failure]:
    """Phase 0: every vitest one test is collected under TEAM_CHAT_CHECK=1 (``vitest list``)."""
    failures = []
    for card, spec in CARDS.items():
        entry = spec["test"]
        if kind(entry) != "vitest":
            continue
        file, _, title = entry.partition("::")
        got = runner(["npx", "vitest", "list", file.removeprefix("app/"), "--json"], root / "app", _child_env())
        if got.returncode != 0:
            failures.append(Failure(card, f"vitest list exit {got.returncode}", file))
            continue
        try:
            names = [t.get("name", "") for t in json.loads(got.stdout)]
        except ValueError:
            names = []
        if not any(n == title or n.endswith(f" > {title}") for n in names):
            failures.append(Failure(card, "one test not collected", file))
    return failures


def check_card(root: Path, card: str, runner: Runner) -> list[Failure]:
    spec = CARDS[card]
    gone = {f for other in CARDS.values() for f in other.get("deleted", [])}     # the scaffold z1 removes
    failures = [Failure(card, "missing file", f) for f in spec["files"]
                if not (root / f).exists() and f not in gone]
    failures += [Failure(card, "file not deleted", f) for f in spec.get("deleted", []) if (root / f).exists()]
    failures += [Failure(card, "not built", where) for where in not_built(root, card)]
    for entry in [spec["test"], *spec["also"]]:
        problems = marker_problems(root, entry)
        failures += [Failure(card, f"test {p}", entry) for p in problems]
        if "missing" in problems:
            continue
        outcome = run_test(root, entry, runner)
        if outcome is not None:
            failures.append(Failure(card, f"test failed: {outcome}", entry))
    return failures


def check_phase(root: Path, phase: str, runner: Runner) -> list[Failure]:
    failures = []
    for card in [c for c, spec in CARDS.items() if spec["phase"] == phase]:
        failures += check_card(root, card, runner)
    if phase == "0":
        failures += vitest_collected(root, runner)
    return failures


def leftovers(root: Path) -> list[Failure]:
    """--final: no not-built marker outside the stub modules, nothing importing them, no test marker."""
    failures = [Failure("z1", "NotBuilt left", where)
                for where in _lines(root, re.compile(r"\bNotBuilt\("), STUB_MODULES + SELF)]
    failures += [Failure("z1", "stub module imported", where) for where in _lines(root, IMPORTS_STUB, SELF)]
    failures += [Failure("z1", "test marker left", where)
                 for where in _lines(root, re.compile(r"mark\.team_chat\b|\bteamChat\("), SELF)]
    return failures


def uncovered(root: Path) -> list[Failure]:
    """--final: every numbered use case of the spec has a journey step or a test, by the mapping the
    end-to-end report is built from (``covering`` in the tree's own scripts/team_chat_e2e.py)."""
    script = root / E2E
    if not script.is_file():
        return [Failure("z1", "use cases unchecked", E2E)]
    loaded = importlib.util.spec_from_file_location("team_chat_e2e_coverage", script)
    e2e = importlib.util.module_from_spec(loaded)
    loaded.loader.exec_module(e2e)
    return [Failure("z1", "use case not covered", uc) for uc in e2e.uncovered()]


def check_final(root: Path, runner: Runner) -> list[Failure]:
    failures = []
    for phase in PHASES:
        failures += check_phase(root, phase, runner)
    failures += leftovers(root)
    failures += uncovered(root)
    return failures + check_card(root, "z1", runner)


def table() -> str:
    out = []
    for card, spec in CARDS.items():
        out.append(f"{card}  phase {spec['phase']}  {len(spec['files'])} files")
        out.append(f"    test: {spec['test']}")
        out += [f"    also: {a}" for a in spec["also"]]
    return "\n".join(out)


def main(argv: list[str] | None = None, *, root: Path | None = None, runner: Runner = run_child) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--phase", choices=PHASES, help="check one phase's cards")
    which.add_argument("--final", action="store_true", help="every phase, no stub or marker left, then z1")
    which.add_argument("--list", action="store_true", help="print the card table")
    args = parser.parse_args(argv)
    root = root or Path(__file__).resolve().parent.parent
    if args.list:
        print(table())
        return 0
    if shutil.which("npx") is None and runner is run_child:
        print("note: npx is not on PATH; vitest and Playwright entries will fail", file=sys.stderr)
    failures = check_final(root, runner) if args.final else check_phase(root, args.phase, runner)
    for failure in failures:
        print(failure.line())
    print(f"{'--final' if args.final else 'phase ' + args.phase}: "
          + (f"{len(failures)} failing" if failures else "every check passes"))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
