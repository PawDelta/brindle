"""The models a session's lead can run on in brindle's own loop: New
session's "In brindle" group (docs/native-supervisor.md).

Three sources, each read from what brindle already keeps:

- a maker's API key, stored (``brindle keys``) or in the environment: that
  maker's lead models, named as Models.dev specs (``anthropic/claude-sonnet-5-5``)
  that native/catalog.py resolves to an endpoint;
- the person's native profiles (a cloud account, a custom endpoint), each
  where its key or route is set up;
- local models: native profiles on this machine whose model the local server
  lists (local_setup.verify_tags), so only a model that would run is offered.

A Claude subscription is never one of them: its token is never stored
(keystore.REFUSED), and a profile that sends it is left out
(profiles.subscription_token_problem). Subscriptions lead in their CLI.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, replace

from brindle import keystore, model_names, profiles
from brindle.native import route

# A maker's API key: its variables, what pays, its Models.dev provider, and the models offered to lead.
KEYS: tuple[tuple[tuple[str, ...], str, str, tuple[str, ...]], ...] = (
    (("ANTHROPIC_API_KEY",), "Anthropic key", "anthropic",
     ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")),
    (("OPENAI_API_KEY",), "OpenAI key", "openai", ("gpt-6.2-sol", "gpt-6.1-terra")),
    (("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"), "Gemini key", "google",
     ("gemini-4-argon", "gemini-3.8-flash")),
    (("OPENROUTER_API_KEY",), "OpenRouter key", "openrouter",
     ("qwen/qwen3-coder", "z-ai/glm-4.6", "moonshotai/kimi-k2")),
)
CLOUD = {"bedrock": "Bedrock", "vertex": "Vertex", "azure": "Azure"}
LOCAL_LOOK = 1.0    # seconds to wait on a local model server's list: New session waits on it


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


def _runs(p: profiles.Profile, local_has) -> bool:
    """Whether native profile ``p`` could lead now: an endpoint, no subscription
    token, its key at hand, and on this machine its model pulled."""
    from brindle.native import runner, serve

    if p.provider != "native" or not p.model or profiles.subscription_token_problem(p):
        return False
    if p.api_key_env and not _has_key(p.api_key_env):
        return False
    try:
        # The key may be stored rather than in this process's environment: checked above.
        ep = runner.endpoint_for(replace(p, api_key_env=None) if p.api_key_env else p)
    except ValueError:
        return False
    if serve.is_local(ep.base_url):
        return local_has(serve._host(ep.base_url), ep.model)
    return True


def lead_models(repo_root: str | None, *, local_has=None) -> list[Lead]:
    """The "In brindle" rows for a new session in ``repo_root``, keys first,
    then profiles; one row per model and payer. ``local_has(host, model)``:
    whether the local server at ``host`` has ``model`` (default: ask it)."""
    from brindle import local_setup

    if local_has is None:
        def local_has(host: str, model: str) -> bool:
            return local_setup.verify_tags(host, model, timeout=LOCAL_LOOK)

    rows: list[Lead] = []
    seen: set[tuple[str, str]] = set()

    def add(lead: Lead) -> None:
        if (lead.label, lead.pays) not in seen:
            seen.add((lead.label, lead.pays))
            rows.append(lead)

    with keystore.reading():
        for names, pays, maker, models in KEYS:
            if any(_has_key(n) for n in names):
                for m in models:
                    add(Lead(f"{maker}/{m}", model_names.model_name(m, "native").display, pays))
        try:
            every = profiles.list_profiles(repo_root)
        except Exception:  # noqa: BLE001 - a broken profile library must not hide the keys' models
            every = []
        for p in every:
            if _runs(p, local_has):
                local = route.of_profile(p).local
                add(Lead(p.model, model_names.model_name(p.model, "native", local=local, api=p.api).display,
                         _pays(p), p.name))
    return rows


def default_lead(rows: list[Lead]) -> Lead | None:
    """The row a new session leads on when the person has picked none: the
    first a medium task suits and a heavy one doesn't (model_catalog's tiers:
    Sonnet before Opus), else the first."""
    from brindle import model_catalog

    for lead in rows:
        found = model_catalog.lookup(lead.model.partition("/")[2] or lead.model)
        if found and "medium" in found.tiers and "heavy" not in found.tiers:
            return lead
    return rows[0] if rows else None
