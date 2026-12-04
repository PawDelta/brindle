"""The models a session's lead can run on in brindle's own loop: New
session's "In brindle" group (docs/native-supervisor.md).

Three sources, each read from what brindle already keeps:

- a maker's API key, stored (``brindle keys``) or in the environment: the
  lead models the Models.dev catalog lists for that maker, each one only
  where native/catalog.py resolves it to an endpoint, as the launcher will:
  the models brindle knows (model_catalog, the newest of each line) and
  brindle's own key-billed picks (worker_models);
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
from brindle.native import route

# A maker's API key: its variables, what pays, and its Models.dev provider.
KEYS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("ANTHROPIC_API_KEY",), "Anthropic key", "anthropic"),
    (("OPENAI_API_KEY",), "OpenAI key", "openai"),
    (("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"), "Gemini key", "google"),
    (("OPENROUTER_API_KEY",), "OpenRouter key", "openrouter"),
)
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


def _maker_models(maker: str, data: dict) -> list[str]:
    """The lead models Models.dev lists for ``maker`` that the launcher can
    resolve: the models brindle knows (model_catalog, newest of each line
    among those that resolve, in its order), then brindle's own key-billed
    picks (worker_models, such as OpenRouter's Qwen3 Coder)."""
    from brindle import worker_models
    from brindle.native import catalog

    provider = data.get(maker)
    listed = provider.get("models") if isinstance(provider, dict) else None
    if not isinstance(listed, dict):
        return []

    def runs(mid: str) -> bool:
        try:
            catalog.resolve(f"{maker}/{mid}", data)
        except catalog.CatalogError:
            return False
        return True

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
    return out


def _bedrock_ready() -> bool:
    """Whether the credential the native loop would sign Bedrock calls with is
    good, read from local state only: the profile and source
    cloud.aws_credentials picks, in its order (environment keys; the profile
    from the environment or ``brindle login``'s stored setup; its brindle
    federation hook, SSO login or shared-file keys), but never minting one:
    no AWS SSO call, no federation exchange."""
    from brindle import cloud_credential, cloud_login
    from brindle.native import client, cloud

    if os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
        return True
    name = cloud._setting("AWS_PROFILE") or cloud._setting("AWS_DEFAULT_PROFILE") or "default"
    config_path, creds_path = cloud._aws_paths()
    try:
        cp = cloud._aws_config(config_path)
        keys = cloud._aws_config(creds_path)
    except client.ClientError:
        return False
    section = "default" if name == "default" else f"profile {name}"
    conf = dict(cp.items(section)) if cp.has_section(section) else {}
    if conf.get("credential_process"):
        hook = cloud.BRINDLE_HOOK_RE.search(conf["credential_process"])
        if not hook or hook.group(1) != "aws":
            return False
        # brindle's federation: a credential it minted that hasn't expired.
        _, _, expires = cloud_credential._cached("aws", hook.group(2))
        return cloud_credential._valid(expires, time.time())
    if conf.get("sso_start_url") or conf.get("sso_session"):
        return cloud_login.status("bedrock", env={"AWS_PROFILE": name, "AWS_CONFIG_FILE": str(config_path)}).ok
    return keys.has_option(name, "aws_access_key_id") and keys.has_option(name, "aws_secret_access_key")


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
    if serve.is_local(ep.base_url):
        builtin = (profiles.profile_source(p.name, repo_root) or "").startswith("built-in profile")
        if builtin and not serve.ollama_available():
            return False
        return local_has(p, ep.base_url, ep.model)
    return True


def lead_models(repo_root: str | None, *, catalog_data: dict | None = None,
                local_has: Callable[[profiles.Profile, str, str], bool] = _local_has,
                cloud_ready: Callable[[str], bool] = _cloud_ready) -> list[Lead]:
    """The "In brindle" rows for a new session in ``repo_root``, keys first,
    then profiles; one row per model and payer. ``catalog_data``: the
    Models.dev catalog (default: native/catalog.load())."""
    from brindle.native import catalog

    rows: list[Lead] = []
    seen: set[tuple[str, str]] = set()

    def add(lead: Lead) -> None:
        if (lead.label, lead.pays) not in seen:
            seen.add((lead.label, lead.pays))
            rows.append(lead)

    with keystore.reading():
        makers = [(pays, maker) for names, pays, maker in KEYS if any(_has_key(n) for n in names)]
        if makers and catalog_data is None:
            try:
                catalog_data = catalog.load()
            except catalog.CatalogError:
                catalog_data = {}
        for pays, maker in makers:
            for m in _maker_models(maker, catalog_data or {}):
                add(Lead(f"{maker}/{m}", model_names.model_name(m, "native").display, pays))
        try:
            every = profiles.list_profiles(repo_root)
        except Exception:  # noqa: BLE001 - a broken profile library must not hide the keys' models
            every = []
        for p in every:
            if _runs(p, repo_root, local_has=local_has, cloud_ready=cloud_ready):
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
