"""The Inbox's GitHub review requests (brindle.inbox_github), read with a fake GitHub."""

import pytest

from brindle import git, github_connect, inbox_github
from brindle.db import Workspace
from brindle.service import inbox


def request(event: str, repo: str = "Acme/App") -> dict:
    return {"id": "PR_1", "url": f"https://github.com/{repo}/pull/7", "title": "Cache the index", "isDraft": False,
            "state": "OPEN", "repository": {"nameWithOwner": repo},
            "timelineItems": {"nodes": [{"id": event, "createdAt": "2026-12-20T10:00:00Z", "actor": {"login": "ana"},
                                         "requestedReviewer": {"login": "Me"}}]}}


def answer(*prs: dict, login: str = "me", more: bool = False) -> inbox_github.Reading:
    search = {"pageInfo": {"hasNextPage": more}, "nodes": list(prs)}
    return inbox_github.parse({"data": {"viewer": {"login": login}, "search": search}})


def open_repo(db, tmp_path, name: str) -> str:
    repo = tmp_path / name
    repo.mkdir()
    git.run(["init", "-q"], repo)
    git.run(["remote", "add", "origin", f"git@github.com:acme/{name}.git"], repo)
    db.add_workspace(Workspace(name, str(repo), name, "main", "main", None, str(repo), None, "root", 1))
    return str(repo)


@pytest.fixture
def signed_in(db, tmp_path, monkeypatch):
    """One open repository on github.com, and gh's config naming who is signed in."""
    repo = open_repo(db, tmp_path, "app")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path))

    def sign_in(login: str | None) -> None:
        hosts = tmp_path / "hosts.yml"
        if login is None:
            hosts.unlink()
        else:
            hosts.write_text(f"github.com:\n    user: {login}\n")

    sign_in("me")
    return repo, sign_in


def rows(db, repo=None):
    return [i for i in inbox.items(db, repo, snapshot_rows=[]) if i.kind == "github_review"]


def changes(db) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'inbox.changed'").fetchone()[0]


def test_a_request_for_an_open_repository_is_a_needs_you_row(db, signed_in):
    repo, _ = signed_in
    found = answer(request("E1"), request("E9", "other/elsewhere"))
    asked = []
    inbox_github.refresh(db, reader=lambda repos: asked.append(repos) or found)
    item, = rows(db, repo)
    assert (item.detail, item.repository, item.from_name, item.inbox_group) == (
        "Cache the index", "Acme/App", "ana", "needs_you")
    assert item.url == "https://github.com/Acme/App/pull/7" and item.created_at
    inbox_github.refresh(db, reader=lambda _: found)
    assert changes(db) == 1      # the same rows again say nothing
    assert asked == [["acme/app"]]


@pytest.mark.parametrize("incomplete", [
    None,
    pytest.param(answer(more=True), marks=pytest.mark.variant("requests past the page aren't gone")),
])
def test_a_failed_or_incomplete_read_keeps_the_last_rows(db, signed_in, incomplete):
    inbox_github.refresh(db, reader=lambda _: answer(request("E1")))
    inbox_github.refresh(db, reader=lambda _: incomplete)
    assert len(rows(db)) == 1 and changes(db) == 1


def test_a_closed_repository_leaves_even_when_github_is_unreachable(db, signed_in, tmp_path):
    other = open_repo(db, tmp_path, "tool")
    inbox_github.refresh(db, reader=lambda _: answer(request("E1"), request("E9", "acme/tool")))
    git.run(["remote", "remove", "origin"], other)
    inbox_github.refresh(db, reader=lambda _: None)
    assert [i.repository for i in rows(db)] == ["Acme/App"]


def test_an_answer_for_another_account_than_the_computers_is_not_kept(db, signed_in):
    _, sign_in = signed_in
    inbox_github.refresh(db, reader=lambda _: answer(request("E1"), login="someone-else"))
    assert rows(db) == []
    sign_in("someone-else")
    assert rows(db) == []


@pytest.mark.parametrize("event, shown, dismissed", [
    pytest.param("E2", ["E2"], True, marks=pytest.mark.variant("asked again, then buried: not the dismissed request")),
    pytest.param(None, ["E1"], False,
                 marks=pytest.mark.variant("the look back gets nothing: the known request stays as it was")),
])
def test_a_request_buried_in_the_timeline_is_looked_back_for(db, signed_in, event, shown, dismissed):
    inbox_github.refresh(db, reader=lambda _: answer(request("E1")))
    if dismissed:
        inbox.dismiss_item(db, rows(db)[0].to_json())
    newer = request(event or "E1")
    others = request("E3")["timelineItems"]["nodes"]
    others[0]["requestedReviewer"] = {"login": "bo"}
    newer["timelineItems"], earlier = ({"pageInfo": {"hasPreviousPage": True, "startCursor": "c1"}, "nodes": others},
                                       newer["timelineItems"])
    bodies = [{"data": {"viewer": {"login": "me"}, "search": {"nodes": [newer]}}},
              {"data": {"p0": {"timelineItems": earlier} if event else None}}]
    inbox_github.refresh(db, reader=lambda repos: inbox_github.read_github(repos, ask=lambda _: bodies.pop(0)))
    assert [i.request_id for i in rows(db)] == shown


def test_another_account_never_sees_the_earlier_rows(db, signed_in):
    _, sign_in = signed_in
    inbox_github.refresh(db, reader=lambda _: answer(request("E1")))
    sign_in("someone-else")
    assert rows(db) == []        # before any refresh
    inbox_github.refresh(db, reader=lambda _: None)
    assert rows(db) == [] and changes(db) == 2


def test_signing_out_hides_cached_rows_until_the_same_account_returns(db, signed_in):
    repo, sign_in = signed_in
    inbox_github.refresh(db, reader=lambda _: answer(request("E1")))
    sign_in(None)
    assert rows(db) == rows(db, repo) == []
    inbox_github.refresh(db, reader=lambda _: None)
    assert changes(db) == 2

    sign_in("Me")
    assert [item.request_id for item in rows(db, repo)] == ["E1"]
    inbox_github.refresh(db, reader=lambda _: None)
    assert changes(db) == 3


def test_connecting_brindle_as_someone_else_hides_the_cli_accounts_rows(db, signed_in, monkeypatch):
    inbox_github.refresh(db, reader=lambda _: answer(request("E1")))
    monkeypatch.setattr(github_connect, "login", lambda: "bob")
    assert rows(db) == []


def test_dismissing_hides_that_request_not_a_later_one(db, signed_in):
    inbox_github.refresh(db, reader=lambda _: answer(request("E1")))
    inbox.dismiss_item(db, rows(db)[0].to_json())
    assert rows(db) == []
    inbox_github.refresh(db, reader=lambda _: answer(request("E2")))
    assert [i.request_id for i in rows(db)] == ["E2"]
