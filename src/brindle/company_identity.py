"""Which company identity each agent signs in as, checked against the org
policy's ``agent_setup`` (see ``company_login``, which applies it).

``brindle doctor`` shows one line per agent and warns on a mismatch; with the
policy's ``enforce`` (Enterprise) a mismatch refuses to launch that provider's
agents. Only the CLIs' status output is read (``claude auth status``,
``aws sts get-caller-identity``, ``gcloud config get-value project``,
``az account show``, ``codex login status``), never a token. A CLI that is
missing, times out or answers nothing leaves the identity *undetermined*: that
is a warning, never a block. A route that leaves the cloud sign-in to the
person (Bedrock without the SSO group, Foundry without a subscription) is
only checked to be signed in: no account is matched, and that cloud's env-var
family stays in the pane (``own_signin``).

Commands are argv lists with a timeout, through ``company_login.run_cmd`` and
``company_login.which`` (which tests replace). Daemon doctor probes refresh in
the background, keyed by executable path, mtime and environment; policy checks
still run on each request. Terminal diagnostics ask for a fresh answer.

A launch (``launch_problem``) also remembers a determined, matching cloud
identity (bedrock, vertex, foundry) for ``LAUNCH_CACHE_SECONDS`` per key (route
and profile or project, plus a fingerprint of the cloud CLI's sign-in files and
env vars: path, mtime and size, never contents), in
``$BRINDLE_HOME/identity-launch-cache.json`` (0600), so the launches that start
together don't each probe; any change to the fingerprint probes again. The
Claude login (subscription, console) is never cached: ``claude auth status``
runs on every launch. A mismatch or an undetermined answer is never
remembered, and doctor never reads the file.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from brindle import cloud_credential, company_login, config, private_file
from brindle.singleflight import SingleFlight

CACHE_SECONDS = 30.0
LAUNCH_CACHE_SECONDS = 300.0
LAUNCH_CACHE_FILE = "identity-launch-cache.json"
PROBE_TIMEOUT = 20.0
RETRY_FACTOR = 3
PERSONAL_PLANS = ("free", "pro", "max")

# Under an enforced company identity (Enterprise), what can pick the account a
# Claude pane runs as. The pane gets exactly the route brindle checked
# (``enforced_route_env``): no profile env line in these families reaches it,
# and the inherited ones the route doesn't set are taken out of the pane, so the
# identity checked is the identity used. Matched by family, not a list of
# names, so a variable this list doesn't know (a new SDK setting) is covered.
PICK_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_SKIP_", "AWS_", "CLOUDSDK_",
                 "GOOGLE_", "GCLOUD_", "CLOUD_ML_", "AZURE_")
ROUTE_VARS = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})   # a picker outside those families
# Where the CLIs keep their sign-in, and how requests leave the machine:
# inherited, brindle's own probe sees the same, so only a profile's env line
# could point a pane elsewhere.
PROFILE_ONLY = frozenset({"CLAUDE_CONFIG_DIR", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
                          "NODE_EXTRA_CA_CERTS", "NODE_OPTIONS"})


def picks_account(name: str) -> bool:
    """Whether ``name`` can choose the backend, account or key of a Claude pane."""
    return name in ROUTE_VARS or name.upper().startswith(PICK_PREFIXES)


def profile_may_set(name: str) -> bool:
    """Whether a profile's env line ``name`` reaches a Claude pane under an
    enforced company identity."""
    return not picks_account(name) and name.upper() not in PROFILE_ONLY


# Always taken out under enforcement, whether or not anything says they're set.
KNOWN_PICKERS = frozenset({
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "ANTHROPIC_BEDROCK_BASE_URL", "AWS_BEARER_TOKEN_BEDROCK", "AWS_PROFILE", "AWS_DEFAULT_PROFILE",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN", "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_VERTEX_BASE_URL", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
    "CLOUDSDK_CONFIG", "CLOUDSDK_CORE_PROJECT", "CLOUDSDK_ACTIVE_CONFIG_NAME",
    "ANTHROPIC_FOUNDRY_RESOURCE", "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_FOUNDRY_BASE_URL",
    "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "AZURE_TENANT_ID", "AZURE_FEDERATED_TOKEN_FILE",
    "AZURE_CONFIG_DIR", "GOOGLE_EXTERNAL_ACCOUNT_ALLOW_EXECUTABLES"})


def enforced_deny(route: dict[str, str], *names, own: tuple[str, ...] = ()) -> list[str]:
    """The names a Claude pane starts without under an enforced company
    identity: every known account picker, plus every picker among ``names``
    (what the pane would inherit from this process and the tmux server, and
    the keys stored for it), less what the checked ``route`` sets and the
    families (``own``, see :func:`own_signin`) the route leaves to the person."""
    out = set(KNOWN_PICKERS)
    for group in names:
        out |= {n for n in group if picks_account(n)}
    return sorted(n for n in out - set(route) if not (own and n.upper().startswith(own)))


def own_signin(claude) -> tuple[str, ...]:
    """The env-var families a pane keeps under enforcement because the
    route leaves that cloud's sign-in to the person: Bedrock without the SSO
    group (``AWS_``), Foundry without a subscription (``AZURE_``). What
    brindle's own probe saw is what the pane gets."""
    if claude.federated:
        return ()       # brindle's own exchange is the sign-in: nothing of the person's stays
    if claude.route == "bedrock" and not claude.aws.sso:
        return ("AWS_",)
    if claude.route == "foundry" and not claude.azure.subscription_id:
        return ("AZURE_",)
    return ()

_cache: dict[tuple[str, ...], tuple[float, tuple[int, str]]] = {}
_probe_ran: ContextVar[bool | None] = ContextVar("company_identity_probe_ran", default=None)


def reset() -> None:
    _cache.clear()


def _now() -> float:
    return time.time()


def _launch_cache_path() -> Path:
    return config.brindle_home() / LAUNCH_CACHE_FILE


def _stat_files(paths) -> list[str]:
    """path, mtime and size of each file (``missing`` when it isn't there);
    never the contents."""
    out = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append(f"{p}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            out.append(f"{p}:missing")
    return out


def _dir_files(d: Path, prefix: str = "") -> list[Path]:
    try:
        return sorted(p for p in d.iterdir() if p.name.startswith(prefix))
    except OSError:
        return []


def _env(*names: str) -> list[str]:
    return [f"{n}={os.environ.get(n, '')}" for n in names]


def _present(*names: str) -> list[str]:
    """Whether each env var is set, never its value (these hold secrets)."""
    return [f"{n}={'set' if os.environ.get(n) else ''}" for n in names]


def _fingerprint(route: str, federated_cache: Path | None = None) -> str:
    """A digest of the cloud CLI's sign-in state for ``route``: the path,
    mtime and size of its credential files (never their contents) and the env
    vars that pick the account. Any change means the cached probe is stale.
    A federated AWS route also counts brindle's own credential cache file."""
    home = Path.home()
    parts: list[str] = [route]
    if federated_cache is not None:
        parts += _stat_files([federated_cache])
    if route == "bedrock":
        aws = home / ".aws"
        parts += _stat_files([aws / "config", aws / "credentials"]
                             + _dir_files(aws / "sso" / "cache") + _dir_files(aws / "cli" / "cache"))
        parts += _env("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION")
        parts += _present("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                          "AWS_WEB_IDENTITY_TOKEN_FILE")
    elif route == "vertex":
        gc = Path(os.environ.get("CLOUDSDK_CONFIG") or home / ".config" / "gcloud")
        parts.append(f"CLOUDSDK_CONFIG={gc}")
        parts += _stat_files([gc / "active_config", gc / "credentials.db", gc / "access_tokens.db",
                              gc / "application_default_credentials.json"]
                             + _dir_files(gc / "configurations", "config_"))
        parts += _env("CLOUDSDK_CORE_PROJECT", "CLOUDSDK_ACTIVE_CONFIG_NAME")
        parts += _present("GOOGLE_APPLICATION_CREDENTIALS")
    elif route == "foundry":
        az = Path(os.environ.get("AZURE_CONFIG_DIR") or home / ".azure")
        parts.append(f"AZURE_CONFIG_DIR={az}")
        parts += _stat_files([az / "azureProfile.json", az / "msal_token_cache.json"])
        parts += _env("AZURE_SUBSCRIPTION_ID")
        parts += _present("AZURE_CLIENT_ID")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _launch_key(org_id: str, claude) -> str | None:
    """The launch cache key for ``claude``'s route: the route key plus the
    credential fingerprint. None when nothing is cached: a gateway has no
    probe, and the Claude login (subscription, console) is probed on every
    launch because a switched login must never be missed."""
    if claude.route == "bedrock":
        base = f"claude|bedrock|{company_login.profile_name(org_id) if claude.aws.sso or claude.federated else 'own'}"
    elif claude.route == "vertex":
        base = f"claude|vertex|{claude.gcp.project}"
    elif claude.route == "foundry":
        z = claude.azure
        base = f"claude|foundry|{(z.subscription_id or z.base_url or z.resource).lower()}"
    else:
        return None
    cache = cloud_credential.aws_cache_path(org_id) if claude.federated and claude.route == "bedrock" else None
    return f"{base}|{_fingerprint(claude.route, cache)}"


def _read_launch_cache() -> dict:
    try:
        got = json.loads(_launch_cache_path().read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _launch_cache_hit(key: str) -> bool:
    at = _read_launch_cache().get(key)
    return isinstance(at, (int, float)) and 0 <= _now() - at < LAUNCH_CACHE_SECONDS


def _remember_launch(key: str) -> None:
    now = _now()
    entries = {k: v for k, v in _read_launch_cache().items()
               if isinstance(v, (int, float)) and 0 <= now - v < LAUNCH_CACHE_SECONDS}
    entries[key] = now
    path = _launch_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = private_file.create_temp(path.parent, f"{path.name}.")     # 0600, or this user's ACL alone
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(entries))
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
    except OSError:
        pass  # a cache that can't be written only means the next launch probes


def _probe(argv: list[str], cache: bool = True, home: dict[str, str] | None = None) -> tuple[int, str] | None:
    """(returncode, output) of a status command; None when its CLI isn't
    installed or the command couldn't run or timed out. ``home``: the config
    home the CLI's agents run with (provider_homes.launch_env), so the
    probe asks the same login; a cached answer is that home's only."""
    path = company_login.which(argv[0])
    if not path:
        return None
    from brindle import doctor

    if cache and doctor._background_probes.get():
        env = {**os.environ, **(home or {})}

        def probe():
            code, out = company_login.run_cmd([path, *argv[1:]], PROBE_TIMEOUT, env=env)
            return None if code in (124, 127) else (code, out)

        return doctor._cached_probe(path, tuple(argv[1:]), tuple(sorted(env.items())),
                                    probe, CACHE_SECONDS)
    key = (*argv, *sorted((home or {}).items()))
    env = {**os.environ, **home} if home else None
    if not cache:
        return _run_probe(argv, env, key)

    def ask() -> tuple[int, str] | None:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        return _run_probe(argv, env, key)

    # Launches side by side (a daemon start's recovery) ask once: the others take that
    # answer, whatever it is (a timeout or an unreadable one too), rather than ask again.
    return _probes.call(key, ask)


_probes = SingleFlight()    # _probe's, per command and config home


def _run_probe(argv: list[str], env: dict[str, str] | None, key: tuple[str, ...]) -> tuple[int, str] | None:
    code, out = company_login.run_cmd(argv, PROBE_TIMEOUT, env=env)
    if code == 124:     # a healthy CLI can miss the timeout on a loaded machine: once more, longer
        code, out = company_login.run_cmd(argv, PROBE_TIMEOUT * RETRY_FACTOR, env=env)
    if code in (124, 127):
        return None
    if _probe_ran.get() is not None:
        _probe_ran.set(True)
    _cache[key] = (time.monotonic(), (code, out))     # as of its answer: a slow probe's lasts its full time
    return code, out


def _json(out: str) -> dict | None:
    try:
        got = json.loads(out)
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


@dataclass
class Identity:
    """One agent's identity. ``problem`` is a mismatch with the policy, with
    its fix; ``determined`` is False when the CLI couldn't say."""
    provider: str
    line: str
    problem: str | None = None
    determined: bool = True
    signed_out: bool = False
    ident: str = ""    # who it is signed in as (ids only, never a token): see signin_pause
    billed: str | None = None       # who pays for this agent's use, when known


def _unknown(provider: str, tool: str, why: str = "", exe: str = "") -> Identity:
    install = company_login.install_hint(tool) if tool in company_login.INSTALL else None
    if why:
        return Identity(provider, f"{tool}: {why}", determined=False)
    if company_login.which(exe or tool):
        return Identity(provider, f"{tool} is installed but its sign-in check couldn't run, "
                        "so the identity can't be checked", determined=False)
    return Identity(provider, f"{tool} isn't installed, so the identity can't be checked"
                    + (f" (install: {install})" if install else ""), determined=False)


FIX = "run `brindle doctor --fix`"


def claude_identity(org_id: str, claude, cache: bool = True, home: dict[str, str] | None = None) -> Identity:
    """Claude's identity against ``claude`` (a ``ClaudeSetup``, or None: no
    policy, so only shown). ``home``: the config home of the agent being
    launched (its stored provider_homes decision), else the current one."""
    route = claude.route if claude is not None else None
    if route == "gateway":
        return Identity("claude", f"gateway {claude.gateway.base_url}",
                        ident=f"gateway:{claude.gateway.base_url}")
    if route == "bedrock":
        return _aws(org_id, claude, cache)
    if route == "vertex":
        return _gcloud(claude, cache)
    if route == "foundry":
        return _az(claude, cache)
    return _claude_login(claude, route, cache, home)


def _claude_login(claude, route, cache, home: dict[str, str] | None = None) -> Identity:
    from brindle import provider_homes, providers

    exe = providers.claude_binary()
    got = _probe([exe, "auth", "status"], cache, provider_homes.launch_env("claude") if home is None else home)
    if got is None:
        return _unknown("claude", "claude", exe=exe)
    status = _json(got[1])
    if status is None:
        return Identity("claude", "claude: status unreadable", determined=False)
    if not status.get("loggedIn", got[0] == 0):
        fix = _claude_login_cmd(route)
        return Identity("claude", "Claude: signed out", signed_out=True,
                        problem=f"Claude is signed out; {FIX} or run `{fix}`" if claude is not None else None)
    org, name, plan = status.get("orgId"), status.get("orgName"), status.get("subscriptionType")
    who = f"org {name or org or 'none'}" + (f" ({org})" if org and name else "") + \
        (f", plan {plan}" if plan else "")
    line = f"Claude: {who}"
    problem = None
    if claude is not None and route in ("subscription", "console"):
        fix = f"{FIX} or run `{_claude_login_cmd(route)}`"
        if claude.org_id and org and claude.org_id.lower() != str(org).lower():
            problem = f"Claude is signed in to {name or org}, not the policy's org {claude.org_id}; {fix}"
        elif claude.org_id and not org:
            problem = f"Claude is signed in without an organization, but the policy says {claude.org_id}; {fix}"
        elif str(plan or "").lower() in PERSONAL_PLANS:
            problem = f"Claude is on a personal {plan} login, but the policy says the company plan; {fix}"
    billed = None
    if org or name:
        owner = f"{name}'s" if name else f"organization {org}'s"
        billed = f"Claude: {owner} {plan + ' ' if plan else ''}plan"
    return Identity("claude", line, problem, billed=billed,
                    # without an org id the name alone never identifies an org (see _org_of)
                    ident=(f"claude org {name} ({org})" if name else f"claude org {org}") if org
                    else "claude org none")


def _claude_login_cmd(route) -> str:
    return "claude auth login " + ("--console" if route == "console" else "--sso")


def _federated_aws(org_id: str, claude) -> Identity:
    """The role brindle's own exchange assumed (from its cache: no AWS CLI)."""
    got = cloud_credential.aws_identity(org_id)
    if got is None:
        return Identity("claude", "AWS federated role: no credential fetched yet", determined=False)
    account, role = got
    problem = None
    if account != claude.aws.account_id:
        problem = f"AWS account is {account}, not the policy's {claude.aws.account_id}; {FIX}"
    return Identity("claude", f"AWS account {account}, role {role}, region {claude.aws.region}", problem,
                    billed=f"Bedrock: AWS account {account[:4]}…", ident=f"AWS account {account}, role {role}")


def _federated_ident(claude) -> str | None:
    """The identity a federated GCP or Azure route runs as, which the policy
    itself names (the cloud answers only to the hook's exchange)."""
    if claude.route == "vertex":
        return f"GCP project {claude.gcp.project}, service account {claude.gcp.federation.service_account}"
    if claude.route == "foundry":
        return f"Azure app {claude.azure.federation.client_id}, tenant {claude.azure.federation.tenant_id}"
    return None


def _aws(org_id: str, claude, cache) -> Identity:
    """Bedrock: the SSO profile brindle wrote, or, when the policy names no
    SSO group, the machine's own AWS sign-in: then only that STS answers is
    checked, no account is matched."""
    if claude.federated:
        return _federated_aws(org_id, claude)
    own = not claude.aws.sso
    if own:
        argv = ["aws", "sts", "get-caller-identity", "--region", claude.aws.region, "--output", "json"]
        who, fix = "AWS", "sign in to AWS the way you usually do (`aws sso login`, `aws configure`, ...)"
    else:
        profile = company_login.profile_name(org_id)
        argv = ["aws", "sts", "get-caller-identity", "--profile", profile, "--output", "json"]
        who, fix = f"AWS profile {profile}", f"{FIX} or run `aws sso login --profile {profile}`"
    got = _probe(argv, cache)
    if got is None:
        return _unknown("claude", "aws")
    ident = _json(got[1]) if got[0] == 0 else None
    if ident is None:
        return Identity("claude", f"{who}: not signed in", signed_out=True,
                        problem=f"{who} isn't signed in; {fix}")
    account, arn = str(ident.get("Account", "")), str(ident.get("Arn", ""))
    parts = arn.split("/")
    role = parts[1] if len(parts) > 1 else "unknown"
    line = f"AWS account {account}, role {role}, region {claude.aws.region}" + (
        " (your own AWS sign-in)" if own else "")
    problem = None
    if not own and account != claude.aws.account_id:
        problem = f"AWS account is {account}, not the policy's {claude.aws.account_id}; {fix}"
    return Identity("claude", line, problem, billed=f"Bedrock: AWS account {account[:4]}…",
                    ident=f"AWS account {account}, role {role}")


def _gcloud(claude, cache) -> Identity:
    if claude.federated:
        who = _federated_ident(claude)
        return Identity("claude", who, billed=f"Vertex: Google Cloud project {claude.gcp.project}", ident=who)
    got = _probe(["gcloud", "config", "get-value", "project"], cache)
    if got is None:
        return _unknown("claude", "gcloud")
    project = got[1].strip().splitlines()[-1].strip() if got[1].strip() else ""
    if got[0] != 0 or not project or project == "(unset)":
        project = ""
    want = claude.gcp.project
    fix = f"{FIX} or run `gcloud config set project {want}`"
    if not project:
        return Identity("claude", "gcloud project: none set", problem=f"no active gcloud project; {fix}")
    problem = None if project == want else f"gcloud project is {project}, not the policy's {want}; {fix}"
    return Identity("claude", f"gcloud project {project}, region {claude.gcp.region}", problem,
                    billed=f"Vertex: Google Cloud project {project}", ident=f"GCP project {project}")


def _az(claude, cache) -> Identity:
    if claude.federated:
        who = _federated_ident(claude)
        return Identity("claude", who, billed=f"Foundry: Azure app {claude.azure.federation.client_id}", ident=who)
    got = _probe(["az", "account", "show", "--output", "json"], cache)
    if got is None:
        return _unknown("claude", "az")
    want = claude.azure.subscription_id      # None: only that az is signed in is checked
    fix = f"{FIX} or run `az login`" + (f" and `az account set --subscription {want}`" if want else "")
    acct = _json(got[1]) if got[0] == 0 else None
    if acct is None:
        return Identity("claude", "Azure: not signed in", signed_out=True, problem=f"Azure isn't signed in; {fix}")
    sub = str(acct.get("id", ""))
    line = f"Azure subscription {acct.get('name') or sub} ({sub})"
    problem = None if want is None or sub.lower() == want.lower() else \
        f"Azure subscription is {sub}, not the policy's {want}; {fix}"
    return Identity("claude", line, problem, billed=f"Foundry: Azure subscription {acct.get('name') or sub}",
                    ident=f"Azure subscription {sub}")


def codex_identity(cache: bool = True) -> Identity:
    """Codex can't be verified beyond signed in: its status line, as information."""
    from brindle import provider_homes

    got = _probe(["codex", "login", "status"], cache, provider_homes.launch_env("codex"))
    if got is None:
        return _unknown("codex", "codex")
    text = next((ln.strip() for ln in got[1].splitlines() if ln.strip()), "")
    if got[0] != 0:
        return Identity("codex", f"Codex: {text or 'not signed in'}", signed_out=True)
    return Identity("codex", f"Codex: {text or 'signed in'} (the organization can't be checked)")


def _antigravity_identity() -> Identity:
    from brindle import providers

    why = providers.signed_out("antigravity")
    return Identity("antigravity", "Antigravity: " + ("signed out" if why else
                    "signed in (the organization can't be checked)"))


def _setup():
    got = company_login.org_setup()
    return None if got is None or got is company_login.UNAVAILABLE else got


def expected_ident(claude) -> str | None:
    """The identity the org's ``agent_setup`` expects Claude to run as, in the
    form ``claude_identity`` reports it (ids only). For a login route only the
    org id is known, so it's ``org:<id>`` (see ``matches``). None when the
    setup names nothing to check against."""
    if claude is None:
        return None
    if claude.route == "gateway":
        return f"gateway:{claude.gateway.base_url}" if claude.gateway else None
    if claude.route == "bedrock" and claude.aws:
        # Without the SSO group the policy names no account: nothing to match.
        return f"AWS account {claude.aws.account_id}, role {claude.aws.role_name}" if claude.aws.sso or claude.federated else None
    if claude.federated and claude.route in ("vertex", "foundry"):
        return _federated_ident(claude)
    if claude.route == "vertex" and claude.gcp:
        return f"GCP project {claude.gcp.project}"
    if claude.route == "foundry" and claude.azure:
        return f"Azure subscription {claude.azure.subscription_id}" if claude.azure.subscription_id else None
    if claude.org_id:
        return f"org:{claude.org_id}"
    return None


def matches(expected: str | None, current: str | None) -> bool:
    """Whether ``current`` (a probed ``Identity.ident``) is the ``expected``
    one from ``expected_ident``, or a recorded ident. Never true when either is
    unknown. The company is the boundary: two Claude org idents match on the
    org id alone (the display name in front of it can be renamed, or differ
    between members), two AWS idents on the account alone (whatever role in
    it). Every other ident (GCP, Azure, gateway) must match exactly."""
    if not expected or not current:
        return False
    if expected.startswith("org:"):
        return (_org_of(current) or "").casefold() == expected[4:].casefold()
    was, now = _company_of(expected), _company_of(current)
    if was and now:
        return was == now
    return expected.casefold() == current.casefold()


def _company_of(ident: str) -> tuple[str, str] | None:
    """(kind, id) of the company an ident belongs to, for the kinds compared
    at that level: a Claude org's id, an AWS account. None for any other."""
    if org := _org_of(ident):
        return "org", org.casefold()
    m = re.fullmatch(r"AWS account ([^,\s]+), role .*", ident)
    return ("aws", m.group(1).casefold()) if m else None


def _org_of(ident: str) -> str | None:
    """The org id in a ``claude_identity`` ident: the last parenthesised group
    of "claude org Name (org)", or the whole of "claude org org". Never a
    match inside the org's name, which its members can set to anything."""
    m = re.fullmatch(r"claude org .* \(([^()\s]+)\)|claude org ([^()\s]+)", ident)
    return (m.group(1) or m.group(2)) if m else None


def enforced_route() -> tuple[dict[str, str], tuple[str, ...]] | None:
    """(the Claude Code variables of the org's route, the env-var families it
    leaves to the person) when its policy enforces the company identity
    (Enterprise), the route ``launch_problem`` checks; None when it doesn't
    enforce or can't be read (as the launch check)."""
    try:
        got = _setup()
        if got is None or not got[1].enforce or got[1].claude is None:
            return None
        return company_login.claude_env(got[0], got[1].claude), own_signin(got[1].claude)
    except Exception:  # noqa: BLE001 - as launch_problem: unreadable never blocks
        return None


def enforced_route_env() -> dict[str, str] | None:
    """The variables of :func:`enforced_route`, or None."""
    got = enforced_route()
    return got[0] if got else None


def _local_setup():
    """The person's own self-serve setup (never enforced), when saved."""
    from brindle import self_serve

    try:
        local = self_serve.local_setup()
    except Exception:  # noqa: BLE001 - never fail doctor over it
        return None
    return (self_serve.SELF_ORG, local) if local is not None else None


def identities(cache: bool = True) -> tuple[list[Identity], bool]:
    """(an identity per installed agent CLI, whether the policy enforces).
    With no org setup, a saved self-serve setup stands in (labelled as such,
    with who is billed; it never enforces)."""
    from brindle import doctor

    got = _setup()
    self_serve_setup = False
    if got is None:
        got = _local_setup()
        self_serve_setup = got is not None
    org_id, setup = got if got else (None, None)
    installed = doctor.signin_providers()
    out: list[Identity] = []
    if "claude" in installed:
        ident = claude_identity(org_id, setup.claude if setup else None, cache)
        if self_serve_setup and setup.claude is not None:
            ident.line += " (self-serve" + (f"; billed to {ident.billed}" if ident.billed else "") + ")"
        out.append(ident)
    if "codex" in installed:
        out.append(codex_identity(cache))
    if "antigravity" in installed:
        out.append(_antigravity_identity())
    return out, bool(setup and setup.enforce and not self_serve_setup)


def checks() -> list:
    """The doctor lines: an identity per agent; a mismatch or an undetermined
    identity is a warning (a refusal at launch is separate: see launch_problem)."""
    from brindle.doctor import OK, WARN, Check

    reset()
    try:
        found, enforce = identities()
    except Exception as e:  # noqa: BLE001 - never fail doctor over an identity probe
        return [Check(WARN, "identity", f"couldn't check: {e}")]
    out = []
    for i in found:
        if i.problem:
            out.append(Check(WARN, f"{i.provider} identity",
                             i.problem + ("; this org refuses to start the agent until then" if enforce else "")))
        elif not i.determined or i.signed_out:   # signed out is never a green check, problem or not
            out.append(Check(WARN, f"{i.provider} identity", i.line))
        else:
            out.append(Check(OK, f"{i.provider} identity", i.line))
    return out


def launch_check(provider: str, home: dict[str, str] | None = None) -> tuple[str | None, str | None, str | None]:
    """The launch identity check for ``provider``: (why its agents must not
    start, the outcome, the policy's route). The problem is set when the org
    policy enforces its company identity (Enterprise) and this machine's
    differs. The outcome is ``identity_match``, ``identity_mismatch`` or
    ``identity_undetermined`` (what route health reports); None, with no
    route, when nothing was checked: the policy doesn't enforce, is missing
    or can't be read. ``home``: the launching agent's stored config home."""
    if provider != "claude":
        return None, None, None
    try:
        got = _setup()
        if got is None or not got[1].enforce or got[1].claude is None:
            return None, None, None
        route = got[1].claude.route
        key = _launch_key(got[0], got[1].claude)
        if key and _launch_cache_hit(key):
            return None, "identity_match", route
        ident = claude_identity(got[0], got[1].claude, cache=False, home=home)
        if key and ident.problem is None and ident.determined:
            _remember_launch(key)
    except Exception:  # noqa: BLE001 - an unreadable identity never blocks a launch
        return None, None, None
    if not ident.determined:
        return None, "identity_undetermined", route
    if ident.problem is None:
        return None, "identity_match", route
    return f"the org policy requires the company sign-in: {ident.problem}", "identity_mismatch", route


def launch_problem(provider: str) -> str | None:
    """Why ``provider``'s agents must not start: the org policy enforces its
    company identity (Enterprise) and this machine's differs. None when it
    doesn't enforce, the identity matches, or it can't be determined."""
    return launch_check(provider)[0]
