"""What an org's policy lets this person do with routing. ``GET /v1/routing``
shows it and ``PUT /v1/routing`` enforces it, by the tests a delegation is
judged by (``team_policy.access``, as the picker asks it, and the managed
models' ``refusal``), so the app never offers a profile a worker would then
be refused. Models are named as the org policy and the website name them
(the model id check_assign matches), agents by their product names."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import lru_cache

from brindle import agents, autopilot, cascade, config, doctor, profiles, quota, routing_rules
from brindle.db import DB, Workspace
from brindle.pro import license, managed_models, team_policy
from brindle.service.dto import (
    RoutingConvertedDTO, RoutingLockDTO, RoutingMigrationDTO, RoutingModelOrderDTO, RoutingPickDTO, RoutingPlanDTO,
    RoutingPolicyDTO, RoutingSavedOrderDTO, RoutingSizeOrdersDTO, SkippedModelDTO,
)
from brindle.service.errors import ServiceError

# A session's root runs these: the Agents page shows them on the model a root launches with.
ROOT_PROFILES = frozenset({agents.SUPERVISOR})


def provider_name(provider: str | None) -> str | None:
    return team_policy.CLI_NAMES.get(provider, provider) if provider else None


def saved_profile_orders(pools, library: str | None) -> dict[str, list[str]]:
    if not isinstance(pools, dict):
        return {}
    return {size: [profiles.current_name(n, library) for n in names if isinstance(n, str)]
            for tier, names in pools.items() if isinstance(names, list)
            and (size := config.normalize_weight(tier)) in config.WEIGHTS}


def pins_in_scope(repo: str, scope: str, agent: str) -> dict[str, list[str]]:
    """``agent``'s pins saved in ``scope``: its order by job size, and under the
    role's own name the model an older review_profile / supervisor_profile pins."""
    library = None if scope == "user" else repo
    settings = config._read_json(config.scope_paths(repo)[scope])
    models = settings.get("agent_models")
    pins = saved_profile_orders(models.get(agent) if isinstance(models, dict) else None, library)
    older = settings.get({"reviewer": "review_profile", "supervisor": "supervisor_profile"}.get(agent, ""))
    return {**pins, agent: [profiles.current_name(older, library)]} if isinstance(older, str) and older else pins


def saved_picker_order(value) -> list[str] | None:
    from brindle import worker_models

    if not isinstance(value, str) or not value:
        return None
    model = worker_models.find(value)
    return [profiles.current_name(model.profile if model else value)]


def saved_routing_orders(repo: str, *, user_only: bool) -> dict[str, RoutingSizeOrdersDTO]:
    """Read each scope's saved orders, even when shadowed or temporarily unavailable."""
    orders = {size: RoutingSizeOrdersDTO(recommended=names, saved=[])
              for size, names in config.DEFAULT_ROUTING.items()}
    for scope, path in config.scope_paths(repo).items():
        if user_only and scope != "user":
            continue
        settings = config._read_json(path)
        library = None if scope == "user" else repo
        locked = config.locked_kinds(settings.get("routing_locked"))

        def add(pools, setting, agent=None):
            for size, names in saved_profile_orders(pools, library).items():
                orders[size].saved.append(RoutingSavedOrderDTO(
                    scope=scope, setting=setting, agent=agent, order=names,
                    locked=setting == "routing" and locked.get(size, False)))

        add(settings.get("routing"), "routing")
        agents = settings.get("agent_models")
        if isinstance(agents, dict):
            for agent, pools in agents.items():
                add(pools, "agent_models", agent)
        if scope == "user":
            for size in orders:
                if names := saved_picker_order(settings.get(f"routing_{size}")):
                    orders[size].saved.append(RoutingSavedOrderDTO(
                        scope=scope, setting="picker", order=names, locked=locked.get(size, False)))
    return orders


def saved_pins(cfg: config.RepoConfig) -> dict[str, dict[str, list[str]]]:
    """Each agent's own pinned order by size, the older reviewer and supervisor pins included."""
    pins = {agent: sizes for agent, sizes in cfg.agent_models.items()
            if sizes and (agent != "reviewer" or not cfg.reviewer_models_inherited)}
    if cfg.review_profile:
        pins["reviewer"] = {size: [cfg.review_profile, *cfg.reviewer_fallbacks] for size in config.WEIGHTS}
    if cfg.supervisor_profile and "supervisor" not in pins:
        pins["supervisor"] = {"supervisor": [cfg.supervisor_profile, *cfg.supervisor_fallbacks]}
    return pins


# The user setting that keeps the "What's changed" notice closed.
MIGRATION_DISMISSED = "routing_migration_dismissed"


def migration_notice(cfg: config.RepoConfig) -> RoutingMigrationDTO | None:
    """What loading ``cfg`` converted from tier lists and which pins it kept, or None:
    nothing to convert, tier lists still in use (``routing_rules: false``) or dismissed."""
    if cfg.routing_rules is False or not cfg.migrated_lists or config.user_settings().get(MIGRATION_DISMISSED):
        return None
    converted = {size: RoutingConvertedDTO(models=cfg.migrated_lists[size][0], rule=cfg.migrated_lists[size][1])
                 for size in config.ROUTING_KINDS if size in cfg.migrated_lists}
    return RoutingMigrationDTO(converted=converted, pins=saved_pins(cfg))


def legacy_medium_override(cfg: config.RepoConfig, name: str, *, pinned: bool) -> list[str] | None:
    """The destination's explicit Medium order when the effective row uses it."""
    if name == "reviewer" and (pinned or cfg.reviewer_models_inherited):
        return None
    return cfg.agent_models.get(name, {}).get("medium")


def shadows_legacy_medium(settings: dict, name: str, *, inherits_medium: bool) -> bool:
    models = settings.get("agent_models")
    sizes = models.get(name) if isinstance(models, dict) else None
    # An empty map resets all inherited overrides for this role.
    return isinstance(sizes, dict) and ((inherits_medium and not sizes) or any(
        config.normalize_weight(size) == "medium" and isinstance(order, list) for size, order in sizes.items()))


def agent_model_orders(cfg: config.RepoConfig, name: str, legacy: RoutingModelOrderDTO | None
                       ) -> dict[str, RoutingModelOrderDTO]:
    if name == "reviewer" and cfg.review_profile and legacy:
        order = RoutingModelOrderDTO(model=legacy.model, fallbacks=legacy.fallbacks, locked=legacy.locked)
        return dict.fromkeys(config.WEIGHTS, order)
    pools = cfg.agent_models.get(name)
    if pools is None and name == "supervisor" and legacy and (legacy.model or legacy.fallbacks):
        return {size: RoutingModelOrderDTO(model=legacy.model, fallbacks=legacy.fallbacks, locked=legacy.locked)
                for size in config.WEIGHTS}
    inherited = legacy if name == "reviewer" and cfg.reviewer_models_inherited else None
    return {size: RoutingModelOrderDTO(
        model=names[0] if names else None, fallbacks=names[1:], locked=inherited.locked if inherited else True,
        learned=inherited.learned if inherited and size != "light" else None,
    ) for size, names in (pools or {}).items()}


def parse_agent_model_changes(agents: dict, known: set[str], library: str | None
                              ) -> dict[str, dict[str, list[str] | None]]:
    changes = {}
    for name, spec in agents.items():
        try:
            is_agent = name in known and profiles.kind_of(name, library) == "agent"
        except (KeyError, profiles.ProfileError):
            is_agent = False
        if not is_agent:
            raise ServiceError("invalid", f"no routable agent named {name!r}")
        models = spec.get("models") if isinstance(spec, dict) else None
        if not isinstance(models, dict):
            raise ServiceError("invalid", f"{name}: models must map sizes to overrides")
        # The doctor names a role's whole pin by the role, not a job size: it can only be cleared.
        if name == "reviewer" and "reviewer" in models and models["reviewer"] is None:
            models = {**dict.fromkeys(config.WEIGHTS), **{k: v for k, v in models.items() if k != "reviewer"}}
        for size, order in models.items():
            if size not in config.WEIGHTS and not (name == size == "supervisor" and order is None):
                raise ServiceError("invalid", f"{name}: size must be one of {', '.join(config.WEIGHTS)}")
            names = None
            if order is not None:
                model = order.get("model") if isinstance(order, dict) else None
                if not isinstance(model, str) or not model:
                    raise ServiceError("invalid", f"{name} {size}: model must be a profile name")
                fallbacks = order.get("fallbacks", [])
                if not isinstance(fallbacks, list) or not all(isinstance(n, str) and n for n in fallbacks):
                    raise ServiceError("invalid", f"{name} {size}: fallbacks must be a list of profile names")
                names = list(dict.fromkeys([model, *fallbacks]))
            changes.setdefault(name, {})[size] = names
    return changes


def merge_agent_model_changes(value, changes: dict[str, dict[str, list[str] | None]]) -> dict:
    stored = dict(value) if isinstance(value, dict) else {}
    for agent, sizes in changes.items():
        old = stored.pop(agent, None)
        pools = dict(old) if isinstance(old, dict) else {}
        for size, names in sizes.items():
            pools = {k: v for k, v in pools.items() if config.normalize_weight(k) != size}
            if names is not None:
                pools[size] = names
        if pools:
            stored[agent] = pools
    return stored


@dataclass
class RoutingPolicy:
    access: team_policy.Access
    managed: managed_models.Managed | None
    repo_root: str
    _runs: dict = field(default_factory=dict)
    user_library: bool = False      # profile names are the person's, never the repo's own
    _model_fields: Callable[[str], tuple[str, str | None] | None] | None = None
    _root_fields: Callable[[str], tuple[str, str | None] | None] | None = None
    _shown: dict = field(default_factory=dict)

    @classmethod
    def load(cls, repo_root: str, *, user_library: bool = False, workspace: Workspace | None = None) -> RoutingPolicy:
        """The policy for ``repo_root``; ``user_library``: judging the
        person's own profiles (scope "user"), under the same policy."""
        acc = team_policy.access(repo_root)
        managed = acc.managed
        if user_library:
            acc = replace(acc, repo_root=None)
        from brindle.policy import workspace_models

        model_fields = workspace_models(workspace, user_library=user_library) if workspace else None
        root_fields = workspace_models(workspace, user_library=user_library,
                                       root_profiles=ROOT_PROFILES) if workspace else None
        return cls(acc, managed, repo_root, user_library=user_library, _model_fields=model_fields,
                   _root_fields=root_fields)

    @property
    def applies(self) -> bool:
        return self.access.org_id is not None or self.access.error is not None

    def _fields(self, profile: str) -> tuple[str | None, str | None]:
        """(provider, model) of ``profile`` as check_assign is given them (an alias kept)."""
        if profile not in self._runs:
            from brindle.policy import _profile_fields

            resolved = self._model_fields(profile) if self._model_fields else None
            self._runs[profile] = resolved or _profile_fields(
                profile, self.repo_root, user_library=self.user_library, managed=self.managed)
        return self._runs[profile]

    def shows(self, profile: str) -> tuple[str | None, str | None]:
        """``runs`` for the Agents page's row of ``profile``: the supervisor's is a session's
        root, on the model its launch takes. Worker routing judges ``runs``."""
        if profile not in ROOT_PROFILES:
            return self.runs(profile)
        if profile not in self._shown:
            from brindle.policy import _profile_fields

            resolved = self._root_fields(profile) if self._root_fields else None
            self._shown[profile] = resolved or _profile_fields(profile, self.repo_root, user_library=self.user_library,
                                                               root=True)
        provider, model = self._shown[profile]
        return provider, self.access.route_model(provider, model)

    def runs(self, profile: str) -> tuple[str | None, str | None]:
        """(provider, model) a worker on ``profile`` runs: an alias the org's
        Claude route pins is named by its route id, as the policy names it."""
        provider, model = self._fields(profile)
        return provider, self.access.route_model(provider, model)

    def refusal(self, profile, *, loaded_profile: bool = False) -> str | None:
        """Why the org won't let a worker run on ``profile`` (a Profile), or None.

        ``loaded_profile`` means the caller just loaded it by name from this
        policy's library, so its provider is already known. Only resolve the
        default model of such a profile when the org restricts models.
        """
        if not self.applies:
            return None
        if self.access.error:
            return self.access.error
        provider, model = ((profile.provider, profile.model) if getattr(profile, "provider", None) == "native" else
                           (profile.provider, None) if loaded_profile and self.access.allowed_models is None
                           else self._fields(profile.name))
        effective = managed_models.apply_profile(self.managed, profile) if provider == "native" else profile
        if why := self.policy_refusal(effective, provider, effective.model if provider == "native" else model):
            return why
        return managed_models.refusal(self.managed, profile) if self.managed is not None else None

    def policy_refusal(self, profile, provider: str | None, model: str | None) -> str | None:
        """The routing policy's own checks (provider, allowed models, allowed
        profiles) on ``profile`` running ``provider`` and ``model``, as given:
        a native supervisor's recorded route (supervisor.route_refusal) is
        judged on its frozen fields, not what its profile's name resolves to now."""
        if not self.applies:
            return None
        acc = self.access
        if acc.error:
            return acc.error
        if not provider:
            return f"brindle can't tell which agent profile {profile.name!r} runs"
        if provider == "native":
            kind = team_policy.native_kind(profile.api, profile.base_url, acc.managed_endpoint)
            file_id = team_policy.native_file_id(kind, model)
            if not acc.allows_native(profile.name, kind, model, file_id):
                return acc.native_denial(kind, model, file_id)
            return None
        if why := acc.refusal(provider):
            return why
        if acc.allowed_models is not None and not acc.allows_run(provider, model):
            model = acc.route_model(provider, model)
            return team_policy.model_refusal(acc.org_id, acc.allowed_models, model or "no declared model",
                                             who=f"profile {profile.name!r}")
        if acc.allowed_profiles is not None and not team_policy._listed(
                profile.name, acc.allowed_profiles, None if self.user_library else self.repo_root):
            return (f"org {acc.org_id} allows only the profiles "
                    f"{', '.join(acc.allowed_profiles) or '(none)'}, not {profile.name!r}")
        return None

    def to_dto(self, profiles: list) -> RoutingPolicyDTO:
        """The policy block; ``profiles``: every profile, to map the allowed models onto."""
        if not self.applies:
            return RoutingPolicyDTO()
        acc = self.access
        if acc.error:
            return RoutingPolicyDTO(applies=True, org_id=acc.org_id, editable=False, reason=acc.error)
        models: dict[str, list[str]] = {m: [] for m in acc.allowed_models or ()}
        for p in profiles:
            provider, model = self._fields(p.name)
            if not model or self.refusal(p):
                continue
            if acc.allowed_models is None:
                models.setdefault(acc.route_model(provider, model), []).append(p.name)
                continue
            # By check_assign's test: an entry may name the alias itself or the id it is pinned to.
            if provider == "native":
                effective, kind = team_policy.effective_native(p, self.managed)
                file_id = team_policy.native_file_id(kind, effective.model)
                for m in acc.allowed_models:
                    if team_policy.local_model_allowed((m,), kind, effective.model, file_id):
                        models[m].append(p.name)
                continue
            pinned = acc.pinned(provider, model)
            for m in acc.allowed_models:
                if team_policy.model_allowed((m,), model, pinned):
                    models[m].append(p.name)
        locked = [RoutingLockDTO(kind="provider", name=cli, reason=why)
                  for cli in team_policy.CLI_NAMES if (why := acc.refusal(cli))]
        m = self.managed
        if m is not None:
            # An enforced agent_setup routes each agent; an older server's provider_config is one route.
            routed = [c for c in ("claude", "codex", "antigravity") if getattr(m, c) is not None]
            if m.config is not None:
                routed.append(m.config.provider)
            locked.extend(RoutingLockDTO(kind="route", name=r,
                                         reason=f"{m.describe()}; only an org admin can change these routes")
                          for r in routed)
        if acc.deny_personal_keys:
            locked.append(RoutingLockDTO(kind="keys", name="personal_api_keys",
                                         reason=f"org {acc.org_id} doesn't allow personal API keys"))
        return RoutingPolicyDTO(
            applies=True, org_id=acc.org_id,
            allowed_providers=_list(acc.allowed_providers), allowed_models=_list(acc.allowed_models),
            allowed_profiles=_list(acc.allowed_profiles), deny_personal_keys=acc.deny_personal_keys,
            models=models, locked=locked)


def _list(v):
    return None if v is None else list(v)


@profiles.reading_for_routing(join=True)
@config.reading_repo_config()
@quota.forecast_reads()
def subscription_forecast(repo: str, *, user_library: bool = False,
                          model_fields: Callable[[str], tuple[str, str | None] | None] | None = None,
                          saving: set[str] | None = None) -> list[quota.Forecast]:
    """Plan windows and named model caps, using the same scope as dispatch: a
    profile's own subscription (its env or auth) is forecast beside the default.
    ``saving``, when given, gets the providers token saving moves work off now."""
    now = time.time()

    projections: dict[tuple[int, str | None], tuple[quota.Quota, quota.Forecast]] = {}

    def project(reading: quota.Quota, model: str | None) -> quota.Forecast:
        key = id(reading), model
        if key not in projections:
            projections[key] = reading, quota.forecast(reading, model=model, now=now)
        return projections[key][1]

    readings = {provider: reading for provider in quota.PROVIDERS if provider != "native"
                if (reading := quota.get(provider, repo_root=repo, now=now)) is not None}
    forecasts = [quota.forecast(reading, now=now) for reading in readings.values()]
    if saving is not None:
        saving.update(f.provider for f in forecasts if autopilot.saves_tokens(f, repo, now))
    capped = {provider for provider, reading in readings.items() if any(w.name for w in reading.windows)}
    for profile in profiles.list_profiles(None if user_library else repo):
        if profile.provider not in capped and not (profile.env or profile.auth != "auto"):
            continue
        try:
            projection = autopilot._saving_forecast(
                profile.name, repo, model_fields(profile.name) if model_fields else None, now,
                user_library=user_library, shown=readings, project=project,
            )
        except (KeyError, profiles.ProfileError):
            continue
        if saving is not None and autopilot.saves_tokens(projection, repo, now, env=profile.env, auth=profile.auth):
            saving.add(projection.provider)
        if projection is not None and projection not in forecasts:
            forecasts.append(projection)
    return forecasts


def plan_status(db: DB, repo: str) -> RoutingPlanDTO:
    try:
        entitlement = license.current(refresh=False)
    except license.LicenseError:
        entitlement = None
    plan = entitlement.plan if entitlement else "free"
    return RoutingPlanDTO(
        plan=plan if plan in ("pro", "team", "enterprise") else "free",
        learning_entitled=bool(entitlement and "learning" in entitlement.features),
        learned_picks=sum(bool(row.learned) for row in db.list_routing_decisions(repo)),
    )


class RoutingPreview:
    """The dispatch cascade for a representative task, without launching a workspace."""

    def __init__(self, db: DB, cfg: config.RepoConfig, policy: RoutingPolicy, workspace: Workspace | None):
        self.db, self.cfg, self.policy, self.workspace = db, cfg, policy, workspace
        self.repo = policy.repo_root
        self.library = None if policy.user_library else self.repo
        self.availability = lru_cache(maxsize=None)(self._availability)

    def _availability(self, name: str) -> str | None:
        try:
            profile = profiles.load_profile(name, self.library)
        except (KeyError, profiles.ProfileError):
            return f"Profile {name} is unavailable"
        return self.policy.refusal(profile) or autopilot._unavailable(
            name, self.cfg, self.repo, workspace=self.workspace, user_library=self.policy.user_library,
            resolved=self.policy._model_fields(name) if self.policy._model_fields else None,
        )

    def _reviewer(self, cfg: config.RepoConfig, availability, *, learned: str | None = None,
                  decision: dict | None = None
                  ) -> tuple[cascade.Result, list[str]]:
        ws = self.workspace or Workspace("preflight", self.repo, "preflight", "root", "", None,
                                         self.repo, None, "", 0.0)
        candidates = agents._reviewer_pool(self.db, ws, cfg, None, preferred_profile=learned,
                                           preview=True, user_library=self.policy.user_library)
        rule = cfg.routing_rules.get("reviewer", {}) if cfg.routing_rules else {}

        def why_not(name):
            if name in rule.get("avoid", ()):
                return f"Avoid rule for reviewer, skipped {name}"
            return availability(name)

        lead = next(iter(candidates.names), None)
        result = cascade.run("reviewer", candidates.names, why_not, repo_root=self.library,
                             lead=lead, pinned=candidates.locked)
        if rule or candidates.pins:
            result.order = routing_rules.apply_rule("reviewer", rule, result.order, pins=candidates.pins)
            result.explicit = set(routing_rules.preferences(rule, candidates.pins))
        if lead in result.order and not result.preferred:
            # Initial reviews use the first configured candidate when it can run.
            result.order.remove(lead)
            result.order.insert(0, lead)
        if decision is not None:
            original = result.first
            result.order.sort(key=candidates.deferred.__contains__)
            decision["token_saving"] = original != result.first
        return result, candidates.pins

    def validate(self, size: str, rule: routing_rules.RoutingRule, *, undo: bool = False) -> None:
        """Raise ValueError for a rule that can't be saved. ``undo``: it was saved before,
        so its models needn't be able to run now; the org's policy still applies."""
        routing_rules.check_structure(size, rule)
        if not rule:
            return
        if undo:
            for name in routing_rules.preferences(rule):
                try:
                    profile = profiles.load_profile(name, self.library)
                except (KeyError, profiles.ProfileError):
                    continue
                if reason := self.policy.refusal(profile):
                    raise ValueError(reason)

        def eligible(name):
            reason = self.availability(name)
            return None if isinstance(reason, autopilot._QuotaWait) else reason

        cfg = replace(self.cfg, routing_rules={})
        if size == "reviewer":
            review, _ = self._reviewer(cfg, eligible)
            pool = review.order
            # A pin's backups are pinned too: Avoid would drop them from its order.
            pins = [cfg.review_profile, *cfg.reviewer_fallbacks] if cfg.review_profile else []
            if not cfg.reviewer_models_inherited:
                pins.extend(name for names in cfg.agent_models.get("reviewer", {}).values() for name in names)
        else:
            from brindle import model_choice

            pool = cascade.workers(
                cfg, self.library, size, availability=eligible,
                standing_fable=model_choice.standing_fable(self.db, self.repo, size)).order
            pins = [name for agent in cfg.agent_models if agent != "reviewer"
                    for name in cascade.agent_pool(cfg, self.library, agent, size) or []]
        routing_rules.validate_rule(size, rule, None if undo else pool, pins=[name for name in pins if eligible(name) is None])

    def picks(self, *, saving: bool) -> tuple[dict[str, RoutingPickDTO], dict[str, str | None]]:
        rows = {}
        learned_picks = {}
        for size in (*config.WEIGHTS, "reviewer"):
            rule = self.cfg.routing_rules.get(size, {}) if self.cfg.routing_rules else {}
            decision = {}
            pin_reason = None
            if size == "reviewer":
                reviewer_learned = None
                if (not self.cfg.review_profile and not self.cfg.routing_locked.get(size)
                        and self.cfg.reviewer_models_inherited):
                    baseline = agents.default_review_profile(self.cfg, None, repo_root=self.repo)
                    candidate = agents.default_review_profile(self.cfg, None, self.db, self.repo)
                    if candidate != baseline:
                        reviewer_learned = candidate
                learned_picks[size] = reviewer_learned
                result, pins = self._reviewer(self.cfg, self.availability, learned=reviewer_learned,
                                              decision=decision)
                pick = result.first
                learned = pick is not None and pick == reviewer_learned and not result.preferred
                if pins and (reason := dict(result.skipped).get(pins[0])) and not isinstance(reason, autopilot._QuotaWait):
                    pin_reason = doctor.preference_reason(reason, pins[0])
                    result.skipped = [(name, pin_reason if name == pins[0] else why) for name, why in result.skipped]
            else:
                pick, learned, _ = autopilot._route_by_weight(
                    self.db, self.cfg, self.repo, size, None, None, decision,
                    policy={"workspace": self.workspace,
                            "managed": self.policy.managed,
                            "model_fields": self.policy._fields if self.policy.user_library else self.policy._model_fields,
                            "availability": self.availability},
                    preview=True, user_library=self.policy.user_library, saving=saving,
                )
                result = decision["cascade"]
                learned_picks[size] = decision.get("learned_pick")
            source = "table"
            if decision.get("token_saving"):
                source = "saving"
            elif learned:
                source = "learned"
            elif pick in routing_rules.preferences(rule) or set(rule.get("avoid", ())).intersection(result.pool):
                source = "rule"
            rows[size] = RoutingPickDTO(
                pick=pick, fallback=next((name for name in result.order if name != pick), None),
                source=source, rule=rule, skipped=[SkippedModelDTO(model=name, reason=reason)
                                                  for name, reason in result.skipped], pin_reason=pin_reason,
            )
        return rows, learned_picks
