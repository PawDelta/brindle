"""The analysis-doc library client: what is uploaded after a merge, the local
copy deleted only after a 200, and the cases where nothing is sent."""
import json
import sqlite3
import threading

import pytest

from brindle import airgap
from brindle.pro import analysis_brief
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, credentials
from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401 - fixtures
from test_pro_remote_learning import login_as

SOURCE = {"kind": "task", "ref": "feat"}


def write_doc(repo_root, branch="feat"):
    d = analysis_brief.docs_dir(str(repo_root), branch)
    (d / "notes").mkdir(parents=True)
    (d / "summary.md").write_text("the TTL is too short")
    (d / "notes" / "raw.md").write_text("raw numbers")
    return d


@pytest.fixture
def remote(backend):
    backend.docs, backend.switches, backend.status = [], {"store": "on", "assist": "on"}, 200   # opt-in
    stored = []

    def store(form, headers):
        backend.docs.append(dict(form))
        doc_id = f"d{len(backend.docs)}"
        if backend.status == 200:
            stored.append({"doc_id": doc_id, "source": form["source"]})
        return backend.status, {"id": doc_id, "version": 1}

    backend.routes["POST /analysis-docs"] = store
    backend.routes["GET /analysis-docs?scope_kind=user&scope_id=user_1"] = lambda f, h: (200, {"docs": stored})
    backend.routes["GET /me/analysis-docs/settings"] = lambda f, h: (200, {"switches": backend.switches})
    return backend


def uploader(tmp_path, remote, notices):
    store = credentials.FileStore(tmp_path / "pro")
    keys = credentials.FileStore(tmp_path / "pro", account="learning-keys")
    return ad.AnalysisDocs(str(tmp_path), client=auth.Client(None, remote), store=store, key_store=keys,
                           identity=lambda: "a" * 40, notice=notices.append, start_thread=False), store


@pytest.fixture
def landing_doc(db, tmp_path, remote, fixed_identity, monkeypatch):
    up, store = uploader(tmp_path, remote, [])
    login_as(remote, store, features=("analysis_docs",))
    monkeypatch.setitem(ad._instances, str(tmp_path), up)
    write_doc(tmp_path)
    doc, = ad.collect(str(tmp_path), "feat", SOURCE, landing=True)
    db.conn.execute("INSERT INTO landing_docs(repo_root, intent_id, part, document) VALUES (?, ?, ?, ?)",
                    (str(tmp_path), "intent", 0, json.dumps(doc.landing_snapshot())))
    return up


def test_landing_doc_replay_not_duplicated(db, remote, landing_doc, monkeypatch):
    db.conn.execute("CREATE TRIGGER interrupted BEFORE DELETE ON landing_docs "
                    "BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
    with monkeypatch.context() as first_sender:
        first_sender.setenv("LANDING_TEST_SECRET", SOURCE["ref"])
        with pytest.raises(sqlite3.IntegrityError):
            landing_doc._drain_landings(db.path)
    assert len(remote.docs) == 1
    assert SOURCE["ref"] not in remote.docs[0]["source"]["ref"]
    db.conn.execute("DROP TRIGGER interrupted")
    landing_doc._drain_landings(db.path)
    assert len(remote.docs) == 1
    assert not db.conn.execute("SELECT 1 FROM landing_docs").fetchone()


@pytest.mark.variant("reusing the checkout for another repository must preserve the collected document's repo key")
def test_landing_doc_pins_repo_identity(db, remote, landing_doc, monkeypatch):
    expected = landing_doc.keys.get(landing_doc.entitlement().org_id).repo_key(landing_doc._identity())
    monkeypatch.setattr(landing_doc, "_identity", lambda: "b" * 40)
    landing_doc._drain_landings(db.path)
    assert [doc["repo_key"] for doc in remote.docs] == [expected]


@pytest.mark.parametrize("status", [200, pytest.param(500, marks=pytest.mark.variant(
    "a failed upload must preserve every local document and omit the success receipt"))])
def test_merged_doc_uploads_and_local_copy_goes_only_after_a_200(status, tmp_path, remote, fixed_identity, db,
                                                                 monkeypatch):
    from brindle import agents, identity_lock, mcp_server, pipeline, procs
    from brindle.db import Agent, Workspace

    notices = []
    folder = write_doc(tmp_path)
    (folder / "big.md").write_text("x" * (ad.MAX_FILE + 1))     # can't go whole: neither sent nor deleted
    up, store = uploader(tmp_path, remote, notices)
    login_as(remote, store, features=("analysis_docs",))
    remote.status = status
    ws = Workspace("proj/feat", str(tmp_path), "feat", "main", "feat", "main",
                   str(tmp_path), None, "brindle-test", 1.0)
    db.add_workspace(ws)
    db.add_agent(Agent("sup", ws.id, "supervisor", "shell", None, "interactive", "processing", "", None, 1.0))
    monkeypatch.setattr(identity_lock, "ensure_workspace", lambda *a: None)
    monkeypatch.setattr(agents, "model_problem", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "_launch", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "same_server", lambda *a, **kw: False)
    monkeypatch.setattr(procs, "stop", lambda *a, **kw: None)
    worker = agents.spawn(db, ws, "developer", provider_name="shell", mode="handoff", parent_id="sup")
    monkeypatch.setattr(agents, "wait_for_result", lambda *a, **kw: "finished")
    assert "Worker" in mcp_server._await_worker(db, worker.id, wait_seconds=0)
    assert db.get_agent(worker.id) is None
    docs = pipeline._deliverables(db, ws)
    assert docs and docs[0].source == {**SOURCE, "session": "sup"}
    up.submit(docs)
    (folder / "summary.md").write_text("edited after it was read")  # not what was sent: kept
    assert up.flush()
    sent = remote.docs[0]
    assert sent["scope"] == {"kind": "user", "id": "user_1"}
    assert sent["source"] == {**SOURCE, "session": "sup"}
    from brindle import knowledge
    assert (("analysis_doc_updated", "d1", "uploaded") in knowledge.receipt(db, "sup")) == (status == 200)
    from test_daemon_api import AUTH, _get
    code, summary = _get("/v1/analysis-docs/session-summary", AUTH, "session=sup")
    assert code == 200 and summary["updated"] == int(status == 200)
    assert sent["files"] == [{"name": "notes/raw.md", "md": "raw numbers"},
                             {"name": "summary.md", "md": "the TTL is too short"}]
    assert len(sent["repo_key"]) == 64 and len(notices) == 1
    assert sorted(p.name for p in folder.rglob("*.md")) == (
        ["big.md", "summary.md"] if status == 200 else ["big.md", "raw.md", "summary.md"])


@pytest.mark.parametrize("case", ["airgap",
    pytest.param("unentitled", marks=pytest.mark.variant("upload requires the analysis-docs entitlement")),
    pytest.param("off", marks=pytest.mark.variant("the person's store opt-out prevents document upload")),
])
def test_nothing_sent(case, tmp_path, remote, fixed_identity, monkeypatch):
    write_doc(tmp_path)
    up, store = uploader(tmp_path, remote, [])
    login_as(remote, store, features=("learning",) if case == "unentitled" else ("analysis_docs",))
    if case == "airgap":
        monkeypatch.setattr(airgap, "enabled", lambda cfg=None: True)
    if case == "off":
        remote.switches = {"store": "off"}
    up.submit(ad.collect(str(tmp_path), "feat", SOURCE))
    up.flush()
    assert remote.docs == []
    if case == "off":
        # The sender remembered the local choice. A later merge must keep it out of the durable queue.
        monkeypatch.setitem(ad._instances, str(tmp_path), up)
        assert not ad.collect(str(tmp_path), "feat", SOURCE, landing=True)


@pytest.mark.parametrize("case", [pytest.param("airgap", marks=pytest.mark.variant(
    "the docs CLI must enforce repository airgap before making any request")), "unentitled"])
def test_docs_cli_sends_nothing(case, tmp_path, remote, monkeypatch):
    import json

    from typer.testing import CliRunner

    from brindle import git
    from brindle.cli import app

    sent = []
    monkeypatch.setattr(git, "main_repo_root", lambda path: str(tmp_path))
    monkeypatch.setattr(auth.UrllibTransport, "request", lambda self, *a: sent.append(a) or (200, {}))
    monkeypatch.setattr(airgap, "_armed", False)
    login_as(remote, credentials.default_store(), features=("learning",))
    if case == "airgap":
        login_as(remote, credentials.default_store(), features=("analysis_docs",))
        (tmp_path / ".brindle").mkdir()
        (tmp_path / ".brindle" / "config.json").write_text(json.dumps({"airgap": True}))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["docs", "show", "doc1"])
    assert result.exit_code == 1 and sent == []


@pytest.mark.parametrize("gate_ok, uploaded", [(True, 1), pytest.param(False, 0, marks=pytest.mark.variant(
    "a failed merge gate cannot publish branch documents"))])
def test_merge_uploads_the_branch_doc_only_when_it_merges(
        gate_ok, uploaded, db, remote, tmp_path, fixed_identity, monkeypatch):
    from brindle import codemap, codemap_docs, gates, git, pipeline, workspaces
    from brindle.db import Workspace

    write_doc(tmp_path, "feat/a")
    other = write_doc(tmp_path, "feat-a")      # a branch whose name differs only in "/": its own folder
    (tmp_path / "wt").mkdir()
    ws = Workspace("w1", str(tmp_path), "feat", "branch", "feat/a", "main", str(tmp_path / "wt"), None, "t", 0.0)
    db.add_workspace(ws)
    up, store = uploader(tmp_path, remote, [])
    login_as(remote, store, features=("analysis_docs",))
    monkeypatch.setitem(ad._instances, ws.repo_root, up)
    monkeypatch.setattr(git, "ahead_behind", lambda path, ref: (0, 1))
    monkeypatch.setattr(gates, "head", lambda w: "abc123")
    monkeypatch.setattr(workspaces, "sync_with_base", lambda w: workspaces.SyncResult("up_to_date"))
    monkeypatch.setattr(gates, "run", lambda *a, **k: gates.Report(sha="abc123") if gate_ok
                        else gates.Report().fail("checks failed"))
    monkeypatch.setattr(workspaces, "merge_back", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(codemap, "refresh_later", lambda *a, **k: None)
    monkeypatch.setattr(codemap_docs, "docs_refresh_note", lambda *a, **k: None)
    out = pipeline.merge(db, None, ws)
    up.flush()
    assert out.startswith("Merged" if gate_ok else "Not merged") and len(remote.docs) == uploaded
    assert len(list(other.rglob("*.md"))) == 2


@pytest.mark.variant("it tests conftest's own fixture, whose lines are not measured: an upload ran on into the next test")
def test_an_upload_still_under_way_is_finished_before_its_test_is_left(tmp_path, monkeypatch):
    """A merge's upload runs on the uploader's own thread, past the end of the test
    that merged: it is finished before the next test, which it would otherwise run
    in (its sign-in, warm token and database). conftest's library_uploads_end_on_leaving."""
    from conftest import library_uploads_end_on_leaving

    doc, sent, leaving = ad.Doc(files=[{"name": "a.md", "md": "# A"}], source={"kind": "branch"}), [], threading.Event()
    monkeypatch.setattr(ad.AnalysisDocs, "entitlement", lambda self: object())
    monkeypatch.setattr(ad.AnalysisDocs, "_send_one", lambda self, d: (leaving.wait(), sent.append(d)))
    try:
        with pytest.MonkeyPatch.context() as test:
            with library_uploads_end_on_leaving(test) as started:
                ad.on_merged(str(tmp_path), [doc])
                [up] = started.values()
                join = up.queue.join
                # Still under way as the test ends: it goes on only once leaving waits for it.
                monkeypatch.setattr(up.queue, "join", lambda: (leaving.set(), join())[1])
            assert sent == [doc]
    finally:
        leaving.set()       # never left blocked, whatever happened


@pytest.mark.parametrize("fmt, status", [("zip", 403), ("md", 200)])
def test_docs_export_writes_only_after_a_200(fmt, status, tmp_path, remote, monkeypatch):
    from typer.testing import CliRunner

    from brindle import git
    from brindle.cli import app

    monkeypatch.setattr(git, "main_repo_root", lambda path: str(tmp_path))
    monkeypatch.setattr(auth.UrllibTransport, "request", lambda self, m, url, form, headers: (
        remote.request(m, url, form, headers)))
    login_as(remote, credentials.default_store(), features=("analysis_docs",))
    if fmt == "md":
        body = b"# Title\n\xff"
        content_type = "text/markdown"
    elif fmt == "docx":
        body = b"PK\x03\x04\x00\xffdocx"
        content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    else:
        body = b"PK"
        content_type = "application/zip"
    export_path = f"GET /analysis-docs/doc1/export?format={fmt}&destination=download"
    if fmt == "md" and status == 200:
        parsed = auth.UrllibTransport._decode_response(status, body, content_type)[1]
        remote.routes[export_path] = [(status, parsed)]
    else:
        remote.routes[export_path] = [
            (status, {"content": body, "content_type": content_type} if status == 200
             else {"error": "destination_not_allowed"})]
    out = tmp_path / "out"
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["docs", "export", "doc1", "--format", fmt, "--out", str(out)])
    assert (result.exit_code, out.exists() and (out / f"doc1.{fmt}").read_bytes() == body) == (
        (0, True) if status == 200 else (1, False))
