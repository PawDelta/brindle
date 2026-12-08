"""Each participant's view, read the way the app reads it.

The app's Library board is worked out in the app from daemon routes
(app/src/screens/Library/libraryStages.ts). ``stage_of`` is a line-for-line
port of its ``stageOf`` so the harness can say which column a card is in for
each person, from the same data: GET /v1/analysis-docs (the list), GET
/v1/analysis-docs/{id} (design, verdict, tasks) and GET /v1/inbox (the queue).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from harness import Installation, WebServer


def _live(tasks) -> list[dict]:
    """libraryStages.ts ``live``: the split's tasks less the cancelled ones."""
    return [t for t in (tasks or []) if t.get("state") != "cancelled"]


def doc_queue(inbox: list[dict]) -> dict[str, str]:
    """libraryStages.ts ``docQueue``."""
    queue: dict[str, str] = {}
    for item in inbox:
        if item.get("doc") is None:
            continue
        doc, kind = str(item["doc"]), item.get("kind")
        if kind == "review_requested":
            queue[doc] = "review"
        elif kind == "changes_requested" and queue.get(doc) != "review":
            queue[doc] = "changes"
        elif kind == "signed_off" and doc not in queue:
            queue[doc] = "signed"
    return queue


def _approved(record: dict | None) -> bool:
    """libraryStages.ts ``approved``."""
    design = (record or {}).get("design") or {}
    verdict = (record or {}).get("verdict") or {}
    return bool(verdict.get("approved") or (design.get("ready") and design.get("rev") is not None
                and any(s.get("rev") == design.get("rev") for s in design.get("sign_offs") or [])))


def stage_of(doc_id: str, queue: dict[str, str], record: dict | None) -> str:
    """libraryStages.ts ``stageOf`` (drafting, in-review, approved, building, shipped)."""
    record = record or {}
    # A shared plan's build, as the Library says: taking it leaves it Approved, Build moves it on.
    build = ((record.get("design") or {}).get("ownership") or {}).get("build")
    if isinstance(build, dict) and build.get("state") == "shipped":
        return "shipped"
    if build:
        return "building"
    tasks = _live(record.get("tasks"))
    if tasks and all(t.get("state") == "merged" for t in tasks):
        return "shipped"
    if any(t.get("state") != "queued" for t in tasks):
        return "building"
    design = record.get("design")
    if queue.get(doc_id) == "changes" and not (record.get("verdict") or {}).get("approved"):
        return "in-review"
    if _approved(record) or (not design and queue.get(doc_id) == "signed"):
        return "approved"
    design = design or {}
    if (queue.get(doc_id) in ("review", "changes") or record.get("shared_with") or design.get("reviewers")
            or design.get("pending_reviewers") or design.get("pending_policies")):
        return "in-review"
    return "drafting"


@dataclass
class Card:
    doc_id: str
    stage: str
    tasks: list[dict] = field(default_factory=list)
    record: dict = field(default_factory=dict)


class View:
    """What one person sees, through their own daemon (and, for the audit log, the server)."""

    def __init__(self, inst: Installation, server: WebServer) -> None:
        self.inst, self.server = inst, server

    @property
    def repo(self) -> str:
        return str(self.inst.checkout)

    def inbox(self) -> list[dict]:
        got = self.inst.call("GET", "/inbox", query={"repo": self.repo})
        return got if isinstance(got, list) else got.get("items", [])

    def docs(self) -> list[dict]:
        got = self.inst.call("GET", "/analysis-docs", query={"repo": self.repo})
        return got.get("docs", []) if isinstance(got, dict) else got

    def record(self, doc_id: str) -> dict:
        """The record as the app holds it: app/src/api/client.ts ``docDetail`` derives ``shared_with``
        from the daemon's ``scopes``, less the document's own ``scope``."""
        from urllib.parse import quote

        got = self.inst.call("GET", f"/analysis-docs/{quote(doc_id, safe='')}", query={"repo": self.repo})
        if isinstance(got, dict):
            home = got.get("scope")

            def same(a, b) -> bool:
                return isinstance(a, dict) and isinstance(b, dict) and a.get("kind") == b.get("kind") \
                    and a.get("id") == b.get("id")
            got["shared_with"] = [s for s in got.get("scopes") or [] if not home or not same(s, home)]
        return got

    def card(self, doc_id: str) -> Card:
        """The board card for ``doc_id`` as this person's app would place it."""
        record = self.record(doc_id)
        return Card(doc_id, stage_of(doc_id, doc_queue(self.inbox()), record), _live(record.get("tasks")), record)

    def board(self) -> dict[str, list[str]]:
        """Every saved design this person lists, by column."""
        queue = doc_queue(self.inbox())
        columns: dict[str, list[str]] = {}
        for d in self.docs():
            if d.get("draft"):
                continue
            columns.setdefault(stage_of(d["id"], queue, self.record(d["id"])), []).append(d["id"])
        return columns

    def plans(self) -> list[dict]:
        """This machine's local plans, from its sessions' snapshot."""
        got = self.inst.call("GET", "/snapshot")
        out = []
        for s in got.get("sessions", []) if isinstance(got, dict) else []:
            out += s.get("plans") or []
        return out

    def plan(self, plan_id: str) -> dict:
        return self.inst.call("GET", f"/plans/{plan_id}")

    def audit(self, kind: str | None = None, since: float | None = None) -> list[dict]:
        """The team org's audit log (from ``since``, epoch seconds), as an admin's account page reads it
        from the server, every page: the log pages oldest first, and on DynamoDB ``kind`` filters each
        page after its limit, so one page can be empty while later ones hold the entries."""
        from urllib.parse import urlencode

        query = {"limit": 200, **({"kind": kind} if kind else {}), **({"since": int(since)} if since else {})}
        items: list[dict] = []
        while True:
            path = f"/orgs/{self.server.seed['org_id']}/audit?{urlencode(query)}"
            status, got = self.server.api("GET", path, self.inst.person.name)
            if status != 200:
                return [{"error": status, "detail": got}]
            items += got.get("items") or []   # {"org_id", "items": [{"ts", "event", "actor", "ip", "detail"}], ...}
            if not got.get("next_cursor"):
                return items
            query["cursor"] = got["next_cursor"]
