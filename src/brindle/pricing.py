"""What a model's tokens cost, in US dollars per million tokens (MTok).

``PRICES`` holds the providers' published list prices as of ``AS_OF``, copied
from their official pricing pages:

- Anthropic: https://platform.claude.com/docs/en/about-claude/pricing
- OpenAI: https://developers.openai.com/api/docs/pricing (Standard tier)
- Gemini: https://ai.google.dev/gemini-api/docs/pricing (Standard tier)

Each price has four rates: uncached input, output, cache write and cache
read. Anthropic's cache write is the 5-minute rate (1.25x input; brindle's
transcripts don't say which TTL a write used). OpenAI lists a cache-write
price (1.25x input) for its gpt-6 and gpt-5.6 models; for the older ones it
lists none, so there the cache write rate is the input rate. OpenAI's prices
are its short-context (<= 272K input tokens) ones: gpt-6's long-context
rates are higher, and brindle doesn't see each request's length.

A model brindle has no price for costs "unknown", never a guess. A profile
that runs on this machine (a native profile whose ``base_url`` is localhost)
costs $0. The ``pricing`` key in ``~/.brindle/config.json`` or a repo's
``.brindle/config.json`` / ``config.local.json`` adds or overrides prices::

    "pricing": {"my-model": {"input": 1, "output": 5, "cache_write": 1.25, "cache_read": 0.1}}

``input`` and ``output`` are required; a missing ``cache_write`` or
``cache_read`` is charged at the input rate. Prices are list prices: a
subscription, batch or negotiated discount makes the real bill lower, and
data residency or fast mode makes it higher.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from brindle.model_catalog import ALIASES, CATALOG, FREE, MTOK, Price, normalize

AS_OF = _dt.date(2026, 10, 6)  # oldest retained rates; new entries carry sources in model_catalog
STALE_DAYS = 90
FREE_LABEL = "Free"

# Compatibility views for callers that inspect the tables. Model facts live in
# model_catalog; adding a row there supplies both the regular and launch rates.
PRICES: dict[str, Price] = {key: model.price for key, model in CATALOG.items()}
PRICES.update({alias: PRICES[key] for alias, key in ALIASES.items()})
PROMOS: dict[str, tuple[_dt.date, Price]] = {
    key: model.promo for key, model in CATALOG.items() if model.promo is not None
}


def _parse_override(value: object) -> Price | None:
    if not isinstance(value, dict):
        return None
    try:
        inp, out = float(value["input"]), float(value["output"])
        write = float(value.get("cache_write", inp))
        read = float(value.get("cache_read", inp))
    except (KeyError, TypeError, ValueError):
        return None
    if min(inp, out, write, read) < 0:
        return None
    return Price(inp, out, write, read)


def overrides(raw: object) -> dict[str, Price]:
    """The valid entries of a ``pricing`` config value, keyed like ``PRICES``.
    An entry without numeric ``input`` and ``output`` is ignored."""
    if not isinstance(raw, dict):
        return {}
    found = {}
    for model, value in raw.items():
        price = _parse_override(value)
        if isinstance(model, str) and price is not None:
            found[normalize(model)] = price
    return found


def repo_overrides(repo_root: str | None) -> dict[str, Price]:
    """The ``pricing`` overrides in force for ``repo_root`` (or the user's
    own, without a repo). An unreadable config means none."""
    from brindle import config

    try:
        if repo_root:
            return overrides(config.load_repo_config(repo_root).pricing)
        return overrides(config.user_settings().get("pricing"))
    except Exception:  # noqa: BLE001 - a broken config: list prices only
        return {}


def price_for(model: str | None, extra: dict[str, Price] | None = None) -> Price | None:
    """``model``'s price (``extra`` first, then a launch rate still running
    today, then ``PRICES``), or None when brindle doesn't know it."""
    if not model:
        return None
    key = normalize(model)
    if extra and key in extra:
        return extra[key]
    promo = PROMOS.get(key)
    if promo and _dt.date.today() < promo[0]:   # checked per lookup: a long-lived daemon crosses the end
        return promo[1]
    return PRICES.get(key)


def is_local(base_url: str | None) -> bool:
    try:
        return urlsplit(base_url or "").hostname in ("localhost", "127.0.0.1", "::1")
    except ValueError:
        return False


def profile_price(name: str | None, repo_root: str | None,
                  extra: dict[str, Price] | None = None) -> Price | None:
    """The price of the model profile ``name`` runs: $0 for a local model,
    None when the profile is unknown or names no model brindle has a price
    for (e.g. a Claude profile without ``model``, which runs whatever the
    account's default is)."""
    from brindle.profiles import load_profile

    if not name:
        return None
    try:
        p = load_profile(name, repo_root)
    except Exception:  # noqa: BLE001 - a profile since removed
        return None
    if is_local(p.base_url):
        return FREE
    return price_for(p.model, extra if extra is not None else repo_overrides(repo_root))


@dataclass(frozen=True)
class RouteRate:
    """What a cloud route charges against a model's list price, as read on ``as_of`` at ``source``."""

    factor: float
    as_of: _dt.date
    source: str


# The cloud routes whose own price differs from the model's list price. Both
# charge 10% more on a regional endpoint than on the global one, for Claude
# from Sonnet 4.5 on; older Claude models and other families keep the list price.
ROUTE_RATES: dict[str, RouteRate] = {
    "bedrock": RouteRate(1.10, _dt.date(2026, 12, 3),
                         "https://platform.claude.com/docs/en/build-with-claude/claude-on-amazon-bedrock"),
    "vertex": RouteRate(1.10, _dt.date(2026, 12, 3),
                        "https://platform.claude.com/docs/en/build-with-claude/claude-on-vertex-ai"),
}
# Claude models older than Sonnet 4.5: the routes charge them the list price everywhere.
_LIST_PRICE_EVERYWHERE = frozenset({"claude-opus-4-1", "claude-opus-4", "claude-sonnet-4", "claude-3-5-haiku"})
_BEDROCK_REGION = r"(?:(?:global|us|eu|apac|jp|au|ca|us-gov)\.)?"
_BEDROCK_PREFIX = re.compile(
    rf"^{_BEDROCK_REGION}(?:ai21|amazon|anthropic|cohere|deepseek|meta|mistral)\."
)
_BEDROCK_VERSIONED_PREFIX = re.compile(rf"^{_BEDROCK_REGION}[a-z][a-z0-9]*\.")
_BEDROCK_REVISION = re.compile(r"-v\d+:\d+$")
_VERTEX_PUBLISHER = re.compile(r"(?:^|/)publishers/[^/]+/models/")
_VERTEX_REVISION = re.compile(r"-\d{3}$")
_SNAPSHOT_DATE = re.compile(r"(?:[-@]\d{8}|-\d{4}-\d{2}-\d{2})$")


@dataclass(frozen=True)
class Estimate:
    """A route's price for a model, and the date the rates behind it were read: an estimate, not a bill."""

    price: Price
    as_of: _dt.date


def route_model(model: str, *, api: str | None = None) -> str:
    """``model`` as the price table keys it, from a cloud route's own id:
    ``us.anthropic.claude-sonnet-5-5-20261001-v1:0`` (Bedrock) and
    ``publishers/anthropic/models/claude-sonnet-5-5@20261001`` (Vertex) are
    ``claude-sonnet-5-5``. Slash-qualified deployments and vendor/model ids
    are keyed by their final segment. Version suffixes such as ``-v3`` are
    part of the model ID unless the route identifies a serving revision."""
    route_id = model.strip().lower()
    key = route_id.rsplit("/", 1)[-1]
    api = (api or "").lower()
    if _BEDROCK_REVISION.search(key):
        key = _BEDROCK_REVISION.sub("", _BEDROCK_VERSIONED_PREFIX.sub("", key))
    else:
        key = _BEDROCK_PREFIX.sub("", key)
    key = _SNAPSHOT_DATE.sub("", key)
    if api == "vertex" or _VERTEX_PUBLISHER.search(route_id):
        key = _VERTEX_REVISION.sub("", key)
    return normalize(key or model)


def route_estimate(api: str | None, model: str | None, *, region: str | None = None, local: bool = False,
                   list_price: tuple[str, ...] = (), extra: dict[str, Price] | None = None) -> Estimate | None:
    """What ``model``'s tokens cost on route ``api`` (``region`` for Bedrock and
    Vertex), or None: for a model on this machine (nothing is billed) and for
    one brindle has no price for on this route. A ``pricing`` override for
    ``"<api>/<model>"`` or ``"<model>"`` wins. Otherwise only a model the route
    is known to sell at the catalog's price (``list_price``: id prefixes, see
    native.route) is priced: a reseller or a custom server serving a known
    model id bills its own prices. On a regional Bedrock or Vertex endpoint a
    Claude model from Sonnet 4.5 on costs ``ROUTE_RATES``' premium; a global
    one (a ``global.`` Bedrock id, the Vertex region ``global``) the list price."""
    if local or not model:
        return None
    api = (api or "openai").lower()
    key = route_model(model, api=api)
    if extra:
        override = extra.get(f"{api}/{key}") or extra.get(key)
        if override is not None:
            return Estimate(override, _dt.date.today())
    price = price_for(key)
    if price is None or not key.startswith(list_price):
        return None
    rate = ROUTE_RATES.get(api)
    globally = model.strip().rsplit("/", 1)[-1].startswith("global.") or (region or "").lower() == "global"
    if rate is None or globally or not key.startswith("claude-") or key in _LIST_PRICE_EVERYWHERE:
        return Estimate(price, AS_OF)
    f = rate.factor
    return Estimate(Price(price.input * f, price.output * f, price.cache_write * f, price.cache_read * f),
                    max(AS_OF, rate.as_of))


def stale_warning(today: _dt.date | None = None) -> str | None:
    """A warning when the built-in prices are more than ``STALE_DAYS`` old."""
    today = today or _dt.date.today()
    age = (today - AS_OF).days
    if age <= STALE_DAYS:
        return None
    return (f"brindle's built-in prices are from {AS_OF.isoformat()} ({age} days ago) and may be "
            "out of date: update brindle, or set current ones under \"pricing\" in "
            "~/.brindle/config.json.")


def money(dollars: float) -> str:
    if dollars and abs(dollars) < 0.01:
        return "<$0.01"
    return f"${dollars:,.2f}"


__all__ = ["ALIASES", "AS_OF", "Estimate", "FREE", "FREE_LABEL", "PRICES", "Price", "ROUTE_RATES", "RouteRate",
           "STALE_DAYS", "is_local", "money", "normalize", "overrides", "price_for", "profile_price",
           "repo_overrides", "route_estimate", "route_model", "stale_warning"]
