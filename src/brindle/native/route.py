"""Where a native profile's requests go, as the drawn session view's header
names it: "Bedrock us-east-1", "Vertex europe-west4", "Azure OpenAI",
"OpenRouter", "Ollama". Read from the profile alone (no credentials, no
network), so the snapshot can say it for every native agent."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from brindle.pricing import is_local

# Hosted APIs by their host (or a parent domain of it).
HOSTS = {
    "api.anthropic.com": "Anthropic API",
    "api.openai.com": "OpenAI API",
    "openrouter.ai": "OpenRouter",
    "generativelanguage.googleapis.com": "Gemini API",
    "api.deepseek.com": "DeepSeek API",
    "z.ai": "Z.ai",
    "api.mistral.ai": "Mistral API",
    "api.groq.com": "Groq",
    "api.together.xyz": "Together AI",
    "api.fireworks.ai": "Fireworks AI",
}
# Model servers on this machine, by their usual port.
LOCAL_PORTS = {11434: "Ollama", 1234: "LM Studio", 8080: "llama.cpp"}


@dataclass(frozen=True)
class Route:
    label: str
    api: str
    region: str | None
    # On this machine: nothing is billed.
    local: bool


def of(api: str | None, base_url: str | None, region: str | None = None) -> Route:
    """The route of a profile with this ``api``, ``base_url`` and ``region``."""
    api = (api or "openai").lower()
    if api in ("bedrock", "vertex"):
        name = "Bedrock" if api == "bedrock" else "Vertex"
        return Route(f"{name} {region}" if region else name, api, region, False)
    if api == "azure":
        return Route("Azure OpenAI", api, None, False)
    parts = urlsplit(base_url or "")
    try:
        port = parts.port
    except ValueError:
        port = None
    if is_local(base_url):
        return Route(LOCAL_PORTS.get(port or 0, "This machine"), api, None, True)
    host = (parts.hostname or "").lower()
    for known, name in HOSTS.items():
        if host == known or host.endswith("." + known):
            return Route(name, api, None, False)
    return Route(host or api, api, None, False)


def of_profile(profile) -> Route:
    """``profile``'s route; a Bedrock or Vertex profile without a region gets
    the one its runner would use (the environment ``brindle login`` set up)."""
    api = (profile.api or "openai").lower()
    region = profile.region
    if api in ("bedrock", "vertex") and not region:
        from brindle.native import cloud

        region = cloud.default_region(api)
    return of(api, profile.base_url, region)
