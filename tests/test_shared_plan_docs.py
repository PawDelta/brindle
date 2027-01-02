"""A plan shared through the Library (brindle.pro.shared_docs), against a fake
of the API in pawdelta-web's docs/shared-designs-api.md."""

import asyncio
import base64
import contextlib
import copy
import dataclasses
import functools
import json
import threading
import time
from types import SimpleNamespace

import loro
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient

from brindle import bus, identity_lock, mcp_server, plan_docs, plan_ownership, plans, tasks, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.crdt import SharedDoc
from brindle.daemon import holds
from brindle.daemon.app import build_app
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, credentials, license, local_library
from brindle.pro import shared_docs as sd
from brindle.service.errors import ServiceError
from pro_fixtures import BASE as BASE_URL, backend, claims, fixed_identity, pro_env, sign, signing_key  # noqa: F401
from test_plans import AUTH, DECISIONS, TOKEN, asked, messages, session, work  # noqa: F401 - fixture
from test_pro_remote_learning import login_as
from plan_drafts import waiting_draft

DOC = "doc_1"
BASE = f"/analysis-docs/{DOC}"
DESIGN = f"{BASE}/design"
LIST = "/analysis-docs?scope_kind=user&scope_id=user_1&session=boss&design=true"
TEAM ={"kind": "group", "id": "t_1"}
TEAM_LOGIN = ("analysis_docs", "analysis_docs_team")
SUMMARY = "Workers run on a machine the customer controls."


class Library:
    """The Library's one design: the head, its review state, and a compare
    on the revision on screen, as the server does."""

    def __init__(self, remote):
        self.rev, self.content, self.threads, self.votes = 0, None, [], {}
        self.permissions, self.reviewers, self.create_status, self.share_status = {}, [], 200, 200
        self.lose_answer, self.lose_create, self.list_status, self.plan = False, False, 200, None
        self.sign_offs, self.author, self.refuse_accept = [], "u_e", False
        self.answer_status, self.refuse_suggest = 200, False     # once committed, answer this; refuse before committing
        self.refuse_vote, self.draft, self.reject_section = False, None, None
        self.frozen, self.seq = None, 1             # the version frozen out of the live draft right now; its last write
        self.as_built, self.before_mark = [], False     # revisions marked as built; a server without the mark
        self.title = "Cloud workers"               # the doc's entry; the design view carries no title
        remote.routes.update({
            f"GET {DESIGN}/people": lambda f, h: (200, {"people": []}),
            f"GET {BASE}": lambda f, h: (200, {"id": DOC, "version": self.rev, "title": self.title}),
            f"GET {DESIGN}/draft": lambda f, h: (200, {"rev": self.rev, "seq": self.seq, "frozen": self.frozen, "snapshot": base64.b64encode(
                self.draft.export_snapshot()).decode(), "texts": {    # an empty text has no container, so no entry
                    sid: text for sid in ["lede", *(s["id"] for s in self.content["sections"])]
                    if (text := self.draft.text(sid))}}),
            **{f"POST {DESIGN}/threads/{n}": functools.partial(self.act, n) for n in range(1, 12)},
            f"POST {DESIGN}/comments": self.comment, f"POST {DESIGN}/suggestions": self.suggest,
            f"POST {DESIGN}/votes": self.vote,
            f"POST {DESIGN}/sign-offs": self.sign_off,
            "POST /analysis-docs": self.create, f"POST {BASE}/share": self.share, f"GET {LIST}": self.list,
            f"GET {DESIGN}": lambda f, h: (200, self.view()), f"POST {DESIGN}/revisions": self.revise,
            f"PUT {DESIGN}/permissions": self.set_permissions, f"PUT {DESIGN}/reviewers": self.set_reviewers,
            f"PUT {DESIGN}/folder": lambda f, h: (200, self.view()),
        })

    def view(self):
        out = {**copy.deepcopy(self.content), "rev": self.rev, "author": self.author,
               "threads": copy.deepcopy(self.threads), "draft": self.draft and {"base_rev": self.rev, "frozen": self.frozen},
               "permissions": dict(self.permissions), "reviewers": list(self.reviewers),
               "sign_offs": list(self.sign_offs), "policy_reviewers": [],
               "pending_reviewers": [r["sub"] for r in self.reviewers if r["required"] and not any(
                   s["sub"] == r["sub"] and s["rev"] == self.rev for s in self.sign_offs)]}
        for d in out["decisions"]:
            d["votes"] = self.votes.get(d["id"], {})
            d["confirmed"] = next((o for o, subs in d["votes"].items() if "user_1" in subs), None)
        return {**out, "ready": not out["pending_reviewers"]}

    def answer(self):
        if self.lose_answer:
            raise auth.AuthError("offline", code="network")
        if self.answer_status != 200:
            return self.answer_status, {"error": "server_error"}
        return 200, self.view()

    def next_id(self):
        return max([t["id"] for t in self.threads] + [r["id"] for t in self.threads for r in t["replies"]],
                   default=0) + 1

    def comment(self, form, headers):
        if form["rev"] != self.rev:
            return 409, {"error": "stale", "rev": self.rev}
        item = {"id": self.next_id(), "author": "user_1", "text": form["text"], "at": 9.0,
                "from_supervisor": form.get("from_supervisor", False)}
        if "parent" in form:
            next(t for t in self.threads if t["id"] == form["parent"])["replies"].append(item)
        else:
            self.threads.append({**item, "kind": "comment", "rev": form["rev"], "status": "open", "replies": [],
                                 "anchor": {**form["anchor"], "state": "current"},
                                 "question": form.get("question", False)})
        return self.answer()

    def suggest(self, form, headers):
        if self.refuse_suggest:
            return 503, {"error": "unavailable"}
        self.threads.append({"id": self.next_id(), "author": "user_1", "text": form["text"], "kind": "suggestion",
                             "rev": form["rev"], "status": "open", "replies": [], "after": form["after"], "at": 9.0,
                             "anchor": {"kind": "text", "section": form["section"], "start": form["start"],
                                        "end": form["start"] + len(form["before"]), "quote": form["before"],
                                        "state": "current", **({"cursor": form["cursor"]} if "cursor" in form else {})}})
        return self.answer()

    def vote(self, form, headers):
        if self.refuse_vote:
            return 403, {"error": "policy_denied"}
        options = self.votes.setdefault(form["decision"], {})
        for subs in options.values():
            subs[:] = [s for s in subs if s != "user_1"]
        options.setdefault(form["option"], []).append("user_1")
        return self.answer()

    def act(self, thread_id, form, headers):
        """As the server: only a comment is resolved, and an accept makes the revision itself."""
        if form["rev"] != self.rev:
            return 409, {"error": "stale", "rev": self.rev}
        t, action = next(t for t in self.threads if t["id"] == thread_id), form["action"]
        if action in ("resolve", "reopen"):
            if t["kind"] != "comment":
                return 422, {"error": "invalid_thread"}
            t["status"] = "resolved" if action == "resolve" else "open"
        elif action == "reject":
            t["status"] = "rejected"
        elif self.draft is not None:      # its text is in the draft already, or it is refused
            if not form.get("in_draft"):
                return 409, {"error": "live_draft"}
            t["status"] = "accepted"
        else:
            if self.refuse_accept:
                return 409, {"error": "stale", "rev": self.rev}
            section, a = next(s for s in self.content["sections"] if s["id"] == t["anchor"]["section"]), t["anchor"]
            body = section["markdown"]
            section["markdown"] = body[:a["start"]] + t["after"] + body[a["start"] + len(a["quote"]):]
            t["status"], self.rev, self.votes = "accepted", self.rev + 1, {}
        return self.answer()

    def _section_refusal(self, design):
        if self.reject_section and any("section" in d for d in design.get("decisions") or []):
            body = self.reject_section if isinstance(self.reject_section, dict) else {
                "detail": [{"type": "extra_forbidden", "loc": ["body", "design", "decisions", 0, "section"]}]}
            return 422, body
        return None

    def create(self, form, headers):
        if self.create_status != 200:
            return self.create_status, {"error": "switch_off"}
        if refused := self._section_refusal(form["design"]):
            return refused
        self.rev, self.content, self.plan = 1, copy.deepcopy(dict(form["design"])), form["source"]["ref"]
        if self.lose_create:
            raise auth.AuthError("offline", code="network")
        return 200, {"id": DOC, "version": 1}

    def list(self, form, headers):
        if self.list_status != 200:
            return self.list_status, {"error": "unavailable"}
        return 200, {"docs": [{"doc_id": DOC, "created_at": 1, "source": {"kind": "goal", "ref": self.plan}}]
                     if self.plan else []}

    def share(self, form, headers):
        return self.share_status, {"id": DOC} if self.share_status == 200 else {"error": "too_many_scopes"}

    def revise(self, form, headers):
        if self.draft is not None:
            return 409, {"error": "live_draft"}
        if refused := self._section_refusal(form):
            return refused
        if refused := self.mark(form):
            return refused
        if form["rev"] != self.rev:
            return 409, {"error": "stale", "rev": self.rev}
        self.rev, self.content = self.rev + 1, {k: copy.deepcopy(v) for k, v in form.items()
                                                if k not in ("rev", "as_built")}
        self.as_built += [self.rev] if form.get("as_built") else []
        self.votes = {}                                    # votes belong to the revision they were cast on
        if self.lose_answer:
            raise auth.AuthError("offline", code="network")
        return 200, self.view()

    def mark(self, form):
        """The refusal of a version marked as built by a server from before the mark, else None."""
        if "as_built" in form and self.before_mark:
            return 422, {"detail": [{"type": "extra_forbidden", "loc": ["body", "as_built"]}]}
        return None

    def open_draft(self):
        """As the relay: the head's text, seeded once, becomes the live draft. An empty text gets no
        container in it."""
        texts = {"lede": self.content["lede"], **{s["id"]: s["markdown"] for s in self.content["sections"]}}
        self.draft = SharedDoc.new({sid: text for sid, text in texts.items() if text})

    def freeze(self):
        """The author freezes the draft: its text is the next version."""
        self.content["lede"] = self.draft.text("lede")
        for s in self.content["sections"]:
            s["markdown"] = self.draft.text(s["id"])
        self.rev, self.votes = self.rev + 1, {}
        self.frozen = self.rev

    def reopen(self):
        """The freeze is withdrawn (another window's Reopen): the draft is editable again."""
        self.frozen = None

    def set_permissions(self, form, headers):
        self.permissions = dict(form["permissions"])
        return 200, self.view()

    def set_reviewers(self, form, headers):
        self.reviewers = list(form["reviewers"])
        return 200, self.view()

    def sign_off(self, form, headers):
        self.sign_offs.append({"rev": form["rev"], "sub": "user_1", "at": 9.0})
        return 200, self.view()


@pytest.fixture
def parts(db, session, tmp_path, backend):
    """A Team login, the fake Library and an open plan."""
    boss, _ = session
    store = credentials.FileStore(tmp_path / "pro")
    login_as(backend, store, features=TEAM_LOGIN)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Cloud workers", [{**DECISIONS[0], "section": "summary"}],
                        sections=[{"id": "summary", "title": "Summary", "markdown": SUMMARY}], plan_id=waiting_draft(db))["id"]
    return pid, Library(backend), {"client": auth.Client(None, backend), "store": store}


def share_asked(db, pid, scope, **kw):
    """Share the plan and ask for approval of it, as the person does to send it out for review: the
    reviewers named on the draft are asked with the ask (a draft is quiet). Returns the link."""
    sd.share(db, pid, scope, **kw)
    asked(db, pid, client=kw.get("client"), store=kw.get("store"))
    return sd.link(db, pid)


def sent(backend, key):
    return [form for k, form, _ in backend.calls if k == key]


@pytest.mark.variant("Missing, refusing, and unreachable relays must all preserve the same HTTP fallback")
@pytest.mark.parametrize("failure", ["404", "forbidden", "unreachable"])
def test_unavailable_relay_keeps_shared_docs_on_http(db, parts, failure):
    from starlette.websockets import WebSocketDisconnect

    from brindle.pro import live_docs, shared_reader

    pid, lib, net = parts
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_1", "required": True}], **net)
    attempts = []
    connections_closed = []

    class Refused:
        async def send(self, text):
            pass

        async def recv(self):
            return json.dumps({"type": "error", "error": "forbidden"})

        async def close(self, code):
            connections_closed.append(code)

    class Connector:
        async def connect(self, doc_id):
            attempts.append(doc_id)
            if failure == "404":
                raise live_docs.RelayError("HTTP 404", "rejected")
            if failure == "unreachable":
                raise OSError("connection refused")
            return Refused()

    manager = live_docs.Manager(Connector(), available=lambda: True)
    app = build_app(TOKEN)
    app.state.live_docs = manager
    with TestClient(app) as client:
        try:
            # Both the author's visual and the teammate's Library reader must
            # close before any state/text frame: DocPresence then uses HTTP.
            for visual_id in (pid, DOC, pid):
                with client.websocket_connect(f"/v1/visuals/{visual_id}/live") as window:
                    window.send_text(TOKEN)
                    with pytest.raises(WebSocketDisconnect) as closed:
                        window.receive_json()
                    assert closed.value.code == 4404
                client.portal.call(manager.sweep)
            assert attempts == [DOC]
            assert bool(connections_closed) == (failure == "forbidden")
            assert live_docs.docs_with_unsent(db) == []
            assert db.conn.execute("SELECT 1 FROM plan_drafts WHERE doc_id=?", (DOC,)).fetchone() is None
            assert shared_reader.read(DOC, **net)["rev"] == 1
            plan_docs.edit(db, pid, 1, "summary", 0, SUMMARY, "Edited through HTTP.")
            sd.sync(db, pid, **net)
            assert lib.content["sections"][0]["markdown"] == "Edited through HTTP."
            sd.sign_off(db, pid, 2, **net)
            assert shared_reader.read(DOC, **net)["gate"]["state"] == "ready"
            assert live_docs.docs_with_unsent(db) == []
        finally:
            client.portal.call(manager.stop)


def test_ask_the_supervisor_routes_to_the_teammates_session(db, parts, monkeypatch):
    from dataclasses import replace
    from brindle.pro import doc_questions as dq

    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    boss = db.get_agent("boss")
    own = replace(boss, id="my-supervisor", provider="codex")
    db.add_agent(own)
    dq.remember_session(db, own, owner="user_1")
    dq.remember_session(db, boss, owner="author")
    lib.author = "author"
    lib.comment({"rev": 1, "anchor": {"kind": "section", "section": "summary"},
                 "text": "Why these workers?", "question": True}, {})
    repo = db.get_workspace(own.workspace_id).repo_root
    before = messages(db)
    first = dq.dispatch(db, DOC, 1, repo_root=repo, **net)
    assert first["agent_id"] == own.id
    assert dq.dispatch(db, DOC, 1, repo_root=repo, **net) == first
    assert db.pending_count(own.id) == 1 and messages(db) == before
    with pytest.raises(ServiceError):
        dq.reply(db, boss, DOC, 1, "Not my question.", **net)
    dq.reply(db, own, DOC, 1, "They keep execution on your machines.", **net)
    assert lib.threads[0]["replies"][0]["from_supervisor"] is True
    assert lib.threads[0]["replies"][0]["author"] == "user_1"


def test_author_can_ask_a_library_question_after_session_cleanup(db, parts, monkeypatch):
    from brindle.pro import doc_questions as dq

    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    boss = db.get_agent("boss")
    db.delete_agent(boss.id)
    lib.author = "user_1"
    lib.comment({"rev": 1, "anchor": {"kind": "section", "section": "summary"},
                 "text": "Why these workers?", "question": True}, {})
    helper = dataclasses.replace(boss, id="doc-helper", mode="doc_question", headless=1)
    db.add_agent(helper)
    monkeypatch.setattr(dq, "_start", lambda *_: helper)
    dq.reply_tool_listed(helper)

    assert dq.dispatch(db, DOC, 1, **net) == {"agent_id": helper.id, "state": "sent"}
    assert db.pending_count(helper.id) == 1


@pytest.mark.variant("a visual answer must search the live reimport, not the cleaned-up copy of the same doc")
def test_library_visual_answer_uses_live_reimport_after_session_cleanup(db, parts):
    from brindle import visuals
    from brindle.pro import shared_reader

    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    share = sd.link(db, pid)
    boss = db.get_agent("boss")
    db.delete_agent(boss.id)
    live = dataclasses.replace(boss, id="new-boss", created_at=time.time())
    db.add_agent(live)
    visual_offers.person_spoke(db, live, "Make a planning doc.")
    imported = plans.propose(db, live, "# Reimported plan", plan_id=waiting_draft(db))["id"]
    db.conn.execute("INSERT INTO plan_shares (plan_id, owner, org_id, doc_id, remote_rev, local_rev)"
                    " VALUES (?,?,?,?,?,?)", (imported, share["owner"], share["org_id"], DOC, 1, 1))
    asked = "Show me the worker diagram"
    visual_offers.person_spoke(db, live, asked)
    visual = visuals.publish(db, live, "Worker diagram", "<p>Worker flow</p>", asked=asked)
    lib.author = "user_1"

    shared_reader.ask_visual(db, DOC, 1, {"kind": "section", "section": "summary"},
                             f"Can you show me brindle://visual/{visual['id']}?", **net)

    reply = lib.threads[0]["replies"][0]
    assert reply["from_supervisor"]
    assert f"brindle://visual/{visual['id']}" in reply["text"]


@pytest.mark.parametrize("provider,failed", [
    ("codex", False),
    pytest.param("claude", False, marks=pytest.mark.variant(
        "claude is the default provider: its resume path must be taken, not another provider's")),
    ("antigravity", False), ("opencode", False),
    (None, False), ("claude", True), ("claude", "blocked"),
])
def test_ask_the_supervisor_without_a_session(db, parts, monkeypatch, provider, failed):
    from brindle import agents, antigravity, codex_hook, mcp_server, opencode, preflight, provider_homes, providers
    from brindle import providers_install
    from brindle.pro import doc_questions as dq
    from brindle.service import sessions

    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    lib.author = "author"
    lib.comment({"rev": 1, "anchor": {"kind": "section", "section": "summary"},
                 "text": "Why these workers?", "question": True}, {})
    monkeypatch.setattr(sessions, "default_provider", lambda repo: provider)
    monkeypatch.setattr(agents, "model_problem", lambda *a, **kw: None)
    monkeypatch.setattr(preflight, "turned_off", lambda *a: None)
    monkeypatch.setattr(provider_homes, "decide", lambda *a: "my-provider-home")
    # Windows reads Claude Code's version before a launch: no CLI is run.
    monkeypatch.setattr(providers_install, "probe_version", lambda path: "2.1.139")
    if provider == "codex":
        monkeypatch.setattr(providers, "_codex_layers", lambda cwd: [])
        monkeypatch.setattr(codex_hook, "hook_command", lambda: "brindle _hook codex-permission-request")
        monkeypatch.setattr(codex_hook, "status", lambda *a: codex_hook.TRUSTED)
        monkeypatch.setattr(codex_hook, "ensure", lambda **kw: codex_hook.TRUSTED)
        monkeypatch.setattr(codex_hook, "policy_on", lambda cwd: False)
    launches = []

    def launch(db_, a, ws, **kw):
        launches.append((a, ws))
        profile = agents._profile_for(db_, a, ws)
        assert profile.strict_mcp and not profile.add_dirs
        ctx = providers.LaunchContext(a.id, profile, None, cwd=ws.path, mode=a.mode)
        if a.provider == "codex":
            import json
            import tomllib

            command = providers.get_provider("codex").command(ctx)
            flags = dict(arg.split("=", 1) for arg in command if arg.startswith(("default_permissions=", "permissions.")))
            name = json.loads(flags["default_permissions"])
            assert json.loads(flags[f"permissions.{name}.extends"]) == ":read-only"
            files = tomllib.loads(f"t = {flags[f'permissions.{name}.filesystem']}")["t"]
            assert files["~/.aws"] == "deny" and "write" not in files.values()
            assert codex_hook.config_flags()[1] in command and codex_hook.config_flags()[3] in command
        elif a.provider == "claude":
            command = providers.get_provider("claude").command(ctx)
            assert command[command.index("--tools") + 1] == ""
            assert command[command.index("--permission-mode") + 1] == "dontAsk"
            assert command[command.index("--allowedTools") + 1] == "mcp__brindle__reply_doc_question"
            assert "--strict-mcp-config" in command
        elif a.provider == "antigravity":
            command = providers.get_provider("antigravity").command(ctx)
            assert "--mode" not in command and antigravity.SKIP_FLAG in command
            assert antigravity.pre_tool_decision(db_, a.id, {"toolCall": {"name": "write_to_file"}})["decision"] == "deny"
            assert antigravity.pre_tool_decision(db_, a.id, {"toolCall": {"name": "call_mcp_tool", "args": {
                "ServerName": "brindle", "ToolName": "reply_doc_question"}}})["decision"] == "allow"
        elif a.provider == "opencode":
            command = providers.get_provider("opencode").command(ctx)
            assert "--agent" not in command
            assert opencode.config(ctx, opencode.launch_for(profile, ws.path))["permission"] == {
                "*": "deny", "brindle_reply_doc_question": "allow",
            }
        if failed is True:
            raise RuntimeError("private credential must never reach the thread")
        db_.update_agent(a.id, headless=1)
        db_.set_status(a.id, "idle")
        if failed == "blocked":
            db_.conn.execute("INSERT INTO startup_prompts (agent_id, pane, launched_at) VALUES (?,'pane',1)", (a.id,))

    monkeypatch.setattr(agents, "_launch", launch)
    before = messages(db)
    got = dq.dispatch(db, DOC, 1, **net)
    assert messages(db) == before
    if provider and not failed:
        a, ws = launches[0]
        assert got["agent_id"] == a.id
        assert a.mode == "doc_question" and a.provider == provider and a.config_home == "my-provider-home"
        assert ws.path != db.get_workspace("ws1").path
        if provider == "codex":
            from dataclasses import replace
            from brindle import config

            cfg = config.load_repo_config(ws.repo_root)
            # Stock supervisor allowances and saved rules cannot grant this
            # helper shell, credential reads, edits or another MCP's tools.
            for policy in ("on", "off"):
                monkeypatch.setattr(config, "load_repo_config", lambda *args, **kwargs: replace(cfg, permission_policy=policy))
                for payload in (
                    {"tool_name": "Bash", "tool_input": {"command": "git add ."}, "cwd": ws.path},
                    {"tool_name": "Bash", "tool_input": {"command": "cat ~/.aws/credentials"}},
                    {"tool_name": "apply_patch", "tool_input": {"command": "*** Begin Patch\n*** Add File: x\n+x\n*** End Patch"}},
                    {"tool_name": "write_stdin", "tool_input": {"chars": "git add .\n"}},
                    {"tool_name": "mcp__other__write"}, {},
                ):
                    answer = agents.permission_request_decision(db, a, payload, provider="codex")
                    assert answer["hookSpecificOutput"]["decision"]["behavior"] == "deny"
                    assert agents.codex_pre_tool_decision(db, a, payload)["hookSpecificOutput"]["permissionDecision"] == "deny"
                reply = {"tool_name": "mcp__brindle__reply_doc_question"}
                assert agents.codex_pre_tool_decision(db, a, reply) is None
                assert agents.permission_request_decision(db, a, reply, provider="codex")["hookSpecificOutput"]["decision"]["behavior"] == "allow"

            ctx = providers.LaunchContext(a.id, agents._profile_for(db, a, ws), None, cwd=ws.path, mode=a.mode)
            with monkeypatch.context() as guard:
                guard.setattr(codex_hook, "status", lambda *a: codex_hook.REMOVED)
                with pytest.raises(codex_hook.CodexHookError):
                    providers.get_provider("codex").command(ctx)
            with monkeypatch.context() as guard:
                guard.setattr(codex_hook, "ensure", lambda **kw: codex_hook.MOVED)
                with pytest.raises(codex_hook.CodexHookError):
                    providers.get_provider("codex").command(ctx)
            with monkeypatch.context() as guard:
                guard.setattr(providers, "_codex_layers", lambda cwd: [("user", {"sandbox_mode": "workspace-write"})])
                with pytest.raises(providers.CodexSandboxRefused):
                    providers.get_provider("codex").command(ctx)
        assert dq.dispatch(db, DOC, 1, **net) == got and len(launches) == 1
        monkeypatch.setattr(mcp_server, "_calling_agent", lambda: a)
        with pytest.raises(mcp_server.ToolError):
            asyncio.run(mcp_server.mcp.call_tool("assign", {"task": "change the repo"}))
        dq.reply_tool_listed(db.get_agent(a.id))
        dq.reply(db, db.get_agent(a.id), DOC, 1, "An answer.", **net)
        assert lib.threads[0]["replies"][0]["from_supervisor"]
        db.delete_agent(a.id)
    else:
        assert got["state"] == "unavailable"
        assert bool(launches) == bool(failed)
        assert lib.threads[0]["replies"]
        assert "private credential" not in str(lib.threads)


def test_ask_the_supervisor_author_gets_immediate_answer_and_questions_are_not_feedback(db, parts, monkeypatch):
    import json
    from brindle.daemon.routes_visuals import plan_comment

    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    lib.author = "user_1"
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    original = sd._require_team
    monkeypatch.setattr(sd, "_require_team", lambda store: original(net["store"]))
    before = messages(db)
    response = plan_comment(db, {"id": pid}, {"rev": 1, "anchor": {"kind": "section", "section": "summary"},
                                             "text": "Why these workers?", "question": True})
    assert messages(db) == before

    async def transport():
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body":
                entered.set()
                await release.wait()

        task = asyncio.create_task(response({"type": "http"}, None, send))
        await entered.wait()
        assert messages(db) == before
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert messages(db) == before
        # A new request whose body reaches the person releases the dispatch.
        release.set()
        await response({"type": "http"}, None, send)

    asyncio.run(transport())
    got = json.loads(response.body)
    assert messages(db)[len(before):] and got["threads"][0]["question"]
    plans.reply(db, db.get_agent("boss"), pid, got["threads"][0]["id"], "An answer.")
    lib.threads.append({"id": 99, "kind": "comment", "rev": 1, "author": "teammate", "question": True,
                        "text": "Teammate private question", "status": "open", "replies": [],
                        "anchor": {"kind": "section", "section": "summary"}})
    lib.reviewers = [{"sub": "teammate", "required": True}]
    lib.sign_offs = [{"sub": "teammate", "rev": 1, "at": 1.0}]
    before = messages(db)
    sd.sync(db, pid, **net)
    assert messages(db) == before
    assert plan_docs.pending(db, plans.get(db, pid)) == ([], [], [])
    threads = plans.to_dto(db, plans.get(db, pid))["threads"]
    assert threads[0]["replies"][0]["from_supervisor"]
    with pytest.raises(ServiceError):
        plans.reply(db, db.get_agent("boss"), pid, threads[-1]["id"], "Not mine to answer.")
    asked(db, pid)                          # out for approval: a draft has no gate
    sd.sign_off(db, pid, 1, **net)
    assert plans.to_dto(db, plans.get(db, pid))["gate"]["state"] == "ready"


@pytest.mark.variant("regression: a shared-plan question must reach the supervisor while the Library post is blocked")
def test_a_question_on_a_shared_plan_reaches_the_supervisor_while_the_library_is_busy(db, parts, monkeypatch):
    """Regression (plan v_d6c7c4cd078e): the daemon's background sync held the
    plan's send when the person asked, so the question had no Library thread
    yet and the supervisor got "could not be sent to the Library" instead of
    the question. It goes to the plan's own supervisor first; the Library
    copy, and the answer with it, follow on a later sync."""
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    lib.author = "user_1"
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    original = sd._require_team
    monkeypatch.setattr(sd, "_require_team", lambda store: original(net["store"]))
    db.conn.execute("UPDATE plan_shares SET claimed_at=? WHERE plan_id=?", (time.time(), pid))   # a sync in flight
    before = messages(db)

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        got = client.post(f"/v1/plans/{pid}/comments", json={
            "rev": 1, "anchor": {"kind": "section", "section": "summary"}, "text": "What can I ask?",
            "question": True})

    assert got.status_code == 200
    delivered = messages(db)[len(before):]
    assert delivered and "What can I ask?" in delivered[-1]
    tid = got.json()["threads"][0]["id"]
    assert not plans.to_dto(db, plans.get(db, pid))["threads"][0]["replies"]      # no system error reply

    db.conn.execute("UPDATE plan_shares SET claimed_at=NULL WHERE plan_id=?", (pid,))
    plans.reply(db, db.get_agent("boss"), pid, tid, "Anything about this design.")
    sd.sync(db, pid, **net)
    assert lib.threads[0]["question"] is True
    assert [(r["text"], r["from_supervisor"]) for r in lib.threads[0]["replies"]] == [
        ("Anything about this design.", True)]
    sd.sync(db, pid, **net)
    assert len(plans.to_dto(db, plans.get(db, pid))["threads"][0]["replies"]) == 1   # it came back as itself


def test_ask_the_supervisor_on_a_local_doc(db, parts):
    from brindle.pro import doc_questions as dq

    pid, _, _ = parts
    tid = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Why?", question=True)
    pending = db.pending_count("boss")
    dq.ask_plan(db, pid, tid)
    assert db.pending_count("boss") == pending + 1
    before = messages(db)
    plans.reply(db, db.get_agent("boss"), pid, tid, "To keep execution local.")
    assert plans.to_dto(db, plans.get(db, pid))["threads"][0]["replies"][0]["from_supervisor"]
    assert plan_docs.pending(db, plans.get(db, pid)) == ([], [], [])
    db.set_status("boss", "paused")
    other = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "More?", question=True)
    dq.ask_plan(db, pid, other)
    assert messages(db) == before
    assert plans.to_dto(db, plans.get(db, pid))["threads"][-1]["replies"][0]["author"] == "system"


def test_required_reviewers_share_sign_off_and_build_through_the_daemon_routes(db, parts, backend, monkeypatch):
    """Sharing, editing reviewers, a teammate's sign-off and the build, as the app drives them."""
    from brindle import bus
    from brindle.pro import library_folders

    pid, lib, net = parts
    owner = {"kind": "user", "id": "user_1"}
    destination = {"scope": owner, "id": "repo-designs"}
    library_folders.remember_repo(db, "user", "user_1", destination["id"], plans.get(db, pid)["visual"]["repo_root"])
    backend.routes["GET /analysis-folders?scope_kind=user&scope_id=user_1"] = [(200, {"folders": [
        {"id": "account-designs", "name": "Designs"}, {"id": destination["id"], "name": "Designs"},
    ]})]
    placement = None

    def place(form, _headers):
        nonlocal placement
        placement = form["folder"]
        return 200, {"folder": placement}

    backend.routes[f"PUT {DESIGN}/folder"] = place
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    uploads = []
    monkeypatch.setattr(ad, "on_merged", lambda *a: uploads.append(a))
    with monkeypatch.context() as clock:
        clock.setattr(plan_docs.time, "time", lambda: 1000.0)
        plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Private drafting note.")
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        post = lambda tail, **body: app.post(f"/v1/plans/{pid}/{tail}", json=body)  # noqa: E731
        got = post("share", scope=TEAM, reviewers=[{"sub": "u_a", "required": True}, {"sub": "user_1", "required": True}])
        assert got.status_code == 200, got.json()
        assert placement == destination
        assert got.json()["gate"] is None and lib.reviewers == []      # a draft is quiet
        asked(db, pid)                      # Ask for approval: now its reviewers are asked
        got = app.get(f"/v1/plans/{pid}")
        assert (got.json()["gate"]["state"], got.json()["gate"]["required"]) == ("waiting", 2)
        assert post("decide", rev=1, approved=True).json()["error"]["code"] == "gate_closed"

        # The owner signs from the doc; a teammate signs in the Library and the sync brings it back.
        before_sign_off = bus.tail(db)[-1]["id"]
        assert post("sign-off", rev=1).json()["gate"]["signed"] == 1
        assert any(e["payload"].get("doc_id") == DOC
                   for e in bus.tail(db, before_sign_off, kinds=("visual.plan_changed",)))
        lib.sign_offs.append({"rev": 1, "sub": "u_a", "at": 9.0})
        assert post("sync").json()["gate"]["state"] == "ready"
        from brindle.pro import shared_reader

        assert lib.threads == []  # the pre-sharing comment stays private, outside the shared review
        assert shared_reader.read(DOC, **net)["gate"]["state"] == "ready"

        # The sharing account is also required. Its later local objection stays
        # authored as "person" after sync, but must revoke its earlier sign-off.
        lib.sign_offs[0]["at"] = 1.0
        with monkeypatch.context() as clock:
            clock.setattr(plan_docs.time, "time", lambda: 1000.0)  # the local clock differs from the Library's
            plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Rework the split.")
        assert plans.gate(db, plans.get(db, pid))["state"] == "changes_requested"  # not sent yet
        lib.lose_answer = True
        with pytest.raises(auth.AuthError):
            sd.sync(db, pid, **net)
        assert plans.gate(db, plans.get(db, pid))["state"] == "changes_requested"  # send outcome unknown
        lib.lose_answer = False
        assert post("sync").json()["gate"]["state"] == "changes_requested"

        assert shared_reader.read(DOC, **net)["gate"]["state"] == "changes_requested"
        refused = post("decide", rev=1, approved=True)
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "gate_closed"
        assert plans.get(db, pid)["state"] == "open"
        # Signing again after the comment clears the objection on both views,
        # comparing Library times rather than the local clock's comment time.
        assert post("sign-off", rev=1).json()["gate"]["state"] == "ready"
        assert shared_reader.read(DOC, **net)["gate"]["state"] == "ready"

        # A required reviewer added in the Library since the last sync: the approval finds out.
        lib.reviewers = [*lib.reviewers, {"sub": "u_b", "required": True}]
        assert post("decide", rev=1, approved=True).status_code == 409
        assert sd.sync_open(db, **net) == 1
        assert plans.get(db, pid)["state"] == "open"

        assert post("reviewers", reviewers=[{"sub": "u_a", "required": True},
                                            {"sub": "user_1", "required": True}]).json()["gate"]["required"] == 2
        assert post("decide", rev=1, approved=True).json()["state"] == "approved"
        assert not uploads                                          # its one Library entry is the shared document
        assert post("reviewers", reviewers=[]).json()["error"]["code"] == "review_closed"
        assert sd.sync_open(db, **net) == 0                         # review closed: nothing more to bring back


def test_required_reviewers_are_synced_in_the_background(monkeypatch):
    from brindle.daemon import health, lifecycle
    from brindle.daemon.session_review import ReadinessWatch

    now, synced = [0.0], []

    class Server:
        should_exit = False

    async def elapse(seconds):
        now[0] += lifecycle.SHARED_DOCS_EVERY + 1
        Server.should_exit = True

    async def watch():
        await lifecycle._watch(Server(), lifecycle.Activity(build_app(TOKEN, port=8123)), False,
                               wait=elapse, clock=lambda: now[0])
        # Finish the background tasks dispatched by this watch tick.
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))

    monkeypatch.setattr(lifecycle, "_sync_shared_docs", lambda: synced.append(True))
    monkeypatch.setattr(lifecycle, "_poll_team_waits", lambda: None)
    monkeypatch.setattr(health.Monitor, "tick", lambda *args: None)
    monkeypatch.setattr(lifecycle, "_send_share_invites", lambda: None)
    monkeypatch.setattr(lifecycle, "_provider_switch_sweep", lambda: None)
    monkeypatch.setattr(lifecycle, "_provider_update_sweep", lambda refresh_policy: None)
    monkeypatch.setattr(ReadinessWatch, "sweep_safely", lambda self: None)
    monkeypatch.setattr(lifecycle, "_purge_typed_words", lambda: None)
    monkeypatch.setattr(lifecycle, "_keep_codex_hook", lambda settle=0.0: None)
    monkeypatch.setattr(lifecycle, "_cull_sweep", lambda: None)
    asyncio.run(watch())
    assert synced


@pytest.mark.variant("a held read must not delay the next approval refresh")
def test_a_blocked_github_refresh_does_not_hold_up_the_shared_plan_sweep(monkeypatch):
    """Hold both GitHub and Team chat waits across two complete approval refreshes."""
    from brindle import inbox_github, inbox_team, inbox_team_work, inbox_waiting
    from brindle.daemon import health, lifecycle
    from brindle.daemon.session_review import ReadinessWatch
    from brindle.pro import review_queue

    now, synced, approvals, seen = [0.0], [], [], {}
    release, ticks = threading.Event(), []
    loop, started, waits_started = None, None, None
    waits_poll = getattr(lifecycle, "_poll_team_waits", lifecycle._poll_review_queue)

    class Server:
        should_exit = False

    def runs(task):                              # the function a to_thread task is running
        frame = task.get_coro().cr_frame
        return frame.f_locals.get("func") if frame is not None else None

    def pending(func):
        return [t for t in asyncio.all_tasks() if runs(t) is func]

    async def settle_sweeps():
        # Only join the sweep if neither held read is inside it.
        if pending(lifecycle._refresh_github_reviews) and pending(waits_poll) and pending(lifecycle._sync_shared_docs):
            await asyncio.wait(pending(lifecycle._sync_shared_docs))

    async def elapse(seconds):
        now[0] += lifecycle.SHARED_DOCS_EVERY + 1
        ticks.append(now[0])
        if len(ticks) == 2:                      # the first GitHub refresh is blocked before the second tick
            await started.wait()
            await waits_started.wait()
            await settle_sweeps()
        if len(ticks) == 3:                      # the second sweep has run; the GitHub refresh is still blocked
            await settle_sweeps()
            Server.should_exit = True

    def sync_open(db, **_):
        synced.append(True)

    def blocked_refresh(db, **_):
        loop.call_soon_threadsafe(started.set)
        release.wait()

    def blocked_waits(db, signed, **_):
        loop.call_soon_threadsafe(waits_started.set)
        release.wait()

    async def watch():
        nonlocal loop, started, waits_started
        loop, started, waits_started = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event()
        try:
            await lifecycle._watch(Server(), lifecycle.Activity(build_app(TOKEN, port=8123)), False,
                                   wait=elapse, clock=lambda: now[0])
            await settle_sweeps()
            seen.update(sweeps=len(synced), approvals=len(approvals),
                        github=len(pending(lifecycle._refresh_github_reviews)), waits=len(pending(waits_poll)))
        finally:
            release.set()
            await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))

    monkeypatch.setattr(sd, "sync_open", sync_open)
    monkeypatch.setattr(review_queue, "account", lambda **_: (None, "me", "token", "team"))
    monkeypatch.setattr(review_queue, "poll", lambda **_: False)
    monkeypatch.setattr(inbox_team, "poll", lambda *a, **kw: False)
    monkeypatch.setattr(inbox_team_work, "poll", blocked_waits)
    monkeypatch.setattr(inbox_waiting, "refresh", lambda *a, **kw: approvals.append(True))
    monkeypatch.setattr(inbox_github, "refresh", blocked_refresh)
    monkeypatch.setattr(health.Monitor, "tick", lambda *args: None)
    monkeypatch.setattr(lifecycle, "_send_share_invites", lambda: None)
    monkeypatch.setattr(lifecycle, "_provider_switch_sweep", lambda: None)
    monkeypatch.setattr(lifecycle, "_provider_update_sweep", lambda refresh_policy: None)
    monkeypatch.setattr(ReadinessWatch, "sweep_safely", lambda self: None)
    monkeypatch.setattr(lifecycle, "_purge_typed_words", lambda: None)
    monkeypatch.setattr(lifecycle, "_keep_codex_hook", lambda settle=0.0: None)
    monkeypatch.setattr(lifecycle, "_cull_sweep", lambda: None)
    asyncio.run(watch())
    assert seen["approvals"] >= 2 and seen["sweeps"] >= 2
    assert seen["github"] == seen["waits"] == 1


def test_slow_github_refreshes_leave_time_for_idle_exit(monkeypatch):
    from brindle.daemon import health, lifecycle

    now, polls = 0.0, []
    server = SimpleNamespace(should_exit=False)
    activity = lifecycle.Activity(build_app(TOKEN, port=8123))
    activity.open = 1
    activity.last -= lifecycle.IDLE_SECONDS

    async def run_maintenance(func, *args):
        nonlocal now
        if func is lifecycle._refresh_github_reviews:
            polls.append(now)
            now += lifecycle.SHARED_DOCS_EVERY + 1
            if len(polls) == 2:
                activity.open = 0

    async def elapse(seconds):
        nonlocal now
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
        now += seconds
        assert now < 4 * lifecycle.SHARED_DOCS_EVERY, "daemon never exited between GitHub polls"

    monkeypatch.setattr(asyncio, "to_thread", run_maintenance)
    monkeypatch.setattr(health.Monitor, "tick", lambda *args: None)
    monkeypatch.setattr(lifecycle.upgrade.InstallWatch, "changed", lambda self: False)
    asyncio.run(lifecycle._watch(server, activity, True, wait=elapse, clock=lambda: now))
    assert server.should_exit and len(polls) == 2
    assert polls[1] - polls[0] >= 2 * lifecycle.SHARED_DOCS_EVERY + 1


def test_a_teammate_with_no_local_plan_gets_the_review_requested_card_from_the_library_queue(
        db, parts, backend, monkeypatch):
    """The card comes from the Library's queue (no plan here), clears when the item leaves it, and a
    failed poll keeps it without an error."""
    from brindle.daemon import lifecycle
    from brindle.pro import review_queue as rq
    from brindle.service import inbox

    pid, lib, net = parts
    queue = {"status": 200, "requests": [{"doc_id": "ad_9", "title": "Cloud workers for Pro", "rev": 3}]}
    from brindle.pro import license
    from pro_fixtures import claims, sign

    store, alice = net["store"], net["store"].load()
    bob = {**alice, "access_token": "bob_access", "refresh_token": "bob_refresh",
           "entitlement": sign(backend.key, claims(sub="u_bob", features=list(TEAM_LOGIN)))}
    signed_in = lambda: license.verify(store.load()["entitlement"], issuer=None, grace=0).sub  # noqa: E731
    during = []                                              # what happens to the stored sign-in mid-request

    def answer(form, headers):
        for record in during:
            store.save(record)
        if headers.get("Authorization") != f"Bearer {alice['access_token']}":
            return 200, {"requests": [{"doc_id": "ad_bob", "title": "Bob's private design"}]}
        return queue["status"], dict(queue)
    backend.routes["GET /me/analysis-docs/review-requests"] = answer
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (signed_in(), None))
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    rq.clear()
    cards = lambda: [(i.kind, i.doc, i.detail) for i in inbox._review_items(db, None)]  # noqa: E731
    assert cards() == []                                     # nothing polled yet
    lifecycle._poll_review_queue()
    assert cards() == [("review_requested", "ad_9", "Cloud workers for Pro")]
    queue["status"] = 503
    lifecycle._poll_review_queue()
    assert len(cards()) == 1                                 # a failed poll keeps the card
    queue.update(status=200, requests=[])
    lifecycle._poll_review_queue()
    assert cards() == []                                     # it left the queue

    # A doc this machine has a plan for follows the queue too, and the plan only adds the session link.
    sd.share(db, pid, TEAM, **net)
    queue["requests"] = [{"doc_id": DOC, "title": "Remote title"}]
    lifecycle._poll_review_queue()
    assert [(i.kind, i.doc, i.request_id) for i in inbox._review_items(db, None)] == [("review_requested", DOC, pid)]
    queue["requests"] = []
    lifecycle._poll_review_queue()
    assert cards() == []

    # The stored sign-in changes while the request runs (Alice -> Bob -> Alice, or ending as Bob): the request
    # still carries Alice's own token and the answer is filed under Alice, never under whoever is signed in after.
    queue["requests"] = [{"doc_id": "ad_alice", "title": "Alice's"}]
    for switches, end in (([bob, alice], "user_1"), ([bob], "u_bob")):
        rq.clear()
        during[:] = switches
        store.save(alice)
        lifecycle._poll_review_queue()
        assert [q["doc_id"] for q in rq.waiting("user_1")] == ["ad_alice"]
        assert rq.waiting("u_bob") == [] and signed_in() == end
    during.clear()

    # An expired token is refreshed from the captured record itself, and the request carries the new token.
    store.save({**alice, "access_expires_at": 0})
    backend.routes["GET /entitlement"] = lambda f, h: (200, {
        "entitlement": sign(backend.key, claims(features=list(TEAM_LOGIN))), "plan": "pro", "status": "active",
        "features": list(TEAM_LOGIN), "seats": 5, "expires_at": int(time.time()) + 3600})
    queue["requests"] = [{"doc_id": "ad_fresh", "title": "After refresh"}]
    seen_token = []
    backend.routes["GET /me/analysis-docs/review-requests"] = lambda f, h: (
        seen_token.append(h["Authorization"]), (200, dict(queue)))[1]
    lifecycle._poll_review_queue()
    assert cards() == [("review_requested", "ad_fresh", "After refresh")]
    assert seen_token == [f"Bearer {store.load()['access_token']}"] != [f"Bearer {alice['access_token']}"]


def test_a_shared_plan_goes_to_the_library_and_what_teammates_write_comes_back(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    grant = {"u_c": {"can_edit": False, "can_suggest": False, "can_comment": True}}
    repo_root = plans.get(db, pid)["visual"]["repo_root"]
    key = "071ca2227754705837aa3ef9748ed59e9f8a015fd765c42f391a4cbc271c6d5e"    # HMAC-SHA256 hex, as orgkey makes it
    monkeypatch.setattr(plan_ownership, "repo_key_of", lambda root, org, **kw: key if root == repo_root else None)
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a"}, {"sub": "u_b", "required": False}], permissions=grant, **net)
    [made] = sent(backend, "POST /analysis-docs")
    assert made["repo_key"] == key             # sent unmasked: a teammate's Build finds their checkout by it (F2)
    assert made["scope"] == {"kind": "user", "id": "user_1"} and "folder" not in made       # the default Designs folder
    assert made["title"] == "Cloud workers"                    # the plan's name, not a heading the Library guesses at
    assert made["design"]["sections"][0]["markdown"] == SUMMARY
    assert sent(backend, f"POST {BASE}/share")[0]["scope"] == TEAM
    assert lib.reviewers == [] and "u_a" not in lib.permissions     # a draft is quiet: asked with the ask
    assert lib.permissions["u_c"] == grant["u_c"]
    assert sd.sync(db, pid, **net)["pushed"] is False and not sent(backend, f"POST {DESIGN}/revisions")

    # What the Library answers: anchors located, an insertion point's context left out; one row this can't read.
    lib.threads = [
        {"id": 1, "kind": "comment", "rev": 1, "author": "u_a", "text": "Does a rented VM count?", "at": 5.0,
         "status": "open", "replies": [{"id": 2, "author": "u_b", "text": "Yes.", "at": 6.0}],
         "anchor": {"kind": "text", "section": "summary", "start": 0, "end": 7, "quote": "Workers", "state": "current"}},
        {"id": 3, "kind": "suggestion", "rev": 1, "author": "u_b", "text": "", "after": "Today, ", "before": "",
         "status": "open", "replies": [],
         "anchor": {"kind": "text", "section": "summary", "start": 0, "end": 0, "quote": "", "state": "current"}},
        {"id": 4, "kind": "comment", "rev": 1, "author": "u_a", "text": "?", "status": "open", "replies": [],
         "anchor": {"kind": "elsewhere"}}]
    lib.votes = {"d1": {"repo": ["u_c"]}}
    assert sd.sync(db, pid, **net)["pulled"] > 0
    assert sd.sync(db, pid, **net)["pulled"] == 0                  # once, however often it runs

    got = plan_docs.fields(db, plans.get(db, pid))
    comment, suggestion = got["threads"]
    assert (comment["author"], comment["anchor"]["state"]) == ("teammate:u_a", "current")
    assert [r["author"] for r in comment["replies"]] == ["teammate:u_b"]
    assert (got["decisions"][0]["votes"], got["decisions"][0]["confirmed"]) == ({"repo": ["teammate:u_c"]}, None)

    lib.threads[0].update(status="resolved", resolved_at=7.0)
    sd.sync(db, pid, **net)
    resolved = plan_docs.fields(db, plans.get(db, pid))["threads"][0]
    assert (resolved["status"], resolved["resolved_by"], resolved["resolved_at"]) == ("resolved", None, 7.0)

    lib.threads[0].update(resolved_by="u_a", resolved_by_name="  Maya Okafor  ")
    sd.sync(db, pid, **net)
    resolved = plan_docs.fields(db, plans.get(db, pid))["threads"][0]
    assert (resolved["status"], resolved["resolved_by"], resolved["resolved_at"]) == ("resolved", "teammate:u_a", 7.0)
    assert resolved["resolved_by_name"] == "Maya Okafor"
    lib.threads[0]["status"] = "open"
    sd.sync(db, pid, **net)
    reopened = plan_docs.fields(db, plans.get(db, pid))["threads"][0]
    assert (reopened["status"], reopened["resolved_by"], reopened["resolved_at"]) == ("open", None, None)
    assert reopened["resolved_by_name"] is None

    # The person takes a teammate's insertion: the Library's own accept makes the revision and closes
    # the thread, and in that one sync the old revision's imported votes go, the person's own staying.
    plan_docs.confirm(db, pid, 1, "d1", "org")
    plan_docs.accept(db, pid, suggestion["id"], 1)
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert sent(backend, f"POST {DESIGN}/threads/3") == [{"rev": 1, "action": "accept"}]
    assert not sent(backend, f"POST {DESIGN}/revisions")            # a second send would apply it twice
    assert lib.content["sections"][0]["markdown"] == "Today, " + SUMMARY and lib.threads[1]["status"] == "accepted"
    assert (sd.link(db, pid)["remote_rev"], sd.link(db, pid)["local_rev"]) == (2, 2)
    assert plan_docs.fields(db, plans.get(db, pid))["decisions"][0]["votes"] == {"org": ["person"]}

    # Both changed: nothing is sent, the screen can say why, and the comments still arrive.
    lib.rev += 1
    lib.threads.append({"id": 5, "kind": "comment", "rev": 3, "author": "u_a", "text": "Name the VM rule.",
                        "status": "open", "replies": [], "anchor": {"kind": "section", "section": "summary"}})
    plan_docs.edit(db, pid, 2, "summary", 0, "Today", "Now")
    assert sd.sync(db, pid, **net)["pushed"] is False
    assert not sent(backend, f"POST {DESIGN}/revisions") and sd.link(db, pid)["local_rev"] == 2
    asked(db, pid, **net)                   # out for approval: the reviewers named on the draft are asked now
    assert lib.reviewers == [{"sub": "u_a", "required": True}, {"sub": "u_b", "required": False}]
    assert lib.permissions["u_a"]["can_comment"] and sd.link(db, pid)["review"]["pending_reviewers"] == ["u_a"]
    assert plans.to_dto(db, plans.get(db, pid))["gate"]["state"] == "conflict"
    assert plans.gate_shut(db, plans.get(db, pid)["root_id"])
    assert plan_docs.fields(db, plans.get(db, pid))["threads"][-1]["text"] == "Name the VM rule."

    # Request changes carries teammates' open comments and replies to the supervisor.
    plans.decide(db, pid, 3, False, approval=PERSON_IN_APP)
    said = messages(db)[-1]
    assert "Name the VM rule." in said and "Yes." in said
    assert "u_a" not in said and "u_b" not in said


class Relay:
    """The relay a live draft's Loro updates travel on, over the Library's draft."""

    def __init__(self, lib):
        self.lib = lib

    def pull(self, doc_id, since):
        return self.lib.draft.export_updates(since), self.lib.draft.version()

    def push(self, doc_id, updates):
        self.lib.draft.import_updates(updates)


def test_two_writers_in_one_shared_section_both_land_in_the_live_draft_and_only_versions_count(
        db, parts, backend, monkeypatch):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a"}], **net)
    lib.sign_offs.append({"rev": 1, "sub": "u_a", "at": 9.0})
    lib.open_draft()
    monkeypatch.setattr(sd, "relays", {DOC: Relay(lib)}, raising=False)
    sd.sync(db, pid, **net)
    dto = lambda: plans.to_dto(db, plans.get(db, pid))  # noqa: E731

    # A teammate adds a sentence while the person rewrites the first one, neither seeing the other's.
    lib.draft.insert("summary", len(SUMMARY), " It stays on.")
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    sd.sync(db, pid, **net)
    both = "Hosts run on a machine the customer controls. It stays on."
    assert lib.draft.text("summary") == dto()["sections"][0]["markdown"] == both
    # No revision is made or sent; the live draft is quiet, so no gate applies until a freeze asks.
    assert not sent(backend, f"POST {DESIGN}/revisions")
    assert (dto()["rev"], dto()["gate"]) == (1, None) and lib.reviewers == []

    # A comment on words only the draft has reaches the Library.
    plan_docs.comment(db, pid, 1, {"kind": "text", "section": "summary", "start": both.index("It"),
                                   "quote": "It stays"}, "Says who?")
    # A suggestion on the last "on" follows its words as a teammate types before them, and is
    # accepted before the Library has it: it goes up, then is marked accepted, its text applied once.
    plan_docs.suggest(db, pid, 1, "summary", both.rindex("on"), "on", "put")
    lib.draft.insert("summary", 0, "The team agreed, after a call: ")
    # A teammate suggests an insertion in words only the draft has: its cursor alone places it.
    stays = lib.draft.text("summary").rindex(" on")
    lib.threads.append({"id": 1, "kind": "suggestion", "rev": 1, "author": "u_b", "text": "", "after": " always",
                        "status": "open", "replies": [], "at": 9.0, "anchor": {
                            "kind": "text", "section": "summary", "start": stays, "end": stays, "quote": "",
                            "state": "current",
                            "cursor": base64.b64encode(lib.draft.cursor("summary", stays)).decode()}})
    lib.refuse_suggest = True
    sd.sync(db, pid, **net)
    for who in ("person", "teammate:u_b"):
        plan_docs.accept(db, pid, next(t["id"] for t in dto()["threads"]
                                       if t["kind"] == "suggestion" and t["author"] == who), 1)
    lib.refuse_suggest = False
    sd.sync(db, pid, **net)
    agreed = "The team agreed, after a call: Hosts run on a machine the customer controls. It stays always put."
    assert lib.draft.text("summary") == dto()["sections"][0]["markdown"] == agreed
    assert dto()["rev"] == 1
    assert [(t["kind"], t["anchor"]["quote"], t["status"]) for t in lib.threads] == [
        ("suggestion", "", "accepted"), ("comment", "It stays", "open"), ("suggestion", "on", "accepted")]

    # Only a version frozen in the Library counts: it comes in, and r1's sign-off isn't on it.
    lib.freeze()
    sd.sync(db, pid, **net)
    got = dto()
    assert (got["rev"], got["sections"][0]["markdown"], got["gate"]["state"]) == (2, agreed, "waiting")
    # The freeze was someone asking for approval: version 1 at the Library's frozen rev, once however
    # often the sync sees it, and only now is the reviewer named on the draft asked.
    sd.sync(db, pid, **net)
    assert [(v["version"], v["rev"], v["state"], v["library_rev"]) for v in db.plan_versions(pid)] == [
        (1, 2, "asking", 2)]
    assert lib.reviewers == [{"sub": "u_a", "required": True}]

    # Reopened in another window before anyone approved it: the version is taken back, not left as
    # the latest, and the text is a quiet draft again.
    lib.reopen()
    sd.sync(db, pid, **net)
    assert db.plan_versions(pid) == [] and dto()["gate"] is None


@pytest.mark.parametrize("first", [
    pytest.param("approve", marks=pytest.mark.variant("David's report: Approve on a frozen version not yet synced here")),  # the approval's own sync brings the version in
    pytest.param("own_sign_off", marks=pytest.mark.variant("the author's own sign-off path to the same frozen version")),  # the author is a reviewer too: their sign-off's sync brings it in, the approval follows
    "no_version",       # an app naming only the older revision is told to read the new one
])
def test_a_frozen_version_read_before_it_came_in_here_is_signed_and_approved_as_the_app_names_it(
        db, parts, backend, monkeypatch, first):
    """The app shows a frozen live version (its own text) while its read of the plan is
    still the revision before the freeze; each sign-off and the approval name that version.
    The sync each makes brings the version in as a new revision here: that one is judged."""
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    signer = ["u_a"]

    def sign(form, headers):            # as the server: only the head, by whoever is signed in
        if form["rev"] != lib.rev:
            return 409, {"error": "stale", "rev": lib.rev}
        lib.sign_offs.append({"rev": form["rev"], "sub": signer[0], "at": 9.0})
        return 200, lib.view()

    backend.routes[f"POST {DESIGN}/sign-offs"] = sign
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a"}, *([{"sub": "user_1"}] if first == "own_sign_off" else [])],
             **net)
    lib.open_draft()
    sd.sync(db, pid, **net)
    lib.draft.insert("summary", 0, "Agreed: ")      # typed live, then frozen as version 2
    lib.freeze()
    screen = {"rev": 1, "version": 2}
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        post = lambda tail, **body: app.post(f"/v1/plans/{pid}/{tail}", json=body)  # noqa: E731
        theirs = app.post(f"/v1/shared-designs/{DOC}/sign-offs", json=screen)       # the teammate, from their reader
        assert theirs.status_code == 200, theirs.json()
        if first == "no_version":
            refused = post("decide", rev=1, approved=True).json()["error"]
            assert (refused["code"], refused["rev"]) == ("stale", 2)        # never a closed gate
            return
        if first == "own_sign_off":
            signer[0] = "user_1"
            mine = post("sign-off", **screen)
            assert mine.status_code == 200, mine.json()
            assert (mine.json()["rev"], mine.json()["gate"]["state"]) == (2, "ready")
        approved = post("decide", approved=True, **screen)
        assert approved.status_code == 200, approved.json()
        assert (approved.json()["state"], approved.json()["rev"]) == ("approved", 2)


@pytest.mark.parametrize("then", [
    pytest.param("came_in", marks=pytest.mark.variant("a held approval applies once its version arrives")),  # the version approved comes in here as a new revision once the Library answers: applied
    "refrozen",     # a later version with the same text as the one here takes its place: not applied
])
def test_an_approval_held_through_an_outage_applies_only_to_the_version_it_was_given_on(
        db, parts, backend, monkeypatch, then):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    view = backend.routes[f"GET {DESIGN}"]
    down = [False]

    def read(form, headers):
        if down[0]:
            raise auth.TransportError("cannot reach brindle Pro backend: network is unreachable")
        return view(form, headers)

    backend.routes[f"GET {DESIGN}"] = read
    sd.share(db, pid, TEAM, reviewers=[], **net)
    lib.open_draft()
    sd.sync(db, pid, **net)
    lib.draft.insert("summary", 0, "Agreed: ")
    lib.freeze()                                    # version 2: new text
    if then == "refrozen":
        sd.sync(db, pid, **net)                     # it came in here as r2 before the outage
    screen = {"rev": plans.get(db, pid)["rev"], "version": 2}
    down[0] = True
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        held = app.post(f"/v1/plans/{pid}/decide", json={"approved": True, **screen}).json()["error"]
    assert (held["code"], held["approval_held"]) == ("gate_unverified", True)
    if then == "refrozen":
        lib.freeze()                                # version 3, the text r2 already has
    down[0] = False
    assert sd.sync_open(db, **net) == 1
    p = plans.get(db, pid)
    if then == "came_in":
        assert (p["state"], p["rev"]) == ("approved", 2)
    else:
        assert p["state"] == "open" and plans.gate(db, p)["approval_refused"]


@pytest.mark.parametrize("meanwhile", [
    "refrozen",     # the author's sign-off: a sync lands a same-text version 3 while version 2 is checked
    "unshared",     # the approval: the share is dropped while version 2 is checked
])
def test_what_lands_while_a_frozen_version_is_checked_never_takes_its_sign_off_or_approval(
        db, parts, backend, monkeypatch, meanwhile):
    from brindle import doc_templates

    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))

    def sign(form, headers):            # as the server: only the head
        if form["rev"] != lib.rev:
            return 409, {"error": "stale", "rev": lib.rev}
        lib.sign_offs.append({"rev": form["rev"], "sub": "user_1", "at": 9.0})
        return 200, lib.view()

    backend.routes[f"POST {DESIGN}/sign-offs"] = sign
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_1"}] if meanwhile == "refrozen" else [], **net)
    lib.open_draft()
    sd.sync(db, pid, **net)
    lib.draft.insert("summary", 0, "Agreed: ")
    lib.freeze()                                    # version 2
    real, landed = doc_templates.require, []

    def checked(here, *args, **kw):                 # between matching version 2 and acting on it
        real(here, *args, **kw)
        if not landed:
            landed.append(True)
            if meanwhile == "refrozen":
                lib.freeze()                        # version 3, the same text
                sd.sync(here, pid, **net)
            else:
                with here.tx() as c:
                    sd.drop_share(c, c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (pid,)).fetchone())

    monkeypatch.setattr(doc_templates, "require", checked)
    screen = {"rev": 1, "version": 2}
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        post = lambda tail, **body: app.post(f"/v1/plans/{pid}/{tail}", json=body)  # noqa: E731
        got = post("sign-off", **screen) if meanwhile == "refrozen" else post("decide", approved=True, **screen)
    assert landed and got.json()["error"]["code"] == "stale"
    assert lib.sign_offs == [] and plans.get(db, pid)["state"] == "open"


@pytest.mark.parametrize(("action", "frozen"), [
    pytest.param("approve", "filled", marks=pytest.mark.variant("template checked on the frozen text, not the cached draft: approve")),  # the cached draft's Summary is empty, the frozen version's is not: approved
    ("approve", "emptied"),     # the cached draft's Summary is filled, the frozen version's is empty: refused
    pytest.param("sign_off", "filled", marks=pytest.mark.variant("template checked on the frozen text, not the cached draft: sign-off")),  # the author's own sign-off on that version goes too
])
def test_a_frozen_version_meets_its_template_by_its_own_text_not_the_cached_draft(
        db, parts, backend, monkeypatch, action, frozen):
    from brindle import doc_templates

    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    monkeypatch.setattr(doc_templates, "format_for", lambda *a, **kw: {"blocks": [doc_templates.SIGN_OFF]})
    with db.tx() as c:
        doc_templates.start(c, pid, {"id": "t", "name": "Design", "default": True, "sections": [
            {"title": "Summary", "kind": "text", "required": True, "hint": ""}]}, None)
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_1"}] if action == "sign_off" else [], **net)
    lib.open_draft()
    if frozen == "filled":
        lib.draft.delete("summary", 0, len(SUMMARY))
    sd.sync(db, pid, **net)                         # the draft as this machine keeps it, from now on behind
    if frozen == "filled":
        lib.draft.insert("summary", 0, SUMMARY)
    else:
        lib.draft.delete("summary", 0, len(SUMMARY))
    lib.freeze()
    screen = {"rev": 1, "version": 2}
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        post = lambda tail, **body: app.post(f"/v1/plans/{pid}/{tail}", json=body)  # noqa: E731
        got = post("sign-off", **screen) if action == "sign_off" else post("decide", approved=True, **screen)
    if frozen == "filled":
        assert got.status_code == 200, got.json()
        assert plans.get(db, pid)["state"] == ("approved" if action == "approve" else "open")
    else:
        assert got.json()["error"]["code"] == "required_sections_missing"
        assert plans.get(db, pid)["state"] == "open"


def test_a_comment_follows_its_words_through_edits_and_detaches_only_when_they_are_deleted(
        db, parts, backend, monkeypatch):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a"}], **net)
    lib.open_draft()
    monkeypatch.setattr(sd, "relays", {DOC: Relay(lib)}, raising=False)
    sd.sync(db, pid, **net)
    quote = "customer"
    plan_docs.comment(db, pid, 1, {"kind": "text", "section": "summary", "start": SUMMARY.index(quote),
                                   "quote": quote}, "Which customer?")
    thread = lambda: plans.to_dto(db, plans.get(db, pid))["threads"][0]["anchor"]  # noqa: E731

    # Another writer types before the words, an emoji among it: the comment stays on the same words.
    lib.draft.insert("summary", 0, "🙂 Note: ")
    sd.sync(db, pid, **net)
    text = lib.draft.text("summary")
    a = thread()
    assert (a["state"], text[a["start"]:a["end"]]) == ("current", quote)
    assert a["start"] == text.index(quote)

    # A reply (which has no anchor of its own) doesn't stop it being pinned again before the
    # server compacts, and it still follows the words, now with a letter typed inside them.
    plan_docs.comment(db, pid, parent=plans.to_dto(db, plans.get(db, pid))["threads"][0]["id"], text="Acme")
    assert plan_docs.reanchor(db, pid, lib.draft) == 1
    lib.draft.insert("summary", lib.draft.text("summary").index(quote) + 4, "😀")
    sd.sync(db, pid, **net)
    a = thread()
    assert (a["state"], lib.draft.text("summary")[a["start"]:a["end"]]) == ("current", "cust😀omer")

    # Deleting the words detaches it, even though the same word is typed elsewhere, and it
    # stays detached once the draft is compacted to a shallow snapshot.
    at = lib.draft.text("summary").index("cust")
    lib.draft.delete("summary", at, len("cust😀omer"))
    lib.draft.insert("summary", 0, quote)
    sd.sync(db, pid, **net)
    assert thread()["state"] == "detached"
    assert plan_docs.reanchor(db, pid, lib.draft) == 1
    raw = lib.draft._doc
    compacted = SharedDoc.load(raw.export(loro.ExportMode.ShallowSnapshot(raw.state_frontiers)))
    stored = json.loads(db.conn.execute("SELECT anchor FROM plan_threads WHERE anchor IS NOT NULL").fetchone()[0])
    cur = plan_docs.current(db, plans.get(db, pid))
    assert plan_docs._where(cur, plan_docs._followed(compacted, stored))["state"] == "detached"


@pytest.mark.parametrize("changed_too", [False, True], ids=["same word typed first", "and the word itself changed"])
def test_an_edit_made_here_before_the_live_draft_arrives_is_carried_into_it_as_a_suggestion(
        db, parts, backend, monkeypatch, changed_too):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")         # r2, not sent yet
    lib.rev, lib.author = 2, "u_b"                                       # meanwhile a teammate's revision,
    lib.content["sections"][0]["markdown"] = SUMMARY + " It stays on."
    lib.open_draft()                                                     # then the draft opens on it,
    lib.draft.insert("summary", 0, "Workers coordinate. ")              # and someone types the same word first
    if changed_too:                                                      # and changes the very word edited here
        lib.draft.replace("summary", len("Workers coordinate. "), len("Workers"), "Machines")
    monkeypatch.setattr(sd, "relays", {DOC: Relay(lib)}, raising=False)
    sd.sync(db, pid, **net)

    got = plans.to_dto(db, plans.get(db, pid))
    if changed_too:     # the word typed first doesn't stand in for it: the change is named, not placed
        assert [t["kind"] for t in got["threads"]] == ["comment"]
        assert got["sections"][0]["markdown"] == "Workers coordinate. Machines run on a machine the customer " \
                                                 "controls. It stays on."
        return
    assert (got["sections"][0]["markdown"], got["gate"]) == (
        "Workers coordinate. " + SUMMARY + " It stays on.", None)          # a draft: quiet, no gate
    [carried] = got["threads"]
    assert (carried["kind"], carried["before"], carried["after"], carried["author"], carried["anchor"]["start"]) == (
        "suggestion", "Workers", "Hosts", "person", len("Workers coordinate. "))
    # It goes up; a teammate then types the same word before it again, and it follows its own.
    lib.draft.insert("summary", 0, "Workers agree. ")
    sd.sync(db, pid, **net)
    # Accepted while the relay is away, it is marked accepted only once the relay has its text.
    relay = sd.relays.pop(DOC)
    plan_docs.accept(db, pid, carried["id"], got["rev"])
    sd.sync(db, pid, **net)
    assert [t["status"] for t in lib.threads] == ["open"] and "Hosts" not in lib.draft.text("summary")
    sd.relays[DOC] = relay
    sd.sync(db, pid, **net)
    assert lib.draft.text("summary") == ("Workers agree. Workers coordinate. Hosts run on a machine the customer "
                                         "controls. It stays on.")
    assert [t["status"] for t in lib.threads] == ["accepted"] and not sent(backend, f"POST {DESIGN}/revisions")


def test_a_teammates_edit_comes_in_as_a_revision_and_later_sends_go_on_it(db, parts, backend):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    lib.rev = 2
    lib.content["sections"][0]["markdown"] = "Workers run anywhere."
    assert sd.sync(db, pid, **net)["pushed"] is False
    got = plans.to_dto(db, plans.get(db, pid))
    assert (got["rev"], got["sections"][0]["markdown"]) == (2, "Workers run anywhere.")
    assert got["decisions"][0]["section"] == "summary"     # the anchor the Library's wire shape doesn't carry
    assert got["revisions"][-1]["author"] == "teammate:u_e"
    assert (sd.link(db, pid)["remote_rev"], sd.link(db, pid)["local_rev"]) == (2, 2)

    # The push that would have been left blocked goes up on the imported head.
    plan_docs.edit(db, pid, 2, "summary", 0, "Workers", "Hosts")
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert [p["rev"] for p in sent(backend, f"POST {DESIGN}/revisions")] == [2]

    # A head that couldn't have been proposed here (it holds a script) isn't taken.
    lib.rev += 1
    lib.content["sections"][0].update(kind="svg", markdown="<svg><script>x</script></svg>")
    with pytest.raises(RuntimeError):
        sd.sync(db, pid, **net)
    assert plans.get(db, pid)["rev"] == 3

    # A redirected plan is the supervisor's to revise, who hears about the teammate's edit.
    lib.content["sections"][0].update(kind="markdown", markdown="Back to text.")
    plans.decide(db, pid, 3, False, note="Tighten it.", approval=PERSON_IN_APP)
    assert "A teammate" in messages(db)[-1] and "u_e" not in messages(db)[-1]
    sd.sync(db, pid, **net)
    assert plans.get(db, pid)["rev"] == 3


@pytest.mark.variant("A vote sent on its own must refresh the Library even when the revision stays the same")
def test_syncing_only_an_author_pick_refreshes_the_library_count(db, parts):
    pid, lib, net = parts
    lib.author = "user_1"
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a"}], **net)
    sd.sync(db, pid, **net)
    plan_docs.confirm(db, pid, 1, "d1", "org")
    before = bus.tail(db)[-1]["id"]

    assert not sd.sync(db, pid, **net)["pushed"]
    assert lib.view()["decisions"][0]["votes"] == {"org": ["user_1"]}
    [event] = bus.tail(db, before, kinds=("visual.plan_changed",))
    assert event["payload"]["visual"] == pid

    sd.sync(db, pid, **net)
    assert not bus.tail(db, event["id"], kinds=("visual.plan_changed",))


@pytest.mark.parametrize("legacy", [
    pytest.param(False, id="pin-supported", marks=pytest.mark.variant(
        "a point pin's drawing digest must reach the Library, or the author reads the pin as changed")),
    pytest.param(True, id="legacy-anchor", marks=pytest.mark.variant(
        "an older Library rejects pin fields but must receive the comment")),
])
def test_a_point_pin_on_a_figure_reaches_the_library_with_its_drawing_digest(db, session, tmp_path, backend, legacy):
    boss, _ = session
    store = credentials.FileStore(tmp_path / "pro")
    login_as(backend, store, features=TEAM_LOGIN)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    flow = "flowchart TD\nA-->B"
    sections = [{"id": "summary", "title": "Summary", "markdown": SUMMARY},
                {"id": "flow", "title": "Flow", "kind": "mermaid", "markdown": flow}]
    decisions = [{**DECISIONS[0], "section": "summary"}]
    pid = plans.propose(db, boss, "# Cloud workers", decisions, sections=sections, plan_id=waiting_draft(db))["id"]
    net = {"client": auth.Client(None, backend), "store": store}
    lib = Library(backend)
    if legacy:
        def old_comment(form, headers):
            if set(form["anchor"]) - {"kind", "section"}:
                return 422, {"error": "invalid_request", "fields": ["<unknown>"]}
            return lib.comment(form, headers)

        backend.routes[f"POST {DESIGN}/comments"] = old_comment
    sd.share(db, pid, TEAM, **net)
    sd.sync(db, pid, **net)
    plan_docs.comment(db, pid, 1, {"kind": "diagram", "section": "flow", "point": {"x": 1.0, "y": 2.0}}, "Too tight.")
    sections[1]["markdown"] = "flowchart TD\nA-->C"
    plans.propose(db, boss, "# Cloud workers", decisions, plan_id=pid, base="r1", sections=sections)
    sd.sync(db, pid, **net)

    [delivered] = lib.threads
    assert delivered["text"] == "Too tight."
    expected = {"kind": "diagram", "section": "flow", "state": "current"}
    if not legacy:
        expected.update(point={"x": 1.0, "y": 2.0}, src=plan_docs._digest(flow))
    assert delivered["anchor"] == expected
    assert all(not {"removed", "changed"}.intersection(body["anchor"])
               for body in sent(backend, f"POST {DESIGN}/comments"))


def test_what_the_person_does_on_the_doc_reaches_the_library_once(db, parts, backend):
    pid, lib, net = parts
    plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Just for me.")
    sd.share(db, pid, TEAM, **net)
    lib.threads = [
        {"id": 1, "kind": "comment", "rev": 1, "author": "u_a", "text": "Which VM?", "status": "open", "replies": [],
         "anchor": {"kind": "section", "section": "summary"}},
        {"id": 2, "kind": "suggestion", "rev": 1, "author": "u_b", "text": "", "after": "Agents", "status": "open",
         "replies": [],
         "anchor": {"kind": "text", "section": "summary", "start": 0, "end": 7, "quote": "Workers", "state": "current"}}]
    sd.sync(db, pid, **net)
    _, theirs, offer = plan_docs.fields(db, plans.get(db, pid))["threads"]

    plan_docs.comment(db, pid, 1, {"kind": "text", "section": "summary", "start": 0, "quote": "Workers"}, "Which ones?")
    plan_docs.comment(db, pid, text="Any VM.", parent=theirs["id"])
    plan_docs.suggest(db, pid, 1, "summary", 0, "Workers", "Hosts")
    plan_docs.resolve(db, pid, theirs["id"], author=plan_docs.PERSON)
    plan_docs.reject(db, pid, offer["id"])
    plan_docs.confirm(db, pid, 1, "d1", "org")

    # The first write lands but its answer is lost: the next sync recognises it instead of sending it again.
    lib.lose_answer = True
    with pytest.raises(auth.AuthError):
        sd.sync(db, pid, **net)
    lib.lose_answer = False
    sd.sync(db, pid, **net)
    sd.sync(db, pid, **net)

    anchor = {"kind": "text", "section": "summary", "start": 0, "end": 7, "quote": "Workers"}
    assert sent(backend, f"POST {DESIGN}/comments") == [{"rev": 1, "anchor": anchor, "text": "Which ones?"},
                                                        {"rev": 1, "parent": 1, "text": "Any VM."}]
    assert sent(backend, f"POST {DESIGN}/suggestions") == [{"rev": 1, "section": "summary", "start": 0,
                                                            "before": "Workers", "after": "Hosts", "text": ""}]
    assert sent(backend, f"POST {DESIGN}/threads/1") == [{"rev": 1, "action": "resolve"}]
    assert sent(backend, f"POST {DESIGN}/threads/2") == [{"rev": 1, "action": "reject"}]
    assert sent(backend, f"POST {DESIGN}/votes") == [{"rev": 1, "decision": "d1", "option": "org"}]

    # What went up doesn't come back as a teammate's.
    got = plan_docs.fields(db, plans.get(db, pid))
    assert [t["author"] for t in got["threads"]] == ["person", "teammate:u_a", "teammate:u_b", "person", "person"]
    assert [r["author"] for r in got["threads"][1]["replies"]] == ["person"]
    assert got["decisions"][0]["votes"] == {"org": ["person"]}

    # A comment goes through, then an org rule refuses the vote: the comment's older answer can't clear
    # the refusal, which holds the gate shut until the Library next answers in full.
    asked(db, pid)                          # out for approval: a draft has no gate
    plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "One more.")
    plan_docs.confirm(db, pid, 1, "d1", "repo")
    lib.refuse_vote = True
    sd.sync(db, pid, **net)
    assert plans.to_dto(db, plans.get(db, pid))["gate"]["state"] == "waiting"
    lib.refuse_vote = False
    sd.sync(db, pid, **net)
    assert plans.to_dto(db, plans.get(db, pid))["gate"]["state"] == "ready"


def test_an_accept_the_library_refuses_holds_the_text_until_it_goes_through(db, parts, backend):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    lib.threads = [{"id": 1, "kind": "suggestion", "rev": 1, "author": "u_b", "text": "", "after": "Agents",
                    "status": "open", "replies": [], "anchor": {"kind": "text", "section": "summary", "start": 0,
                                                                "end": 7, "quote": "Workers", "state": "current"}}]
    sd.sync(db, pid, **net)
    plan_docs.accept(db, pid, plan_docs.fields(db, plans.get(db, pid))["threads"][0]["id"], 1)

    # Refused: sending the text anyway would leave the Library's thread open for good.
    lib.refuse_accept = True
    with pytest.raises(RuntimeError):
        sd.sync(db, pid, **net)
    assert not sent(backend, f"POST {DESIGN}/revisions") and sd.link(db, pid)["local_rev"] == 1

    # Once it goes through the thread is closed and the change applied once, and it is never sent again.
    lib.refuse_accept = False
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert lib.threads[0]["status"] == "accepted" and not sent(backend, f"POST {DESIGN}/revisions")
    assert lib.content["sections"][0]["markdown"] == SUMMARY.replace("Workers", "Agents", 1)
    plan_docs.edit(db, pid, 2, "summary", 0, "Agents", "Hosts")
    sd.sync(db, pid, **net)
    assert len(sent(backend, f"POST {DESIGN}/threads/1")) == 2


def test_acceptances_replay_in_order_on_the_text_each_was_made_on(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    with monkeypatch.context() as m:        # both in one tick of a coarse clock, as on Windows
        tick = time.time()
        m.setattr(time, "time", lambda: tick)
        plan_docs.accept(db, pid, plan_docs.suggest(db, pid, 1, "summary", 0, "Workers", "Hosts"), 1)
        plan_docs.accept(db, pid, plan_docs.suggest(db, pid, 2, "summary", 0, "Hosts", "Agents"), 2)

    # The suggestion can't be made yet: nothing goes past it, and the text waits.
    lib.refuse_suggest = True
    with pytest.raises(RuntimeError):
        sd.sync(db, pid, **net)
    assert lib.content["sections"][0]["markdown"] == SUMMARY and sd.link(db, pid)["local_rev"] == 1

    # Each is made on the text it changed and closed by the Library's accept; no bulk upload needed.
    lib.refuse_suggest = False
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert [s["before"] for s in sent(backend, f"POST {DESIGN}/suggestions")[1:]] == ["Workers", "Hosts"]
    assert [t["status"] for t in lib.threads] == ["accepted", "accepted"]
    assert lib.content["sections"][0]["markdown"] == SUMMARY.replace("Workers", "Agents", 1)
    assert not sent(backend, f"POST {DESIGN}/revisions")

    # An edit the suggestion was written on goes up first, as its own revision.
    plan_docs.edit(db, pid, 3, "summary", 0, "Agents", "Nodes")
    plan_docs.accept(db, pid, plan_docs.suggest(db, pid, 4, "summary", 0, "Nodes", "Boxes"), 4)
    assert sd.sync(db, pid, **net)["pushed"] is True
    [edit] = sent(backend, f"POST {DESIGN}/revisions")
    assert edit["rev"] == 3 and edit["sections"][0]["markdown"].startswith("Nodes")
    assert [t["status"] for t in lib.threads] == ["accepted"] * 3
    assert lib.content["sections"][0]["markdown"] == SUMMARY.replace("Workers", "Boxes", 1)
    assert sd.link(db, pid)["local_rev"] == 5

    # That edit lands but its answer is lost, and a later revision repeats its words: recovery
    # takes the head as the edit, not as the acceptances after it, which still go up and close once.
    plan_docs.edit(db, pid, 5, "summary", 0, "Boxes", "Hosts")
    plan_docs.accept(db, pid, plan_docs.suggest(db, pid, 6, "summary", 0, "Hosts", "Agents"), 6)
    plan_docs.accept(db, pid, plan_docs.suggest(db, pid, 7, "summary", 0, "Agents", "Hosts"), 7)
    lib.lose_answer = True
    with pytest.raises(auth.AuthError):
        sd.sync(db, pid, **net)
    lib.lose_answer = False
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert len(sent(backend, f"POST {DESIGN}/revisions")) == 2
    assert [t["status"] for t in lib.threads] == ["accepted"] * 5
    assert lib.content["sections"][0]["markdown"] == SUMMARY.replace("Workers", "Hosts", 1)
    assert sd.link(db, pid)["local_rev"] == 8
    assert all(len(sent(backend, f"POST {DESIGN}/threads/{n}")) == 1 for n in (4, 5))

    # An accept that lands with its answer lost is known by the thread the Library closed.
    lib.threads.append({"id": 6, "kind": "suggestion", "rev": 8, "author": "u_b", "text": "", "after": "Nodes",
                        "status": "open", "replies": [], "anchor": {"kind": "text", "section": "summary", "start": 0,
                                                                    "end": 5, "quote": "Hosts", "state": "current"}})
    sd.sync(db, pid, **net)
    plan_docs.accept(db, pid, plan_docs.fields(db, plans.get(db, pid))["threads"][-1]["id"], 8)
    lib.lose_answer = True
    with pytest.raises(auth.AuthError):
        sd.sync(db, pid, **net)
    lib.lose_answer = False
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert len(sent(backend, f"POST {DESIGN}/threads/6")) == 1 and sd.link(db, pid)["local_rev"] == 9


@pytest.mark.variant("from review: a write the Library committed before a 500 was pulled as a teammate's and resent")
def test_a_comment_the_library_committed_before_a_server_error_stays_one_thread(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    mine = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Which ones?")
    lib.answer_status = 500
    sd.sync(db, pid, **net)
    def delivery():
        return next(item["state"] for item in plans.to_dto(db, plans.get(db, pid))["outbox"]
                    if item["body"]["thread_item"] == mine)

    assert delivery() == "waiting"
    lib.answer_status = 200
    now = time.time()   # a sent item shows for 3 s of the module's clock, which a slow runner outlasted
    monkeypatch.setattr(sd, "time", SimpleNamespace(time=lambda: now))
    sd.sync(db, pid, **net)
    assert delivery() == "sent"
    assert len(lib.threads) == 1 and len(sent(backend, f"POST {DESIGN}/comments")) == 1
    assert [t["author"] for t in plan_docs.fields(db, plans.get(db, pid))["threads"]] == ["person"]

    plan_docs.resolve(db, pid, mine, author=plan_docs.PERSON)
    sd.sync(db, pid, **net)
    assert lib.threads[0]["status"] == "resolved"


@pytest.mark.variant("from review: identical text on another anchor was taken for the sent comment and resolved it")
def test_the_same_words_elsewhere_from_this_account_are_another_thread(db, parts, backend):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    lib.threads = [{"id": 1, "kind": "comment", "rev": 1, "author": "user_1", "text": "Same words.", "status": "open",
                    "replies": [], "anchor": {"kind": "text", "section": "summary", "start": 0, "end": 7,
                                              "quote": "Workers", "state": "current"}}]
    mine = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Same words.")
    plan_docs.resolve(db, pid, mine, author=plan_docs.PERSON)
    sd.sync(db, pid, **net)
    assert len(sent(backend, f"POST {DESIGN}/comments")) == 1 and not sent(backend, f"POST {DESIGN}/threads/1")
    assert [t["status"] for t in lib.threads] == ["open", "resolved"]


@pytest.mark.variant("from review: a thread resolved or rejected before its first sync never reached the Library")
def test_a_thread_closed_before_its_first_send_still_goes_up_then_closes(db, parts, backend):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    comment = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "summary"}, "Settled already.")
    plan_docs.comment(db, pid, text="Agreed.", parent=comment)
    plan_docs.resolve(db, pid, comment, author=plan_docs.PERSON)
    plan_docs.reject(db, pid, plan_docs.suggest(db, pid, 1, "summary", 8, "run", "work"))
    plan_docs.accept(db, pid, plan_docs.suggest(db, pid, 1, "summary", 0, "Workers", "Hosts"), 1)
    assert sd.sync(db, pid, **net)["pushed"] is True

    # The accepted one is placed on the text the Library holds and closes through the Library's accept.
    assert not sent(backend, f"POST {DESIGN}/revisions")
    assert lib.content["sections"][0]["markdown"] == SUMMARY.replace("Workers", "Hosts", 1)
    by_text = {t.get("after") or t["text"]: t for t in lib.threads}
    assert by_text["Settled already."]["status"] == "resolved"
    assert [r["text"] for r in by_text["Settled already."]["replies"]] == ["Agreed."]
    assert (by_text["work"]["status"], by_text["Hosts"]["status"]) == ("rejected", "accepted")


def _private_saves(backend, lib, monkeypatch, kw, where=local_library.SERVER):
    """The Library a plan is saved to privately: its lookup by plan (no design filter), and the
    session and Library location every save and approval reads (``where``; None: read them)."""
    backend.routes[f"GET {LIST.replace('&design=true', '')}"] = lib.list
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (client or kw["client"], store or kw["store"]))
    if where is not None:
        monkeypatch.setattr(sd, "library_location", lambda client=None, store=None: where)


@pytest.mark.parametrize("order", [
    "approve-then-pass",
    pytest.param("save-then-approve", marks=pytest.mark.variant(
        "the order that left two Library rows: the private save, then an approval record of its own")),
])
def test_a_plan_that_isnt_shared_still_files_its_approval_record(db, parts, backend, monkeypatch, order):
    pid, lib, kw = parts
    _private_saves(backend, lib, monkeypatch, kw)
    uploads = []
    monkeypatch.setattr(ad, "on_merged", lambda *a: uploads.append(a))
    if order == "save-then-approve":
        assert sd.save_private(db, pid) == DOC
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    sd.sync_open(db, **kw)
    # The approval is recorded in the plan's one document: no second document is made for it.
    assert uploads == [] and len(sent(backend, "POST /analysis-docs")) == 1
    assert db.conn.execute("SELECT library_doc_id FROM plans WHERE id=?", (pid,)).fetchone()[0] == DOC
    assert lib.content["sections"][0]["markdown"] == SUMMARY


@pytest.mark.variant("with the Library location set to this Mac, a plan and its approval must never be uploaded")
def test_a_library_on_this_mac_gets_nothing_and_keeps_the_plan_here(db, parts, backend, monkeypatch):
    pid, lib, kw = parts
    _signed_in(backend, kw["store"], **NO_TEAM)
    local_library.remember(local_library.LOCAL, kw["store"])        # Settings › Library location: this Mac
    _private_saves(backend, lib, monkeypatch, kw, where=None)
    repo = plans.get(db, pid)["visual"]["repo_root"]
    up = ad.AnalysisDocs(repo, client=kw["client"], store=kw["store"], identity=lambda: "a" * 40, start_thread=False)
    monkeypatch.setitem(ad._instances, repo, up)

    sd.sync_open(db, **kw)
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    assert up.flush()
    sd.sync_open(db, **kw)

    assert sent(backend, "POST /analysis-docs") == []
    assert [r["source"]["ref"] for r in local_library.records(kw["store"])] == [pid]


@pytest.mark.variant("a Library location that can't be read is unknown, not 'server': nothing may upload until it is")
def test_an_unread_library_location_uploads_nothing_until_it_is_read(db, parts, backend, monkeypatch):
    pid, lib, kw = parts
    _signed_in(backend, kw["store"], **NO_TEAM)
    _private_saves(backend, lib, monkeypatch, kw, where=None)
    backend.routes["GET /me/analysis-docs/settings"] = lambda f, h: (503, {"error": "unavailable"})

    sd.sync_open(db, **kw)
    assert sent(backend, "POST /analysis-docs") == []

    backend.routes["GET /me/analysis-docs/settings"] = lambda f, h: (200, {"switches": {"store": "on"}})
    sd.sync_open(db, **kw)
    assert len(sent(backend, "POST /analysis-docs")) == 1
    assert db.conn.execute("SELECT library_doc_id FROM plans WHERE id=?", (pid,)).fetchone()[0] == DOC


def _signed_in(backend, store, **over):
    t = backend.issue()
    store.save({"access_token": t["access_token"], "refresh_token": t["refresh_token"],
                "access_expires_at": time.time() + 900, "base_url": BASE_URL,
                "entitlement": sign(backend.key, claims(**over))})
    license.clear_cache()


def _server_says(backend, key=None, **over):
    """What ``GET /entitlement`` issues from now on."""
    backend.routes["GET /entitlement"] = lambda f, h: (200, {"entitlement": sign(key or backend.key, claims(**over))})


NO_TEAM = {"features": ["analysis_docs"]}
ANOTHER_ACCOUNT = {**NO_TEAM, "sub": "user_2"}
ANOTHER_ORG = {**NO_TEAM, "org_id": "org_2"}


def _lapsed(db, pid, backend, store):
    _signed_in(backend, store, **NO_TEAM)
    _server_says(backend, **NO_TEAM)


def _no_network(db, pid, backend, store):
    _signed_in(backend, store, **NO_TEAM)
    backend.routes["GET /entitlement"] = [auth.AuthError("offline", code="network")]


def _sign_in_expired(db, pid, backend, store):
    _signed_in(backend, store, **NO_TEAM)
    backend.revoked = True


def _no_sign_in(db, pid, backend, store):
    store.delete()
    license.clear_cache()


def _unverifiable(db, pid, backend, store):
    _signed_in(backend, store, **NO_TEAM)
    _server_says(backend, key=Ed25519PrivateKey.generate(), **NO_TEAM)


def _no_entitlement(db, pid, backend, store):
    _signed_in(backend, store, **NO_TEAM)
    backend.routes["GET /entitlement"] = lambda f, h: (200, {})


def _library_down(db, pid, backend, store):
    _server_says(backend, **NO_TEAM)                # even so: only the Library's own refusal asks the question
    backend.routes[f"GET {DESIGN}"] = lambda f, h: (503, {"error": "unavailable"})


def _keys_unavailable(db, pid, backend, store):
    _server_says(backend, **NO_TEAM)
    backend.routes[f"GET {DESIGN}"] = lambda f, h: (403, {"error": "key_unavailable"})


def _other_account(db, pid, backend, store):
    _signed_in(backend, store, **ANOTHER_ACCOUNT)
    _server_says(backend, **ANOTHER_ACCOUNT)


def _other_org(db, pid, backend, store):
    _signed_in(backend, store, **ANOTHER_ORG)
    _server_says(backend, **ANOTHER_ORG)


def _no_org_on_record(db, pid, backend, store):
    db.conn.execute("UPDATE plan_shares SET org_id=NULL WHERE plan_id=?", (pid,))
    _lapsed(db, pid, backend, store)


def _bypass(arrange, why):
    return pytest.param(arrange, marks=pytest.mark.variant(f"bypass attempt: {why}"), id=arrange.__name__.strip("_"))


@pytest.mark.parametrize("arrange", [
    pytest.param(_lapsed, id="lapsed"),
    _bypass(_no_network, "a stored entitlement without Team, and no way to ask the server"),
    _bypass(_sign_in_expired, "the session is revoked, so nothing verified says the plan ended"),
    _bypass(_no_sign_in, "nobody is signed in"),
    _bypass(_unverifiable, "the server's answer carries a signature that doesn't check out"),
    _bypass(_no_entitlement, "the server answers without an entitlement"),
    _bypass(_library_down, "an outage is not a lapse"),
    _bypass(_keys_unavailable, "an org rule's 403 is not a lapse"),
    _bypass(_other_account, "switching to an account without Team must not dodge the review"),
    _bypass(_other_org, "the same person in an org without Team says nothing about the org that shared it"),
    _bypass(_no_org_on_record, "a missing identity never matches"),
])
def test_lapsed_plan_becomes_a_personal_doc(db, parts, session, backend, monkeypatch, arrange):
    pid, lib, net = parts
    boss, started = session
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    monkeypatch.setattr(credentials, "default_store", lambda: net["store"])
    monkeypatch.setattr(ad, "on_merged", lambda *a: None)
    # Its background passes ask the server again right after an outage: no wait after a failed
    # entitlement fetch (test_entitlement_refetch_backs_off_until_a_success covers the wait).
    monkeypatch.setattr(auth, "ENTITLEMENT_BACKOFF_FIRST", 0.0)
    share_asked(db, pid, TEAM, reviewers=[{"sub": "u_a"}, {"sub": "u_b"}], **net)
    lib.sign_offs.append({"rev": 1, "sub": "u_a", "at": 9.0})
    lib.threads = [{"id": 1, "kind": "comment", "rev": 1, "author": "u_a", "text": "Which VM?", "status": "open",
                    "at": 5.0, "replies": [], "anchor": {"kind": "section", "section": "summary"}}]
    sd.sync(db, pid, **net)
    root = plans.get(db, pid)["root_id"]
    arrange(db, pid, backend, net["store"])

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        approve = lambda: app.post(f"/v1/plans/{pid}/decide", json={"rev": 1, "approved": True})  # noqa: E731
        if arrange is not _lapsed:
            refused = approve()
            assert refused.json()["error"]["code"] in ("gate_unverified", "gate_closed"), refused.json()
            sd.sync_open(db, **net)
            now = plans.to_dto(db, plans.get(db, pid))
            assert (now["state"], now["team_ended"]) == ("open", False) and now["gate"]["state"] != "ready"
            assert plans.gate_shut(db, root)
            return

        # The background pass finds out; nothing more is asked of the Library.
        before = len(sent(backend, f"GET {DESIGN}"))
        assert sd.sync_open(db, **net) == 0 and len(sent(backend, f"GET {DESIGN}")) == before
        got = plans.to_dto(db, plans.get(db, pid))
        assert got["gate"] is None and got["team_ended"] is True and plans.gate_shut(db, root) is None
        assert got["threads"][0]["text"] == "Which VM?"

        # Work queued behind the doc, then the app goes away: only a current confirmation lifts the review
        # gate, and the work still waits for the person's approval.
        assert "behind plan" in asyncio.run(mcp_server.assign("developer", "build it", **work(db))) and started == []
        monkeypatch.setattr(holds, "app_connected", lambda: False)

        def offline():
            backend.routes["GET /entitlement"] = [auth.AuthError("offline", code="network")]

        def age(seconds, plan=pid):
            db.conn.execute("UPDATE plan_shares SET lapsed_at=? WHERE plan_id=?", (time.time() - seconds, plan))

        def released():
            assert plans.gate_shut(db, root) is None and tasks.build_gate_refusal(db, boss.id) is None
            assert plans.holding(db, root)["id"] == pid and started == []

        def held():
            assert plans.holding(db, root) and plans.gate_shut(db, root) and tasks.build_gate_refusal(db, boss.id)
            assert tasks.sweep(db) == 0 and started == []
            assert plans.to_dto(db, plans.get(db, pid))["team_ended"] is False

        def confirmed_again():
            _server_says(backend, **NO_TEAM)
            sd.sync_open(db, **net)
            released()

        released()

        # The same account's plan in another session, locked to another provider identity: the server's
        # answer is about the brindle account, so it goes for both, and the lock doesn't get in its way.
        boss2 = dataclasses.replace(boss, id="boss2", tmux_window="%2")
        db.add_agent(boss2)
        visual_offers.person_spoke(db, boss2, "Make a planning doc.")
        other = plans.propose(db, boss2, "# Other", DECISIONS, sections=[{"id": "s", "title": "S", "markdown": "T"}], plan_id=waiting_draft(db))["id"]
        db.conn.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, org_id, remote_rev, local_rev)"
                        " VALUES (?, 'doc_2', 'user_1', 'org_1', 1, 1)", (other,))
        monkeypatch.setattr(identity_lock, "locked_by", lambda a: "another identity" if a == "boss2" else None)
        confirmed_again()
        assert sd.link(db, other)["lapsed_at"] is not None

        # A refused approval takes the confirmation back: the server has to say it again.
        offline()
        assert approve().json()["error"]["code"] == "gate_unverified"
        held()
        assert sd.link(db, other)["lapsed_at"] is None
        confirmed_again()

        # A re-check that fails takes it back too, even from a plan confirmed a moment ago.
        age(sd.LAPSE_CHECK_AFTER + 1, other)
        offline()
        sd.sync_open(db, **net)
        held()
        confirmed_again()

        # And one nobody renews runs out by itself.
        age(sd.LAPSE_GOOD_FOR + 1)
        held()
        confirmed_again()

        # It stands only for the account it was confirmed for.
        now = int(time.time())
        for changed in (lambda: _signed_in(backend, net["store"], **ANOTHER_ACCOUNT),
                        lambda: _signed_in(backend, net["store"], **NO_TEAM, iat=now - 7200, exp=now - 1800),
                        lambda: _no_sign_in(db, pid, backend, net["store"])):
            changed()
            sd.sync_open(db, **net)
            held()

        # Resubscribing picks the same document back up, with its review.
        _signed_in(backend, net["store"], features=list(TEAM_LOGIN))
        _server_says(backend, features=list(TEAM_LOGIN))
        assert sd.sync_open(db, **net) == 1
        back = plans.to_dto(db, plans.get(db, pid))
        assert back["gate"]["waiting_on"] == ["u_b"] and back["team_ended"] is False
        assert sd.link(db, pid)["doc_id"] == DOC and len(sent(backend, "POST /analysis-docs")) == 1

        # Lapsed again, the approval itself finds out and goes through with no reviewers to wait for.
        _lapsed(db, pid, backend, net["store"])
        assert approve().json()["state"] == "approved" and started == ["build it"]

        # Built on an approval the server confirmed: the doc keeps saying what it is, however long ago.
        age(sd.LAPSE_GOOD_FOR + 1)
        built = plans.to_dto(db, plans.get(db, pid))
        assert built["gate"] is None and built["team_ended"] is True


def test_reviewers_change_after_sharing_and_a_folder_is_only_used_when_named(db, parts, backend):
    pid, lib, net = parts
    folder = {"scope": TEAM, "id": "f_1"}
    share_asked(db, pid, TEAM, reviewers=[{"sub": "u_a"}], folder=folder, **net)
    assert sent(backend, f"PUT {DESIGN}/folder") == [{"folder": folder}]
    lib.permissions["u_x"] = {"can_edit": True, "can_suggest": True, "can_comment": True}

    sd.set_reviewers(db, pid, [{"sub": "u_b", "required": False}], **net)
    assert lib.reviewers == [{"sub": "u_b", "required": False}]
    assert lib.permissions["u_x"]["can_edit"] and lib.permissions["u_b"]["can_comment"]   # added to, not replaced
    assert sd.link(db, pid)["review"]["ready"] is True
    with pytest.raises(RuntimeError):
        sd.set_reviewers(db, pid, [{"required": True}], **net)
    assert lib.reviewers == [{"sub": "u_b", "required": False}]


def test_set_reviewers_refuses_interleaved_roster_change_and_withdrawal(db, parts, backend, monkeypatch):
    from test_plan_library_versions import VersionedLibrary, asking

    pid, _, net = parts
    lib = VersionedLibrary(backend, newer=True)
    monkeypatch.setattr(ad, "_session", lambda *a: (net["client"], net["store"]))

    def put_person(sub, form):
        if "sign_off" in form:
            lib.reviewers = [r for r in lib.reviewers if r["sub"] != sub]
            if form["sign_off"] != "none":
                lib.reviewers.append({"sub": sub, "required": form["sign_off"] == "required"})
            lib.permissions[sub] = {"can_edit": False, **lib.permissions.get(sub, {}),
                                    "can_comment": True, "can_suggest": True}
        return 200, lib.view()

    def delete_reviewer(sub):
        lib.reviewers = [r for r in lib.reviewers if r["sub"] != sub]
        return 200, lib.view()

    for sub in ("u_a", "u_b", "u_c", "u_d", "u_e", "u_f", "u_new"):
        backend.routes[f"PUT {DESIGN}/permissions/{sub}"] = lambda f, h, sub=sub: put_person(sub, f)
        backend.routes[f"DELETE {DESIGN}/reviewers/{sub}"] = lambda f, h, sub=sub: delete_reviewer(sub)

    initial = [{"sub": "u_a", "required": True}, {"sub": "u_c", "required": True}, {"sub": "u_b", "required": False}]
    asking(db, pid, lib, net, initial)
    version = db.latest_plan_version(pid)["version"]
    requested = [{"sub": "u_new", "required": True}, {"sub": "u_c", "required": True}, {"sub": "u_b", "required": False}]

    def write_calls():
        return [k for k, _, _ in backend.calls if k.startswith((f"PUT {DESIGN}/permissions", f"PUT {DESIGN}/reviewers",
                                                                f"DELETE {DESIGN}/reviewers"))]

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        # 1. Teammate edits the roster between the caller's read and write: refused before grant, stage or write.
        lib.reviewers.append({"sub": "u_d", "required": False})
        before_writes = len(write_calls())
        refused = app.post(f"/v1/plans/{pid}/reviewers", json={
            "reviewers": requested, "expected_version": version, "expected_reviewers": initial,
        })
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "stale"
        assert len(write_calls()) == before_writes
        assert sd.link(db, pid)["reviewers_wanted"] is None
        assert lib.reviewers == [*initial, {"sub": "u_d", "required": False}]

        # 2. Matching expectations write per person, so an edit landing after GET /design is not overwritten.
        seen_roster = [*initial, {"sub": "u_d", "required": False}]
        next_requested = [*requested, {"sub": "u_d", "required": False}]
        base_get = backend.routes[f"GET {DESIGN}"]
        interleaved = False

        def get_with_concurrent_edit(form, headers):
            nonlocal interleaved
            status, body = base_get(form, headers)
            if not interleaved:
                interleaved = True
                lib.reviewers.append({"sub": "u_e", "required": False})
            return status, body

        backend.routes[f"GET {DESIGN}"] = get_with_concurrent_edit
        before_writes = len(write_calls())
        ok = app.post(f"/v1/plans/{pid}/reviewers", json={
            "reviewers": next_requested, "expected_version": version, "expected_reviewers": seen_roster,
        })
        backend.routes[f"GET {DESIGN}"] = base_get
        assert ok.status_code == 200, ok.text
        assert write_calls()[before_writes:] == [f"PUT {DESIGN}/permissions/u_new", f"DELETE {DESIGN}/reviewers/u_a"]
        assert sorted((r["sub"], r["required"]) for r in lib.reviewers) == sorted([
            ("u_new", True), ("u_c", True), ("u_b", False), ("u_d", False), ("u_e", False),
        ])

        # A reviewer who answered after the caller looked keeps their place: the roster and the version still match.
        for answer in ("approved", "asked for changes"):
            if answer == "approved":
                lib.sign_offs.append({"sub": "u_c", "rev": lib.rev, "at": 5.0})
            else:
                lib.sign_offs.pop()
                lib.threads.append({"id": 90, "kind": "comment", "rev": lib.rev, "author": "u_c", "text": "Not yet",
                                    "anchor": {"kind": "doc"}, "status": "open", "at": 6.0, "replies": []})
            before_writes = len(write_calls())
            answered = app.post(f"/v1/plans/{pid}/reviewers", json={
                "reviewers": [r for r in lib.reviewers if r["sub"] != "u_c"] + [{"sub": "u_a", "required": True}],
                "expected_version": version, "expected_reviewers": list(lib.reviewers),
            })
            assert (answered.status_code, len(write_calls())) == (409, before_writes), answer
        lib.threads.pop()

        # A second window replacing the same reviewer, and an approval landing while the replacement is added.
        roster = list(lib.reviewers)
        swap = {"expected_version": version, "expected_reviewers": roster}
        others = [r for r in roster if r["sub"] != "u_c"]
        put_replacement = backend.routes[f"PUT {DESIGN}/permissions/u_a"]
        second = []

        def meanwhile(form, headers):
            second.append(app.post(f"/v1/plans/{pid}/reviewers", json={
                "reviewers": [*others, {"sub": "u_f", "required": True}], **swap}))
            second.append(app.put(f"/v1/plans/{pid}/reviewers/u_c", json={"required": False}))
            second.append(app.delete(f"/v1/plans/{pid}/reviewers/u_b"))
            # The Share panel's own routes.
            second.append(app.put(f"/v1/plans/{pid}/people/u_c/sign-off", json={"must": False}))
            second.append(app.delete(f"/v1/plans/{pid}/people/u_b"))
            # Whole lists: a save that says nothing of what it saw, one with a share, and one still owed.
            second.append(app.post(f"/v1/plans/{pid}/reviewers", json={"reviewers": others}))
            second.append(app.post(f"/v1/plans/{pid}/share", json={"scope": TEAM, "reviewers": others}))
            with db.tx() as c:
                c.execute("UPDATE plan_shares SET reviewers_wanted=? WHERE plan_id=?", (json.dumps(others), pid))
            assert not sd.try_send_wanted_reviewers(db, pid, **net)
            lib.sign_offs.append({"sub": "u_c", "rev": lib.rev, "at": 7.0})
            return put_replacement(form, headers)

        backend.routes[f"PUT {DESIGN}/permissions/u_a"] = meanwhile
        before_writes = len(write_calls())
        overtaken = app.post(f"/v1/plans/{pid}/reviewers", json={
            "reviewers": [*others, {"sub": "u_a", "required": True}], **swap})
        backend.routes[f"PUT {DESIGN}/permissions/u_a"] = put_replacement
        assert [r.status_code for r in second] == [409] * 7
        # The one added stays asked beside the one who answered: said so, and kept here as the Library has it.
        assert (overtaken.status_code, overtaken.json()["error"]["code"]) == (409, "partly_changed")
        review = db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()["review"]
        assert sd._roster_key(sd._listed(review)) == sd._roster_key([*roster, {"sub": "u_a", "required": True}])
        assert write_calls()[before_writes:] == [f"PUT {DESIGN}/permissions/u_a"]
        assert sd.link(db, pid)["reviewers_wanted"] is not None
        with db.tx() as c:
            c.execute("UPDATE plan_shares SET reviewers_wanted=NULL WHERE plan_id=?", (pid,))
        assert "u_c" in [r["sub"] for r in lib.reviewers]
        lib.reviewers, lib.sign_offs = roster, []

        # A newer version reaching the Library during any one of the writes stops the ones after it.
        added = [{"sub": "u_a", "required": True}, {"sub": "u_f", "required": True}]
        fewer = [r for r in others if r["sub"] != "u_b"]
        steps = [f"PUT {DESIGN}/permissions/u_a", f"PUT {DESIGN}/permissions/u_f",
                 f"DELETE {DESIGN}/reviewers/u_b", f"DELETE {DESIGN}/reviewers/u_c"]
        rev = lib.rev
        for i, step in enumerate(steps[:-1]):
            write = backend.routes[step]

            def newer_version(form, headers, write=write):
                lib.rev = rev + 1
                return write(form, headers)

            backend.routes[step] = newer_version
            lib.reviewers = list(roster)
            before_writes = len(write_calls())
            overtaken = app.post(f"/v1/plans/{pid}/reviewers", json={"reviewers": [*fewer, *added], **swap})
            backend.routes[step] = write
            made = write_calls()[before_writes:]
            assert (overtaken.status_code, len(made), made[-1]) == (409, i + 1, step)
            lib.reviewers, lib.rev = list(roster), rev

        # A Library too old for {sign_off} refuses it; an answer landing by then stops the older grant too.
        def refuse_sign_off(form, headers):
            if "sign_off" not in form:
                return put_replacement({"sign_off": "required"}, headers)
            lib.sign_offs.append({"sub": "u_c", "rev": lib.rev, "at": 8.0})
            return 422, {"error": "invalid_request"}

        backend.routes[f"PUT {DESIGN}/permissions/u_a"] = refuse_sign_off
        before_writes = len(write_calls())
        overtaken = app.post(f"/v1/plans/{pid}/reviewers", json={
            "reviewers": [*others, {"sub": "u_a", "required": True}], **swap})
        backend.routes[f"PUT {DESIGN}/permissions/u_a"] = put_replacement
        assert (overtaken.status_code, len(write_calls()) - before_writes, lib.reviewers) == (409, 1, roster)
        lib.sign_offs.pop()

        # 3. Owner withdraws the ask locally between read and write: refused before staging on the draft or writing.
        current_roster = list(lib.reviewers)
        plans.withdraw_ask(db, pid, version, by=plan_docs.PERSON)
        assert plans.is_quiet(db, pid)
        before_writes = len(write_calls())
        withdrawn = app.post(f"/v1/plans/{pid}/reviewers", json={
            "reviewers": requested, "expected_version": version, "expected_reviewers": current_roster,
        })
        assert withdrawn.status_code == 409, withdrawn.text
        assert withdrawn.json()["error"]["code"] == "stale"
        assert sd.link(db, pid)["reviewers_wanted"] is None
        assert len(write_calls()) == before_writes

        # 4. Ask withdrawn remotely at the Library before local sync: refused before granting, staging or writing.
        lib.freeze()
        sd.sync(db, pid, **net)
        version2 = db.latest_plan_version(pid)["version"]
        lib.withdraw({"rev": lib.frozen}, {})
        before_writes = len(write_calls())
        remote_withdrawn = app.post(f"/v1/plans/{pid}/reviewers", json={
            "reviewers": requested, "expected_version": version2, "expected_reviewers": current_roster,
        })
        assert remote_withdrawn.status_code == 409, remote_withdrawn.text
        assert remote_withdrawn.json()["error"]["code"] == "stale"
        assert sd.link(db, pid)["reviewers_wanted"] is None
        assert len(write_calls()) == before_writes

        # 5. A new draft can't open between the version check and the write: the replacement holds the plan.
        sd.sync(db, pid, **net)
        lib.freeze()
        sd.sync(db, pid, **net)
        latest3 = db.latest_plan_version(pid)
        assert latest3["library_rev"] == lib.frozen
        version3 = latest3["version"]
        real_is_quiet = plans.is_quiet
        opened = False

        def open_draft_before_quiet(check_db, check_pid):
            nonlocal opened
            if not opened and check_pid == pid:
                opened = True
                with pytest.raises(ServiceError):
                    plans.start_draft(check_db, pid, author=plan_docs.PERSON)
            return real_is_quiet(check_db, check_pid)

        monkeypatch.setattr(plans, "is_quiet", open_draft_before_quiet)
        before_writes = len(write_calls())
        draft_opened = app.post(f"/v1/plans/{pid}/reviewers", json={
            "reviewers": requested, "expected_version": version3, "expected_reviewers": current_roster,
        })
        monkeypatch.setattr(plans, "is_quiet", real_is_quiet)
        assert opened
        assert draft_opened.status_code == 200, draft_opened.text
        assert not plans.is_quiet(db, pid)
        assert len(write_calls()) > before_writes


def test_an_interrupted_share_or_send_keeps_one_document_and_one_revision(db, parts, backend):
    pid, lib, net = parts
    # A refused create leaves no claim behind.
    lib.create_status = 403
    with pytest.raises(RuntimeError, match="switch_off"):
        sd.share(db, pid, TEAM, **net)
    assert sd.link(db, pid) is None
    lib.create_status = 200

    # A claim that died before the Library got anything: nothing to find, so it creates.
    now = time.time()
    db.conn.execute("INSERT INTO plan_shares (plan_id, owner, claimed_at) VALUES (?, 'user_1', ?)", (pid, now))
    assert sd.share(db, pid, TEAM, now=now + sd.CLAIM_FOR + 1, **net)["doc_id"] == DOC
    assert len(sent(backend, "POST /analysis-docs")) == 2
    db.conn.execute("DELETE FROM plan_shares WHERE plan_id=?", (pid,))
    db.conn.execute("DELETE FROM plan_library_saves WHERE plan_id=?", (pid,))   # start the next case without a saved copy
    lib.plan = None

    # A create that commits but whose answer is lost: the outcome is kept, and a second share leaves it alone.
    lib.lose_create = True
    with pytest.raises(auth.AuthError):
        sd.share(db, pid, TEAM, now=now, **net)
    lib.lose_create = False
    assert sd.link(db, pid)["doc_id"] is None
    # While the claim stands, a share only looks: one that hasn't landed yet makes no second document.
    planned, lib.plan = lib.plan, None
    with pytest.raises(RuntimeError, match="already being shared"):
        sd.share(db, pid, TEAM, now=now + 1, **net)
    lib.plan = planned

    # When the Library can't say whether it landed, nothing is created, during the claim or after it.
    lib.list_status = 500
    for at in (now + 1, now + sd.CLAIM_FOR + 1):
        with pytest.raises(RuntimeError):
            sd.share(db, pid, TEAM, now=at, **net)
    lib.list_status = 200
    assert len(sent(backend, "POST /analysis-docs")) == 3 and sd.link(db, pid)["doc_id"] is None

    # A later share finds that document; one that fails after it is known finishes on the same document.
    lib.share_status = 500
    with pytest.raises(RuntimeError, match="too_many_scopes"):
        sd.share(db, pid, TEAM, now=now + 2 * sd.CLAIM_FOR + 2, **net)
    lib.share_status = 200
    assert sd.share(db, pid, TEAM, **net)["doc_id"] == DOC
    assert len(sent(backend, "POST /analysis-docs")) == 3 and len(sent(backend, f"POST {BASE}/share")) == 3

    # A send in flight is left alone.
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    db.conn.execute("UPDATE plan_shares SET claimed_at=? WHERE plan_id=?", (now, pid))
    assert sd.sync(db, pid, now=now + 1, **net)["pushed"] is False
    assert not sent(backend, f"POST {DESIGN}/revisions")
    db.conn.execute("UPDATE plan_shares SET claimed_at=NULL WHERE plan_id=?", (pid,))

    # A send whose answer is lost isn't sent twice: the next sync sees it landed.
    lib.lose_answer = True
    with pytest.raises(auth.AuthError):
        sd.sync(db, pid, **net)
    lib.lose_answer = False
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert len(sent(backend, f"POST {DESIGN}/revisions")) == 1 and sd.link(db, pid)["remote_rev"] == 2


def test_an_insertion_the_library_cant_place_here_stays_detached(db, parts):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)

    def insertion(tid, state):
        return {"id": tid, "kind": "suggestion", "rev": 1, "author": "u_b", "text": "", "after": "Today, ",
                "status": "open", "replies": [],
                "anchor": {"kind": "text", "section": "summary", "start": 0, "end": 0, "quote": "", "state": state}}

    def refused_last():
        thread = plan_docs.fields(db, plans.get(db, pid))["threads"][-1]
        assert thread["anchor"]["state"] == "detached"
        with pytest.raises(ServiceError) as refused:
            plan_docs.accept(db, pid, thread["id"], plans.get(db, pid)["rev"])
        assert refused.value.code == "stale"

    lib.threads = [insertion(1, "detached")]                # the Library says it is gone
    sd.sync(db, pid, **net)
    refused_last()
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    lib.rev += 1                                            # placed, but on text this plan doesn't have
    lib.threads.append(insertion(2, "current"))
    sd.sync(db, pid, **net)
    refused_last()


def test_nothing_is_sent_without_team_or_from_another_account(db, parts, backend):
    pid, lib, net = parts
    login_as(backend, net["store"], features=("analysis_docs",))
    with pytest.raises(RuntimeError):
        sd.share(db, pid, TEAM, **net)
    login_as(backend, net["store"], features=TEAM_LOGIN)
    with pytest.raises(RuntimeError):
        sd.share(db, pid, {"kind": "user", "id": "u_a"}, **net)
    assert not sent(backend, "POST /analysis-docs") and sd.link(db, pid) is None

    sd.share(db, pid, TEAM, **net)
    db.conn.execute("UPDATE plan_shares SET owner='someone_else' WHERE plan_id=?", (pid,))
    with pytest.raises(RuntimeError):
        sd.sync(db, pid, **net)
    assert not sent(backend, f"GET {DESIGN}")


def test_local_author_sees_an_optional_reviewers_request_on_its_imported_thread(db, parts):
    pid, lib, net = parts
    share_asked(db, pid, TEAM, reviewers=[{"sub": "u_a", "required": False}], **net)
    lib.threads.append({"id": 91, "rev": lib.rev, "author": "u_a", "kind": "comment", "request": True,
                        "text": "Cover rollback.", "status": "open", "at": 9,
                        "anchor": {"kind": "section", "section": "lede"}, "replies": []})
    sd.sync(db, pid, **net)
    read = plans.to_dto(db, plans.get(db, pid))
    local_id = read["threads"][0]["id"]
    assert local_id != 91
    assert read["gate"]["state"] == "ready"
    assert read["gate"]["change_request_threads"] == [local_id]

    lib.threads[0]["status"] = "resolved"
    sd.sync(db, pid, **net)
    assert plans.to_dto(db, plans.get(db, pid))["gate"]["change_request_threads"] == []


@pytest.mark.variant("a teammate's request must never message the author's supervisor by itself")
def test_a_library_change_request_reaches_supervisor_only_on_author_send_back(db, parts):
    pid, lib, net = parts
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a", "required": True}], **net)
    lib.open_draft()                    # co-edited in a live draft, and its frozen version is out for sign-off
    sd.sync(db, pid, **net)
    lib.freeze()
    sd.sync(db, pid, **net)
    anchor = {"kind": "section", "section": "lede"}
    lib.threads += [
        {"id": 91, "rev": lib.rev, "author": "u_a", "kind": "comment", "request": True, "text": "Cover rollback.",
         "status": "open", "at": 9, "anchor": anchor, "replies": []},
        {"id": 92, "rev": lib.rev, "author": "u_a", "kind": "comment", "text": "Name the regions.",
         "status": "open", "at": 9, "anchor": anchor, "replies": []},
    ]
    before, plan = len(messages(db)), plans.get(db, pid)
    event_cursor = bus.tail(db)[-1]["id"]
    sd.sync(db, pid, **net)
    sd.sync(db, pid, **net)
    assert not messages(db)[before:]
    assert any(event["payload"]["visual"] == pid
               for event in bus.tail(db, event_cursor, kinds=("visual.plan_changed",)))
    after = plans.get(db, pid)
    assert (after["state"], after["rev"], after["decision"]) == (plan["state"], plan["rev"], plan["decision"])
    read = plans.to_dto(db, after)
    assert read["gate"]["state"] == plans.CHANGES
    assert read["gate"]["change_request_threads"] == [read["threads"][0]["id"]]
    assert all(not thread["sent"] for thread in read["threads"])

    # The author sends the live draft back without writing an additional comment.
    plans.decide(db, pid, after["rev"], False, approval=PERSON_IN_APP)
    sd.sync(db, pid, **net)
    [verdict] = messages(db)[before:]
    assert verdict.count("Cover rollback.") == verdict.count("Name the regions.") == 1
    assert all(thread["sent"] for thread in plans.to_dto(db, plans.get(db, pid))["threads"])


def _summary(db, pid):
    return next(s["markdown"] for s in plan_docs.current(db, plans.get(db, pid))["sections"] if s["id"] == "summary")


@pytest.mark.parametrize("opened", [
    pytest.param("first-sync", marks=pytest.mark.variant(
        "an edit made after only a first Library sync was left out of the version asked for, unsaid")),
    pytest.param("reopened", marks=pytest.mark.variant(
        "with no copy of the draft here at the reopen, the edit never went into the draft at all")),
])
def test_an_edit_in_a_draft_only_the_library_answered_for_waits_to_be_sent_and_outlives_a_teammates(
        db, parts, backend, monkeypatch, opened):
    from brindle import plan_drafts
    from brindle.pro import live_docs
    from test_plan_library_versions import VersionedLibrary

    pid, _, net = parts
    lib = VersionedLibrary(backend, newer=True)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    monkeypatch.setattr(sd, "relays", {})
    sd.share(db, pid, TEAM, **net)
    lib.open_draft()
    sd.sync(db, pid, **net)
    # With no relay link and nothing unsent, a comment on the draft's text still reaches the Library.
    plan_docs.comment(db, pid, plans.get(db, pid)["rev"], {"kind": "text", "section": "summary",
                      "start": SUMMARY.index("customer"), "quote": "customer"}, "Which customer?")
    sd.sync(db, pid, **net)
    assert [(t["text"], "cursor" in t["anchor"]) for t in lib.threads] == [("Which customer?", True)]
    if opened == "reopened":
        lib.freeze()
        sd.sync(db, pid, **net)
        plan_drafts.drop(db, DOC)
        plans.start_draft(db, pid, author=plan_docs.PERSON)
    plans.decide(db, pid, plans.get(db, pid)["rev"], False, note="Add the relay.", approval=PERSON_IN_APP)
    plans.edit(db, db.get_agent("boss"), pid,
               [{"op": "replace", "id": "summary", "markdown": f"{SUMMARY} A relay connects them."}])

    assert live_docs.docs_with_unsent(db) == [DOC]
    frozen = lib.frozen
    with pytest.raises(ServiceError) as blocked:
        plans.ask_for_approval(db, pid, plans.get(db, pid)["rev"], approval=None, asked_by="supervisor")
    assert blocked.value.code == "unsent" and lib.frozen is frozen is None

    lib.draft.insert("summary", 0, "Typed there. ")
    sd.sync(db, pid, **net)
    assert _summary(db, pid) == f"Typed there. {SUMMARY} A relay connects them."
    assert live_docs.docs_with_unsent(db) == [DOC]


@pytest.mark.variant("comments written since the last sync are missed, or the next version freezes the old text")
@pytest.mark.parametrize("source", [
    "sync-only", "local-seed",
    pytest.param("recovered", marks=pytest.mark.variant("typed between a cut-short accept and its recovery: never read")),
])
def test_a_building_revision_request_brings_fresh_comments_and_a_version_that_waits_for_approval(
        db, parts, backend, monkeypatch, source):
    from brindle import plan_revision_requests
    from brindle.pro import live_docs
    from test_plan_library_versions import VersionedLibrary

    pid, _, net = parts
    lib = VersionedLibrary(backend, newer=True)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    monkeypatch.setattr(sd, "relays", {})
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a", "required": True}], **net)
    lib.open_draft()
    if source == "local-seed":
        sections = lib.draft.sections()
        replica = sd.DraftReplica.open(db, DOC, SharedDoc.new(sections).export_snapshot())
        live_docs.note_seed(db, DOC, sections, replica.version())
    sd.sync(db, pid, **net)
    lib.draft.insert("summary", 0, "Typed there. ")
    lib.freeze()
    sd.sync(db, pid, **net)
    signed = {"rev": lib.rev, "sub": "u_a", "at": 9.0}
    lib.sign_offs.append(signed)
    sd.sync(db, pid, **net)
    plans.decide(db, pid, plans.get(db, pid)["rev"], True, approval=PERSON_IN_APP, then_build=True)
    [built] = db.plan_versions(pid)
    boss, told = db.get_agent("boss"), len(messages(db))

    def comment(n, text):
        lib.threads.append({"id": n, "rev": lib.rev, "author": "u_a", "kind": "comment", "text": text, "status": "open",
                            "at": 10.0, "anchor": {"kind": "section", "section": "summary"}, "replies": []})

    # One comment syncs while the version builds; another is written after the request, and nothing here has it yet.
    comment(91, "Cover rollback.")
    sd.sync(db, pid, **net)
    asked = plan_revision_requests.request(db, boss, pid, 1, built["rev"], "Workers can't reach the machine.")
    comment(92, "Name the regions.")
    assert messages(db)[told:] == [] and plans.phase(db, pid) == plans.P_BUILDING

    with monkeypatch.context() as cut:
        if source == "recovered":       # the daemon stops once the draft is open, before the feedback goes
            cut.setattr(plans, "decide", lambda *a, **kw: 1 / 0)
        with pytest.raises(ZeroDivisionError) if source == "recovered" else contextlib.nullcontext():
            got = plan_revision_requests.resolve(db, "boss", asked["id"], 1, built["rev"], True, "Use a relay.",
                                                 approval=PERSON_IN_APP)
            assert got["draft_rev"] == plans.get(db, pid)["rev"]
    if source == "recovered":
        lib.draft.insert("summary", 0, "Typed before recovery. ")
        assert plan_revision_requests.recover(db) == 1
    [message] = messages(db)[told:]
    assert [message.count(t) for t in ("Cover rollback.", "Name the regions.", "Use a relay.")] == [1, 1, 1]
    assert plans.phase(db, pid) == plans.P_PAUSED

    # The builder revises the text it reads, what a teammate types after the accept included, and asks for
    # approval of the next version itself.
    assert _summary(db, pid) == lib.draft.text("summary")
    lib.draft.insert("summary", 0, "Typed since. ")
    sd.sync(db, pid, **net)
    summary = _summary(db, pid)
    assert summary == lib.draft.text("summary")
    assert not live_docs.unsent(db, DOC)
    plans.edit(db, boss, pid, [{"op": "replace", "id": "summary", "markdown": f"{summary} A relay connects them."}])
    with pytest.raises(ServiceError) as blocked:
        plans.ask_for_approval(db, pid, plans.get(db, pid)["rev"], approval=None, asked_by="supervisor")
    assert blocked.value.code == "unsent"
    assert DOC in live_docs.docs_with_unsent(db)
    sd.relays[DOC] = Relay(lib)
    sd.sync(db, pid, **net)
    two = plans.ask_for_approval(db, pid, plans.get(db, pid)["rev"], approval=None, asked_by="supervisor")

    old, new = db.plan_versions(pid)
    assert (old["approved_at"], old["built_at"], old["library_rev"]) == (
        built["approved_at"], built["built_at"], built["library_rev"])
    assert (new["version"], new["state"], new["approved_at"]) == (two["version"], plans.V_ASKING, None)
    assert sd.link(db, pid)["doc_id"] == DOC and len(sent(backend, "POST /analysis-docs")) == 1
    assert signed in lib.sign_offs and "A relay connects them." in lib.view()["sections"][0]["markdown"]
    # Version 1's sign-off and approval don't carry over: the person can't build Version 2 yet.
    sd.sync(db, pid, **net)
    assert plans.gate(db, plans.get(db, pid))["state"] == "waiting"
    with pytest.raises(ServiceError):
        plans.build(db, pid, 2, approval=PERSON_IN_APP)


def _asked_to_revise(db, parts, backend, monkeypatch, *, newer):
    """A signed, shared plan whose builder asks to revise the version it is building:
    ``(plan id, the Library, its sign-offs then, the request)``."""
    from brindle import plan_revision_requests
    from test_plan_library_versions import VersionedLibrary

    pid, _, net = parts
    lib = VersionedLibrary(backend, newer=newer)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    monkeypatch.setattr(sd, "relays", {})
    sd.share(db, pid, TEAM, reviewers=[{"sub": "u_a", "required": True}], **net)
    lib.open_draft()
    sd.sync(db, pid, **net)
    lib.freeze()
    sd.sync(db, pid, **net)
    lib.sign_offs.append({"rev": lib.rev, "sub": "u_a", "at": 9.0})
    sd.sync(db, pid, **net)
    plans.decide(db, pid, plans.get(db, pid)["rev"], True, approval=PERSON_IN_APP, then_build=True)
    asked = plan_revision_requests.request(db, db.get_agent("boss"), pid, 1, plans.get(db, pid)["rev"],
                                           "Workers can't reach the machine.")
    return pid, lib, list(lib.sign_offs), asked


def _lose_reply(backend, monkeypatch, key):
    """The Library acts on ``key``, and its answer never arrives."""
    act = backend.routes[key]

    def lost(form, headers):
        act(form, headers)
        raise auth.AuthError("offline", code="network")

    monkeypatch.setitem(backend.routes, key, lost)


@pytest.mark.parametrize("finisher", [
    pytest.param("restart", marks=pytest.mark.variant(
        "recovery must take the draft the Library already opened: a second POST, or none found, would lose the answer")),
    pytest.param("press", marks=pytest.mark.variant("a second press must not open a second draft or drop the first note")),
])
def test_an_accept_whose_library_reply_was_lost_is_finished_once_with_its_note(
        db, parts, backend, monkeypatch, finisher):
    from brindle import plan_as_built, plan_revision_requests
    from brindle.db import DB

    pid, lib, signed, asked = _asked_to_revise(db, parts, backend, monkeypatch, newer=True)
    told = len(messages(db))

    def answer(on, accept, note=None, approval=PERSON_IN_APP):
        return plan_revision_requests.resolve(on, "boss", asked["id"], 1, asked["rev"], accept, note, approval=approval)

    with monkeypatch.context() as cut:
        _lose_reply(backend, cut, f"POST {DESIGN}/draft")
        with pytest.raises(ServiceError) as lost:
            answer(db, True, "Use a relay.")
    assert lost.value.code == "library_refused" and lib.frozen is None

    # The Library has the draft and nothing here does: the answer stands, and no queued work starts on Version 1.
    after = DB(db.path)
    try:
        assert plan_revision_requests.current(after, "boss")[0]["state"] == "accepting"
        assert plans.holding(after, "boss")["id"] == pid and messages(after)[told:] == []
        asyncio.run(mcp_server.assign("developer", "build it", **work(after)))
        assert plans.to_dto(after, plans.get(after, pid))["queued"] == 1
        with pytest.raises(ServiceError) as declined:
            answer(after, False)
        with pytest.raises(ServiceError) as unguarded:
            answer(after, True, approval=None)
        with pytest.raises(ServiceError) as as_built:       # nor does an as-built version take Version 1's place
            plan_as_built.compare(after, pid, 1, 0, approval=PERSON_IN_APP)
        assert (declined.value.code, unguarded.value.code, as_built.value.code) == ("stale", "forbidden", "draft_open")

        # Only the account that shared the plan finishes it.
        after.conn.execute("UPDATE plan_shares SET owner='someone-else' WHERE plan_id=?", (pid,))
        calls = len(backend.calls)
        assert plan_revision_requests.recover(after) == 0
        assert len(backend.calls) == calls and plans.phase(after, pid) == plans.P_BUILDING
        after.conn.execute("UPDATE plan_shares SET owner='user_1' WHERE plan_id=?", (pid,))

        if finisher == "press":
            assert answer(after, True, "Another note.")["accepted"]
        else:
            assert plan_revision_requests.recover(after) == 1
        assert plan_revision_requests.recover(after) == 0
        [message] = messages(after)[told:]
        assert message.count("Use a relay.") == 1 and "Another note." not in message
        assert plans.phase(after, pid) == plans.P_PAUSED and plan_revision_requests.current(after, "boss") == []
    finally:
        after.conn.close()
    assert len(sent(backend, f"POST {DESIGN}/draft")) == 1 and lib.sign_offs == signed


@pytest.mark.parametrize("learned", [
    pytest.param("at-the-press", marks=pytest.mark.variant(
        "Accept itself must refuse an older Library, whose reopen withdrew the sign-offs and reported success")),
    pytest.param("in-recovery", marks=pytest.mark.variant(
        "the first reply was lost, so only recovery hears that the Library can't: the build must not stay held")),
])
def test_an_accept_an_older_library_cannot_keep_sign_offs_for_is_the_persons_to_answer_again(
        db, parts, backend, monkeypatch, learned):
    from brindle import plan_revision_requests

    pid, lib, signed, asked = _asked_to_revise(db, parts, backend, monkeypatch, newer=False)
    told = len(messages(db))
    with monkeypatch.context() as cut:
        if learned == "in-recovery":
            _lose_reply(backend, cut, f"POST {DESIGN}/draft")
        with pytest.raises(ServiceError) as refused:
            plan_revision_requests.resolve(db, "boss", asked["id"], 1, asked["rev"], True, "Use a relay.",
                                           approval=PERSON_IN_APP)
    if learned == "in-recovery":
        assert plans.holding(db, "boss")["id"] == pid
        assert plan_revision_requests.recover(db) == 0
    else:
        assert refused.value.code == "draft_unsupported"

    assert lib.sign_offs == signed and lib.frozen == lib.rev and not sent(backend, f"POST {DESIGN}/reopen")
    assert messages(db)[told:] == []
    _answered_again(db, pid, asked)


@pytest.mark.variant("an edit made before recovery reopened the version on an older Library, withdrawing its sign-offs")
def test_a_draft_started_while_an_accept_is_unfinished_keeps_the_versions_sign_offs(db, parts, backend, monkeypatch):
    from brindle import plan_revision_requests

    pid, lib, signed, asked = _asked_to_revise(db, parts, backend, monkeypatch, newer=False)
    with monkeypatch.context() as cut:
        _lose_reply(backend, cut, f"POST {DESIGN}/draft")
        with pytest.raises(ServiceError):
            plan_revision_requests.resolve(db, "boss", asked["id"], 1, asked["rev"], True, "Use a relay.",
                                           approval=PERSON_IN_APP)
    # The person edits before recovery runs: the older Library's reopen would withdraw what the accept must keep.
    with pytest.raises(ServiceError) as refused:
        plans.start_draft(db, pid, author=plan_docs.PERSON)
    assert refused.value.code == "draft_unsupported"
    assert lib.sign_offs == signed and lib.frozen == lib.rev and not sent(backend, f"POST {DESIGN}/reopen")


def _answered_again(db, pid, asked):
    """The accepted request is back with its note, the build goes on, and the person can decline."""
    from brindle import plan_revision_requests

    [now] = plan_revision_requests.current(db, "boss")
    assert (now["state"], now["note"]) == ("open", "Use a relay.")
    assert plans.phase(db, pid) == plans.P_BUILDING and plans.holding(db, "boss") is None
    assert plan_revision_requests.resolve(db, "boss", asked["id"], 1, asked["rev"], False,
                                          approval=PERSON_IN_APP)["accepted"] is False


@pytest.mark.parametrize("stopped", [
    pytest.param("unreadable", marks=pytest.mark.variant("a corrupt snapshot before opening must release queued work")),
    pytest.param("signed-out", marks=pytest.mark.variant("nothing was sent, yet the build stayed held with no way out")),
    pytest.param("document-gone", marks=pytest.mark.variant("a deleted document was waited on for good after a lost reply")),
    pytest.param("signed-out-while-synced", marks=pytest.mark.variant(
        "that nothing was sent was forgotten when a sync held the plan, so the build stayed held for good")),
    pytest.param("team-ended", marks=pytest.mark.variant(
        "a lost reply, then no Team plan: nothing else ever records that for a building plan, so it stayed held")),
])
def test_an_accept_the_library_can_no_longer_answer_never_leaves_the_build_held(
        db, parts, backend, monkeypatch, stopped):
    from brindle import plan_revision_requests

    pid, _, _, asked = _asked_to_revise(db, parts, backend, monkeypatch, newer=True)
    store, told, calls = parts[2]["store"], len(messages(db)), len(backend.calls)
    with monkeypatch.context() as cut:
        if stopped.startswith("signed-out"):
            _no_sign_in(db, pid, backend, store)
        elif stopped == "unreadable":
            cut.setitem(backend.routes, f"GET {DESIGN}/draft", lambda f, h: (200, {"snapshot": "!"}))
        else:
            _lose_reply(backend, cut, f"POST {DESIGN}/draft")
        synced = plan_docs.revision_guard(db, pid) if stopped == "signed-out-while-synced" else contextlib.nullcontext()
        with synced, pytest.raises(ServiceError) as refused:
            plan_revision_requests.resolve(db, "boss", asked["id"], 1, asked["rev"], True, "Use a relay.",
                                           approval=PERSON_IN_APP)
    assert refused.value.code == "library_refused"
    if stopped == "signed-out-while-synced":
        assert plans.holding(db, "boss")["id"] == pid        # it couldn't be put back under the sync
        assert plan_revision_requests.recover(db) == 0
        return _answered_again(db, pid, asked)

    if stopped == "unreadable":
        return _answered_again(db, pid, asked)
    if stopped == "signed-out":
        assert len(backend.calls) == calls
        return _answered_again(db, pid, asked)
    assert plans.holding(db, "boss")["id"] == pid
    if stopped == "document-gone":
        backend.routes[f"GET {DESIGN}/draft"] = lambda f, h: (404, {"error": "not_found"})
        assert plan_revision_requests.recover(db) == 0
        return _answered_again(db, pid, asked)
    # Team ended, and the server says so: the plan is a personal doc, revised here with the kept note.
    _lapsed(db, pid, backend, store)
    assert plan_revision_requests.recover(db) == 1
    [message] = messages(db)[told:]
    assert "Use a relay." in message and plans.phase(db, pid) == plans.P_PAUSED

@pytest.mark.variant("a document deleted after the draft opened left the version paused, with no finish or discard")
def test_an_accept_whose_document_is_deleted_once_its_draft_is_open_still_finishes(db, parts, backend, monkeypatch):
    from brindle import plan_revision_requests

    pid, _, _, asked = _asked_to_revise(db, parts, backend, monkeypatch, newer=True)
    told = len(messages(db))

    def offline(form, headers):
        raise auth.AuthError("offline", code="network")

    with monkeypatch.context() as cut:
        cut.setitem(backend.routes, f"GET {DESIGN}", offline)
        with pytest.raises(ServiceError):
            plan_revision_requests.resolve(db, "boss", asked["id"], 1, asked["rev"], True, "Use a relay.",
                                           approval=PERSON_IN_APP)
    assert plan_revision_requests.current(db, "boss")[0]["state"] == "accepting" and messages(db)[told:] == []
    for key in [k for k in backend.routes if DESIGN in k]:      # deleted elsewhere: nothing here was told
        monkeypatch.setitem(backend.routes, key, lambda f, h: (404, {"error": "not_found"}))

    assert plan_revision_requests.recover(db) == 1
    [message] = messages(db)[told:]
    assert "Use a relay." in message and sd.link(db, pid) is None
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert plans.phase(db, pid) == plans.P_BUILDING


@pytest.mark.variant("a pick changed after approving must reach the author, not strand the plan")
def test_a_reviewers_changed_pick_after_approving_reaches_the_authors_history(db, parts):
    pid, lib, net = parts
    share_asked(db, pid, TEAM, reviewers=[{"sub": "u_a", "required": True}], **net)

    def picks():
        return sorted((e["actor"], e["option"], e["rev"], e["after_approval"])
                      for e in plan_docs.timeline(db, pid)["events"] if e["kind"] == "pick" and e["decision"] == "d1")

    def row():
        return [(r["sub"], r["status"], r["picked_after"]) for r in plans.to_dto(db, plans.get(db, pid))["gate"]["reviewers"]]

    lib.votes = {"d1": {"repo": ["u_a"]}}
    sd.sync(db, pid, **net)
    # The approval and a changed pick reach this Mac in one sync: they can't be ordered, so a plain pick.
    lib.votes = {"d1": {"org": ["u_a"]}}
    lib.sign_offs.append({"rev": lib.rev, "sub": "u_a", "at": 9.0})
    sd.sync(db, pid, **net)
    assert row() == [("u_a", "signed_off", None)]
    # Changed again once that approval was known here: changed after approving, and the approval stands.
    lib.votes = {"d1": {"repo": ["u_a"]}}
    sd.sync(db, pid, **net)
    sd.sync(db, pid, **net)                                         # once, however often it runs
    assert picks() == [("teammate:u_a", "org", 1, False), ("teammate:u_a", "repo", 1, False), ("teammate:u_a", "repo", 1, True)]
    gate = plans.to_dto(db, plans.get(db, pid))["gate"]
    assert gate["state"] == "ready" and row() == [("u_a", "signed_off", 1)]     # on the Library revision approved

    # A teammate's edit makes r2. A pick on it, before u_a approves r2, isn't after an approval:
    # theirs of r1 says nothing about r2.
    lib.rev += 1
    lib.content["sections"][0]["markdown"] = "Workers run anywhere."
    lib.votes = {"d1": {"org": ["u_a"]}}
    sd.sync(db, pid, **net)
    assert plans.get(db, pid)["rev"] == 2
    assert [p for p in picks() if p[2] == 2] == [("teammate:u_a", "org", 2, False)]
    asked(db, pid)                          # r2 is a draft until it goes out for approval as version 2
    assert row() == [("u_a", "waiting", None)]


@pytest.mark.variant("a share held under another org must say so instead of showing a stale review")
def test_a_share_from_this_account_in_another_org_says_so_instead_of_a_stale_review(db, parts, backend):
    # The author's account moved to another org (a joined team seat): every sync is refused here
    # before the Library is asked, so the review must say why, not keep reading as it last stood.
    pid, lib, net = parts
    share_asked(db, pid, TEAM, reviewers=[{"sub": "u_a", "required": True}], **net)
    _signed_in(backend, net["store"], features=list(TEAM_LOGIN), org_id="org_2")
    _server_says(backend, features=list(TEAM_LOGIN), org_id="org_2")
    sd.sync_open(db, **net)
    gate = plans.to_dto(db, plans.get(db, pid))["gate"]
    assert gate["unconfirmed"]["reason"] == plans.OTHER_ORG and not gate["unconfirmed"]["approval_held"]


def test_a_plan_with_no_sections_is_refused_before_anything_is_created(db, session, tmp_path, backend):
    boss, _ = session
    store = credentials.FileStore(tmp_path / "pro")
    login_as(backend, store, features=TEAM_LOGIN)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Just a title\n\nNo headings.", plan_id=waiting_draft(db))["id"]
    with db.tx() as c:      # a free-form plan from before the spine, with no ## headings
        c.execute("UPDATE plan_revisions SET sections='[]' WHERE plan_id=?", (pid,))
    Library(backend)
    with pytest.raises(RuntimeError):
        sd.share(db, pid, TEAM, client=auth.Client(None, backend), store=store)
    assert not sent(backend, "POST /analysis-docs") and sd.link(db, pid) is None


def test_decision_section_round_trips_to_reader_and_falls_back_for_older_servers(db, parts, session, backend):
    from brindle.pro import shared_reader

    pid, lib, net = parts
    # Newer server: the decision's section anchor goes up on share and revision and round-trips to the reader.
    sd.share(db, pid, TEAM, **net)
    assert sent(backend, "POST /analysis-docs")[0]["design"]["decisions"][0]["section"] == "summary"
    assert shared_reader.read(DOC, **net)["decisions"][0]["section"] == "summary"
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    assert sd.sync(db, pid, **net)["pushed"] is True
    assert sent(backend, f"POST {DESIGN}/revisions")[0]["decisions"][0]["section"] == "summary"
    assert shared_reader.read(DOC, **net)["decisions"][0]["section"] == "summary"

    # Older server rejecting extra fields (422): an unrelated field 422 is not resent,
    # whereas an unknown-field 422 resends once without section and remembers for the session.
    boss, _ = session
    boss2 = dataclasses.replace(boss, id="boss2", tmux_window="%2")
    db.add_agent(boss2)
    visual_offers.person_spoke(db, boss2, "Make another planning doc.")
    other = plans.propose(db, boss2, "# Older server", [{**DECISIONS[0], "section": "summary"}],
                          sections=[{"id": "summary", "title": "Summary", "markdown": SUMMARY}], plan_id=waiting_draft(db))["id"]
    lib.reject_section = {"error": "invalid_request", "fields": ["lede"]}
    creates_before = len(sent(backend, "POST /analysis-docs"))
    with pytest.raises(RuntimeError, match="invalid_request"):
        sd.share(db, other, TEAM, **net)
    assert len(sent(backend, "POST /analysis-docs")) == creates_before + 1
    assert sd.link(db, other) is None

    lib.reject_section = True
    creates_before = len(sent(backend, "POST /analysis-docs"))
    assert sd.share(db, other, TEAM, **net)["doc_id"] == DOC
    creates = sent(backend, "POST /analysis-docs")[creates_before:]
    assert len(creates) == 2
    assert "section" in creates[0]["design"]["decisions"][0]
    assert "section" not in creates[1]["design"]["decisions"][0]
    assert shared_reader.read(DOC, **net)["decisions"][0]["section"] == plan_docs.OPEN_QUESTIONS

    # Remembered for the session: the next revision omits section on the first try, and
    # lost-answer recovery still recognizes the landed revision even though the Library omits section.
    revs_before = len(sent(backend, f"POST {DESIGN}/revisions"))
    plan_docs.edit(db, other, 1, "summary", 0, "Workers", "Hosts")
    lib.lose_answer = True
    with pytest.raises(auth.AuthError):
        sd.sync(db, other, **net)
    lib.lose_answer = False
    assert sd.sync(db, other, **net)["pushed"] is True
    revs = sent(backend, f"POST {DESIGN}/revisions")[revs_before:]
    assert len(revs) == 1 and "section" not in revs[0]["decisions"][0]
    assert (sd.link(db, other)["remote_rev"], sd.link(db, other)["local_rev"]) == (2, 2)

    # Fresh session hitting 422 on a revision first: resends once without section and remembers.
    license.clear_cache()
    lib.reject_section = {"error": "invalid_request", "fields": ["<unknown>"]}
    revs_before = len(sent(backend, f"POST {DESIGN}/revisions"))
    plan_docs.edit(db, other, 2, "summary", 0, "Hosts", "Agents")
    assert sd.sync(db, other, **net)["pushed"] is True
    revs = sent(backend, f"POST {DESIGN}/revisions")[revs_before:]
    assert len(revs) == 2 and "section" in revs[0]["decisions"][0] and "section" not in revs[1]["decisions"][0]
    plan_docs.edit(db, other, 3, "summary", 0, "Agents", "Nodes")
    assert sd.sync(db, other, **net)["pushed"] is True
    assert len(sent(backend, f"POST {DESIGN}/revisions")[revs_before:]) == 3


@pytest.mark.parametrize("answer", [
    # As pawdelta.com's firewall did: the 403 names no error.
    pytest.param({}, marks=pytest.mark.variant(
        "the reported bug (plan v_a2dc46db3d0f): the background pass alone must record the refusal, tell the "
        "person and still send the comment made after it")),
    {"error": "forbidden"},     # the Library's own: this account may not write here, not a refusal of the text
])
def test_a_revision_the_firewall_refuses_for_good_is_told_to_the_person(db, parts, backend, monkeypatch, answer):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    # With a required reviewer, so the unsent revision keeps the build waiting.
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_1", "required": True}], **net)
    revise = lib.revise
    # A body holding a drawing never reaches the Library.
    backend.routes[f"POST {DESIGN}/revisions"] = lambda f, h: (403, answer) if "<svg" in json.dumps(f) else revise(f, h)
    plan_docs.edit(db, pid, 1, "summary", 0, "", "<svg><rect/></svg> ")
    plan_docs.comment(db, pid, 2, {"kind": "section", "section": "summary"}, "Looks right.")
    sd.sync_open(db, **net)
    sd.sync_open(db, **net)
    if answer:
        assert sd.link(db, pid)["text_refused"] is None
        return

    # Nobody clicked Approve, and the background pass alone must say the revision was refused: today the gate
    # only says it "hasn't reached the Library yet", the comment waits behind it, and each pass posts it again.
    asked(db, pid)                          # out for approval: a draft has no gate
    gate = plans.gate(db, plans.get(db, pid))
    assert sd.link(db, pid)["local_rev"] == 1 and gate["state"] in plans.GATE_SHUT
    assert gate["unconfirmed"] is not None
    assert [item["state"] for item in sd.author_delivery(db, pid)] != ["waiting"]


@pytest.mark.variant("Approve on a shared draft must first ask its named reviewers, as its own step, then approve and build")
def test_approving_a_shared_draft_through_the_app_asks_its_reviewers_then_approves_and_builds(
        db, parts, backend, monkeypatch):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_2", "required": False}], **net)    # named on the draft
    assert lib.reviewers == [] and plans.is_quiet(db, pid)

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        decided = app.post(f"/v1/plans/{pid}/decide", json={"approved": True, "rev": plans.get(db, pid)["rev"]})

    assert decided.status_code == 200, decided.json()
    assert lib.reviewers == [{"sub": "user_2", "required": False}]      # asked with the ask, its own step
    v = db.latest_plan_version(pid)
    assert (v["version"], v["state"], v["asked_by"]) == (1, plans.V_BUILDING, plan_docs.PERSON)
    assert plans.get(db, pid)["state"] == "approved"


@pytest.mark.variant("a reviewer ask the Library refuses on every pass must not stop the rest of the plan's sync")
def test_a_reviewer_ask_the_library_keeps_refusing_never_stops_the_plans_sync(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_1", "required": True}], **net)    # named on the draft
    backend.routes[f"PUT {DESIGN}/reviewers"] = lambda f, h: (403, {"error": "forbidden"})
    asked(db, pid)                          # the ask: user_1 is owed theirs, which the Library refuses

    assert sd.sync_open(db, **net) == 1     # the plan still syncs
    assert sd.link(db, pid)["reviewers_wanted"] is not None     # and user_1 is asked again next pass


def test_the_background_pass_posts_a_refused_text_again_only_when_its_turn_comes(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    sd.share(db, pid, TEAM, **net)
    revise = lib.revise
    backend.routes[f"POST {DESIGN}/revisions"] = lambda f, h: (403, {}) if "<svg" in json.dumps(f) else revise(f, h)
    plan_docs.edit(db, pid, 1, "summary", 0, "", "<svg><rect/></svg> ")
    # On the refused words: the Library's text doesn't have them, so the comment waits for it.
    plan_docs.comment(db, pid, 2, {"kind": "text", "section": "summary", "start": 0, "quote": "<svg>"}, "Drawn?")
    refused = lambda: [f for f in sent(backend, f"POST {DESIGN}/revisions") if "<svg" in json.dumps(f)]  # noqa: E731
    now = time.time()

    sd.sync_open(db, **net, now=now)
    sd.sync_open(db, **net, now=now + 60)
    assert len(refused()) == 1
    assert [item["state"] for item in sd.author_delivery(db, pid)] == [sd.WAITING_ON_TEXT]

    sd.sync_open(db, **net, now=now + sd.REFUSED_WAIT)      # its turn: posted once more
    assert len(refused()) == 2


def test_no_review_required_builds_with_library_behind(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    sd.share(db, pid, TEAM, **net)
    sd.sync(db, pid, **net)                 # the Library says: no reviewers, no org rules
    backend.routes[f"POST {DESIGN}/revisions"] = lambda f, h: (403, {})      # r2 never lands
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    asked(db, pid)                          # out for approval: a draft has no gate
    assert plans.gate(db, plans.get(db, pid))["state"] == "ready"

    # Build asks the Library first, which answers and refuses only the text: nothing to wait for.
    assert plans.decide(db, pid, 2, True, approval=PERSON_IN_APP, then_build=True)["state"] == "approved"
    assert sd.link(db, pid)["local_rev"] == 1


@pytest.mark.variant("pressing again while a send is in flight must not post the revision a second time")
def test_refused_gate_offers_resend(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_1", "required": True}], **net)
    revise = lib.revise
    backend.routes[f"POST {DESIGN}/revisions"] = lambda f, h: (403, {})
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    asked(db, pid)                          # out for approval: a draft has no gate
    sd.sync_open(db, **net)
    posts = lambda: len(sent(backend, f"POST {DESIGN}/revisions"))      # noqa: E731
    gate = lambda: plans.gate(db, plans.get(db, pid))["state"]          # noqa: E731
    assert (gate(), posts()) == ("refused", 1) and "refused" in plans.GATE_SHUT

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        press = lambda: app.post(f"/v1/plans/{pid}/sync", json={})      # noqa: E731 - what "Retry now" calls
        assert not press().is_success and (gate(), posts()) == ("refused", 2)     # posted once, refused again

        db.conn.execute("UPDATE plan_shares SET claimed_at=? WHERE plan_id=?", (time.time(), pid))
        assert press().json()["gate"]["state"] == "refused" and posts() == 2      # a send is in flight

        db.conn.execute("UPDATE plan_shares SET claimed_at=NULL WHERE plan_id=?", (pid,))
        backend.routes[f"POST {DESIGN}/revisions"] = revise
        assert press().json()["gate"]["state"] == "waiting" and posts() == 3      # landed: now the sign-off
