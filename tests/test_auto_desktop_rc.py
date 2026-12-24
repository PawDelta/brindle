import json
from pathlib import Path

import pytest

# Match the workflow's `python3 scripts/auto_desktop_rc.py` import path.
with pytest.MonkeyPatch.context() as patch:
    patch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import auto_desktop_rc as rc


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc.git("init", "--initial-branch=main")
    rc.git("config", "user.name", "Test")
    rc.git("config", "user.email", "test@example.com")
    rc.git("config", "commit.gpgsign", "false")
    package = tmp_path / "app" / "package.json"
    package.parent.mkdir()

    def commit(version):
        package.write_text(json.dumps({"version": version}), encoding="utf-8")
        rc.git("add", "app/package.json")
        rc.git("commit", "--allow-empty", "-m", version)
        return rc.git("rev-parse", "HEAD")

    commit("1.2.2")
    return commit


def run_for(sha, **changes):
    return {
        "id": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "head_sha": sha,
        "head_branch": "main",
        "head_repository": {"full_name": "owner/repo"},
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        **changes,
    }


def test_rc_gate_rechecks_before_push(history, monkeypatch, tmp_path):
    sha = history("1.2.3-rc.1")
    remote = str(tmp_path / "remote.git")
    rc.git("init", "--bare", remote)
    rc.git("remote", "add", "origin", remote)
    rc.git("push", "origin", "main")
    rc.git("fetch", "origin")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    runs = [run_for(sha)]
    monkeypatch.setattr(rc, "workflow_runs", lambda *_: runs)
    tag = rc.ready_tag("owner/repo", sha)
    runs.append(run_for(sha, id=2, status="in_progress", conclusion=None))
    rc.push_tag(tag, sha, "desktop-rc")
    assert not rc.git("ls-remote", "origin", f"refs/tags/{tag}")


def test_green_version_change_pushes_one_annotated_tag(history, monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    sha = history("1.2.3-rc.1")
    remote = str(tmp_path / "remote.git")
    rc.git("init", "--bare", remote)
    rc.git("remote", "add", "origin", remote)
    rc.git("push", "origin", "main")
    rc.git("fetch", "origin")
    monkeypatch.setattr(rc, "workflow_runs", lambda *_: [run_for(sha)])

    tag = rc.ready_tag("owner/repo", sha)
    assert tag == "app-v1.2.3-rc.1"
    rc.push_tag(tag, sha, "desktop-rc")
    oid = rc.git("-C", remote, "rev-parse", tag)
    assert rc.git("-C", remote, "cat-file", "-t", oid) == "tag"
    assert rc.git("-C", remote, "rev-parse", f"{tag}^{{}}") == sha
    rc.push_tag(tag, sha, "desktop-rc")
    assert rc.git("-C", remote, "rev-parse", tag) == oid

    history("1.2.3")
    other = history("1.2.3-rc.1")
    rc.git("push", "origin", "main")
    with pytest.raises(RuntimeError):
        rc.push_tag(tag, other, "desktop-rc")
    assert rc.git("-C", remote, "rev-parse", tag) == oid


def test_only_rc_version_changes_on_main_are_eligible(history):
    stable = history("1.2.3")
    bump = history("1.2.4-rc.1")
    unchanged = history("1.2.4-rc.1")
    rc.git("update-ref", "refs/remotes/origin/main", unchanged)
    off_main = history("1.2.4-rc.2")

    assert rc.candidate_tag(stable) is None
    assert rc.candidate_tag(unchanged) is None
    assert rc.candidate_tag(off_main) is None
    assert rc.candidate_tag(bump) == "app-v1.2.4-rc.1"


@pytest.mark.variant("The tagger accepted rc.0 even though the release gate requires a positive RC number")
def test_rc_zero_is_ineligible_on_main(history):
    sha = history("1.2.3-rc.0")
    rc.git("update-ref", "refs/remotes/origin/main", sha)
    assert rc.candidate_tag(sha) is None


def test_gate_requires_same_sha_and_latest_success(history, monkeypatch):
    sha = history("1.2.3-rc.1")
    rc.git("update-ref", "refs/remotes/origin/main", sha)
    runs = {
        "ci.yml": [run_for(sha)],
        "app.yml": [run_for("a" * 40), run_for(sha, event="pull_request")],
    }
    monkeypatch.setattr(rc, "workflow_runs", lambda _repo, workflow, _sha: runs[workflow])
    assert rc.ready_tag("owner/repo", sha) is None

    runs["app.yml"] = [run_for(sha)]
    runs["ci.yml"].append(run_for(sha, id=2, status="in_progress", conclusion=None))
    assert rc.ready_tag("owner/repo", sha) is None

    runs["ci.yml"][-1].update(status="completed", conclusion="failure")
    assert rc.ready_tag("owner/repo", sha) is None
