"""Claude subscription identity from its public config, never its token store."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

STATUS_IDENTITY = "BRINDLE_CLAUDE_USAGE_IDENTITY"
STATUS_AUTH = "BRINDLE_CLAUDE_USAGE_AUTH"


def identity() -> str | None:
    from brindle import provider_homes

    # An explicit token can belong to someone other than the config's account.
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return None
    return identity_from_config(Path(provider_homes.claude_global_config()))


def identity_from_config(path: Path) -> str | None:
    """The public OAuth account in a known config file, without resolving the CLI home."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    account = data.get("oauthAccount") if isinstance(data, dict) else None
    if not isinstance(account, dict):
        return None
    parts = [account.get("accountUuid"), account.get("organizationUuid")]
    if all(isinstance(part, str) and part.strip() for part in parts):
        return json.dumps(parts)
    # Corporate SSO/Enterprise configs can carry organizationUuid (or orgId)
    # without an accountUuid; scope by org (plus email when present) so
    # org accounts stay isolated from each other and from empty configs.
    org = account.get("organizationUuid") or account.get("orgId")
    if isinstance(org, str) and org.strip():
        acct = account.get("accountUuid") or account.get("emailAddress") or ""
        return json.dumps([acct.strip() if isinstance(acct, str) else "", org.strip()])
    return None


def cache_key(provider: str, *, who: str | None = None) -> str | None:
    if provider != "claude":
        return provider
    who = who or identity()
    return "claude:" + hashlib.sha256(who.encode()).hexdigest() if who else None


def route_limit_key(provider: str, route: str | None = None) -> str:
    """Fallback quota.json key for real CLI limit errors when no subscription
    identity applies (Bedrock, Vertex, API keys, corporate gateways, explicit
    OAuth tokens), optionally scoped by a secret-free route fingerprint."""
    return f"{provider}:limit:{route}" if route else f"{provider}:limit"


def limit_key(provider: str, *, who: str | None = None, route: str | None = None) -> str:
    """Key under which a real CLI limit error is stored for ``provider``."""
    if route:
        return route_limit_key(provider, route)
    return cache_key(provider, who=who) or route_limit_key(provider)
