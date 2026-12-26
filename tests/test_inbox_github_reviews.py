"""The Inbox's GitHub review requests (brindle.inbox_github), read with a fake GitHub."""

import pytest

from brindle import git, inbox_github
from brindle.db import Workspace
from brindle.service import inbox


def request(event: str, repo: str = "Acme/App") -> dict:
    return {"id": "PR_1", "url": f"https://github.com/{repo}/pull/7", "title": "Cache the index", "isDraft": False,
            "state": "OPEN", "repository": {"nameWithOwner": repo},
            "timelineItems": {"nodes": [{"id": event, "createdAt": "2026-12-20T10:00:00Z", "actor": {"login": "ana"},
                                         "requestedReviewer": {"login": "Me"}}]}}


def answer(*prs: dict, login: str = "me") -> inbox_github.Reading:
    return inbox_github.parse({"data": {"viewer": {"login": login}, "search": {"nodes": list(prs)}}})


@pytest.fixture
def signed_in(db, tmp_path, monkeypatch):
    """One open repository on github.com, and gh's config naming who is signed in."""
    repo = tmp_path / "app"
    repo.mkdir()
    git.run(["init", "-q"], repo)
    git.run(["remote", "add", "origin", "git@github.com:acme/app.git"], repo)
    db.add_workspace(Workspace("ws", str(repo), "app", "main", "main", None, str(repo), None, "root", 1))
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path))

    def sign_in(login: str) -> None:
        (tmp_path / "hosts.yml").write_text(f"github.com:\n    user: {login}\n")

    sign_in("me")
    return str(repo), sign_in


def rows(db, repo=None):
    return [i for i in inbox.items(db, repo, snapshot_rows=[]) if i.kind == "github_review"]


def changes(db) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'inbox.changed'").fetchone()[0]


def test_a_request_for_an_open_repository_is_a_needs_you_row(db, signed_in):
    repo, _ = signed_in
    found = answer(request("E1"), request("E9", "other/elsewhere"))
    inbox_github.refresh(db, reader=lambda: found)
    item, = rows(db, repo)
    assert (item.detail, item.repository, item.from_name, item.inbox_group) == (
        "Cache the index", "Acme/App", "ana", "needs_you")
    assert item.url == "https://github.com/Acme/App/pull/7" and item.created_at
    inbox_github.refresh(db, reader=lambda: found)
    assert changes(db) == 1      # the same rows again say nothing


def test_a_failed_read_keeps_the_last_rows(db, signed_in):
    inbox_github.refresh(db, reader=lambda: answer(request("E1")))
    inbox_github.refresh(db, reader=lambda: None)
    assert len(rows(db)) == 1 and changes(db) == 1


def test_another_account_never_sees_the_earlier_rows(db, signed_in):
    _, sign_in = signed_in
    inbox_github.refresh(db, reader=lambda: answer(request("E1")))
    sign_in("someone-else")
    assert rows(db) == []        # before any refresh
    inbox_github.refresh(db, reader=lambda: None)
    assert rows(db) == [] and changes(db) == 2


def test_dismissing_hides_that_request_not_a_later_one(db, signed_in):
    inbox_github.refresh(db, reader=lambda: answer(request("E1")))
    inbox.dismiss_item(db, rows(db)[0].to_json())
    assert rows(db) == []
    inbox_github.refresh(db, reader=lambda: answer(request("E2")))
    assert [i.request_id for i in rows(db)] == ["E2"]
