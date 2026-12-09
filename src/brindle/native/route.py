"""Where a native profile's requests go, as the drawn session view's header
names it: "Bedrock us-east-1", "Vertex europe-west4", "Azure OpenAI",
"OpenRouter", "Ollama". Read from the profile, and from where the
transcript's usage events say requests actually went (a refusal can switch a
worker to a local model), without credentials or network, so the snapshot can
say it for every native agent."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from brindle.pricing import is_local

# Hosted APIs by their host (or a parent domain of it), and the models each bills at the catalog's
# list price: a maker's own API, its own models. A reseller's prices aren't known, so none.
HOSTS = {
    "api.anthropic.com": ("Anthropic API", ("claude-",)),
    "api.openai.com": ("OpenAI API", ("gpt-", "o3", "o4-")),
    "openrouter.ai": ("OpenRouter", ()),
    "generativelanguage.googleapis.com": ("Gemini API", ("gemini-",)),
    "api.deepseek.com": ("DeepSeek API", ("deepseek-",)),
    "z.ai": ("Z.ai", ("glm-",)),
    "api.mistral.ai": ("Mistral API", ("mistral-", "codestral-", "devstral-", "magistral-")),
    "api.groq.com": ("Groq", ()),
    "api.together.xyz": ("Together AI", ()),
    "api.fireworks.ai": ("Fireworks AI", ()),
}
# Claude uses pricing.ROUTE_RATES. Vertex Gemini uses the catalog's list price.
CLOUD_LIST_PRICE = {"bedrock": ("claude-",), "vertex": ("claude-", "gemini-")}
# Model servers on this machine, by their usual port.
LOCAL_PORTS = {11434: "Ollama", 1234: "LM Studio", 8080: "llama.cpp"}


@dataclass(frozen=True)
class Route:
    label: str
    api: str
    region: str | None
    # On this machine: nothing is billed.
    local: bool
    # The model ids (prefixes) this route is known to bill at the catalog's price (see
    # pricing.route_estimate); any other is priced only by an override.
    list_price: tuple[str, ...] = ()


def of(api: str | None, base_url: str | None, region: str | None = None) -> Route:
    """The route of a profile with this ``api``, ``base_url`` and ``region``."""
    api = (api or "openai").lower()
    if api in ("bedrock", "vertex"):
        name = "Bedrock" if api == "bedrock" else "Vertex"
        return Route(f"{name} {region}" if region else name, api, region, False, CLOUD_LIST_PRICE[api])
    if api == "azure":    # deployment prices vary by region and deployment type: none assumed
        return Route("Azure OpenAI", api, None, False)
    try:
        parts = urlsplit(base_url or "")
    except ValueError:
        return Route(api, api, None, False)
    try:
        port = parts.port
    except ValueError:
        port = None
    if is_local(base_url):
        return Route(LOCAL_PORTS.get(port or 0, "This machine"), api, None, True)
    host = (parts.hostname or "").lower()
    for known, (name, list_price) in HOSTS.items():
        if host == known or host.endswith("." + known):
            return Route(name, api, None, False, list_price)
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


def origin(base_url: object) -> str | None:
    """``base_url``'s scheme, host and port alone: what a route is told by,
    and safe to keep. A path, query or user part can hold a credential. None
    for one that can't be read (not a string, not a URL): an unknown route."""
    if not isinstance(base_url, str):
        return None
    try:
        parts = urlsplit(base_url)
        host = parts.hostname
    except ValueError:      # "http://[bad": an unclosed IPv6 bracket
        return None
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        port = None
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme or 'https'}://{host}" + (f":{port}" if port else "")


# Where a request went, as a usage event records it: (api, origin, region); all None for an
# event from before brindle recorded it (the profile's route, then).
Where = tuple[str | None, str | None, str | None]


@dataclass
class Spend:
    """A native transcript's usage events, summed by where each request went
    and the model that answered: ``by`` maps (*Where, model) to [input,
    output, cache read] tokens. ``last``: where the last request went (None
    before any recorded it)."""

    by: dict[tuple, list[int]] = field(default_factory=dict)
    last: Where | None = None


_SPEND: dict[str, tuple[int, int, Spend]] = {}    # path -> (inode, bytes read, what they held)
_SPEND_LOCK = threading.Lock()


def spend(path: Path | str) -> Spend:
    """``path``'s Spend, read on from where the last call stopped (a
    transcript only grows; one replaced or shortened is read again)."""
    p = Path(path)
    with _SPEND_LOCK:
        try:
            st = p.stat()
        except OSError:
            return Spend()
        inode, offset, s = _SPEND.get(str(p), (st.st_ino, 0, Spend()))
        if inode != st.st_ino or offset > st.st_size:
            offset, s = 0, Spend()
        try:
            with p.open("rb") as f:
                f.seek(offset)
                data = f.read()
        except OSError:
            data = b""    # unreadable now: what was read before still stands
        end = data.rfind(b"\n") + 1    # a line still being written waits for the next read
        for line in data[:end].splitlines():
            if b'"usage"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("type") != "usage":
                continue
            r = e.get("route") if isinstance(e.get("route"), dict) else {}
            # An earlier record kept the whole base_url: only its origin is read from it.
            where: Where = (r.get("api"), r.get("origin") or origin(r.get("base_url")), r.get("region"))
            tokens = s.by.setdefault((*where, e.get("model")), [0, 0, 0])
            for i, name in enumerate(("input_tokens", "output_tokens", "cache_read_tokens")):
                n = e.get(name)
                tokens[i] += n if isinstance(n, int) else 0
            if r:
                s.last = where
        _SPEND[str(p)] = (st.st_ino, offset + end, s)
        # A copy: the cached one goes on growing under the lock while the caller reads this.
        return Spend({k: list(v) for k, v in s.by.items()}, s.last)
