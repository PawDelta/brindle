"""The models a session's lead can run on in brindle's own loop: New
session's "In brindle" group (docs/native-supervisor.md).

Three sources, each read from what brindle already keeps:

- a maker's API key, stored (``brindle keys``) or in the environment: the
  lead models the Models.dev catalog lists for that maker, each one only
  where native/catalog.py resolves it to an endpoint, as the launcher will:
  the models brindle knows (model_catalog, the newest of each line) and
  brindle's own key-billed picks (worker_models), or the provider's catalog
  models that support tools when there are no such picks;
- the person's native profiles (a cloud account, a custom endpoint): where
  the runner accepts the profile, its key is at hand and, for Bedrock or
  Vertex, a credential the native loop signs with is good;
- local models: native profiles on this machine whose model the local
  server lists, asked the way that server answers (model_availability's
  discovery: Ollama's /api/tags, /v1/models for LM Studio, llama.cpp and
  other OpenAI-compatible servers). A built-in local profile is only asked
  about once Ollama is installed: until then nobody has set it up.

A Claude subscription is never one of them: its token is never stored
(keystore.REFUSED), and a profile that sends it is left out
(profiles.subscription_token_problem). Subscriptions lead in their CLI.
"""

from __future__ import annotations

import os
import time
from dataclasses import asdict, dataclass, replace
from typing import Callable

from brindle import keystore, model_availability, model_catalog, model_names, profiles
from brindle.native import catalog, route

CLOUD = {"bedrock": "Bedrock", "vertex": "Vertex", "azure": "Azure"}
LOCAL_LOOK = 1.0    # seconds to wait on a local model server's list: New session waits on it

# One checker for the daemon: a local server's list is kept for its TTL, so
# opening New session again doesn't ask the server again.
_CHECKER = model_availability.ModelAvailabilityChecker(timeout=LOCAL_LOOK)


@dataclass(frozen=True)
class Lead:
    model: str               # what POST /sessions sends with provider "native"
    label: str               # "Claude Sonnet 5.5"
    pays: str                # "Anthropic key", "Bedrock", "This machine"
    profile: str | None = None   # the native profile it runs on, when it comes from one

    def to_json(self) -> dict:
        return asdict(self)


def _has_key(name: str) -> bool:
    if name in keystore.REFUSED:
        return False
    return bool(os.environ.get(name, "").strip()) or keystore.get_key(name) is not None


def _pays(p: profiles.Profile) -> str:
    r = route.of_profile(p)
    if r.local:
        return "This machine"
    if r.api in CLOUD:
        return CLOUD[r.api]
    name = r.label.removesuffix(" API")
    return f"{name} key" if p.api_key_env else name


def _maker_models(maker: str, data: dict, access) -> list[str]:
    """The lead models Models.dev lists for ``maker`` that the launcher can
    resolve: the models brindle knows (model_catalog, newest of each line
    among those that resolve, in its order), then brindle's own key-billed
    picks (worker_models, such as OpenRouter's Qwen3 Coder). When there are no
    curated picks, offer resolvable models that aren't marked as tool-less."""
    from brindle import agents, worker_models

    provider = data.get(maker)
    listed = provider.get("models") if isinstance(provider, dict) else None
    if not isinstance(listed, dict):
        return []

    def runs(mid: str) -> bool:
        try:
            resolved = catalog.resolve(f"{maker}/{mid}", data)
        except catalog.CatalogError:
            return False
        profile = profiles.Profile(agents.SUPERVISOR, "", "native", "", model=resolved.model,
                                   api=resolved.api, base_url=resolved.base_url, api_key_env=resolved.api_key_env)
        return access.allows_native_profile(profile, resolved.model)

    known: dict[str, str] = {}      # model_catalog key -> the id Models.dev lists it under
    for mid in listed:
        key = model_catalog.normalize(mid)
        entry = model_catalog.CATALOG.get(key)
        if entry is None or entry.provider == "opencode" or not runs(mid):
            continue
        if key not in known or mid == key:
            known[key] = mid
    newest = [k for k in known if not any(n in known for n in model_catalog.newer_versions(k))]
    order = list(model_catalog.CATALOG)
    out = [known[k] for k in sorted(newest, key=order.index)]
    for pick in worker_models.CATALOG:
        if pick.how == worker_models.KEY and pick.model in listed and pick.model not in out and runs(pick.model):
            out.append(pick.model)
    return out or [mid for mid, model in listed.items()
                   if isinstance(model, dict) and model.get("tool_call") is not False and runs(mid)]


def _bedrock_ready() -> bool:
    """Whether the credential the native loop would sign Bedrock calls with is
    good, read from local state only: the source the runner's
    cloud.aws_source picks and checks (environment keys; the profile from the
    environment or ``brindle login``'s stored setup; its brindle federation,
    SSO role or shared-file keys), never minting one: no AWS SSO call, no
    federation exchange. brindle's federation counts while the credential it
    last minted is still valid."""
    from brindle import cloud_credential
    from brindle.native import client, cloud

    try:
        src = cloud.aws_source()
    except client.ClientError:
        return False
    if src.brindle_org is None:
        return True
    _, _, expires = cloud_credential._cached("aws", src.brindle_org)
    return cloud_credential._valid(expires, time.time())


def _cloud_ready(api: str) -> bool:
    """Whether the machine's Bedrock or Vertex sign-in is good now."""
    from brindle import cloud_login

    return _bedrock_ready() if api == "bedrock" else cloud_login.status(api).ok


def _local_has(p: profiles.Profile, base_url: str, model: str) -> bool:
    env = dict(os.environ)
    if p.api_key_env and p.api_key_env not in env:
        stored = keystore.get_key(p.api_key_env)
        if stored:
            env[p.api_key_env] = stored
    asked = replace(p, base_url=base_url, model=model)
    return _CHECKER.check(asked, effective_env=env, timeout=LOCAL_LOOK).status == "available"


def _runs(p: profiles.Profile, repo_root: str | None, *, local_has, cloud_ready) -> bool:
    """Whether native profile ``p`` could lead now: the runner takes it, no
    subscription token, its key at hand, its cloud sign-in good, and on this
    machine its model listed by the local server."""
    from brindle.native import cloud, runner, serve

    if p.provider != "native" or not p.model or profiles.subscription_token_problem(p):
        return False
    api = (p.api or "openai").lower()
    if p.api_key_env and api not in cloud.CLOUD_APIS and not _has_key(p.api_key_env):
        return False
    try:
        # A cloud profile is checked as it is (it may not name a key); another's
        # key may be stored rather than in this process's environment: checked above.
        ep = runner.endpoint_for(p if api in cloud.CLOUD_APIS or not p.api_key_env
                                 else replace(p, api_key_env=None))
    except ValueError:
        return False
    if api in cloud.CLOUD_APIS:
        return cloud_ready(api)
    if serve.is_llama(ep.base_url):
        # brindle's own runtime, which may serve a custom model under another name.
        return serve.reachable(serve.Server(serve._host(ep.base_url), [ep.model]),
                               timeout=LOCAL_LOOK, require_model=True)
    if serve.is_local(ep.base_url):
        builtin = (profiles.profile_source(p.name, repo_root) or "").startswith("built-in profile")
        if builtin and not serve.ollama_available():
            return False
        return local_has(p, ep.base_url, ep.model)
    return True


@model_catalog.one_list()
def lead_models(repo_root: str | None, *, catalog_data: dict | None = None,
                local_has: Callable[[profiles.Profile, str, str], bool] = _local_has,
                cloud_ready: Callable[[str], bool] = _cloud_ready) -> list[Lead]:
    """The "In brindle" rows for a new session in ``repo_root``, keys first,
    then profiles; one row per model and payer. ``catalog_data``: the
    Models.dev catalog (default: native/catalog.load())."""
    from brindle.pro import team_policy

    access = team_policy.access(repo_root)
    if not access.offers_native():
        return []
    rows: list[Lead] = []
    seen: set[tuple[str, str]] = set()

    def add(lead: Lead) -> None:
        if (lead.label, lead.pays) not in seen:
            seen.add((lead.label, lead.pays))
            rows.append(lead)

    with keystore.reading(), keystore.listed_reads():
        makers = [(maker, provider.name) for maker, provider in catalog.KEY_PROVIDERS.items()
                  if not access.deny_personal_keys and any(_has_key(name) for name in provider.key_envs)]
        if makers and catalog_data is None:
            try:
                catalog_data = catalog.load()
            except catalog.CatalogError:
                catalog_data = {}
        for maker, name in makers:
            for m in _maker_models(maker, catalog_data or {}, access):
                add(Lead(f"{maker}/{m}", model_names.model_name(m, "native").display, f"{name} key"))
        try:
            every = profiles.list_profiles(repo_root)
        except Exception:  # noqa: BLE001 - a broken profile library must not hide the keys' models
            every = []
        for p in every:
            if (p.provider == "native" and access.allows_native_profile(p, p.model)
                    and _runs(p, repo_root, local_has=local_has, cloud_ready=cloud_ready)):
                local = route.of_profile(p).local
                add(Lead(p.model, model_names.model_name(p.model, "native", local=local, api=p.api).display,
                         _pays(p), p.name))
    return rows


def default_lead(rows: list[Lead]) -> Lead | None:
    """The row a new session leads on when the person has picked none: the
    first a medium task suits and a heavy one doesn't (model_catalog's tiers:
    Sonnet before Opus), else the first."""
    for lead in rows:
        found = model_catalog.lookup(lead.model.partition("/")[2] or lead.model)
        if found and "medium" in found.tiers and "heavy" not in found.tiers:
            return lead
    return rows[0] if rows else None
