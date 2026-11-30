"""After a daemon restart the open session took 7.2 s to resume, 3.7 s of it
in two lookups every session repeated: the key step read every profile
(known_names: 0.25 s a session, 1.6 s cold) though it wanted only provider
names, and the Claude resume check listed every project folder of Claude's
config (1,820 on the owner's machine: 0.01 s alone, 2.1 s beside the threads
busy on a daemon start) to find a transcript the agent's hooks had recorded."""
import glob
import os
import time

from brindle import agents, pipeline, procs, profiles, providers, spawn, tasks, tmux
from brindle.daemon import lifecycle
from brindle.db import Agent, Workspace


def test_a_recovery_reads_no_profile_library_and_lists_no_project_folders(db, tmp_path, monkeypatch):
    here = tmux.current_server()
    config = tmp_path / "claude"
    for n in range(30):
        (config / "projects" / f"-other-{n}").mkdir(parents=True)
    roots = ["s0", "s1", "s2"]
    for root in roots:
        path = tmp_path / root
        path.mkdir()
        transcript = config / "projects" / f"-{root}" / f"ref-{root}.jsonl"
        transcript.parent.mkdir()
        transcript.write_text("{}\n")
        db.add_workspace(Workspace(id=f"ws-{root}", repo_root=str(tmp_path), name=root, kind="worktree",
                                   branch=root, base_branch="main", path=str(path), port_base=None,
                                   tmux_session=f"t-{root}", created_at=time.time()))
        db.add_agent(Agent(root, f"ws-{root}", "developer", "claude", None, "interactive", "paused", "", None,
                           time.time(), time.time(), "t", tmux_server=here, session_ref=f"ref-{root}",
                           transcript_path=str(transcript)))
    lifecycle._record_resume([{"id": root, "server": here} for root in roots])
    monkeypatch.setattr(providers, "claude_config_dir", lambda: str(config))
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "settle_panes", lambda db_, candidates, **kw: set())
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)
    resumed_with = {}
    monkeypatch.setattr(agents, "_launch", lambda db_, agent, ws, **kw: resumed_with.update({agent.id: kw["resume"]}))

    scans, listings = [], []
    real_list, real_glob = profiles.list_profiles, glob.glob
    monkeypatch.setattr(profiles, "list_profiles", lambda *a, **kw: scans.append(a) or real_list(*a, **kw))

    def counted_glob(pattern, *a, **kw):
        if os.path.join(str(config), "projects") in pattern:
            listings.append(pattern)
        return real_glob(pattern, *a, **kw)

    monkeypatch.setattr(glob, "glob", counted_glob)

    assert sorted(lifecycle.resume_after_start()) == roots
    # Each chat continues its own conversation, found without the slow lookups.
    assert resumed_with == {root: f"ref-{root}" for root in roots}
    assert scans == [] and listings == []
