"""The Inbox's GitHub review requests (brindle.inbox_github), read with a fake GitHub."""

from functools import partial

import pytest

from brindle import git, github_connect, inbox_github, tmux
from brindle.daemon import routes_read
from brindle.db import Agent, Workspace
from brindle.service import inbox

refresh = partial(inbox_github.refresh, listed_repos=routes_read.listed_repos)


def request(event: str, repo: str = "Acme/App") -> dict:
    return {"id": "PR_1", "url": f"https://github.com/{repo}/pull/7", "title": "Cache the index", "isDraft": False,
            "state": "OPEN", "repository": {"nameWithOwner": repo},
            "timelineItems": {"nodes": [{"id": event, "createdAt": "2026-12-20T10:00:00Z", "actor": {"login": "ana"},
                                         "requestedReviewer": {"login": "Me"}}]}}


def search_page(*prs: dict, login: str = "me", cursor: str | None = None) -> dict:
    search = {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "nodes": list(prs)}
    return {"data": {"viewer": {"login": login}, "search": search}}


def answer(*prs: dict, login: str = "me", more: bool = False) -> inbox_github.Reading:
    return inbox_github.parse(search_page(*prs, login=login, cursor="next" if more else None))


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


@pytest.fixture
def close_temporary_chat(db, tmp_path, monkeypatch):
    temp = tmp_path / "temporary"
    temp.mkdir()
    monkeypatch.setattr(routes_read, "TEMP_ROOTS", (f"{temp}/",))
    open_repo(db, temp, "tool")
    server = tmux.current_server()
    db.add_agent(Agent("chat", "tool", "supervisor", "claude", None, "interactive", "running", "%1", None,
                       1, tmux_server=server))
    up = {"%1": True}

    def list_panes():
        panes = tmux.PaneSnapshot(server)
        panes.update(up)
        return panes

    monkeypatch.setattr(tmux, "list_panes", list_panes)
    return up.clear


def rows(db, repo=None):
    return [i for i in inbox.items(db, repo, snapshot_rows=[]) if i.kind == "github_review"]


def changes(db) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'inbox.changed'").fetchone()[0]


def test_a_request_for_an_open_repository_is_a_needs_you_row(db, signed_in):
    repo, _ = signed_in
    found = answer(request("E1"), request("E9", "other/elsewhere"))
    asked = []
    refresh(db, reader=lambda repos: asked.append(repos) or found)
    item, = rows(db, repo)
    assert (item.detail, item.repository, item.from_name, item.inbox_group) == (
        "Cache the index", "Acme/App", "ana", "needs_you")
    assert item.url == "https://github.com/Acme/App/pull/7" and item.created_at
    refresh(db, reader=lambda _: found)
    assert changes(db) == 1      # the same rows again say nothing
    assert asked == [["acme/app"]]


@pytest.mark.parametrize("incomplete", [
    None,
    pytest.param(answer(more=True), marks=pytest.mark.variant("requests past the page aren't gone")),
])
def test_a_failed_or_incomplete_read_keeps_the_last_rows(db, signed_in, incomplete):
    refresh(db, reader=lambda _: answer(request("E1")))
    refresh(db, reader=lambda _: incomplete)
    assert len(rows(db)) == 1 and changes(db) == 1


@pytest.mark.parametrize("last_page, expected", [
    pytest.param(search_page(request("later"), login="Me"), {"first", "later"}, id="complete"),
    pytest.param(None, {"kept"}, id="failed",
                 marks=pytest.mark.variant("a failed continuation leaves all kept rows intact")),
    pytest.param(search_page(login="someone-else"), {"kept"}, id="wrong-account",
                 marks=pytest.mark.variant("a continuation for another viewer invalidates the whole read")),
])
def test_search_reads_later_pages_before_replacing_kept_reviews(db, signed_in, last_page, expected):
    refresh(db, reader=lambda _: answer({**request("kept"), "url": "https://github.com/Acme/App/pull/2"}))
    first = {**request("first"), "url": "https://github.com/Acme/App/pull/3"}

    def ask(query):
        if 'after: "next"' in query:
            return last_page
        return search_page(first, cursor="next")

    refresh(db, reader=lambda repos: inbox_github.read_github(repos, ask=ask))
    assert {i.request_id for i in rows(db)} == expected
    assert changes(db) == (2 if "later" in expected else 1)


def test_search_keeps_rows_beyond_githubs_search_limit(db, signed_in):
    kept = {**request("kept"), "url": "https://github.com/Acme/App/pull/1001"}
    refresh(db, reader=lambda _: answer(kept))

    def ask(query):
        _, delim, cursor = query.partition('after: "page-')
        page = int(cursor.split('"', 1)[0]) if delim else 1
        prs = [{**request(f"E{number}"), "url": f"https://github.com/Acme/App/pull/{number}"}
               for number in range(100 * (page - 1) + 1, 100 * page + 1)]
        body = search_page(*prs, cursor=f"page-{page + 1}" if page < 10 else None)
        body["data"]["search"]["issueCount"] = 1001
        return body

    refresh(db, reader=lambda repos: inbox_github.read_github(repos, ask=ask))
    assert {i.request_id for i in rows(db)} == {"kept", *(f"E{number}" for number in range(1, 1001))}


def test_review_stays_visible_when_its_pr_is_updated_between_pages(db, signed_in):
    older = request("older")
    refresh(db, reader=lambda _: answer(older))
    newer = [{**request(f"E{number}"), "url": f"https://github.com/Acme/App/pull/{number}"}
             for number in range(100, 200)]

    def ask(query):
        if 'after: "next"' not in query:
            return search_page(*newer, cursor="next")
        # The older PR was updated during the read. In update order it moves to the
        # first page, displacing its last result to the continuation page.
        return search_page(newer[-1] if "sort:updated" in query else older)

    refresh(db, reader=lambda repos: inbox_github.read_github(repos, ask=ask))
    assert {"older", "E100"} <= {item.request_id for item in rows(db)}


def test_a_closed_repository_leaves_even_when_github_is_unreachable(db, signed_in, tmp_path):
    other = open_repo(db, tmp_path, "tool")
    refresh(db, reader=lambda _: answer(request("E1"), request("E9", "acme/tool")))
    git.run(["remote", "remove", "origin"], other)
    refresh(db, reader=lambda _: None)
    assert [i.repository for i in rows(db)] == ["Acme/App"]


@pytest.mark.variant("A checkout with its origin intact leaves the app before the refresh starts")
def test_temporary_checkout_loses_reviews_when_its_chat_exits(db, signed_in, close_temporary_chat):
    refresh(db, reader=lambda _: answer(request("E1"), request("E9", "acme/tool")))
    assert {i.repository for i in rows(db)} == {"Acme/App", "acme/tool"}

    close_temporary_chat()
    refresh(db, reader=lambda _: None)
    assert [i.repository for i in rows(db)] == ["Acme/App"]


def test_temporary_checkout_that_leaves_during_read_is_not_saved(db, signed_in, close_temporary_chat):
    def read(repos):
        assert "acme/tool" in repos
        close_temporary_chat()
        return answer(request("E1"), request("E9", "acme/tool"))

    refresh(db, reader=read)
    assert [i.repository for i in rows(db)] == ["Acme/App"]


def test_a_folder_that_switches_origin_during_read_gets_neither_review(db, signed_in, tmp_path):
    repo, _ = signed_in
    other = open_repo(db, tmp_path, "tool")

    def read(repos):
        git.run(["remote", "set-url", "origin", "git@github.com:acme/tool.git"], repo)
        return answer(request("E1"), request("E9", "acme/tool"))

    refresh(db, reader=read)
    assert rows(db, repo) == []
    assert [i.repository for i in rows(db, other)] == ["acme/tool"]


def test_an_answer_for_another_account_than_the_computers_is_not_kept(db, signed_in):
    _, sign_in = signed_in
    refresh(db, reader=lambda _: answer(request("E1"), login="someone-else"))
    assert rows(db) == []
    sign_in("someone-else")
    assert rows(db) == []


@pytest.mark.parametrize("event, shown, dismissed", [
    pytest.param("E2", ["E2"], True, marks=pytest.mark.variant("asked again, then buried: not the dismissed request")),
    pytest.param(None, ["E1"], False,
                 marks=pytest.mark.variant("the look back gets nothing: the known request stays as it was")),
])
def test_a_request_buried_in_the_timeline_is_looked_back_for(db, signed_in, event, shown, dismissed):
    refresh(db, reader=lambda _: answer(request("E1")))
    if dismissed:
        inbox.dismiss_item(db, rows(db)[0].to_json())
    newer = request(event or "E1")
    others = request("E3")["timelineItems"]["nodes"]
    others[0]["requestedReviewer"] = {"login": "bo"}
    newer["timelineItems"], earlier = ({"pageInfo": {"hasPreviousPage": True, "startCursor": "c1"}, "nodes": others},
                                       newer["timelineItems"])
    bodies = [search_page(newer), {"data": {"viewer": {"login": "me"},
                                          "p0": {"timelineItems": earlier} if event else None}}]
    refresh(db, reader=lambda repos: inbox_github.read_github(repos, ask=lambda _: bodies.pop(0)))
    assert [i.request_id for i in rows(db)] == shown


def test_another_account_never_sees_the_earlier_rows(db, signed_in):
    _, sign_in = signed_in
    refresh(db, reader=lambda _: answer(request("E1")))
    sign_in("someone-else")
    assert rows(db) == []        # before any refresh
    refresh(db, reader=lambda _: None)
    assert rows(db) == [] and changes(db) == 2


def test_signing_out_hides_cached_rows_until_the_same_account_returns(db, signed_in):
    repo, sign_in = signed_in
    refresh(db, reader=lambda _: answer(request("E1")))
    sign_in(None)
    assert rows(db) == rows(db, repo) == []
    refresh(db, reader=lambda _: None)
    assert changes(db) == 2

    sign_in("Me")
    assert [item.request_id for item in rows(db, repo)] == ["E1"]
    refresh(db, reader=lambda _: None)
    assert changes(db) == 3


def test_connecting_brindle_as_someone_else_hides_the_cli_accounts_rows(db, signed_in, monkeypatch):
    refresh(db, reader=lambda _: answer(request("E1")))
    monkeypatch.setattr(github_connect, "login", lambda: "bob")
    assert rows(db) == []


def test_dismissing_hides_that_request_not_a_later_one(db, signed_in):
    refresh(db, reader=lambda _: answer(request("E1")))
    inbox.dismiss_item(db, rows(db)[0].to_json())
    assert rows(db) == []
    refresh(db, reader=lambda _: answer(request("E2")))
    assert [i.request_id for i in rows(db)] == ["E2"]
