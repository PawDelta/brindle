"""The cloud routes of brindle's own loop: Bedrock and Vertex AI, any model family.

``Endpoint.api`` ``"bedrock"`` talks to the Bedrock Converse API
(``/model/{id}/converse`` and ``/converse-stream``), signed with AWS
Signature Version 4. Converse has one shape for every model family (Claude,
Llama, Mistral, Nova, DeepSeek, ...), tool use and reasoning included.

``"vertex"`` uses a Google access token and the API that serves the model
(see :func:`vertex_wire`): Claude through ``:rawPredict`` /
``:streamRawPredict`` (Anthropic bodies), Gemini through
``:generateContent`` / ``:streamGenerateContent`` (function calling), Meta's
Muse models through Meta's Responses endpoint, and other partner or open
models named ``publisher/model`` (Llama, Mistral, DeepSeek, Grok, ...)
through Vertex's OpenAI-compatible ``endpoints/openapi/chat/completions``.

Replies that carry state the model wants back (Converse reasoning blocks
and their signatures, Gemini's signed parts, Responses output items) keep
their blocks, in order, as ``Reply.raw``. The loop stores that on the
assistant message (and in a saved conversation), and the request builders
here send it back as it came.

Credentials are the ones the machine already has, found the way the cloud's
own tools find them, without starting a process:

- AWS: ``AWS_ACCESS_KEY_ID``/``AWS_SECRET_ACCESS_KEY``, else the profile in
  ``AWS_PROFILE`` (or the one ``brindle login`` stored, or ``default``): an
  SSO profile (the ``brindle-<org>`` profile ``company_login`` writes) through
  the SSO token cache and the portal, brindle's own federated
  ``credential_process`` called in this process (``cloud_credential``), or
  static keys from the shared credentials file.
- Google: Application Default Credentials: ``GOOGLE_APPLICATION_CREDENTIALS``
  (or the one ``brindle login`` stored), else gcloud's
  ``application_default_credentials.json``, else the metadata server of the
  machine's attached service account. Files may be ``authorized_user``,
  ``service_account`` (a signed JWT), ``impersonated_service_account`` or
  ``external_account`` (brindle's own federated hook or a file source).

Each credential goes only to the service it is for: a model request only to
the Bedrock runtime of its region or to Vertex AI, a token exchange only to
Google's STS, IAM credentials or OAuth hosts. Anything else is refused
before a credential is looked up or sent, and redirects never leave the
host (see ``client._SameOriginRedirects``).
"""

from __future__ import annotations

import base64
import configparser
import hashlib
import hmac
import json
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from brindle.native import client as _client

CLOUD_APIS = ("bedrock", "vertex")
VERTEX_ANTHROPIC_VERSION = "vertex-2023-10-16"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
METADATA_TOKEN_URL = ("http://metadata.google.internal/computeMetadata/v1/instance/"
                      "service-accounts/default/token")
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
REFRESH_MARGIN = 300.0          # get a new credential this long before the old one expires
CREDENTIAL_TIMEOUT = 30.0
METADATA_TIMEOUT = 3.0          # off Google Cloud nothing answers; don't hang the turn on it
MAX_CREDENTIAL_BODY = 256 * 1024

REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-\d{1,2}")
VERTEX_REGION_RE = re.compile(r"global|us|eu|[a-z]+(-[a-z]+)*\d{1,2}")   # global, multi-region, region
PROJECT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,62}")
# brindle's own hook command (cloud_credential.hook_command), called in this process instead.
BRINDLE_HOOK_RE = re.compile(r"\bcloud-credential\s+(aws|gcp)\s+--org\s+([A-Za-z0-9_-]{1,64})\s*$")

# Where each credential may go: one pattern per service, matched against the whole host.
VERTEX_HOST = re.compile(r"(?:[a-z0-9-]+-)?aiplatform\.googleapis\.com"
                         r"|aiplatform\.(?:us|eu)\.rep\.googleapis\.com"           # multi-region
                         r"|[a-z0-9-]*aiplatform[a-z0-9-]*\.p\.googleapis\.com")   # Private Service Connect
GOOGLE_STS_HOST = re.compile(r"sts\.googleapis\.com")
GOOGLE_IAM_HOST = re.compile(r"iamcredentials\.googleapis\.com")
GOOGLE_OAUTH_HOST = re.compile(r"oauth2\.googleapis\.com")


def bedrock_host(region: str) -> re.Pattern:
    """The Bedrock runtime of ``region``: public, FIPS, or a VPC interface endpoint."""
    r = re.escape(region)
    return re.compile(rf"bedrock-runtime(?:-fips)?\.{r}\.amazonaws\.com"
                      rf"|vpce-[a-z0-9-]+\.bedrock-runtime\.{r}\.vpce\.amazonaws\.com")


def _err(message: str) -> _client.ClientError:
    return _client.ClientError(message)


def _setting(name: str) -> str | None:
    """``name`` from the environment, else from the company environment
    ``brindle login`` stored for Claude panes (AWS_PROFILE, AWS_REGION,
    ANTHROPIC_VERTEX_PROJECT_ID, CLOUD_ML_REGION, GOOGLE_APPLICATION_CREDENTIALS)."""
    got = os.environ.get(name)
    if got:
        return got
    try:
        from brindle import company_login

        return company_login.stored_env().get(name) or None
    except Exception:  # noqa: BLE001 - no stored setup is the same as none
        return None


def default_region(api: str) -> str | None:
    if api == "bedrock":
        return _setting("AWS_REGION") or _setting("AWS_DEFAULT_REGION")
    return _setting("CLOUD_ML_REGION")


def default_project() -> str | None:
    return _setting("ANTHROPIC_VERTEX_PROJECT_ID") or _setting("GOOGLE_CLOUD_PROJECT")


def check_origin(url: str, host: re.Pattern, what: str, scheme: str = "https") -> None:
    """Refuse ``url`` unless it is ``scheme`` on a host ``host`` matches whole."""
    try:
        parts = urllib.parse.urlsplit(url)
        name = (parts.hostname or "").lower()
        ok = parts.scheme == scheme and parts.port in (None, 443 if scheme == "https" else 80) \
            and host.fullmatch(name) is not None
    except ValueError:
        name, ok = "", False
    if not ok:
        raise _err(f"refusing to send {what} to {name or url!r}: not the service it is for")


def check_host(endpoint, url: str) -> None:
    """A model request's URL must be the endpoint's own service."""
    if endpoint.api == "bedrock":
        check_origin(url, bedrock_host(endpoint.region or ""), "AWS credentials")
    else:
        check_origin(url, VERTEX_HOST, "Google credentials")


# -- URLs and wire formats ------------------------------------------------------------------------

def endpoint_url(endpoint, stream: bool = False) -> str:
    """The request URL for a bedrock or vertex ``endpoint``. A ``base_url``
    replaces the cloud's default host (a VPC or private endpoint); it must
    still be the same service (see :func:`check_host`)."""
    model = urllib.parse.quote(endpoint.model or "", safe="")
    if not model:
        raise _err("no model given")
    region = endpoint.region or ""
    if endpoint.api == "bedrock":
        if not REGION_RE.fullmatch(region):
            raise _err(f"bedrock needs an AWS region (e.g. us-east-1), not {region!r}")
        base = (endpoint.base_url or "").rstrip("/") or f"https://bedrock-runtime.{region}.amazonaws.com"
        url = f"{base}/model/{model}/converse" + ("-stream" if stream else "")
    else:
        project = endpoint.project or ""
        if not VERTEX_REGION_RE.fullmatch(region):
            raise _err(f"vertex needs a Google Cloud region (e.g. us-east5 or global), not {region!r}")
        if not PROJECT_RE.fullmatch(project):
            raise _err(f"vertex needs a Google Cloud project id, not {project!r}")
        host = ("aiplatform.googleapis.com" if region == "global"
                else f"aiplatform.{region}.rep.googleapis.com" if region in ("us", "eu")
                else f"{region}-aiplatform.googleapis.com")
        base = (endpoint.base_url or "").rstrip("/") or f"https://{host}"
        where = f"{base}/v1/projects/{project}/locations/{region}"
        wire = vertex_wire(endpoint.model)
        name = urllib.parse.quote(vertex_model(endpoint.model), safe="")
        if wire == "openai":
            url = f"{where}/endpoints/openapi/chat/completions"
        elif wire == "responses":
            url = f"{where}/publishers/{vertex_publisher(endpoint.model)}/v1/responses"
        elif wire == "gemini":
            url = (f"{where}/publishers/google/models/{name}"
                   + (":streamGenerateContent?alt=sse" if stream else ":generateContent"))
        else:
            url = (f"{where}/publishers/anthropic/models/{name}"
                   + (":streamRawPredict" if stream else ":rawPredict"))
    check_host(endpoint, url)
    return url


# Vertex partner models that answer only on their publisher's own Responses
# endpoint (``publishers/<publisher>/v1/responses``), not Chat Completions:
# Meta's Muse models and OpenAI's GPT models (gpt-6..., by bare id or as
# openai/gpt-...). OpenAI's open-weight gpt-oss models are served models on
# the OpenAI-compatible endpoint (openai/gpt-oss-...-maas), so they don't match.
VERTEX_RESPONSES_PUBLISHERS = (("meta", re.compile(r"muse-")), ("openai", re.compile(r"gpt-\d")))


def _responses_publisher(model: str) -> str | None:
    bare = (model or "").lower().split("/", 1)[-1]
    return next((publisher for publisher, prefix in VERTEX_RESPONSES_PUBLISHERS if prefix.match(bare)), None)


def vertex_wire(model: str) -> str:
    """Which Vertex API serves ``model``: 'anthropic' (Claude, rawPredict),
    'gemini' (generateContent), 'responses' (a publisher's Responses
    endpoint: Meta's Muse and OpenAI's GPT models) or 'openai' (the
    OpenAI-compatible endpoint, for other partner and open models named
    ``publisher/model``, such as ``meta/llama-4-maverick-17b-128e-instruct-maas``)."""
    m = (model or "").lower()
    if m.startswith(("claude", "anthropic/")):
        return "anthropic"
    if m.startswith(("gemini", "google/gemini")):
        return "gemini"
    if _responses_publisher(m):
        return "responses"
    if "/" in m:
        return "openai"
    raise _err(f"vertex can't tell which API serves {model!r}: name a claude-*, gemini-*, gpt-* or muse-* "
               "model, or a publisher/model id (e.g. meta/llama-...) for Vertex's OpenAI-compatible endpoint")


def vertex_publisher(model: str) -> str:
    return _responses_publisher(model) or model.split("/", 1)[0]


def vertex_model(model: str) -> str:
    """``model`` as its Vertex API names it: the publisher/model id on the
    OpenAI-compatible endpoint, the bare id otherwise."""
    if vertex_wire(model) == "openai":
        return model
    return model.split("/", 1)[1] if "/" in model else model


def _raw(message: dict, wire: str):
    """The provider blocks an assistant message kept from ``wire``, if any."""
    raw = message.get("raw")
    return raw if isinstance(raw, dict) and raw.get("wire") == wire else None


def vertex_request(anthropic_payload: dict) -> dict:
    """The Anthropic messages body as Vertex wants it: the model is in the
    URL and the version in the body."""
    body = {k: v for k, v in anthropic_payload.items() if k != "model"}
    body["anthropic_version"] = VERTEX_ANTHROPIC_VERSION
    return body


# -- Bedrock Converse -----------------------------------------------------------------------------

def _converse_text(text: str) -> dict:
    # Converse refuses blank text blocks.
    return {"text": text if text.strip() else "(empty)"}


def _takes_tool_status(model: str) -> bool:
    # Converse's toolResult ``status`` is only accepted by Claude and Nova models.
    m = (model or "").lower()
    return "anthropic" in m or "claude" in m or "nova" in m


def converse_request(system: str | None, messages: list[dict], tools: list, max_tokens: int,
                     model: str = "") -> dict:
    """brindle's messages as a Converse body. Converse is the same for every
    Bedrock model family; only a failed tool's ``status`` is said in the text
    for models that don't take it. An assistant turn that kept its Converse
    blocks (reasoning and its signature included) is sent back as it came,
    but only while the conversation is the one the model saw (each turn is
    sealed with its prefix, :func:`seal_converse`): AWS refuses signed
    blocks once earlier messages changed. If a kept turn no longer matches
    (history trimmed, folded or masked on save), the conversation restarts
    there: that turn and every turn before it go back as plain text and
    tool calls, no old signature carried forward. Turns after it were
    sealed against that same rebuilt prefix (the request that restarted is
    what the model saw), so their own signed blocks still go back."""
    status = _takes_tool_status(model)
    system_blocks = [{"text": system}] if system else None

    def build(plain_through: int) -> tuple[list[dict], int | None]:
        """The messages, turns up to index ``plain_through`` plain; and the
        index of the first later kept turn whose seal doesn't match."""
        out: list[dict] = []

        def add(role: str, block: dict) -> None:
            if out and out[-1]["role"] == role and role == "user":
                out[-1]["content"].append(block)
            else:
                out.append({"role": role, "content": [block]})

        for i, m in enumerate(messages):
            role = m["role"]
            if role == "assistant":
                raw = _raw(m, "converse") if i > plain_through else None
                if raw is not None:
                    turn = {"role": "assistant", "content": list(raw["content"])}
                    if raw.get("digest") != converse_digest(system_blocks, [*out, turn]):
                        return out, i
                    out.append(turn)
                    continue
                blocks = [{"text": m["content"]}] if (m.get("content") or "").strip() else []
                blocks += [{"toolUse": {"toolUseId": c.id, "name": c.name, "input": c.arguments}}
                           for c in m.get("tool_calls") or []]
                out.append({"role": "assistant", "content": blocks or [_converse_text("")]})
            elif role == "tool":
                text = str(m.get("content") or "")
                if m.get("is_error") and not status:
                    text = "Error: " + text
                result = {"toolUseId": m["tool_call_id"], "content": [_converse_text(text)]}
                if m.get("is_error") and status:
                    result["status"] = "error"
                add("user", {"toolResult": result})
            else:
                add("user", _converse_text(m["content"]))
        return out, None

    out, stale = build(-1)
    while stale is not None:   # each pass moves the restart later: at most one per turn
        out, stale = build(stale)
    body: dict = {"messages": out, "inferenceConfig": {"maxTokens": max_tokens}}
    if system:
        body["system"] = system_blocks
    if tools:
        body["toolConfig"] = {"tools": [
            {"toolSpec": {"name": t.name, "description": t.description or t.name,
                          "inputSchema": {"json": t.parameters or {"type": "object"}}}}
            for t in tools]}
    return body


CONVERSE_STOPS = {"guardrail_intervened": "refusal", "content_filtered": "refusal"}


def converse_to_anthropic(data: dict, model: str | None = None) -> dict:
    """A Converse reply (or the one ``read_eventstream`` assembles) as an
    Anthropic messages reply, for ``Client._parse_anthropic``."""
    if not isinstance(data, dict) or "output" not in data:
        message = (data.get("message") or data.get("Message")) if isinstance(data, dict) else None
        raise _err(f"error from bedrock: {message or _client._error_text(json.dumps(data))}")
    msg = (data.get("output") or {}).get("message") or {}
    content = []
    for b in msg.get("content") or []:
        if "text" in b:
            content.append({"type": "text", "text": b.get("text") or ""})
        elif "toolUse" in b:
            use = b["toolUse"] or {}
            content.append({"type": "tool_use", "id": use.get("toolUseId"), "name": use.get("name"),
                            "input": use.get("input")})
    reason = data.get("stopReason")
    u = data.get("usage") or {}
    return {"type": "message", "model": model, "content": content,
            "stop_reason": CONVERSE_STOPS.get(reason, reason),
            "usage": {"input_tokens": u.get("inputTokens") or 0,
                      "output_tokens": u.get("outputTokens") or 0,
                      "cache_read_input_tokens": u.get("cacheReadInputTokens") or 0}}


def converse_digest(system_blocks, messages: list[dict]) -> str:
    """A fingerprint of a Converse conversation up to and including a turn."""
    data = json.dumps({"system": system_blocks, "messages": messages}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def seal_converse(reply, payload: dict) -> None:
    """Mark ``reply``'s blocks with the conversation they answer (the
    request ``payload`` sent), so they are replayed only after that same
    prefix (see :func:`converse_request`)."""
    if reply.raw is not None and reply.raw.get("wire") == "converse":
        turn = {"role": "assistant", "content": list(reply.raw["content"])}
        reply.raw["digest"] = converse_digest(payload.get("system"), [*payload["messages"], turn])


def parse_converse(data: dict, model: str | None = None):
    """A Converse reply as a Reply that keeps its blocks for the next request."""
    reply = _client.Client._parse_anthropic(converse_to_anthropic(data, model))
    content = ((data.get("output") or {}).get("message") or {}).get("content") or []
    if all(isinstance((b.get("toolUse") or {}).get("input", {}), dict) for b in content):
        reply.raw = {"wire": "converse", "content": content}
    return reply


# -- the AWS event stream (converse-stream) -------------------------------------------------------

def _read_exact(resp, n: int) -> bytes:
    out = b""
    while len(out) < n:
        chunk = resp.read(n - len(out))
        if not chunk:
            break
        out += chunk
    return out


_HEADER_FIXED = {0: 0, 1: 0, 2: 1, 3: 2, 4: 4, 5: 8, 8: 8, 9: 16}


def _headers_of(raw: bytes) -> dict[str, object]:
    out: dict[str, object] = {}
    i = 0
    while i < len(raw):
        n = raw[i]
        name = raw[i + 1:i + 1 + n].decode("utf-8", "replace")
        i += 1 + n
        kind = raw[i]
        i += 1
        if kind in (6, 7):     # bytes, string: a 2-byte length
            (size,) = struct.unpack(">H", raw[i:i + 2])
            value = raw[i + 2:i + 2 + size]
            out[name] = value.decode("utf-8", "replace") if kind == 7 else value
            i += 2 + size
        elif kind in _HEADER_FIXED:
            out[name] = {0: True, 1: False}.get(kind, raw[i:i + _HEADER_FIXED[kind]])
            i += _HEADER_FIXED[kind]
        else:
            raise _err(f"bedrock sent an event-stream header of unknown type {kind}")
    return out


def eventstream_messages(resp):
    """Each (headers, payload) of an ``application/vnd.amazon.eventstream``
    body, checksums checked."""
    while True:
        prelude = _read_exact(resp, 12)
        if not prelude:
            return
        if len(prelude) < 12:
            raise _err("the bedrock stream broke off mid-message")
        total, header_len, prelude_crc = struct.unpack(">III", prelude)
        if zlib.crc32(prelude[:8]) != prelude_crc or total < 16 + header_len:
            raise _err("the bedrock stream sent a damaged message")
        rest = _read_exact(resp, total - 12)
        if len(rest) < total - 12:
            raise _err("the bedrock stream broke off mid-message")
        (message_crc,) = struct.unpack(">I", rest[-4:])
        if zlib.crc32(prelude + rest[:-4]) != message_crc:
            raise _err("the bedrock stream sent a damaged message")
        yield _headers_of(rest[:header_len]), rest[header_len:-4]


def read_eventstream(resp, on_text: Callable[[str], None]) -> dict:
    """Read a converse-stream response to its end, handing each text delta
    to ``on_text``, and return the reply ``/converse`` would have sent: its
    blocks in order, reasoning (with its signature) included."""
    blocks: dict[int, dict] = {}
    stop = None
    usage: dict = {}
    try:
        for headers, payload in eventstream_messages(resp):
            try:
                ev = json.loads(payload or b"{}")
            except ValueError:
                ev = {}
            if headers.get(":message-type") in ("exception", "error"):
                kind = headers.get(":exception-type") or headers.get(":error-code") or "error"
                raise _err(f"error from bedrock ({kind}): {ev.get('message') or ev.get('Message') or payload[:300]!r}")
            event = headers.get(":event-type")
            index = ev.get("contentBlockIndex", 0)
            if event == "contentBlockStart":
                use = (ev.get("start") or {}).get("toolUse")
                if use:
                    blocks[index] = {"toolUse": {"toolUseId": use.get("toolUseId"), "name": use.get("name")},
                                     "_json": []}
            elif event == "contentBlockDelta":
                delta = ev.get("delta") or {}
                if "text" in delta:
                    block = blocks.setdefault(index, {"text": ""})
                    block["text"] = block.get("text", "") + (delta["text"] or "")
                    if delta["text"]:
                        on_text(delta["text"])
                elif "toolUse" in delta:
                    block = blocks.setdefault(index, {"toolUse": {}, "_json": []})
                    block.setdefault("_json", []).append((delta["toolUse"] or {}).get("input") or "")
                elif "reasoningContent" in delta:
                    part = delta["reasoningContent"] or {}
                    block = blocks.setdefault(index, {"reasoningContent": {}})
                    rc = block.setdefault("reasoningContent", {})
                    if "redactedContent" in part:
                        rc["redactedContent"] = part["redactedContent"]
                    else:
                        rt = rc.setdefault("reasoningText", {"text": ""})
                        rt["text"] += part.get("text") or ""
                        if part.get("signature"):
                            rt["signature"] = part["signature"]
            elif event == "messageStop":
                stop = ev.get("stopReason") or stop
            elif event == "metadata":
                usage = ev.get("usage") or usage
    except (OSError, TimeoutError) as e:
        raise _err(f"the bedrock stream broke off: {e}") from None
    content = []
    for _, b in sorted(blocks.items()):
        if "toolUse" in b:
            raw_json = "".join(b.pop("_json", []))
            try:
                b["toolUse"]["input"] = json.loads(raw_json) if raw_json.strip() else {}
            except ValueError:
                b["toolUse"]["input"] = raw_json   # the loop hands the model the parse error
        content.append(b)
    return {"output": {"message": {"role": "assistant", "content": content}},
            "stopReason": stop, "usage": usage}


# -- Gemini on Vertex (generateContent) -----------------------------------------------------------

# The JSON-schema keywords Vertex's function declarations take (an OpenAPI subset).
GEMINI_SCHEMA_KEYS = {"type", "format", "title", "description", "nullable", "enum", "items", "properties",
                      "required", "minItems", "maxItems", "minimum", "maximum", "minLength", "maxLength",
                      "pattern", "anyOf", "propertyOrdering", "minProperties", "maxProperties"}
GENERATED_CALL_ID = "gemini_call_"     # an id brindle made up: Gemini sent none, so none goes back
GEMINI_STOPS = {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter",
                "RECITATION": "content_filter", "BLOCKLIST": "content_filter",
                "PROHIBITED_CONTENT": "content_filter", "SPII": "content_filter"}


def gemini_schema(schema):
    """``schema`` cut down to what Vertex's Schema accepts."""
    if isinstance(schema, list):
        return [gemini_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key not in GEMINI_SCHEMA_KEYS:
            continue
        if key == "type" and isinstance(value, list):     # ["string", "null"]
            kinds = [v for v in value if v != "null"]
            if "null" in value:
                out["nullable"] = True
            value = kinds[0] if kinds else "string"
        elif key == "properties" and isinstance(value, dict):
            value = {k: gemini_schema(v) for k, v in value.items()}
        elif key in ("items", "anyOf"):
            value = gemini_schema(value)
        out[key] = value
    return out


def gemini_request(system: str | None, messages: list[dict], tools: list, max_tokens: int) -> dict:
    """brindle's messages as a generateContent body. A model turn that kept
    its parts goes back exactly as it came: order, thoughts and every
    thoughtSignature (Gemini 3 refuses a turn whose signatures are missing).
    Tool results carry the tool's name, which Gemini matches calls by."""
    contents: list[dict] = []

    def add(role: str, part: dict) -> None:
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].append(part)
        else:
            contents.append({"role": role, "parts": [part]})

    for m in messages:
        role = m["role"]
        if role == "assistant":
            raw = _raw(m, "gemini")
            if raw is not None:
                for part in raw["parts"]:
                    add("model", dict(part))
                continue
            if m.get("content"):
                add("model", {"text": m["content"]})
            for c in m.get("tool_calls") or []:
                call = {"name": c.name, "args": c.arguments}
                if not c.id.startswith(GENERATED_CALL_ID):
                    call["id"] = c.id
                add("model", {"functionCall": call})
        elif role == "tool":
            response = {"name": m.get("name") or "",
                        "response": {"error" if m.get("is_error") else "content": m["content"]}}
            if not str(m["tool_call_id"]).startswith(GENERATED_CALL_ID):
                response["id"] = m["tool_call_id"]
            add("user", {"functionResponse": response})
        else:
            add("user", {"text": m["content"]})
    body: dict = {"contents": contents, "generationConfig": {"maxOutputTokens": max_tokens}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        body["tools"] = [{"functionDeclarations": [
            {"name": t.name, "description": t.description, "parameters": gemini_schema(t.parameters)}
            for t in tools]}]
    return body


def legacy_gemini_raw(message: dict) -> dict | None:
    """The Gemini parts of a saved assistant message from before Reply.raw,
    when it kept thoughtSignatures on its tool calls (``"signature"`` in
    each saved call): the parts that format sent, signatures in place."""
    calls = message.get("tool_calls") or []
    if message.get("raw") is not None or not any(isinstance(c, dict) and c.get("signature") for c in calls):
        return None
    parts: list[dict] = [{"text": message["content"]}] if message.get("content") else []
    for c in calls:
        call = {"name": c.get("name") or "", "args": c.get("arguments") or {}}
        if not str(c.get("id") or "").startswith(GENERATED_CALL_ID):
            call["id"] = c.get("id")
        part: dict = {"functionCall": call}
        if c.get("signature"):
            part["thoughtSignature"] = c["signature"]
        parts.append(part)
    return {"wire": "gemini", "parts": parts}


def parse_gemini(data: dict, model: str | None = None):
    """A generateContent reply as a Reply that keeps its parts."""
    if not isinstance(data, dict) or data.get("error"):
        raise _err(f"error from vertex: {_client._error_text(json.dumps(data))}")
    meta = data.get("usageMetadata") or {}
    usage = _client.Usage(int(meta.get("promptTokenCount") or 0), int(meta.get("candidatesTokenCount") or 0),
                          int(meta.get("cachedContentTokenCount") or 0))
    model = data.get("modelVersion") or model
    candidates = data.get("candidates") or []
    if not candidates:
        if (data.get("promptFeedback") or {}).get("blockReason"):
            return _client.Reply("", [], "content_filter", usage, model)
        raise _err(f"no candidates in the vertex reply: {_client._error_text(json.dumps(data))}")
    first = candidates[0]
    parts = (first.get("content") or {}).get("parts") or []
    text: list[str] = []
    calls = []
    for i, part in enumerate(parts):
        if part.get("thought"):
            continue
        if "text" in part:
            text.append(part.get("text") or "")
        elif "functionCall" in part:
            fc = part["functionCall"] or {}
            calls.append(_client._tool_call(fc.get("id") or f"{GENERATED_CALL_ID}{i}", fc.get("name") or "",
                                            fc.get("args") or {}))
    reason = first.get("finishReason") or "STOP"
    stop = GEMINI_STOPS.get(reason, reason.lower())
    if calls and stop == "stop":
        stop = "tool_calls"
    return _client.Reply("".join(text), calls, stop, usage, model,
                         raw={"wire": "gemini", "parts": parts} if parts else None)


def _merge_gemini(chunks: list[dict]) -> dict:
    """Streamed generateContent chunks as the one reply they add up to.
    Each part stays the part it came as (a signed one, even with empty text,
    goes back exactly as sent), except that pieces of plain unsigned text
    of the same kind (thought or not) join: Google allows merging those, and
    never a signed part with any other."""
    plain = {"text", "thought"}
    parts: list[dict] = []
    out: dict = {}
    finish = None
    for chunk in chunks:
        if chunk.get("error"):
            raise _err(f"error from vertex: {_client._error_text(json.dumps(chunk))}")
        for key in ("usageMetadata", "modelVersion", "promptFeedback"):
            if chunk.get(key):
                out[key] = chunk[key]
        for cand in chunk.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                last = parts[-1] if parts else None
                if (last is not None and "text" in part and "text" in last
                        and set(part) <= plain and set(last) <= plain
                        and bool(last.get("thought")) == bool(part.get("thought"))):
                    last["text"] += part.get("text") or ""
                else:
                    parts.append(dict(part))
            finish = cand.get("finishReason") or finish
    if parts or finish:
        out["candidates"] = [{"content": {"role": "model", "parts": parts}, "finishReason": finish}]
    return out


def read_gemini_stream(resp, on_text: Callable[[str], None]) -> dict:
    """Read a streamGenerateContent (``alt=sse``) response to its end, handing
    each text delta to ``on_text``; the reply generateContent would have sent."""
    def shown(chunk: dict) -> None:
        for cand in chunk.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                if part.get("text") and not part.get("thought"):
                    on_text(part["text"])

    if "event-stream" not in (resp.headers.get("Content-Type") or ""):
        try:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        except ValueError as e:
            raise _err(f"the endpoint's reply wasn't JSON: {e}") from None
        chunks = [c for c in (data if isinstance(data, list) else [data]) if isinstance(c, dict)]
        for c in chunks:
            shown(c)
        return _merge_gemini(chunks)
    chunks = []
    try:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                chunk = json.loads(line[5:].strip())
            except ValueError:
                continue
            if isinstance(chunk, dict):
                if chunk.get("error"):
                    raise _err(f"error from vertex: {_client._error_text(json.dumps(chunk))}")
                shown(chunk)
                chunks.append(chunk)
    except (OSError, TimeoutError) as e:
        raise _err(f"the vertex stream broke off: {e}") from None
    return _merge_gemini(chunks)


# -- Responses API (Meta's Muse models on Vertex) -------------------------------------------------

def responses_request(system: str | None, messages: list[dict], tools: list, max_tokens: int,
                      model: str) -> dict:
    """brindle's messages as a Responses body, kept stateless (``store``
    off): an assistant turn that kept its output items (encrypted reasoning
    included) sends them back as they came."""
    items: list[dict] = []
    for m in messages:
        role = m["role"]
        if role == "assistant":
            raw = _raw(m, "responses")
            if raw is not None:
                items += [dict(i) for i in raw["output"]
                          if i.get("type") != "reasoning" or i.get("encrypted_content")]
                continue
            if m.get("content"):
                items.append({"role": "assistant", "content": m["content"]})
            items += [{"type": "function_call", "call_id": c.id, "name": c.name,
                       "arguments": json.dumps(c.arguments)} for c in m.get("tool_calls") or []]
        elif role == "tool":
            output = m["content"] if not m.get("is_error") else "Error: " + m["content"]
            items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": output})
        else:
            items.append({"role": "user", "content": m["content"]})
    body: dict = {"model": vertex_model(model), "input": items, "max_output_tokens": max_tokens,
                  "store": False}
    if system:
        body["instructions"] = system
    if tools:
        body["tools"] = [{"type": "function", "name": t.name, "description": t.description,
                          "parameters": t.parameters} for t in tools]
    return body


def parse_responses(data: dict, model: str | None = None):
    """A Responses reply as a Reply that keeps its output items."""
    if not isinstance(data, dict) or data.get("error") or data.get("status") == "failed":
        raise _err(f"error from vertex: {_client._error_text(json.dumps(data))}")
    output = data.get("output") or []
    text: list[str] = []
    calls = []
    for item in output:
        if item.get("type") == "message":
            text += [c.get("text") or "" for c in item.get("content") or []
                     if c.get("type") in ("output_text", "text")]
        elif item.get("type") == "function_call":
            calls.append(_client._tool_call(item.get("call_id") or item.get("id") or f"call_{len(calls)}",
                                            item.get("name") or "", item.get("arguments")))
    if data.get("status") == "incomplete":
        reason = (data.get("incomplete_details") or {}).get("reason") or "incomplete"
        stop = "length" if reason == "max_output_tokens" else reason
    else:
        stop = "tool_calls" if calls else "stop"
    u = data.get("usage") or {}
    usage = _client.Usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
                          int((u.get("input_tokens_details") or {}).get("cached_tokens") or 0))
    return _client.Reply("".join(text), calls, stop, usage, data.get("model") or model,
                         raw={"wire": "responses", "output": output} if output else None)


def read_responses_stream(resp, on_text: Callable[[str], None]) -> dict:
    """Read a streamed Responses reply: text deltas go to ``on_text``, and
    the final response event carries the whole reply."""
    if "event-stream" not in (resp.headers.get("Content-Type") or ""):
        try:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        except ValueError as e:
            raise _err(f"the endpoint's reply wasn't JSON: {e}") from None
        shown = parse_responses(data).text if isinstance(data, dict) and not data.get("error") else ""
        if shown:
            on_text(shown)
        return data
    final = None
    try:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("type")
            if kind == "response.output_text.delta" and ev.get("delta"):
                on_text(ev["delta"])
            elif kind in ("response.completed", "response.incomplete", "response.failed"):
                final = ev.get("response")
            elif kind == "error" or ev.get("error"):
                raise _err(f"error from vertex: {_client._error_text(json.dumps(ev))}")
    except (OSError, TimeoutError) as e:
        raise _err(f"the vertex stream broke off: {e}") from None
    if not isinstance(final, dict):
        raise _err("the vertex stream ended without its final response")
    return final


# -- AWS Signature Version 4 ----------------------------------------------------------------------

@dataclass
class AwsCredentials:
    access_key: str
    secret_key: str
    session_token: str | None = None
    expires: float | None = None      # epoch seconds; None: doesn't expire

    def __repr__(self) -> str:        # never print a secret
        return f"AwsCredentials(access_key={self.access_key[:4]}..., expires={self.expires})"


def canonical_uri(path: str) -> str:
    """SigV4's canonical URI: every service but S3 encodes the (already
    encoded) path once more, so a model id's ``%3A`` signs as ``%253A``."""
    return urllib.parse.quote(path or "/", safe="/-_.~")


def sigv4_headers(method: str, url: str, headers: dict[str, str], body: bytes, region: str,
                  service: str, creds: AwsCredentials, now: float) -> dict[str, str]:
    """``headers`` plus ``x-amz-date`` (and the session token) and the
    ``Authorization`` that signs every one of them and ``body``."""
    parts = urllib.parse.urlsplit(url)
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = dict(headers)
    out["Host"] = parts.netloc
    out["X-Amz-Date"] = stamp
    if creds.session_token:
        out["X-Amz-Security-Token"] = creds.session_token
    signed = {k.lower(): " ".join(str(v).split()) for k, v in out.items()}
    names = sorted(signed)
    query = "&".join(sorted(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)))
    request = "\n".join([method, canonical_uri(parts.path), query,
                         "".join(f"{n}:{signed[n]}\n" for n in names), ";".join(names),
                         hashlib.sha256(body).hexdigest()])
    scope = f"{stamp[:8]}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode()).hexdigest()])
    key = ("AWS4" + creds.secret_key).encode()
    for part in (stamp[:8], region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={creds.access_key}/{scope}, "
                            f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return out


# -- credential lookups ---------------------------------------------------------------------------

def _fetch(url: str, host: re.Pattern | None, *, data: bytes | None = None,
           headers: dict[str, str] | None = None, what: str, scheme: str = "https",
           wait: float = CREDENTIAL_TIMEOUT) -> dict:
    """One credential request to ``url``, which must be on ``host``; the
    answer's JSON. Errors never carry the body (it may hold a token)."""
    from brindle import airgap

    if host is not None:
        check_origin(url, host, what, scheme)
    try:
        airgap.guard(url, what)
    except airgap.AirGapError as e:
        raise _err(str(e)) from None
    req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **(headers or {})},
                                 method="POST" if data is not None else "GET")
    try:
        with _client._opener().open(req, timeout=wait) as resp:
            raw = resp.read(MAX_CREDENTIAL_BODY + 1)
    except urllib.error.HTTPError as e:
        raise _err(f"{what} failed: HTTP {e.code} from {urllib.parse.urlsplit(url).hostname}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise _err(f"{what} failed: couldn't reach {urllib.parse.urlsplit(url).hostname}: "
                   f"{getattr(e, 'reason', e)}") from None
    try:
        got = json.loads(raw[:MAX_CREDENTIAL_BODY])
    except ValueError:
        got = None
    if not isinstance(got, dict):
        raise _err(f"{what} failed: the answer wasn't JSON")
    return got


def _epoch(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000 if value > 1e11 else 1)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _aws_config(path: Path) -> configparser.RawConfigParser:
    cp = configparser.RawConfigParser()
    try:
        cp.read(path, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError) as e:
        raise _err(f"couldn't read {path}: {e}") from None
    return cp


def _aws_paths() -> tuple[Path, Path]:
    home = Path.home() / ".aws"
    return (Path(os.environ.get("AWS_CONFIG_FILE") or home / "config"),
            Path(os.environ.get("AWS_SHARED_CREDENTIALS_FILE") or home / "credentials"))


@dataclass(frozen=True)
class AwsSource:
    """Where the native loop's AWS credentials come from, chosen and checked
    from local state only (aws_source): keys at hand, brindle's federation for
    an org, or an SSO role whose sign-in is cached and unexpired."""
    profile: str
    keys: AwsCredentials | None = None
    brindle_org: str | None = None
    sso: tuple[str, str, str, str] | None = None    # (SSO region, account, role, cached token)


def aws_source(profile: str | None = None, now: float | None = None) -> AwsSource:
    """The source aws_credentials signs with for ``profile`` (default:
    AWS_PROFILE, the profile ``brindle login`` stored, else ``default``),
    without calling AWS or brindle: raises ClientError when it has none."""
    now = time.time() if now is None else now
    if profile is None and os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
        return AwsSource("environment", keys=AwsCredentials(
            os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"],
            os.environ.get("AWS_SESSION_TOKEN") or None))
    name = profile or _setting("AWS_PROFILE") or _setting("AWS_DEFAULT_PROFILE") or "default"
    config_path, creds_path = _aws_paths()
    cp = _aws_config(config_path)
    section = "default" if name == "default" else f"profile {name}"
    conf = dict(cp.items(section)) if cp.has_section(section) else {}
    if conf.get("credential_process"):
        m = BRINDLE_HOOK_RE.search(conf["credential_process"])
        if not m or m.group(1) != "aws":
            raise _err(f"AWS profile {name!r} gets its credentials from a credential_process, which "
                       "brindle's native loop doesn't run; use an SSO profile or keys")
        return AwsSource(name, brindle_org=m.group(2))
    if conf.get("sso_start_url") or conf.get("sso_session"):
        return AwsSource(name, sso=_sso_role(name, conf, cp, now))
    keys = _aws_config(creds_path)
    if keys.has_option(name, "aws_access_key_id") and keys.has_option(name, "aws_secret_access_key"):
        return AwsSource(name, keys=AwsCredentials(
            keys.get(name, "aws_access_key_id"), keys.get(name, "aws_secret_access_key"),
            keys.get(name, "aws_session_token", fallback=None) or None))
    raise _err(f"no AWS credentials for profile {name!r}: run `brindle login` or `aws sso login --profile {name}`")


def aws_credentials(profile: str | None = None, now: float | None = None) -> AwsCredentials:
    """The machine's AWS credentials for ``profile`` (see aws_source),
    fetched from brindle's federation or AWS SSO where the source needs it."""
    src = aws_source(profile, now)
    if src.keys is not None:
        return src.keys
    if src.brindle_org is not None:
        return _brindle_aws(src.brindle_org)
    assert src.sso is not None
    return _sso_credentials(*src.sso)


def _brindle_aws(org_id: str) -> AwsCredentials:
    """brindle's own federated credential_process, called in this process."""
    from brindle import cloud_credential

    try:
        doc = json.loads(cloud_credential.credential("aws", org_id))
    except cloud_credential.CredentialError as e:
        raise _err(str(e)) from None
    return AwsCredentials(doc["AccessKeyId"], doc["SecretAccessKey"], doc.get("SessionToken"),
                          _epoch(doc.get("Expiration")))


def _sso_role(name: str, conf: dict, cp: configparser.RawConfigParser, now: float) -> tuple[str, str, str, str]:
    """An SSO profile's (SSO region, account, role, cached token), checked
    without calling AWS: a complete setup and an unexpired sign-in."""
    session = conf.get("sso_session")
    if session:
        sect = f"sso-session {session}"
        sconf = dict(cp.items(sect)) if cp.has_section(sect) else {}
        start_url, sso_region, cache_key = sconf.get("sso_start_url"), sconf.get("sso_region"), session
    else:
        start_url, sso_region, cache_key = conf.get("sso_start_url"), conf.get("sso_region"), conf.get("sso_start_url")
    account, role = conf.get("sso_account_id"), conf.get("sso_role_name")
    if not (start_url and sso_region and account and role and REGION_RE.fullmatch(sso_region)):
        raise _err(f"AWS profile {name!r} has an incomplete SSO setup; run `brindle login`")
    cache = Path.home() / ".aws" / "sso" / "cache" / (hashlib.sha1(cache_key.encode()).hexdigest() + ".json")
    try:
        token = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        token = {}
    if not isinstance(token, dict):     # valid JSON, but not a sign-in (null, a list)
        token = {}
    # The AWS CLI always writes when a sign-in expires, as an ISO timestamp: one without that
    # (missing, unreadable, or a number, which could be NaN, infinite or too large) is no sign-in.
    stamp = token.get("expiresAt")
    expires = _epoch(stamp) if isinstance(stamp, str) else None
    if not isinstance(token.get("accessToken"), str) or not token["accessToken"] or expires is None or expires <= now:
        raise _err(f"the AWS SSO sign-in for profile {name!r} has expired; run `aws sso login --profile {name}`")
    return sso_region, account, role, token["accessToken"]


def _sso_credentials(sso_region: str, account: str, role: str, token: str) -> AwsCredentials:
    query = urllib.parse.urlencode({"account_id": account, "role_name": role})
    got = _fetch(f"https://portal.sso.{sso_region}.amazonaws.com/federation/credentials?{query}",
                 re.compile(rf"portal\.sso\.{re.escape(sso_region)}\.amazonaws\.com"),
                 headers={"x-amz-sso_bearer_token": token}, what="the AWS SSO credential request")
    rc = got.get("roleCredentials") or {}
    if not (rc.get("accessKeyId") and rc.get("secretAccessKey")):
        raise _err("AWS SSO sent no role credentials")
    return AwsCredentials(rc["accessKeyId"], rc["secretAccessKey"], rc.get("sessionToken"),
                          _epoch(rc.get("expiration")))


def _adc_path() -> Path:
    # gcloud's application default credentials: under CLOUDSDK_CONFIG if set,
    # else %APPDATA%\gcloud on Windows and ~/.config/gcloud elsewhere (#610).
    named = _setting("GOOGLE_APPLICATION_CREDENTIALS")
    if named:
        return Path(named)
    config_dir = os.environ.get("CLOUDSDK_CONFIG")
    appdata = os.environ.get("APPDATA") if os.name == "nt" else None
    if config_dir:
        root = Path(config_dir)
    elif appdata:
        root = Path(appdata) / "gcloud"
    else:
        root = Path.home() / ".config" / "gcloud"
    return root / "application_default_credentials.json"


def google_access_token(now: float | None = None) -> tuple[str, float | None]:
    """A Google access token from Application Default Credentials, and when
    it expires: the credentials file if there is one, else the metadata
    server of the machine's attached service account."""
    now = time.time() if now is None else now
    path = _adc_path()
    named = bool(_setting("GOOGLE_APPLICATION_CREDENTIALS"))
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if named:
            raise _err(f"GOOGLE_APPLICATION_CREDENTIALS names {path}, which doesn't exist") from None
        return _metadata_token(now)
    except (OSError, ValueError) as e:
        raise _err(f"couldn't read the Google credentials at {path}: {e}") from None
    if not isinstance(info, dict):
        raise _err(f"the Google credentials at {path} aren't a JSON object")
    _check_google_urls(info)
    return _token_for(info, now)


def _check_google_urls(info: dict) -> None:
    """Every URL a credentials file names must be the service it is for,
    checked before any credential is fetched or sent."""
    if info.get("token_url"):
        check_origin(info["token_url"], GOOGLE_STS_HOST, "a Google subject token")
    if info.get("service_account_impersonation_url"):
        check_origin(info["service_account_impersonation_url"], GOOGLE_IAM_HOST, "a Google access token")
    if isinstance(info.get("source_credentials"), dict):
        _check_google_urls(info["source_credentials"])


def _token_for(info: dict, now: float) -> tuple[str, float | None]:
    kind = info.get("type")
    if kind == "authorized_user":
        got = _fetch(GOOGLE_TOKEN_URL, GOOGLE_OAUTH_HOST, what="the Google token refresh",
                     data=urllib.parse.urlencode({
                         "grant_type": "refresh_token", "client_id": info.get("client_id", ""),
                         "client_secret": info.get("client_secret", ""),
                         "refresh_token": info.get("refresh_token", "")}).encode(),
                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        return _token_of(got, "access_token", now)
    if kind == "service_account":
        return _service_account_token(info, now)
    if kind == "impersonated_service_account":
        source = info.get("source_credentials")
        if not isinstance(source, dict):
            raise _err("the Google impersonation credentials have no source credentials")
        token, _ = _token_for(source, now)
        return _impersonate(info, token, now)
    if kind == "external_account":
        return _external_account(info, now)
    raise _err(f"Google credentials of type {kind!r} aren't supported by brindle's native loop; "
               "use `gcloud auth application-default login` or `brindle login`")


def _token_of(got: dict, field: str, now: float) -> tuple[str, float | None]:
    token = got.get(field)
    if not token:
        raise _err("Google sent no access token")
    expires = _epoch(got.get("expireTime")) if "expireTime" in got else \
        (now + float(got["expires_in"]) if got.get("expires_in") else None)
    return str(token), expires


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def service_account_assertion(info: dict, now: float) -> str:
    """The RS256-signed JWT a service account trades for an access token
    (OAuth's JWT bearer grant), signed with the key file's private key."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    if not (info.get("client_email") and info.get("private_key")):
        raise _err("the Google service account key file has no client_email or private_key")
    try:
        key = serialization.load_pem_private_key(info["private_key"].encode(), password=None)
    except (ValueError, TypeError):
        raise _err("the Google service account's private key can't be read") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise _err("the Google service account's private key isn't an RSA key")
    header = {"alg": "RS256", "typ": "JWT"}
    if info.get("private_key_id"):
        header["kid"] = info["private_key_id"]
    claims = {"iss": info["client_email"], "scope": GOOGLE_SCOPE, "aud": GOOGLE_TOKEN_URL,
              "iat": int(now), "exp": int(now) + 3600}
    signing_input = _b64url(json.dumps(header).encode()) + "." + _b64url(json.dumps(claims).encode())
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return signing_input + "." + _b64url(signature)


def _service_account_token(info: dict, now: float) -> tuple[str, float | None]:
    # The key file's token_uri is not trusted: the assertion only goes to Google's OAuth host.
    got = _fetch(GOOGLE_TOKEN_URL, GOOGLE_OAUTH_HOST, what="the Google service account token request",
                 data=urllib.parse.urlencode({"grant_type": JWT_BEARER,
                                              "assertion": service_account_assertion(info, now)}).encode(),
                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    return _token_of(got, "access_token", now)


def _impersonate(info: dict, token: str, now: float) -> tuple[str, float | None]:
    url = info.get("service_account_impersonation_url")
    if not url:
        raise _err("the Google credentials name no service account to impersonate")
    lifetime = (info.get("service_account_impersonation") or {}).get("token_lifetime_seconds") or 3600
    body: dict = {"scope": [GOOGLE_SCOPE], "lifetime": f"{int(lifetime)}s"}
    if info.get("delegates"):
        body["delegates"] = list(info["delegates"])
    got = _fetch(url, GOOGLE_IAM_HOST, what="the Google impersonation request", data=json.dumps(body).encode(),
                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    return _token_of(got, "accessToken", now)


def _metadata_token(now: float) -> tuple[str, float | None]:
    """The attached service account's token from the metadata server (on
    Google Cloud: Compute Engine, GKE, Cloud Run, ...)."""
    try:
        got = _fetch(METADATA_TOKEN_URL, re.compile(r"metadata\.google\.internal"), scheme="http",
                     headers={"Metadata-Flavor": "Google"}, what="the Google metadata token request",
                     wait=METADATA_TIMEOUT)
    except _client.ClientError as e:
        raise _err("no Google credentials: run `gcloud auth application-default login` or `brindle login` "
                   f"(no credentials file, and no metadata server: {e})") from None
    return _token_of(got, "access_token", now)


def _external_account(info: dict, now: float) -> tuple[str, float | None]:
    source = info.get("credential_source") or {}
    command = (source.get("executable") or {}).get("command") or ""
    if command:
        m = BRINDLE_HOOK_RE.search(command)
        if not m or m.group(1) != "gcp":
            raise _err("the Google credentials file runs a command, which brindle's native loop doesn't run")
        from brindle import cloud_credential

        try:
            subject = json.loads(cloud_credential.credential("gcp", m.group(2))).get("id_token")
        except cloud_credential.CredentialError as e:
            raise _err(str(e)) from None
    elif source.get("file"):
        try:
            text = Path(source["file"]).read_text(encoding="utf-8")
        except OSError as e:
            raise _err(f"couldn't read the Google subject token: {e}") from None
        fmt = source.get("format") or {}
        subject = json.loads(text).get(fmt.get("subject_token_field_name")) if fmt.get("type") == "json" \
            else text.strip()
    else:
        raise _err("the Google credentials file has no credential source brindle's native loop can use")
    if not subject:
        raise _err("no Google subject token")
    if not info.get("token_url"):
        raise _err("the Google credentials file gives no token_url")
    sts = _fetch(info["token_url"], GOOGLE_STS_HOST, what="the Google token exchange",
                 data=urllib.parse.urlencode({
                     "grant_type": TOKEN_EXCHANGE, "audience": info.get("audience", ""),
                     "scope": GOOGLE_SCOPE, "requested_token_type": ACCESS_TOKEN_TYPE,
                     "subject_token": subject,
                     "subject_token_type": info.get("subject_token_type", "")}).encode(),
                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    token, expires = _token_of(sts, "access_token", now)
    if not info.get("service_account_impersonation_url"):
        return token, expires
    return _impersonate(info, token, now)


# -- per-endpoint auth ----------------------------------------------------------------------------

class _Cached:
    """Holds a credential until shortly before it expires."""

    def __init__(self, fetch: Callable[[], tuple[object, float | None]], clock: Callable[[], float]):
        self._fetch = fetch
        self.clock = clock
        self._value = None
        self._expires: float | None = None
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if self._value is None or (self._expires is not None
                                       and self._expires - REFRESH_MARGIN <= self.clock()):
                self._value, self._expires = self._fetch()
            return self._value


class BedrockAuth:
    """Signs each bedrock request with the machine's AWS credentials."""

    def __init__(self, region: str, credentials: Callable[[], AwsCredentials] | None = None,
                 clock: Callable[[], float] = time.time):
        self.region = region
        self.clock = clock

        def fetch():
            creds = (credentials or (lambda: aws_credentials(now=clock())))()
            return creds, creds.expires
        self._creds = _Cached(fetch, clock)

    def headers(self, method: str, url: str, base: dict[str, str], body: bytes) -> dict[str, str]:
        check_origin(url, bedrock_host(self.region), "AWS credentials")
        try:
            creds = self._creds.get()
        except _client.ClientError:
            raise _client.CredentialError("bedrock") from None
        return sigv4_headers(method, url, base, body, self.region, "bedrock", creds, self.clock())


class VertexAuth:
    """Puts a Google access token on each vertex request."""

    def __init__(self, token: Callable[[], tuple[str, float | None]] | None = None,
                 clock: Callable[[], float] = time.time):
        self._token = _Cached(token or (lambda: google_access_token(clock())), clock)

    def headers(self, method: str, url: str, base: dict[str, str], body: bytes) -> dict[str, str]:
        check_origin(url, VERTEX_HOST, "Google credentials")
        try:
            token = self._token.get()
        except _client.ClientError:
            raise _client.CredentialError("vertex") from None
        return {**base, "Authorization": f"Bearer {token}"}


def auth_for(endpoint) -> BedrockAuth | VertexAuth:
    if endpoint.api == "bedrock":
        return BedrockAuth(endpoint.region or "")
    return VertexAuth()
