"""Review escapes (approved, merged work that later proves broken) and the
``second_review`` config that asks for another reviewer on heavier work."""
import json
import time
from pathlib import Path

import pytest

from conftest import sh
from fast_repo import build_repo, copy_tree, moved, no_screen_gap, repo_template, scratch_db  # noqa: F401
from portable import exists, py
from brindle import agents, autopilot, bus, config, escapes, gates, history, workspaces

REAL_REQUEST_REVIEW = agents.request_review
from brindle.config import RepoConfig
from brindle.db import Agent, Task


def add(db, ws, agent_id, mode, profile="developer", parent=None, status="idle", **kw):
    db.add_agent(Agent(agent_id, ws.id, profile, "claude", parent, mode, status, "@0", None,
                       time.time(), **kw))


def escape_rows(db, repo):
    return db.list_history(str(repo), "escape")


# -- signal (a): a milestone that passed now fails after a merge ---------------


@pytest.fixture
def goal(db, repo):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "boss", "interactive", "supervisor", status="processing")
    db.add_autopilot("boss")
    # A second milestone that never passes keeps the goal open between checks.
    autopilot.set_goal(db, "boss", "Settings", [("API", exists("api.txt"), None),
                                                 ("UI", exists("never.txt"), None)])
    return ws


def merge_branch(repo, name, remove=None):
    sh(f"git switch -qc {name}", repo)
    if remove:
        sh(f"git rm -q {remove}", repo)
    else:
        (repo / f"{name.replace('/', '-')}.txt").write_text("x")
        sh("git add -A", repo)
    sh(f"git commit -qm {name.replace('/', '-')}", repo)
    sh("git switch -q -", repo)
    sh(f"git merge -q --no-ff {name} -m \"Merge branch '{name}'\"", repo)


def test_the_same_regression_is_recorded_once(db, repo, goal):
    (repo / "api.txt").write_text("")
    sh("git add -A && git commit -qm api", repo)
    off = RepoConfig(goal_audit=False)
    autopilot.check_milestones(db, "boss", goal, cfg=off)
    merge_branch(repo, "feat/bad", remove="api.txt")
    autopilot.check_milestones(db, "boss", goal, cfg=off)
    autopilot.check_milestones(db, "boss", goal, cfg=off)   # still failing: nothing new
    assert len(escape_rows(db, repo)) == 1


# -- signal (b): a completion audit with gaps names a merged branch ------------


def test_audit_gaps_naming_no_merged_branch_record_nothing(db, repo, goal):
    history.record(db, str(repo), "merge", branch="feat/ui", task="merge feat/ui into main")
    for report in ("The settings page is missing entirely.", "feat/ui-extra is not merged and unrelated."):
        db.update_autopilot("boss", state="auditing")
        autopilot.record_audit(db, "boss", False, report)
        assert report in db.get_autopilot("boss").audit_history
    assert escape_rows(db, repo) == []


# -- second_review -------------------------------------------------------------


@pytest.fixture(scope="module")
def feat_template(tmp_path_factory):
    """The repo with a ``feat`` worktree one commit (new.py) ahead, made once."""
    base = tmp_path_factory.mktemp("feat-template")
    repo_ = build_repo(base)
    with scratch_db(tmp_path_factory.mktemp("feat-template-home")) as db_:
        ws = workspaces.create(db_, str(repo_), "feat").workspace
    (Path(ws.path) / "new.py").write_text("x = 1\n")
    sh("git add new.py && git -c user.name=t -c user.email=t@example.com commit -qm work", Path(ws.path))
    return base, ws


@pytest.fixture
def repo(request, repo_template, tmp_path):
    """conftest's repo; with the ``feat`` worktree for the tests that use ``piped``."""
    if "piped" in request.fixturenames:
        return copy_tree(request.getfixturevalue("feat_template")[0], tmp_path)
    return copy_tree(repo_template, tmp_path)


@pytest.fixture
def piped(db, repo, tmp_path, feat_template, monkeypatch):
    def setup(second=None, weight="heavy"):
        cfg = {"review": True, "auto_merge_default_branch": True}
        if second is not None:
            cfg["second_review"] = second
        (repo / ".brindle").mkdir(exist_ok=True)
        (repo / ".brindle" / "config.json").write_text(json.dumps(cfg))
        root = workspaces.adopt_root(db, str(repo))
        add(db, root, "boss", "interactive", "supervisor", status="processing")
        ws = moved(feat_template[1], feat_template[0], tmp_path)
        db.add_workspace(ws)
        add(db, ws, "w1", "assign", parent="boss", status="processing")
        db.add_task(Task("t1", str(repo), "w1", "boss", root.id, "developer", "do it", "assign", 1,
                         "feat", None, None, None, "started", time.time(), weight=weight))
        return ws

    started = []

    def fake_review(db_, caller, ws_, profile=None, focus=None, cfg=None, **kw):
        agent_id = f"rev{len(started)}"
        add(db_, ws_, agent_id, "review", profile or "reviewer", parent=caller.id)
        db_.update_agent(agent_id, review_slot=profile if kw.get("second") else "")   # as _request_review
        started.append(profile)
        return db_.get_agent(agent_id)

    monkeypatch.setattr(agents, "request_review", fake_review)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "reconcile", lambda db_, a, **kw: a)
    monkeypatch.setattr(agents, "warm_checks", lambda ws_: None)
    monkeypatch.setattr(agents, "close_later", lambda agent_id, delay=5.0: None)
    monkeypatch.setattr(agents, "_detach", lambda argv: None)
    monkeypatch.setattr(agents, "_stop", lambda db_, a: None)
    monkeypatch.setattr(agents, "unusable", lambda p, *a, **k: "not installed" if p == "antigravity" else None)
    return setup, started


def merged(repo):
    return "new.py" in sh("git ls-tree --name-only HEAD", repo)


@pytest.mark.parametrize("moved", [True])
def test_a_weight_without_a_second_reviewer_gets_one_review(db, repo, piped, moved):
    setup, started = piped
    ws = setup(second={"heavy": "review.gpt"}, weight="light")
    agents.report_result(db, "w1", "added new.py")
    assert started == [None]
    if moved:   # the branch moves on, and is reported again, before rev0's verdict lands
        db.update_agent("rev0", review_sha=gates.head(ws))
        (Path(ws.path) / "later.py").write_text("y = 2\n")
        sh("git add later.py && git commit -qm later", Path(ws.path))
        agents.report_result(db, "w1", "added later.py")
        db.update_agent("rev1", review_sha=gates.head(ws))
    agents.submit_review(db, "rev0", True, "lgtm")
    if moved:   # the new head needs a review of its own, and its pipeline is untouched
        assert not merged(repo) and gates.verdict(db, ws.id, gates.head(ws)) is None
        assert db.get_agent("w1").pipeline == "reviewing"
        agents.submit_review(db, "rev1", True, "lgtm")
        assert merged(repo)
        return
    assert merged(repo)
    assert [(e["kind"], e["agent_id"]) for e in bus.tail(db, kinds=(
        "agent.reported", "review.submitted", "pipeline.merged"))] == [
        ("agent.reported", "w1"), ("review.submitted", "rev0"), ("pipeline.merged", "w1"),
        ("agent.reported", "rev0")]


def test_second_review_needs_both_approvals_before_it_merges(db, repo, piped):
    setup, started = piped
    ws = setup(second={"heavy": "review.gpt"})
    agents.report_result(db, "w1", "added new.py")
    assert started == ["review.claude-sonnet.high", "review.gpt"]   # both carry a concrete profile
    agents.submit_review(db, "rev0", True, "lgtm")
    assert not merged(repo) and db.get_agent("w1").pipeline == "reviewing"
    agents.submit_review(db, "rev1", True, "also lgtm")
    assert merged(repo) and db.get_workspace(ws.id) is None


@pytest.mark.parametrize("slot", [
    pytest.param(None, marks=pytest.mark.variant("a second review arriving first cannot bypass the primary approval")),
    pytest.param("", marks=pytest.mark.variant("#216 fallback race: two profiles approve only the primary slot")),
])
def test_the_second_reviewer_approving_first_still_waits_for_the_other(db, repo, piped, slot):
    setup, started = piped
    setup(second={"heavy": "review.gpt"})
    agents.report_result(db, "w1", "added new.py")
    if slot is not None:
        # #216: a fallback and a late original verdict can both approve the
        # same slot, even when their reviewer profiles differ.
        for rid in ("rev0", "rev1"):
            db.update_agent(rid, review_slot=slot)
    agents.submit_review(db, "rev1", True, "codex approves")
    assert not merged(repo) and db.get_agent("w1").pipeline == "reviewing"
    agents.submit_review(db, "rev0", True, "reviewer approves")
    if slot is None:
        assert merged(repo)
    else:
        assert not merged(repo) and db.get_agent("w1").pipeline == "reviewing"


@pytest.mark.parametrize("rejected_second", [True])
def test_either_reviewer_asking_for_changes_blocks_the_merge(db, repo, piped, monkeypatch, rejected_second):
    """#216: only a new verdict in the rejected slot can replace its rejection,
    even when the replacement reviewer uses the other slot's profile."""
    setup, _started = piped
    ws = setup(second={"heavy": "review.gpt"})
    db.update_agent("w1", result="added new.py", pipeline="reviewing")
    monkeypatch.setattr(agents, "request_review", REAL_REQUEST_REVIEW)
    spawned = []

    def fake_spawn(db_, ws_, profile, **kw):
        spawned.append(f"s{len(spawned)}")
        add(db_, ws_, spawned[-1], "review", profile, parent=kw.get("parent_id"), review_sha=kw.get("review_sha"))
        return db_.get_agent(spawned[-1])

    monkeypatch.setattr(agents, "spawn", fake_spawn)
    monkeypatch.setattr(agents, "_review_profile", lambda db_, ws_, profile, cfg, **kw: profile or "reviewer")
    monkeypatch.setattr(agents, "_review_kill_switch", lambda ws_: None)
    boss, cfg = db.get_agent("boss"), config.load_repo_config(repo)
    rejected_profile = "review.gpt" if rejected_second else "reviewer"
    other_profile = "reviewer" if rejected_second else "review.gpt"
    rejected = agents.request_review(db, boss, ws, rejected_profile, cfg=cfg, second=rejected_second)
    agents.submit_review(db, rejected.id, False, "missing a test")
    assert db.get_agent("w1").pipeline == "fixing"
    other = agents.request_review(db, boss, ws, other_profile, cfg=cfg, second=not rejected_second)
    agents.submit_review(db, other.id, True, "lgtm")   # a late approval can't outvote it
    assert not merged(repo) and db.get_agent("w1").pipeline == "fixing"
    assert db.latest_review(ws.id, gates.head(ws)) is not None
    again = agents.request_review(db, boss, ws, "review.gpt", cfg=cfg, second=rejected_second)
    assert spawned == ["s0", "s1", "s2"] and again.id == "s2"
    agents.submit_review(db, again.id, True, "test added")
    assert merged(repo)


@pytest.mark.variant("a counter, not a branch: two rejecting reviewers on one report counted two rounds (0.6.3 stress test)")
def test_both_reviewers_asking_for_changes_is_one_fix_round(db, repo, piped):
    """Two verdicts on one report send the worker both sets of findings, but
    count one round: the second must not bring the cap, or the tests-only
    waiver, a round early."""
    setup, _ = piped
    setup(second={"heavy": "review.gpt"})
    agents.report_result(db, "w1", "added new.py")
    agents.submit_review(db, "rev0", False, "missing a test")
    agents.submit_review(db, "rev1", False, "new.py:1 is wrong")
    assert db.get_agent("w1").pipeline == "fixing"
    assert db.get_agent("w1").pipeline_rounds == 1


@pytest.mark.variant("race: a commit pushed while the reviewer is reading must not inherit its approval")
def test_a_commit_during_review_gets_no_approval(db, repo, piped):
    setup, _ = piped
    ws = setup(weight="light")
    agents.report_result(db, "w1", "added new.py")
    reviewed = gates.head(ws)
    db.update_agent("rev0", review_sha=reviewed)
    (Path(ws.path) / "new.py").write_text("x = 2\n")
    sh("git commit -qam unreviewed", Path(ws.path))
    agents.submit_review(db, "rev0", True, "lgtm")
    assert db.latest_review(ws.id, reviewed).approved
    assert db.latest_review(ws.id, gates.head(ws)) is None
    assert not merged(repo)


@pytest.mark.variant("parallel review requests must not deduplicate away the other required review slot")
def test_both_reviewers_start_even_with_checks(db, repo, piped, monkeypatch):
    from brindle import knowledge
    from brindle.pro import analysis_brief

    setup, _ = piped
    ws = setup(second={"heavy": "review.gpt"})
    cfg = json.loads((repo / ".brindle" / "config.json").read_text())
    (repo / ".brindle" / "config.json").write_text(json.dumps({**cfg, "checks": [py("pass")]}))   # `true`, which cmd.exe lacks
    # The real request_review, not the fixture's fake. Never monkeypatch.undo():
    # it would also drop BRINDLE_HOME and run against the real ~/.brindle.
    monkeypatch.setattr(agents, "request_review", REAL_REQUEST_REVIEW)
    spawned = []

    def fake_spawn(db_, ws_, profile, **kw):
        add(db_, ws_, f"s{len(spawned)}", "review", profile, parent=kw.get("parent_id"),
            review_sha=kw.get("review_sha"))
        spawned.append(profile)
        return db_.get_agent(f"s{len(spawned) - 1}")

    detached = []
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "_detach", detached.append)
    monkeypatch.setattr(agents, "_review_profile", lambda db_, ws_, profile, cfg, **kw: profile or "reviewer")
    monkeypatch.setattr(agents, "_review_kill_switch", lambda ws_: None)
    cfg = config.load_repo_config(repo)
    cited = [(analysis_brief.DOC_ITEM, "review-doc", "4")]
    monkeypatch.setattr(analysis_brief, "review_context", lambda *a, **kw: ("brief", cited))
    parent = db.get_agent("boss")
    agents.start_review(db, parent, ws, "reviewer", None, cfg)
    agents.start_review(db, parent, ws, "review.gpt", None, cfg, second=True)
    assert len(detached) == 2 and spawned == []   # neither swallowed by the other's process
    # Whichever detached process gets there first, the other still isn't deduped away.
    agents.review_after_checks(db, "boss", ws, "review.gpt", cfg=cfg,
                               request_id=detached[1][-1], second=True)
    agents.review_after_checks(db, "boss", ws, "reviewer", cfg=cfg,
                               request_id=detached[0][-1])
    assert sorted(spawned) == ["review.gpt", "reviewer"]
    assert (analysis_brief.SESSION_DOC_ITEM, "review-doc", "4") in knowledge.receipt(db, "boss")
    assert (analysis_brief.DOC_ITEM, "review-doc", "4") in knowledge.receipt(db, "s0")


# -- review-depth suggestions --------------------------------------------------


@pytest.fixture
def pro(monkeypatch):
    from brindle.pro import license

    monkeypatch.setattr(license, "has", lambda f: f == "cost")


def seed(db, repo, weight, n, reviewer="reviewer", escaped=0, tag=None):
    """``n`` merged branches of ``weight`` reviewed by ``reviewer``, ``escaped`` of them escaped."""
    tag = tag or f"{weight}-{reviewer}"
    for i in range(n):
        branch, agent = f"feat/{tag}-{i}", f"{tag}-{i}"
        db.add_routing_decision(str(repo), task_id=f"t-{agent}", agent_id=agent, weight=weight,
                                baseline_profile="developer", profile="developer", learned=False)
        db.add_history(str(repo), "worker_result", agent_id=agent, branch=branch, profile="developer")
        history.record(db, str(repo), "review", branch=branch, profile=reviewer)
        history.record(db, str(repo), "merge", branch=branch, task=f"merge {branch} into main")
        if i < escaped:
            escapes.record(db, str(repo), branch, "audit", "gaps")


def suggestions(db, repo, second=None, **kw):
    return escapes.review_depth_suggestions(db, str(repo), second or {}, **kw)


def test_no_escapes_over_twenty_merges_suggests_dropping_the_second_review(db, repo, pro):
    seed(db, repo, "heavy", 20)
    assert suggestions(db, repo, {"heavy": "review.gpt"}) == [
        'drop the second review for heavy (20 merges, no escapes in 90 days): '
        'remove "heavy" from "second_review"']


def test_no_entitlement_means_no_suggestions(db, repo, monkeypatch):
    from brindle.pro import license

    monkeypatch.setattr(license, "has", lambda f: False)
    seed(db, repo, "heavy", 10, escaped=5)
    seed(db, repo, "light", 20)
    assert suggestions(db, repo, {"light": "reviewer"}) == []
    monkeypatch.setattr(license, "has", lambda f: 1 / 0)   # an unreadable license fails closed too
    assert suggestions(db, repo) == []


def test_cost_report_shows_the_suggestions_and_leaves_config_alone(db, repo, pro):
    from brindle import cost

    seed(db, repo, "heavy", 10, escaped=2)
    text = cost.describe_report(cost.report(db, str(repo)), str(repo))
    assert 'Review depth suggestions' in text
    assert '"second_review": {"heavy": "review.gpt"}' in text
    assert not (repo / ".brindle" / "config.json").exists()
