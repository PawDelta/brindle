"""The Share panel talks to the Library one person at a time."""

from starlette.testclient import TestClient

from brindle import doc_templates, plans, visual_offers
from brindle.daemon.app import build_app
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, credentials
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401
from test_doc_templates import DESIGN
from test_plans import AUTH, DECISIONS, TOKEN, asked, session  # noqa: F401
from test_pro_remote_learning import login_as
from plan_drafts import waiting_draft


class Library:
    def __init__(self, remote):
        self.reviewers = {}
        self.permissions = {}
        self.link = None
        self.scopes = []
        self.revoke_on_share = False
        self.conflict_on_share = False
        self.fail = "b"
        self.people = [{"id": sub, "display_name": sub.upper(), "email": f"{sub}@example.com",
                        "teams": [{"id": "core", "name": "Core"}], "role": "member",
                        "on_plan": False, "on_plan_role": None} for sub in ("a", "b")]
        path = "/analysis-docs/doc_1/design"
        remote.routes["POST /analysis-docs/doc_1/share"] = self.share
        remote.routes["GET /analysis-docs/doc_1"] = lambda f, h: (200, {"scopes": self.scopes})
        remote.routes[f"GET {path}"] = lambda f, h: (200, self.view())
        remote.routes[f"GET {path}/people"] = lambda f, h: (200, {"people": self.people})
        remote.routes[f"GET {path}/people?q=a&team=core&role=member&on_plan=false"] = lambda f, h: (200, {"people": self.people[:1]})
        for sub in ("a", "b"):
            remote.routes[f"PUT {path}/permissions/{sub}"] = lambda f, h, sub=sub: self.put(sub, f)
            remote.routes[f"DELETE {path}/reviewers/{sub}"] = lambda f, h, sub=sub: self.remove(sub)
        remote.routes[f"GET {path}/share-link"] = lambda f, h: (200, {"link": self.link})
        remote.routes[f"POST {path}/share-link"] = self.create_link
        remote.routes[f"PUT {path}/share-link"] = self.update_link

    def view(self):
        return {"rev": 1, "title": "Design", "lede": "", "ask": None,
                "sections": [{"id": "summary", "title": "Summary", "kind": "markdown", "markdown": "A design."}], "decisions": [], "split": [],
                "reviewers": [{"sub": sub, "required": required} for sub, required in self.reviewers.items()],
                "permissions": self.permissions,
                "sign_offs": [], "pending_reviewers": list(self.reviewers), "policy_reviewers": [], "ready": False}

    def share(self, form, headers):
        scope = form["scope"]
        others = [s for s in self.scopes if (s["kind"], s["id"]) != (scope["kind"], scope["id"])]
        present = len(others) != len(self.scopes)
        if self.revoke_on_share:
            self.revoke_on_share = False
            self.scopes = others
            present = False
        if form.get("only_if_exists") and not present:
            return 409, {"error": "conflict", "error_description": "the scope is no longer shared"}
        if self.conflict_on_share:
            self.conflict_on_share = False
            return 409, {"error": "conflict", "error_description": "the design changed concurrently; read it again"}
        self.scopes = others
        self.scopes.append({**scope, "access": form.get("access", "comment")})
        return 200, {"id": "doc_1", "scopes": self.scopes, "design": self.view()}

    def put(self, sub, form):
        if self.fail == sub:
            return 409, {"error": "conflict"}
        self.reviewers[sub] = form["sign_off"] == "required"
        self.permissions[sub] = {"can_edit": False, **self.permissions.get(sub, {}), "can_comment": True, "can_suggest": True}
        return 200, self.view()

    def remove(self, sub):
        self.reviewers.pop(sub, None)
        return 200, self.view()

    def create_link(self, form, headers):
        self.link = {"url": "https://plans.pawdelta.com/b/dsl_one", "access": "anyone", "created_at": 1,
                     "permission": form.get("permission", "view")}
        return 200, {"link": self.link}

    def update_link(self, form, headers):
        self.link.update(form)
        return 200, {"link": self.link}


def test_share_panel_proxies_preserve_other_people_on_failure_and_update_link_access(
        db, session, tmp_path, backend, monkeypatch, pro_env):
    store = credentials.FileStore(tmp_path / "pro")
    login_as(backend, store, features=("analysis_docs", "analysis_docs_team"))
    monkeypatch.setattr(ad, "_session", lambda *a: (auth.Client(None, backend), store))
    library = Library(backend)
    formats = doc_templates.LocalStore()
    levels = {"org": {"templates": [DESIGN]}, "team:infra": {"blocks": ["sign_off"]}}
    monkeypatch.setattr(formats, "_levels", lambda: levels)
    monkeypatch.setattr(doc_templates, "store", lambda: formats)
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Design", DECISIONS, plan_id=waiting_draft(db))["id"]
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, local_rev, remote_rev) VALUES (?, 'doc_1', 'user_1', 1, 1)", (pid,))
    asked(db, pid)                  # out for approval: reviewers named on it are asked at once
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        core = {"kind": "group", "id": "core"}
        infra = {"kind": "group", "id": "infra"}
        for team, access in ((core, "view"), (infra, "comment"), (core, "comment")):
            shared = app.post(f"/v1/plans/{pid}/share", json={"scope": team, "access": access})
            assert shared.status_code == 200, shared.json()
        assert doc_templates.team_of(db, pid) == "infra"

        # A new format rule would block another initial share to Core. Its existing share can still be edited.
        levels["team:core"] = {"blocks": ["share"]}
        changed = app.post(f"/v1/plans/{pid}/share", json={"scope": core, "access": "edit"})
        assert changed.status_code == 200, changed.json()
        assert app.get(f"/v1/plans/{pid}/access").json()["scopes"] == [
            {**infra, "access": "comment"}, {**core, "access": "edit"},
        ]
        assert doc_templates.format_for(db, pid)["blocks"] == ["sign_off"]

        library.conflict_on_share = True
        conflict = app.post(f"/v1/plans/{pid}/share", json={"scope": core, "access": "comment", "only_if_exists": True})
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "conflict"
        assert {**core, "access": "edit"} in app.get(f"/v1/plans/{pid}/access").json()["scopes"]

        library.revoke_on_share = True
        for settings in ({}, {"only_if_exists": True}):  # revoked at commit, then already gone
            changed = app.post(f"/v1/plans/{pid}/share", json={"scope": core, "access": "comment", **settings})
            assert changed.status_code == 200, changed.json()
            assert app.get(f"/v1/plans/{pid}/access").json()["scopes"] == [{**infra, "access": "comment"}]
        for base in ("/v1/library/designs/doc_1", f"/v1/plans/{pid}"):
            got = app.get(f"{base}/people?q=a&team=core&role=member&on_plan=false")
            assert got.status_code == 200 and got.json()["people"] == library.people[:1]
            added = app.put(f"{base}/reviewers/a", json={"required": True})
            assert added.status_code == 200, added.json()
            assert app.put(f"{base}/reviewers/a", json={"required": None}).status_code == 400
            assert library.reviewers == {"a": True}
            failed = app.put(f"{base}/reviewers/b", json={"required": False})
            assert failed.status_code == 409
            assert library.reviewers == {"a": True}
            library.fail = None
            assert app.put(f"{base}/reviewers/b", json={"required": False}).status_code == 200
            assert library.reviewers == {"a": True, "b": False}
            assert app.delete(f"{base}/reviewers/a").status_code == 200
            assert library.reviewers == {"b": False}
            assert app.delete(f"{base}/reviewers/b").status_code == 200
            library.fail = "b"
            link = app.post(f"{base}/share-link", json={"permission": "comment"}).json()["link"]
            assert link["permission"] == "comment"
            for permission in ("edit", "view"):
                changed = app.put(f"{base}/share-link", json={"permission": permission})
                assert changed.status_code == 200
                assert changed.json()["link"]["permission"] == permission
                assert changed.json()["link"]["url"] == link["url"]
