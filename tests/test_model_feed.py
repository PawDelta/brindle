"""The published model list: its daily fetch, and what it may add to the built-in catalog."""
import contextlib
import importlib.util
import io
import json
import threading
import urllib.request
from email.message import Message
from urllib.response import addinfourl

import pytest
from typer.testing import CliRunner

from brindle import (
    agents, airgap, cli, config, doctor, filelock, model_catalog, model_feed, model_names, pricing, private_file,
    updates, worker_models,
)

NOW = 1_800_000_000.0


def row(id="claude-opus-5-7", **changed):
    return {"id": id, "provider": "claude", "family": "Claude", "display": "Claude Opus 5.7", "maker": "Anthropic",
            "price": {"input": 3, "output": 15, "cache_write": 3.75, "cache_read": 0.15},
            "tiers": ["heavy", "advanced"], "aliases": ["opus"], "efforts": ["low", "high"], **changed}


def document(*rows, **changed):
    return {"schema": 1, "updated": "2026-12-22", "models": list(rows), **changed}


def keep(home, *rows, checked_at=NOW):
    home.mkdir(exist_ok=True)
    private_file.write_text(home / model_feed.FILE, json.dumps({**document(*rows), "checked_at": checked_at}))


@contextlib.contextmanager
def held_fetch(monkeypatch):
    """The list's fetch, held until the function this gives is called, which also waits for its
    thread (the end of the block does both too). Run on the caller's own thread it fails at once."""
    caller, before, answer = threading.current_thread(), set(threading.enumerate()), threading.Event()

    def fetch():
        if threading.current_thread() is caller:
            pytest.fail("the model list was fetched on the caller's own thread")
        answer.wait()
        return json.dumps(document(row())).encode()

    def finish():
        answer.set()
        for thread in set(threading.enumerate()) - before:
            if thread.name == "model-list":
                thread.join()

    monkeypatch.setattr(model_feed, "_fetch", fetch)
    try:
        yield finish
    finally:
        finish()


@pytest.fixture
def site(monkeypatch):
    """getbrindle.io as urllib reaches it: ``pages`` by URL, ``asked`` in order."""
    class Site(urllib.request.HTTPSHandler, urllib.request.HTTPHandler):
        pages: dict = {}
        asked: list = []
        now = NOW

        def https_open(self, request):
            Site.asked.append(request)
            code, value = Site.pages[request.full_url]
            if isinstance(value, BaseException):
                raise value
            headers = Message()
            if code == 302:
                headers["Location"] = value
                value = b""
            response = addinfourl(io.BytesIO(value), headers, request.full_url, code)
            response.msg = ""
            return response

        http_open = https_open      # so a followed downgrade shows in ``asked``, never on the network

    Site.pages, Site.asked = {}, []
    monkeypatch.delenv("BRINDLE_NO_UPDATE_CHECK")
    monkeypatch.setattr(model_feed, "build_opener", lambda *handlers: urllib.request.build_opener(*handlers, Site))
    monkeypatch.setattr(model_feed.time, "time", lambda: Site.now)
    return Site


def test_the_list_is_fetched_once_a_day_and_says_nothing_about_the_person(brindle_home, site):
    moved = "https://getbrindle.io/v1/models.json"
    site.pages = {model_feed.URL: (302, moved), moved: (200, json.dumps(document(row())).encode())}
    for _ in range(2):
        model_feed.refresh(brindle_home)
    assert [r.full_url for r in site.asked] == [model_feed.URL, moved]
    assert all(set(r.headers) == {"Accept", "User-agent"} and r.headers["User-agent"] == "brindle" and r.data is None
               for r in site.asked)
    assert model_catalog.ALIASES["opus"] == "claude-opus-5-7"

    site.now += model_feed.DAY
    model_feed.refresh(brindle_home)
    assert len(site.asked) == 4


@pytest.mark.parametrize("code, reply", [
    pytest.param(302, "https://example.com/models.json", marks=pytest.mark.variant(
        "a redirect to another host must not be followed")),
    (200, json.dumps(document(row("claude-opus-5-9"), padding="x" * model_feed.MAX_BYTES)).encode()),
    pytest.param(200, json.dumps(document(row("claude-opus-5-9"), schema=2)).encode(), marks=pytest.mark.variant(
        "a later schema may mean its rows differently, so none of them may be read")),
    (200, json.dumps(document(models={})).encode()),
    pytest.param(200, json.dumps(document(row("claude-opus-5-9", price=None), "claude-opus-5-9")).encode(),
                 marks=pytest.mark.variant("a list whose every row is malformed must not replace the good copy")),
    pytest.param(200, b"<html>", marks=pytest.mark.variant("an error page served as the list")),
    pytest.param(302, "http://getbrindle.io/models.json", marks=pytest.mark.variant(
        "a downgrade to plain HTTP would let the network rewrite the list")),
], ids=["other host", "too large", "later schema", "not a list", "all malformed", "not json", "plain http"])
def test_a_bad_reply_keeps_the_last_good_copy_and_counts_as_todays_check(brindle_home, site, code, reply):
    keep(brindle_home, row(), checked_at=NOW - model_feed.DAY)
    site.pages = {model_feed.URL: (code, reply)}
    for _ in range(2):
        model_feed.refresh(brindle_home)
    assert [r.full_url for r in site.asked] == [model_feed.URL]
    assert model_catalog.ALIASES["opus"] == "claude-opus-5-7"


@pytest.mark.parametrize("rows", [
    pytest.param([row("claude-opus-5-6")], marks=pytest.mark.variant(
        "a list with nothing newer than this brindle ships is a good one, not a malformed one")),
    pytest.param([], marks=pytest.mark.variant("an emptied list withdraws what it listed before")),
])
def test_a_list_that_adds_nothing_replaces_the_last_copy(brindle_home, site, rows):
    keep(brindle_home, row(), checked_at=NOW - model_feed.DAY)
    site.pages = {model_feed.URL: (200, json.dumps(document(*rows)).encode())}
    model_feed.refresh(brindle_home)
    assert model_catalog.ALIASES["opus"] == model_catalog.BUILTIN_ALIASES["opus"]


@pytest.mark.variant("a process that exits mid-request must not leave the next one to ask again the same day")
def test_an_interrupted_fetch_counts_as_todays_check(brindle_home, site, monkeypatch):
    keep(brindle_home, row(), checked_at=NOW - model_feed.DAY)
    site.pages = {model_feed.URL: (200, SystemExit())}
    with pytest.raises(SystemExit):
        model_feed.refresh(brindle_home)

    spec = importlib.util.find_spec(model_feed.__name__)
    next_process = importlib.util.module_from_spec(spec)        # shares nothing but the disk
    spec.loader.exec_module(next_process)
    monkeypatch.setattr(next_process, "build_opener", model_feed.build_opener)
    site.pages = {model_feed.URL: (200, json.dumps(document(row("claude-opus-5-8"))).encode())}
    next_process.refresh(brindle_home)
    assert len(site.asked) == 1
    assert next_process.listed().aliases["opus"] == "claude-opus-5-7"

    site.now += model_feed.DAY
    next_process.refresh(brindle_home)
    assert next_process.listed().aliases["opus"] == "claude-opus-5-8"


@pytest.mark.variant("the daemon looks every 30 seconds: a full disk must not turn that into a request each time")
def test_a_home_that_cannot_be_written_is_never_asked_for(brindle_home, site, monkeypatch):
    def full(path, text):
        raise OSError("no space left")

    monkeypatch.setattr(private_file, "write_text", full)
    site.pages = {model_feed.URL: (200, json.dumps(document(row())).encode())}
    model_feed.refresh(brindle_home)
    assert not site.asked


@pytest.mark.parametrize("why", [
    pytest.param("air-gap", marks=pytest.mark.variant("air-gap mode must make no request")),
    pytest.param("opted out", marks=pytest.mark.variant("the update opt-out covers this request too")),
    pytest.param("another process", marks=pytest.mark.variant("a second process must leave a running fetch alone")),
])
def test_no_request_is_made(brindle_home, site, monkeypatch, why):
    brindle_home.mkdir()
    with (brindle_home / "model-list.lock").open("a") as lock:
        if why == "air-gap":
            monkeypatch.setenv(airgap.ENV, "1")
        elif why == "opted out":
            monkeypatch.setenv("BRINDLE_NO_UPDATE_CHECK", "")
        else:
            filelock.acquire(lock)
        model_feed.refresh(brindle_home)
    assert not site.asked


@pytest.mark.variant("starting a session must start the fetch without waiting for it; a continue with nothing to "
                     "resume, over at once, must not use up the day's check")
def test_a_session_start_fetches_the_list_in_the_background(brindle_home, db, repo, site, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(updates, "newer_version", lambda **kw: None)
    monkeypatch.setattr(cli, "_resolve_supervisor", lambda *a, **kw: "claude")
    for name in ("_preflight", "_trust_codex_hook", "_cull_detached", "_local_models_detached",
                 "_settings_sync_detached"):
        monkeypatch.setattr(cli, name, lambda *a, **kw: None)
    monkeypatch.setattr(agents, "model_problem", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "_launch", lambda *a, **kw: None)
    with held_fetch(monkeypatch):
        assert CliRunner().invoke(cli.app, ["continue", "--no-attach"]).exit_code == 1
    assert not (brindle_home / model_feed.FILE).exists()

    with held_fetch(monkeypatch) as finish:
        started = CliRunner().invoke(cli.app, ["start", "--no-attach", "--yes", "--no-watch"])
        assert started.exit_code == 0, started.output
        assert model_catalog.ALIASES["opus"] == model_catalog.BUILTIN_ALIASES["opus"]
        finish()
        assert model_catalog.ALIASES["opus"] == "claude-opus-5-7"


def test_a_running_process_follows_the_list_everywhere(brindle_home):
    def seen():
        pick = worker_models.find("claude-opus")
        return (model_catalog.normalize("opus"), model_names.model_name("opus").display, pricing.price_for("opus").output,
                pick.label, model_catalog.newer_versions("claude-opus-5-5")[0],
                pricing.PRICES["opus"].output, model_names.MODELS["opus"].display,
                model_catalog.normalize("sonnet"), model_catalog.newer_versions("gpt-6.1-sol")[0])

    shipped, before = seen(), dict(model_catalog.CATALOG)
    keep(brindle_home, row(), row("claude-sonnet-5-10", display="Claude Sonnet 5.10", aliases=["sonnet"]),
         row("claude-sonnet-5-9", aliases=["sonnet"]),
         row("gpt-6.3-sol", provider="codex", family="GPT", maker="OpenAI", display="GPT‑6.3 Sol", aliases=[]))
    # The worker picker's label stays: which version its profile runs depends on the account.
    assert seen() == ("claude-opus-5-7", "Claude Opus 5.7", 15, "Claude Opus 5.6",
                      "claude-opus-5-7", 15, "Claude Opus 5.7", "claude-sonnet-5-10", "gpt-6.3-sol")
    order = list(model_catalog.CATALOG)
    assert order.index("claude-opus-5-7") + 1 == order.index("claude-opus-5-6")
    assert {key: model_catalog.CATALOG[key] for key in before} == before

    keep(brindle_home)
    assert seen() == shipped
    (brindle_home / model_feed.FILE).write_text("{")
    assert seen() == shipped
    keep(brindle_home, row(), checked_at=10 ** 400)     # more than a float holds
    assert model_catalog.normalize("opus") == "claude-opus-5-7"


@pytest.mark.variant("a listed version's own task sizes must not decide what a saved pick may do")
def test_a_saved_medium_pick_survives_a_version_listed_for_bigger_tasks(brindle_home, repo, monkeypatch):
    monkeypatch.setattr(doctor, "signed_in_providers", lambda: ["claude"])
    monkeypatch.setattr(worker_models, "_signed_in", None)
    config.set_user("routing_medium", "claude-opus")
    keep(brindle_home, row(tiers=["heavy", "advanced"]))
    assert model_catalog.lookup("opus").tiers == model_catalog.BUILTIN["claude-opus-5-6"].tiers
    cfg = config.load_repo_config(str(repo))
    assert cfg.routing["medium"] == ["dev.claude-opus"]
    assert cfg.routing_sources["medium"] == str(config.user_config_path())


@pytest.mark.parametrize("bad", [
    row("claude-opus-5-6", price=dict.fromkeys(("input", "output", "cache_write", "cache_read"), 0)),
    row("claude-opus-5-5-1"),
    row("claude-epic-6"),
    row("claude-opus-5-8", provider="codex"),
    row("claude-opus-5-8", maker="Someone"),
    row("claude-opus-5-8", price={"input": 3, "output": 15}),
    row("claude-opus-5-8", price={"input": float("nan"), "output": 1, "cache_write": 1, "cache_read": 1}),
    row("claude-opus-5-8", price={"input": True, "output": 1, "cache_write": 1, "cache_read": 1}),
    row("claude-opus-5-8", display="#(touch /tmp/x)"),
    row("claude-opus-5-8", efforts="high"),
    "claude-opus-5-8",
], ids=["built-in", "older", "new line", "other provider", "maker", "no price", "nan", "bool price",
        "display", "efforts", "not a row"])
@pytest.mark.variant("each row breaks a different rule, and must be dropped without the good row beside it")
def test_a_row_that_breaks_a_rule_is_dropped_alone(brindle_home, bad):
    keep(brindle_home, bad, row())
    assert model_catalog.CATALOG.keys() - model_catalog.BUILTIN.keys() == {"claude-opus-5-7"}
    assert model_catalog.ALIASES["opus"] == "claude-opus-5-7"
    assert model_catalog.CATALOG["claude-opus-5-6"] == model_catalog.BUILTIN["claude-opus-5-6"]


def test_an_alias_moves_only_within_its_own_line(brindle_home):
    keep(brindle_home, row(aliases=["sonnet", "claude-opus-4-0", "newest", 7]))
    assert "claude-opus-5-7" in model_catalog.CATALOG
    assert dict(model_catalog.ALIASES) == model_catalog.BUILTIN_ALIASES
