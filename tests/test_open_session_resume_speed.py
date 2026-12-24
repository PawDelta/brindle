"""After a daemon restart the open session took 7.2 s to resume, 3.7 s of it
in two lookups every session repeated: the key step read every profile
(known_names: 0.25 s a session, 1.6 s cold) though it wanted only provider
names, and the Claude resume check listed every project folder of Claude's
config (1,820 on the owner's machine: 0.01 s alone, 2.1 s beside the threads
busy on a daemon start) to find a transcript the agent's hooks had recorded."""
import glob
import os
import time

import pytest

from brindle import agents, config as brindle_config, keystore, pipeline, procs, profiles, providers, spawn, tasks, tmux
from brindle.daemon import lifecycle
from brindle.db import Agent, Workspace


@pytest.mark.parametrize("profile, key_env, library_reads", [
    pytest.param("developer", None, 0, id="provider keys only",
                 marks=pytest.mark.variant("a recovery that needs only provider keys reads no profile library")),
    # A profile naming a cloud selector as its key: the library is read, once for the
    # whole recovery, and every session gets the key's rotated stored value, but not
    # the stored value of another profile's key that is one of its identity settings.
    pytest.param("cloudy", "GOOGLE_CLOUD_PROJECT", 1, id="profile's own key"),
])
def test_a_recovery_reads_the_profile_library_at_most_once_and_lists_no_project_folders(
        db, tmp_path, monkeypatch, profile, key_env, library_reads):
    here = tmux.current_server()
    stored = {}
    if key_env:
        agents_dir = brindle_config.user_profiles_dir()
        agents_dir.mkdir(parents=True, exist_ok=True)
        for name, env in ((profile, key_env), ("unrelated", "GOOGLE_CLOUD_LOCATION")):
            (agents_dir / f"{name}.md").write_text(f"---\nname: {name}\ndescription: x\nprovider: claude\n"
                                                   f"model: sonnet\napi_key_env: {env}\n---\nprompt\n")
            monkeypatch.setenv(env, "")
        stored = {key_env: "rotated-value", "GOOGLE_CLOUD_LOCATION": "another-profiles-value"}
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
        db.add_agent(Agent(root, f"ws-{root}", profile, "claude", None, "interactive", "paused", "", None,
                           time.time(), time.time(), "t", tmux_server=here, session_ref=f"ref-{root}",
                           transcript_path=str(transcript)))
    lifecycle._record_resume([{"id": root, "server": here} for root in roots])
    lifecycle.record_viewed(roots[0])
    monkeypatch.setattr(keystore, "get_key_info", lambda name: (stored.get(name), 100.0 if name in stored else 0.0))
    monkeypatch.setattr(providers, "claude_config_dir", lambda: str(config))
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "settle_panes", lambda db_, candidates, **kw: set())
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)
    resumed_with = {}
    monkeypatch.setattr(agents, "_launch", lambda db_, agent, ws, **kw: resumed_with.update({agent.id: kw["resume"]}))
    warming, warm = [], agents.warm_launch_profiles

    def warm_profiles(db_, root_ids):
        warming.extend(root_ids)
        return warm(db_, root_ids)

    monkeypatch.setattr(agents, "warm_launch_profiles", warm_profiles)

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
    assert next(iter(resumed_with)) == roots[0]
    assert warming == roots[:1]
    assert len(scans) == library_reads and listings == []
    if key_env:
        creds = [db.get_session_credentials(root) for root in roots]
        assert all(c.get(key_env) == "rotated-value" and "GOOGLE_CLOUD_LOCATION" not in c for c in creds)
