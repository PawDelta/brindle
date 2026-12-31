"""Policy: let an installed plugin refuse a delegation or a merge.

Before ``assign``/``handoff`` start (or queue) a worker, brindle asks the
repo's policy plugin ``check_assign``; before ``merge_workspace`` (and the
pipeline's own merge) touches the base branch, ``check_merge``. Each
returns a ``Decision``: ``allow()``, or ``deny(reason)``, and the reason is
what the caller sees ("Not started: ..." / "Not merged: ...").

A plugin is a package registering an entry point in the ``brindle.policy``
group whose object is a factory ``make(repo_root) -> PolicyPlugin | None``;
see ``brindle.plugins`` for how one is selected. Without a plugin everything
is allowed. A policy fails closed: once a plugin is in play, an exception,
an unreadable answer, or a plugin the repo config names that can't be loaded
refuses the delegation or merge, since a policy that errors open (skipping a
required human review, say) is worse than one that blocks. Every refusal is
also reported to the repo's events plugins (``deny_assign`` / ``deny_merge``
with the reason; see ``brindle.events``).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass

from brindle import plugins
from brindle.config import RepoConfig
from brindle.db import DB, Agent, Workspace

log = logging.getLogger(__name__)

GROUP = plugins.POLICY
_UNREAD = object()


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""


def allow() -> Decision:
    return Decision(True)


def deny(reason: str) -> Decision:
    return Decision(False, reason.strip() or "refused by the repo's policy")


@dataclass(frozen=True)
class AssignInfo:
    """A delegation about to start, as brindle describes it to the plugin.
    ``mode`` is "assign" or "handoff"; ``actor`` the caller's agent id."""
    repo_root: str
    task: str = ""
    files: tuple[str, ...] = ()
    weight: str | None = None
    profile: str | None = None
    provider: str | None = None
    model: str | None = None
    mode: str = "assign"
    branch: str | None = None
    actor: str | None = None
    running_workers: int | None = None  # this repo's workers still at work, before this one
    kind: str | None = None
    file_id: str | None = None
    user_library: bool = False


@dataclass(frozen=True)
class MergeInfo:
    """A merge about to happen: ``branch`` into ``base_branch``, the work of
    ``agent_id`` (the workspace's worker, if any), asked for by ``actor``."""
    repo_root: str
    workspace_id: str
    branch: str
    base_branch: str | None
    agent_id: str | None = None
    profile: str | None = None
    provider: str | None = None
    model: str | None = None
    actor: str | None = None


class PolicyPlugin(ABC):
    """What a policy plugin implements."""

    @abstractmethod
    def check_assign(self, info: AssignInfo) -> Decision:
        """Whether this delegation may start."""

    @abstractmethod
    def check_merge(self, info: MergeInfo) -> Decision:
        """Whether this branch may be merged into its base."""


def plugin(cfg: RepoConfig, repo_root: str) -> PolicyPlugin | None:
    return plugins.select(GROUP, cfg, repo_root)  # type: ignore[return-value]


def _decide(what: str, cfg: RepoConfig, repo_root: str, ask) -> Decision:
    configured = cfg.plugins.get(plugins.short(GROUP)) if isinstance(cfg.plugins, dict) else None
    configured = configured.strip() if isinstance(configured, str) else ""
    try:
        p = plugin(cfg, repo_root)
    except Exception:
        log.exception("brindle: couldn't load the policy plugin")
        p = None
    if p is None:
        if configured and configured != plugins.OFF:
            return deny(f"the policy plugin {configured!r} named in .brindle/config.json "
                        "couldn't be loaded")
        return allow()
    try:
        d = ask(p)
    except Exception:
        log.exception("brindle: the policy plugin failed to check a %s; refusing it", what)
        return deny(f"the policy plugin failed while checking this {what}")
    if isinstance(d, Decision):
        return d
    if d is True:
        return allow()
    return deny(d if isinstance(d, str) else f"the policy plugin gave no decision on this {what}")


def _profile_fields(profile: str | None, repo_root: str, *,
                    user_library: bool = False, cwd: str | None = None,
                    env: dict[str, str] | None = None,
                    resolve_version: bool = False, root: bool = False, native: dict | None = None,
                    managed=_UNREAD) -> tuple[str | None, str | None]:
    """(provider, model) of ``profile``, best effort. ``user_library``: the
    person's profile of that name, never the repo's own (the company route
    is still the repo's). ``root``: as a session's root launches it. When
    requested, fill ``native`` from the same profile snapshot, including the
    managed endpoint and model as launched."""
    if not profile:
        return None, None
    try:
        from brindle.model_catalog import CLAUDE_FLOATING_ALIASES, default_model
        from brindle.profiles import load_profile

        p = load_profile(profile, None if user_library else repo_root)
        if p.provider == "native" and (native is not None or managed is not _UNREAD):
            from brindle.pro import managed_models, team_policy

            try:
                if managed is _UNREAD:
                    managed = managed_models.current(repo_root)
                p, kind = team_policy.effective_native(p, managed)
                if native is not None:
                    native.update(api=p.api, base_url=p.base_url, kind=kind,
                                  file_id=team_policy.native_file_id(kind, p.model))
            except Exception:
                return "native", None   # unknown kind fails closed
            return p.provider, p.model
        model = p.model
        if (model and resolve_version) or p.provider == "claude":
            from brindle.agents import routing_model

            model = routing_model(p, repo_root, cwd=cwd, env=env)
        if not model and default_model(p.provider):
            from brindle.agents import routing_default_model

            model = routing_default_model(p, repo_root, cwd=cwd, env=env, root=root,
                                          library=None if user_library else repo_root)
            if p.provider == "claude":
                from brindle.autopilot import effective_profile_model

                # Legacy managed routes can also supply the unpinned model.
                model = effective_profile_model(p, repo_root, model) or None
                if model in CLAUDE_FLOATING_ALIASES:
                    from dataclasses import replace

                    model = routing_model(replace(p, model=model), repo_root, cwd=cwd, env=env)
            return p.provider, model
        if not model:
            try:
                from brindle.autopilot import effective_profile_model
                model = effective_profile_model(p, None if user_library else repo_root) or None
            except Exception:
                pass
        return p.provider, model
    except Exception:
        return None, None


def check_assign(cfg: RepoConfig, repo_root: str, profile: str, task: str, mode: str, *,
                 files: list[str] | None = None, weight: str | None = None,
                 branch: str | None = None, actor: Agent | None = None,
                 running_workers: int | None = None, cwd: str | None = None,
                 env: dict[str, str] | None = None,
                 resolved: tuple[str, str | None] | None = None) -> Decision:
    """The plugin's decision on starting ``task`` with ``profile`` (allow
    without a plugin). In air-gap mode (``brindle.airgap``) only a local
    profile gets as far as the plugin. A denial is audited."""
    d = assign_decision(cfg, repo_root, profile, task, mode, files=files, weight=weight, branch=branch,
                        actor=actor, running_workers=running_workers, cwd=cwd, env=env,
                        **({"resolved": resolved} if resolved is not None else {}))
    if not d.allowed:              # an air-gap refusal is audited like any other denial
        from brindle import events

        provider, model = resolved or _profile_fields(profile, repo_root, cwd=cwd, env=env, resolve_version=True)
        events.emit_denial(cfg, repo_root, "assign", d.reason, branch=branch, profile=profile,
                           provider=provider, model=model, actor=actor.id if actor else "user")
    return d


def assign_decision(cfg: RepoConfig, repo_root: str, profile: str, task: str, mode: str, *,
                    files: list[str] | None = None, weight: str | None = None,
                    branch: str | None = None, actor: Agent | None = None,
                    running_workers: int | None = None, cwd: str | None = None,
                    env: dict[str, str] | None = None,
                    resolved: tuple[str, str | None] | None = None,
                    user_library: bool = False, managed=_UNREAD) -> Decision:
    """``check_assign``'s decision without auditing it: routing asks it of
    each candidate it weighs (brindle.cascade), and only the delegation that
    actually starts (or is refused) is audited."""
    from brindle import airgap

    native = {}
    if resolved is None or resolved[0] == "native":
        provider, model = _profile_fields(profile, repo_root, cwd=cwd, env=env, resolve_version=True,
                                          native=native, user_library=user_library, managed=managed)
        if resolved and (provider, model) != resolved:
            return deny("The selected model changed before admission")
    else:
        provider, model = resolved
    info = AssignInfo(
        repo_root=repo_root, task=task, files=tuple(files or ()), weight=weight,
        profile=profile, provider=provider, model=model, mode=mode, branch=branch,
        actor=actor.id if actor else "user", running_workers=running_workers,
        kind=native.get("kind"), file_id=native.get("file_id"), user_library=user_library,
    )
    if airgap.enabled(cfg):
        ok, why = airgap.check_profile(profile, None if user_library else repo_root)
        if not ok:
            return deny(why)
    return _decide("delegation", cfg, repo_root, lambda p: p.check_assign(info))


def worker_delegation(db: DB, worker_id: str, agent: Agent) -> tuple[str, list[str], Agent | None]:
    """Read the task's current assignment context, including a transferred caller."""
    from brindle import tasks

    row = db.conn.execute(
        "SELECT task_text, files, caller_id FROM tasks WHERE agent_id=? OR "
        "id=(SELECT task_id FROM task_launches WHERE agent_id=?)", (worker_id, worker_id)
    ).fetchone()
    caller_id = row["caller_id"] if row else agent.parent_id
    return (row["task_text"] if row else agent.task or "", tasks._loads(row["files"]) if row else [],
            db.get_agent(caller_id) if caller_id else None)


def check_launch(cfg: RepoConfig, ws: Workspace, agent: Agent, env: dict[str, str] | None = None, *,
                 resolved: tuple[str, str | None] | None = None) -> Decision:
    """Recheck delegation in the actual pane context before dispatch.

    A queued worker may not have had its target worktree at admission. A
    resume already has a row, so exclude itself from the capacity check.
    """
    from brindle.db import DB

    db = DB()
    try:
        running = sum(a.id != agent.id for a in worker_agents(db, ws.repo_root))
        source = getattr(agent, "_policy_source_id", None)
        task, mode, delegation = agent.task or "", agent.mode, {}
        if source:
            task, files, actor = worker_delegation(db, source, agent)
            mode = "handoff" if mode == "handoff_detached" else mode
            delegation = dict(files=files, actor=actor, weight=agent.weight)
    finally:
        db.conn.close()
    return check_assign(cfg, ws.repo_root, agent.profile, task, mode,
                        branch=ws.branch, running_workers=running, cwd=ws.path, env=env, **delegation,
                        **({"resolved": resolved} if resolved is not None else {}))


def workspace_models(ws: Workspace, *, mode: str = "assign", parent_id: str | None = None,
                     user_library: bool = False, root_profiles: frozenset[str] = frozenset()):
    """Resolve launch defaults and floating Claude aliases in an existing checkout.
    ``root_profiles``: profiles resolved as a session's root launches them, whatever ``mode``."""
    from functools import cache

    from brindle import agents, keystore, model_catalog, profiles

    @cache
    def resolve(name: str) -> tuple[str, str | None] | None:
        if not keystore.prompts_allowed():   # a launch's environment reads stored keys
            return None
        try:
            profile = profiles.load_profile(name, None if user_library else ws.repo_root)
        except (KeyError, profiles.ProfileError):
            return None
        claude_alias = profile.provider == "claude" and profile.model in model_catalog.CLAUDE_FLOATING_ALIASES
        if not claude_alias and (profile.model or not model_catalog.default_model(profile.provider)):
            return None
        if user_library:
            _, model = _profile_fields(name, ws.repo_root, user_library=True, cwd=ws.path,
                                       root=name in root_profiles)
        else:
            try:
                root = name in root_profiles
                model = agents.workspace_default_model(profile, ws, "interactive" if root else mode,
                                                       None if root else parent_id)
            except agents.AgentError:
                model = None
        return profile.provider, model

    return resolve


def worker_agents(db: DB, repo_root: str) -> list[Agent]:
    """``repo_root``'s workers still at work (not paused, done or dismissed,
    and not reviewers)."""
    from brindle import agents, tasks

    every = db.list_agents()
    roots = {w.id: w.repo_root for w in (db.get_workspace(a.workspace_id) for a in every)
             if w is not None}
    return tasks.workers_with_live_launches(db, [
        a for a in every if roots.get(a.workspace_id) == repo_root and a.parent_id
        and a.mode in agents.REPORTING_MODES and a.mode != "review"
        and agents.counts_as_load(db, a, active_only=False)
    ])


def running_workers(db: DB, repo_root: str) -> int:
    """How many of ``repo_root``'s workers are still at work (``worker_agents``)."""
    return len(worker_agents(db, repo_root))


def check_merge(cfg: RepoConfig, ws: Workspace, worker: Agent | None,
                actor: Agent | None = None) -> Decision:
    """The plugin's decision on merging ``ws``'s branch (allow without a
    plugin)."""
    _provider, model = _profile_fields(worker.profile if worker else None, ws.repo_root)
    info = MergeInfo(
        repo_root=ws.repo_root, workspace_id=ws.id, branch=ws.branch, base_branch=ws.base_branch,
        agent_id=worker.id if worker else None, profile=worker.profile if worker else None,
        provider=worker.provider if worker else None, model=model,
        actor=actor.id if actor else "user",
    )
    d = _decide("merge", cfg, ws.repo_root, lambda p: p.check_merge(info))
    if not d.allowed:
        from brindle import events

        events.emit_denial(cfg, ws.repo_root, "merge", d.reason, branch=ws.branch,
                           profile=info.profile, provider=info.provider, model=model,
                           actor=info.actor, agent_id=info.agent_id, workspace_id=ws.id)
    return d


__all__ = ["GROUP", "AssignInfo", "Decision", "MergeInfo", "PolicyPlugin", "allow",
           "check_assign", "check_launch", "check_merge", "deny", "plugin", "running_workers", "worker_agents"]
