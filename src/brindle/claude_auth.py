"""Claude credential and managed-route selection without loading the provider registry."""

import json
import os
from dataclasses import dataclass


# Where Claude Code reads its org-managed settings (its documented system
# paths); BRINDLE_CLAUDE_MANAGED_SETTINGS (os.pathsep-separated) replaces them.
MANAGED_SETTINGS_PATHS = (
    "/Library/Application Support/ClaudeCode/managed-settings.json",   # macOS
    "/etc/claude-code/managed-settings.json",                          # Linux, WSL
    "C:\\Program Files\\ClaudeCode\\managed-settings.json",            # Windows
)
# Variables in a managed `env` that mean the org picks Claude's backend or credential.
MANAGED_ENV_KEYS = ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                    "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
                    "ANTHROPIC_FOUNDRY_BASE_URL")


def managed_settings_paths() -> list[str]:
    override = os.environ.get("BRINDLE_CLAUDE_MANAGED_SETTINGS")
    return [p for p in override.split(os.pathsep) if p] if override is not None else list(MANAGED_SETTINGS_PATHS)


def claude_org_managed() -> str | None:
    """What Claude Code's managed settings take over, or None: ``apiKeyHelper``,
    or the name of the first credential/backend variable in a managed ``env``.
    An unreadable or malformed file counts as absent."""
    for path in managed_settings_paths():
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("apiKeyHelper"):
            return "apiKeyHelper"
        env = data.get("env")
        if isinstance(env, dict):
            for key in MANAGED_ENV_KEYS:
                if env.get(key):
                    return key
    return None


def _stored_key(name: str) -> bool:
    from brindle import keystore

    try:
        return bool(keystore.get_key(name))
    except keystore.CredentialError:
        return False


@dataclass
class Credential:
    kind: str            # "org-managed", "cloud", "token", "api key", "subscription"
    name: str = ""       # the variable or setting that supplies it
    source: str = ""     # "environment" or the key store's backend

    @property
    def keyed(self) -> bool:
        """Billed per token through a key or token."""
        return self.kind in ("api key", "token")


def backend_label(backend: str) -> str:
    """How a key store backend (keystore.backend_name) reads in doctor."""
    return {"keychain": "keychain", "secret-service": "secret service"}.get(backend, "key file")


def claude_credential(*, auth: str | None = None) -> Credential:
    """Which credential Claude Code uses in a brindle pane, in its own order of
    precedence: an org's managed settings, a cloud provider, ANTHROPIC_AUTH_TOKEN,
    ANTHROPIC_API_KEY (exported, else stored when auth permits it), else the
    subscription login. Names only; no value is read out."""
    from brindle import connections, keystore

    org = claude_org_managed()
    if org:
        return Credential("org-managed", org)
    for name in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        if os.environ.get(name):
            return Credential("cloud", name, "environment")
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return Credential("subscription", "CLAUDE_CODE_OAUTH_TOKEN", "environment")
    # A profile's auth takes precedence over the saved connection. The
    # background /usage command still sees inherited environment credentials.
    if auth is None:
        use_stored = (connections.saved("claude").get("method") != "sign_in"
                      or connections.org_managed("claude"))
    else:
        use_stored = auth not in ("subscription", "cloud")
    for name, kind in (("ANTHROPIC_AUTH_TOKEN", "token"), ("ANTHROPIC_API_KEY", "api key")):
        if os.environ.get(name):
            return Credential(kind, name, "environment")
        if keystore.prompts_allowed():
            stored = use_stored and _stored_key(name)
        else:   # unread: a stored API key counts only when the profile or the person chose one
            stored = (use_stored and name == "ANTHROPIC_API_KEY"
                      and "api_key" in (auth, connections.saved("claude").get("method")))
        if stored:
            try:
                backend = keystore.backend_name()
            except keystore.CredentialError:
                backend = "file"
            return Credential(kind, name, backend_label(backend))
    return Credential("subscription")
