"""One ``complete`` call over either chat wire format.

Messages are kept in brindle's own shape and converted per request, so the
loop never sees the difference between backends:

    {"role": "user", "content": "..."}
    {"role": "assistant", "content": "...", "tool_calls": [ToolCall, ...]}
    {"role": "tool", "tool_call_id": "...", "name": "...", "content": "...", "is_error": bool}

The system prompt is passed separately (OpenAI wants it as a message,
Anthropic as a top-level field). Only the standard library is used: a
worker's dependencies should stay brindle's own.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Callable

ANTHROPIC_VERSION = "2023-06-01"
AZURE_API_VERSION = "2024-10-21"
RETRY_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}
CLOUD_APIS = ("bedrock", "vertex")
APIS = ("openai", "anthropic", "azure", *CLOUD_APIS)
# These hosts require provider metadata from previous assistant turns.
OPENAI_HISTORY_FIELDS = {
    "generativelanguage.googleapis.com": "extra_content",
    "api.deepseek.com": "reasoning_content",
}


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict  # JSON schema for the arguments object


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    # Set when the model's arguments weren't a JSON object: the loop hands
    # this back as the tool's error so the model can try again.
    parse_error: str | None = None


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(self.input_tokens + other.input_tokens,
                     self.output_tokens + other.output_tokens,
                     self.cache_read_tokens + other.cache_read_tokens)


@dataclass
class Reply:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str  # 'stop' | 'tool_calls' | 'length' | other backend value
    usage: Usage = field(default_factory=Usage)
    model: str | None = None
    # The text ended in an unfinished tool call the backend didn't parse
    # (e.g. a bare "<tool_call>" from Qwen): the loop asks for it again.
    truncated_call: bool = False
    # The reply's own blocks, in order, for wires whose model wants them back
    # as they came (signed reasoning, Gemini's signed parts, Responses items):
    # {"wire": ..., ...}. The loop keeps it on the assistant message; see
    # brindle.native.cloud. JSON-shaped, so a saved conversation keeps it too.
    raw: dict | None = None


TOOL_CALL_BLOCK = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)
DANGLING_CALL = re.compile(r"<tool_call>\s*(\{.*)?$", re.S)


def recover_text_tool_calls(text: str, calls: list[ToolCall]) -> tuple[str, list[ToolCall], bool]:
    """Some models write tool calls into their text (Qwen's ``<tool_call>``
    blocks) when the backend's parser misses them. Complete blocks become
    ToolCalls; an unfinished one at the end is cut off and flagged."""
    if "<tool_call>" not in text:
        return text, calls, False
    found: list[ToolCall] = []

    def take(m: re.Match) -> str:
        try:
            data = json.loads(m.group(1))
        except ValueError:
            return m.group(0)  # not JSON: leave it in the text
        if isinstance(data, dict) and data.get("name"):
            args = data.get("arguments", data.get("parameters", {}))
            found.append(_tool_call(f"text_{len(calls) + len(found)}", str(data["name"]), args))
            return ""
        return m.group(0)

    text = TOOL_CALL_BLOCK.sub(take, text)
    truncated = False
    m = DANGLING_CALL.search(text)
    if m:
        text = text[:m.start()]
        truncated = True
    return text.strip(), calls + found, truncated


@dataclass
class Endpoint:
    """Where and how to talk to the model."""

    base_url: str
    model: str
    # 'openai' or 'azure' (chat completions) | 'anthropic' (messages) | 'bedrock' (Converse,
    # SigV4) | 'vertex' (Anthropic on Vertex AI); the last two: see brindle.native.cloud.
    api: str = "openai"
    api_key: str | None = None
    max_tokens: int = 8192
    timeout: float = 600.0       # a slow local model can take minutes per reply
    retries: int = 3
    headers: dict[str, str] = field(default_factory=dict)
    region: str | None = None    # bedrock and vertex
    project: str | None = None   # vertex
    api_key_env: str | None = None
    file_id: str | None = None    # a launch authorized for one specific custom GGUF

    def url(self, stream: bool = False) -> str:
        """Where requests go. Only the cloud routes have a separate streaming URL."""
        if self.api in CLOUD_APIS:
            from brindle.native import cloud

            return cloud.endpoint_url(self, stream)
        base = self.base_url.rstrip("/")
        if self.api == "anthropic":
            return base + ("/messages" if base.endswith("/v1") else "/v1/messages")
        if self.api == "azure":
            return self._azure_url()
        return base + "/chat/completions"

    def azure_model_id(self) -> str:
        """Return the model ID even when a profile was loaded without the catalog."""
        from brindle.native.catalog import AZURE_ENV

        provider, _, model_id = self.model.partition("/")
        return model_id if model_id and provider in AZURE_ENV else self.model

    def azure_deployment(self) -> str:
        path = urllib.parse.urlsplit(self.base_url).path
        deployment = path.partition("/openai/deployments/")[2].partition("/")[0]
        return urllib.parse.unquote(deployment) if deployment else self.azure_model_id()

    def _azure_url(self) -> str:
        url = urllib.parse.urlsplit(self.base_url)
        path = url.path.rstrip("/")
        query = urllib.parse.parse_qsl(url.query, keep_blank_values=True)
        if not path.endswith("/openai/v1"):
            deployment = urllib.parse.quote(self.azure_deployment(), safe="")
            prefix = path.partition("/openai/deployments/")[0].removesuffix("/openai")
            path = f"{prefix}/openai/deployments/{deployment}"
            if not any(name == "api-version" for name, _ in query):
                query.append(("api-version", AZURE_API_VERSION))
        return url._replace(path=path + "/chat/completions", query=urllib.parse.urlencode(query), fragment="").geturl()


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the same scheme, host and port. The request
    carries the endpoint's key, which must never travel to another host on
    the endpoint's say-so."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from brindle.native import serve

        old = urllib.parse.urlsplit(req.full_url)
        try:
            new = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
            same = (old.scheme, serve.endpoint_hostname(req.full_url).lower(), old.port) == \
                   (new.scheme, serve.endpoint_hostname(new.geturl()).lower(), new.port)
        except ValueError:
            same = False
        if not same:
            raise urllib.error.HTTPError(req.full_url, code, "refusing a redirect to another host",
                                         headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(*, loopback: bool = False) -> urllib.request.OpenerDirector:
    if loopback:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _SameOriginRedirects())
    return urllib.request.build_opener(_SameOriginRedirects())


class ClientError(Exception):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class CredentialError(ClientError):
    """A credential could not be obtained or was rejected by the model API."""

    def __init__(self, api: str, *, status: int | None = None, key_env: str | None = None):
        self.credential = {"bedrock": "aws", "vertex": "google"}.get(api, "key")
        self.key_env = key_env if key_env and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", key_env) else None
        # Neither a credential lookup's details nor an HTTP response body is safe to show.
        message = (f"The model endpoint rejected the credentials (HTTP {status})." if status is not None
                   else "The model credentials are unavailable.")
        super().__init__(message, status=status)


class LocalMemoryError(ClientError):
    """The local model no longer fits in free memory, so it was not loaded.
    The task should move to a cloud profile."""


# A model declining the request: Anthropic's stop_reason, OpenAI's finish_reason.
REFUSALS = ("refusal", "content_filter")

BackoffCallback = Callable[[int, int, int, str], bool | None]


class Client:
    def __init__(self, endpoint: Endpoint, sleep=time.sleep,
                 on_text: Callable[[str], None] | None = None,
                 fallback: Callable[[], Endpoint | None] | None = None, auth=None):
        self.endpoint = endpoint
        self._sleep = sleep
        self.on_text = on_text
        self.fallback = fallback  # finds a local model to ask when the endpoint's model refuses
        self._ollama_hosts: dict[str, bool] = {}   # only what discovery confirmed
        # A cloud route's signer (cloud.BedrockAuth / VertexAuth), for ``endpoint`` only.
        self._auth, self._auth_endpoint = auth, endpoint

    # -- the one public call ------------------------------------------------

    def complete(self, system: str | None, messages: list[dict], tools: list[ToolSpec],
                 on_text: Callable[[str], None] | None = None, *,
                 on_backoff: BackoffCallback | None = None) -> Reply:
        """One model call. With an ``on_text`` (here or on the client) the
        reply is streamed and each text delta is handed to it as it arrives;
        the Reply is the same either way. An endpoint that refuses the
        stream request with an HTTP error is asked again without streaming.
        A reply that refuses the request (see REFUSALS) is asked again of
        the endpoint ``fallback`` finds, if it finds one, and every later
        call goes there too: the conversation now holds the request the
        first model refused. The Reply's ``model`` says which model answered.
        ``on_backoff`` receives the upcoming attempt number (including the
        initial send), total attempts, wait seconds and a safe reason. It may
        return True after handling the wait itself."""
        try:
            reply = self._complete(system, messages, tools, on_text, on_backoff)
        finally:
            self._release_local()
        if reply.stop_reason in REFUSALS and self.fallback is not None:
            other, self.fallback = self.fallback(), None
            if other is not None:
                self.endpoint = other
                try:
                    reply = self._complete(system, messages, tools, on_text, on_backoff)
                finally:
                    self._release_local()
        return reply

    def _ollama_kind(self) -> bool | None:
        """Whether the endpoint is a local Ollama server (see
        ``runner.ollama_kind``). A failed discovery (None) isn't kept, so it
        neither sticks as "not Ollama" nor skips a later check."""
        from brindle.local_setup import TAGS_TIMEOUT
        from brindle.native import runner, serve

        if self.endpoint.api in CLOUD_APIS:
            return False
        base = self.endpoint.base_url
        if serve.is_llama(base):
            return False
        if base not in self._ollama_hosts:
            try:
                local = serve.is_local(base, strict=True)
            except ValueError:
                raise ClientError("Invalid model endpoint") from None
            kind = local and runner.ollama_kind(self.endpoint, TAGS_TIMEOUT)
            if kind is None:
                return None
            self._ollama_hosts[base] = kind
        return self._ollama_hosts[base]

    def _local_ollama(self) -> bool:
        return self._ollama_kind() is True

    def _release_local(self) -> None:
        # Ollama's OpenAI compatibility API can ignore keep_alive. A native
        # request without a prompt applies it even on those server versions.
        try:
            ollama = self._local_ollama()
        except ClientError:
            return
        if not ollama:
            return
        from brindle.native import runner

        req = urllib.request.Request(
            runner._host(self.endpoint) + "/api/generate",
            data=json.dumps({"model": self.endpoint.model, "keep_alive": "0"}).encode(),
            headers=self._headers(), method="POST",
        )
        try:
            with _opener().open(req, timeout=self.endpoint.timeout) as response:
                response.read()
        except (OSError, ValueError):
            pass  # Preserve the completion or its original error.

    def _complete(self, system: str | None, messages: list[dict], tools: list[ToolSpec],
                  on_text: Callable[[str], None] | None,
                  on_backoff: BackoffCallback | None) -> Reply:
        on_text = on_text or self.on_text
        api = self.endpoint.api
        wire = self._wire()
        anthropic = wire == "anthropic"
        if api in CLOUD_APIS:
            from brindle.native import cloud
        if wire == "converse":
            payload = cloud.converse_request(system, messages, tools, self.endpoint.max_tokens,
                                             self.endpoint.model)
        elif wire == "gemini":
            payload = cloud.gemini_request(system, messages, tools, self.endpoint.max_tokens)
        elif wire == "responses":
            payload = cloud.responses_request(system, messages, tools, self.endpoint.max_tokens,
                                              self.endpoint.model)
        elif anthropic:
            payload = self._anthropic_request(system, messages, tools)
            if api == "vertex":
                payload = cloud.vertex_request(payload)
        else:
            payload = self._openai_request(system, messages, tools)
            if api == "vertex":   # Vertex's OpenAI-compatible endpoint wants the publisher/model id
                payload["model"] = cloud.vertex_model(self.endpoint.model)
        kind = self._ollama_kind()
        if kind is None:   # not known to be Ollama or not: no memory check, so no load
            raise ClientError(f"couldn't reach {self.endpoint.base_url} to tell whether it is "
                              "Ollama, so its free memory can't be checked; not sending the request")
        if kind:
            from brindle.local_setup import endpoint_memory_problem

            # Admission at launch isn't enough: each request reloads the model.
            # An Ollama server this client already identified stays Ollama.
            if problem := endpoint_memory_problem(self.endpoint.base_url, self.endpoint.model,
                                                  ollama=kind):
                raise LocalMemoryError(f"{problem}; not loading it. Requeue this task on a cloud profile")
            payload["keep_alive"] = "0"
        model = self.endpoint.model
        if wire == "converse":
            def parse(data: dict) -> Reply:
                reply = cloud.parse_converse(data, model)
                cloud.seal_converse(reply, payload)   # signed blocks go back only after this same prefix
                return reply

            def read(resp) -> dict:
                return self._read_eventstream(resp, on_text)
        elif wire == "gemini":
            def parse(data: dict) -> Reply:
                return cloud.parse_gemini(data, model)

            def read(resp) -> dict:
                return cloud.read_gemini_stream(resp, on_text)
        elif wire == "responses":
            def parse(data: dict) -> Reply:
                return cloud.parse_responses(data, model)

            def read(resp) -> dict:
                return cloud.read_responses_stream(resp, on_text)
        else:
            parse = self._parse_anthropic if anthropic else self._parse_openai

            def read(resp) -> dict:
                return self._read_stream(resp, anthropic, on_text)
        if on_text is None:
            return parse(self._post(payload, on_backoff=on_backoff))
        payload["stream"] = True
        if wire == "openai":
            payload["stream_options"] = {"include_usage": True}
        try:
            return parse(self._post(payload, read, on_backoff=on_backoff))
        except ClientError as e:
            if e.status is None or isinstance(e, CredentialError):
                raise
        payload["stream"] = False
        payload.pop("stream_options", None)
        return parse(self._post(payload, on_backoff=on_backoff))

    def _wire(self) -> str:
        """The body format: 'openai', 'anthropic', 'converse' (Bedrock, any
        model family), 'gemini' (Vertex's generateContent) or 'responses'
        (a Vertex publisher's Responses endpoint). Vertex serves Claude,
        Gemini and partner models each on its own API."""
        api = self.endpoint.api
        if api == "bedrock":
            return "converse"
        if api == "vertex":
            from brindle.native import cloud

            return cloud.vertex_wire(self.endpoint.model)
        return "anthropic" if api == "anthropic" else "openai"

    # -- transport ------------------------------------------------------------

    def _cloud_auth(self):
        if self._auth is None or self._auth_endpoint is not self.endpoint:
            from brindle.native import cloud

            self._auth, self._auth_endpoint = cloud.auth_for(self.endpoint), self.endpoint
        return self._auth

    def _headers(self, url: str | None = None, body: bytes = b"", stream: bool = False) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json",
             "User-Agent": "brindle-native"}
        key = self.endpoint.api_key
        if self.endpoint.api in CLOUD_APIS:
            # The cloud's own credential, never the endpoint's api_key; signed for
            # this URL alone (the signer refuses any host that isn't the cloud's).
            if stream and self.endpoint.api == "bedrock":
                h["Accept"] = "application/vnd.amazon.eventstream"
            h.update(self.endpoint.headers)
            return self._cloud_auth().headers("POST", url or self.endpoint.url(stream), h, body)
        if self.endpoint.api == "anthropic":
            h["anthropic-version"] = ANTHROPIC_VERSION
            if key:
                h["x-api-key"] = key
                h["Authorization"] = f"Bearer {key}"  # gateways that want it this way
        elif key:
            if self.endpoint.api == "azure":
                h["api-key"] = key
            else:
                h["Authorization"] = f"Bearer {key}"
        h.update(self.endpoint.headers)
        from brindle.native import serve

        if serve.is_llama(self.endpoint.base_url):
            if key := serve.llama_credentials(self.endpoint.api):
                h["Authorization"] = f"Bearer {key}"
        return h

    def _read_stream(self, resp, anthropic: bool, on_text: Callable[[str], None]) -> dict:
        """Read an SSE response to its end and return the body a
        non-streaming request would have had, so the ordinary parsers apply."""
        if "event-stream" not in (resp.headers.get("Content-Type") or ""):
            # The endpoint ignored "stream": a plain JSON body, shown in one piece.
            body = resp.read().decode("utf-8", "replace")
            try:
                data = json.loads(body)
            except ValueError as e:
                raise ClientError(f"the endpoint's reply wasn't JSON: {e}", body=body[:2000]) from None
            try:
                shown = (self._parse_anthropic if anthropic else self._parse_openai)(data).text
            except ClientError:
                shown = ""
            if shown:
                on_text(shown)
            return data
        text: list[str] = []
        finish = None
        model = None
        usage: dict = {}
        oa_calls: dict[int, dict] = {}      # openai: tool calls by index
        oa_extra_content = None
        oa_reasoning: list[str] = []
        blocks: dict[int, dict] = {}        # anthropic: content blocks by index
        stop_reason = None

        def emit(t: str) -> None:
            if t:
                text.append(t)
                on_text(t)

        try:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue  # blank separators, 'event:' names, comments
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    ev = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("error") or ev.get("type") == "error":
                    raise ClientError(f"error from the endpoint: {_error_text(json.dumps(ev))}")
                if anthropic:
                    kind = ev.get("type")
                    if kind == "message_start":
                        msg = ev.get("message") or {}
                        model = msg.get("model") or model
                        usage.update(msg.get("usage") or {})
                    elif kind == "content_block_start":
                        blocks[ev.get("index", 0)] = dict(ev.get("content_block") or {}, _json=[])
                        first = blocks[ev.get("index", 0)]
                        if first.get("type") == "text":
                            emit(first.get("text") or "")
                    elif kind == "content_block_delta":
                        block = blocks.setdefault(ev.get("index", 0), {"type": "text", "_json": []})
                        delta = ev.get("delta") or {}
                        if delta.get("type") == "text_delta":
                            block["text"] = block.get("text", "") + (delta.get("text") or "")
                            emit(delta.get("text") or "")
                        elif delta.get("type") == "input_json_delta":
                            block["_json"].append(delta.get("partial_json") or "")
                    elif kind == "message_delta":
                        stop_reason = (ev.get("delta") or {}).get("stop_reason") or stop_reason
                        usage.update(ev.get("usage") or {})
                else:
                    model = ev.get("model") or model
                    usage = ev.get("usage") or usage
                    for choice in ev.get("choices") or []:
                        delta = choice.get("delta") or {}
                        content = delta.get("content")
                        if isinstance(content, str):
                            emit(content)
                        if delta.get("extra_content"):
                            oa_extra_content = delta["extra_content"]
                        if isinstance(delta.get("reasoning_content"), str):
                            oa_reasoning.append(delta["reasoning_content"])
                        for c in delta.get("tool_calls") or []:
                            slot = oa_calls.setdefault(c.get("index", len(oa_calls)),
                                                       {"id": None, "name": "", "arguments": ""})
                            slot["id"] = c.get("id") or slot["id"]
                            fn = c.get("function") or {}
                            slot["name"] += fn.get("name") or ""
                            slot["arguments"] += fn.get("arguments") or ""
                            if c.get("extra_content"):
                                slot["extra_content"] = c["extra_content"]
                        finish = choice.get("finish_reason") or finish
        except (OSError, TimeoutError) as e:
            raise ClientError(f"the stream from {self.endpoint.url()} broke off: {e}") from None
        joined = "".join(text)
        if anthropic:
            content = []
            for _, b in sorted(blocks.items()):
                raw_json = "".join(b.pop("_json", []))
                if b.get("type") == "tool_use":
                    b["input"] = raw_json if raw_json.strip() else b.get("input") or {}
                content.append(b)
            return {"type": "message", "model": model, "content": content,
                    "stop_reason": stop_reason, "usage": usage}
        message: dict = {"role": "assistant", "content": joined or None}
        if oa_extra_content:
            message["extra_content"] = oa_extra_content
        if oa_reasoning:
            message["reasoning_content"] = "".join(oa_reasoning)
        if oa_calls:
            message["tool_calls"] = [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]},
                 **({"extra_content": c["extra_content"]} if "extra_content" in c else {})}
                for _, c in sorted(oa_calls.items())]
        return {"model": model, "choices": [{"message": message, "finish_reason": finish}], "usage": usage}

    def _read_eventstream(self, resp, on_text: Callable[[str], None]) -> dict:
        """Bedrock's converse-stream: the Converse reply it adds up to. A plain
        JSON body (the stream request answered without streaming) is shown in
        one piece."""
        from brindle.native import cloud

        if "eventstream" in (resp.headers.get("Content-Type") or ""):
            return cloud.read_eventstream(resp, on_text)
        body = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(body)
        except ValueError as e:
            raise ClientError(f"the endpoint's reply wasn't JSON: {e}", body=body[:2000]) from None
        try:
            shown = self._parse_anthropic(cloud.converse_to_anthropic(data)).text
        except ClientError:
            shown = ""
        if shown:
            on_text(shown)
        return data

    def _post(self, payload: dict, read: Callable | None = None, *,
              on_backoff: BackoffCallback | None = None) -> dict:
        """POST ``payload``; ``read`` (given the open response) turns it into
        the result, by default the JSON body. Only a streamed request has a ``read``."""
        stream = read is not None
        if self.endpoint.api in CLOUD_APIS and self._wire() in ("converse", "gemini"):
            # The URL says whether to stream, not the body.
            payload = {k: v for k, v in payload.items() if k != "stream"}
        data = json.dumps(payload).encode("utf-8")
        last: ClientError | None = None
        # Defence in depth for air-gap mode: the profile gate at launch is the
        # first line, this refuses an endpoint that still isn't local (a
        # base_url overridden after the gate, or a profile wrongly marked local).
        from brindle import airgap, spawn
        from brindle.native import runner, runtime, serve

        try:
            url = self.endpoint.url(stream)
            serve.endpoint_hostname(url)
        except ValueError:
            raise ClientError("Invalid model endpoint") from None
        try:
            airgap.guard(url, "model request")
        except airgap.AirGapError as e:
            raise ClientError(str(e)) from None
        llama = serve.is_llama(self.endpoint.base_url)
        for attempt in range(self.endpoint.retries + 1):
            wire = self.endpoint
            request_data = data
            if llama:
                try:
                    selection = runtime.selection(self.endpoint.model)
                    if self.endpoint.file_id and selection.file_id != self.endpoint.file_id:
                        raise ClientError("The authorized model file changed")
                    alias = selection.alias
                except (OSError, ValueError):
                    raise ClientError("could not resolve the local runtime selection") from None
                if alias != self.endpoint.model:
                    wire = replace(self.endpoint, model=alias)
                    request_data = json.dumps({**payload, "model": alias}).encode("utf-8")
            # Built per attempt: a cloud signature carries the time it was made.
            req = urllib.request.Request(url, data=request_data, headers=self._headers(url, request_data, stream),
                                         method="POST")
            auth = req.get_header("Authorization", "") if llama else ""
            key = auth.removeprefix("Bearer ")
            try:
                if llama:
                    answered, served = runner.llama_status(wire, serve.PROBE_SECONDS)
                    if answered and not serve.llama_owned(self.endpoint.base_url):
                        raise ClientError("unowned llama-server on the reserved port; refusing to send credentials or prompts")
                    if served is False:
                        raise ClientError(f"the running llama-server does not serve {self.endpoint.model}")
                    if served is None:
                        raise urllib.error.URLError(f"llama-server model {self.endpoint.model} is unverified")
                    try:
                        current = runtime.selection(self.endpoint.model)
                    except (OSError, ValueError):
                        raise ClientError("could not resolve the local runtime selection") from None
                    if current != selection:
                        raise ClientError("the local runtime selection changed before the request")
                    try:
                        if self.endpoint.file_id:
                            serve.require_model_verification(self.endpoint.base_url, current, self.endpoint.file_id)
                        else:
                            serve.require_model_identity(self.endpoint.base_url)
                    except serve.LaunchDenied as e:
                        raise ClientError(str(e)) from None
                    except BlockingIOError:
                        raise urllib.error.URLError("The local runtime is busy updating its server record") from None
                    except (OSError, ValueError, spawn.Busy, subprocess.SubprocessError):
                        raise ClientError("Could not verify the running model's identity") from None
                if llama and not serve.llama_owned(self.endpoint.base_url):
                    raise ClientError("unowned llama-server on the reserved port; refusing to send credentials or prompts")
                opener = _opener(loopback=True) if llama else _opener()
                with opener.open(req, timeout=self.endpoint.timeout) as resp:
                    if read is not None:
                        return read(resp)
                    body = resp.read().decode("utf-8", "replace")
                try:
                    return json.loads(body)
                except ValueError as e:
                    raise ClientError(f"the endpoint's reply wasn't JSON: {e}", body=body[:2000]) from None
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    e.close()
                    raise CredentialError(self.endpoint.api, status=e.code,
                                          key_env=self.endpoint.api_key_env) from None
                body = e.read().decode("utf-8", "replace") if e.fp else ""
                if key:
                    body = body.replace(key, "[redacted]")
                last = ClientError(f"HTTP {e.code} from {url}: {_error_text(body)}",
                                   status=e.code, body=body[:2000])
                if e.code not in RETRY_STATUSES:
                    raise last from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                detail = str(e).replace(key, "[redacted]") if key else str(e)
                last = ClientError(f"couldn't reach {url}: {detail}")
            except ClientError as e:
                if key:
                    raise ClientError(str(e).replace(key, "[redacted]"), status=e.status,
                                      body=e.body.replace(key, "[redacted]")) from None
                raise
            if attempt < self.endpoint.retries:
                if on_backoff is not None:
                    reason = f"HTTP {last.status}" if last.status is not None else "connection error"
                    if on_backoff(attempt + 2, self.endpoint.retries + 1, min(2 ** attempt, 20), reason):
                        continue
                self._sleep(min(2 ** attempt, 20))
        assert last is not None
        raise last

    # -- OpenAI chat completions --------------------------------------------

    def _openai_request(self, system: str | None, messages: list[dict], tools: list[ToolSpec]) -> dict:
        out: list[dict] = []
        host = urllib.parse.urlsplit(self.endpoint.base_url).hostname
        if system:
            out.append({"role": "system", "content": system})
        for m in messages:
            role = m["role"]
            if role == "assistant":
                entry: dict = {"role": "assistant", "content": m.get("content") or None}
                raw = m.get("raw") or {}
                fields = raw.get("fields", {}) if raw.get("wire") == "openai" and raw.get("host") == host else {}
                field = OPENAI_HISTORY_FIELDS.get(host)
                if field in fields:
                    entry[field] = fields[field]
                calls = m.get("tool_calls") or []
                if calls:
                    call_extra = fields.get("tool_extra_content", {})
                    entry["tool_calls"] = [{
                        "id": c.id, "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                        **({"extra_content": call_extra[c.id]} if c.id in call_extra else {}),
                    } for c in calls]
                out.append(entry)
            elif role == "tool":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            else:
                out.append({"role": role, "content": m["content"]})
        model = self.endpoint.model
        limit_field = "max_tokens"
        if self.endpoint.api == "azure":
            model = self.endpoint.azure_deployment()
            if re.match(r"(?:o[0-9]|gpt-[56])(?:[.-]|$)", self.endpoint.azure_model_id()):
                limit_field = "max_completion_tokens"
        payload: dict = {"model": model, "messages": out,
                         limit_field: self.endpoint.max_tokens, "stream": False}
        if tools:
            payload["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters,
            }} for t in tools]
        return payload

    def _parse_openai(self, data: dict) -> Reply:
        choices = data.get("choices") or []
        if not choices:
            raise ClientError(f"no choices in reply: {_error_text(json.dumps(data))}")
        choice = choices[0]
        message = choice.get("message") or {}
        text = message.get("content") or ""
        if isinstance(text, list):  # some gateways return content parts
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        host = urllib.parse.urlsplit(self.endpoint.base_url).hostname
        field = OPENAI_HISTORY_FIELDS.get(host)
        fields = {field: message[field]} if field in message else {}
        call_extra = {}
        calls = []
        for i, c in enumerate(message.get("tool_calls") or []):
            fn = c.get("function") or {}
            call_id = c.get("id") or f"call_{i}"
            calls.append(_tool_call(call_id, fn.get("name") or "", fn.get("arguments")))
            if field == "extra_content" and c.get("extra_content"):
                call_extra[call_id] = c["extra_content"]
        if call_extra:
            fields["tool_extra_content"] = call_extra
        text, calls, truncated = recover_text_tool_calls(text, calls)
        finish = choice.get("finish_reason") or ("tool_calls" if calls else "stop")
        stop = {"stop": "stop", "tool_calls": "tool_calls", "length": "length"}.get(finish, finish)
        if calls and stop == "stop":
            stop = "tool_calls"
        u = data.get("usage") or {}
        details = u.get("prompt_tokens_details") or {}
        usage = Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0),
                      int(details.get("cached_tokens") or 0))
        raw = {"wire": "openai", "host": host, "fields": fields} if fields else None
        return Reply(text, calls, stop, usage, data.get("model"), truncated_call=truncated, raw=raw)

    # -- Anthropic messages ---------------------------------------------------

    def _anthropic_request(self, system: str | None, messages: list[dict], tools: list[ToolSpec]) -> dict:
        out: list[dict] = []
        for m in messages:
            role = m["role"]
            if role == "assistant":
                blocks: list[dict] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for c in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments})
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            elif role == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if m.get("is_error"):
                    block["is_error"] = True
                # Consecutive tool results share one user message, as the API requires.
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                        and out[-1]["content"] and out[-1]["content"][-1].get("type") == "tool_result":
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
            else:
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append({"type": "text", "text": m["content"]})
                else:
                    out.append({"role": "user", "content": m["content"]})
        payload: dict = {"model": self.endpoint.model, "messages": out,
                         "max_tokens": self.endpoint.max_tokens}
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [{"name": t.name, "description": t.description,
                                 "input_schema": t.parameters} for t in tools]
        return payload

    @staticmethod
    def _parse_anthropic(data: dict) -> Reply:
        if data.get("type") == "error":
            raise ClientError(f"error from the endpoint: {_error_text(json.dumps(data))}")
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for i, block in enumerate(data.get("content") or []):
            kind = block.get("type")
            if kind == "text":
                text_parts.append(block.get("text") or "")
            elif kind == "tool_use":
                calls.append(_tool_call(block.get("id") or f"toolu_{i}", block.get("name") or "",
                                        block.get("input")))
        text, calls, truncated = recover_text_tool_calls("".join(text_parts), calls)
        reason = data.get("stop_reason") or ("tool_use" if calls else "end_turn")
        stop = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length",
                "stop_sequence": "stop"}.get(reason, reason)
        if calls and stop == "stop":
            stop = "tool_calls"
        u = data.get("usage") or {}
        usage = Usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
                      int(u.get("cache_read_input_tokens") or 0))
        return Reply(text, calls, stop, usage, data.get("model"), truncated_call=truncated)


def _tool_call(call_id: str, name: str, arguments) -> ToolCall:
    """A ToolCall from whatever the model sent as arguments: a JSON string
    (OpenAI), an object (Anthropic), or something broken."""
    if arguments is None or arguments == "":
        return ToolCall(call_id, name, {})
    if isinstance(arguments, dict):
        return ToolCall(call_id, name, arguments)
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except ValueError as e:
            return ToolCall(call_id, name, {}, parse_error=f"arguments were not valid JSON ({e}): {arguments[:500]}")
        if isinstance(parsed, dict):
            return ToolCall(call_id, name, parsed)
        return ToolCall(call_id, name, {}, parse_error=f"arguments must be a JSON object, got {type(parsed).__name__}")
    return ToolCall(call_id, name, {}, parse_error=f"arguments must be a JSON object, got {type(arguments).__name__}")


def _error_text(body: str) -> str:
    """The message inside an error body, if it has the usual shape."""
    try:
        data = json.loads(body)
    except ValueError:
        return body[:300].strip() or "(empty body)"
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict) and err.get("message"):
        return str(err["message"])[:300]
    if isinstance(err, str):
        return err[:300]
    if isinstance(data, dict) and isinstance(data.get("message"), str):   # AWS's shape
        return data["message"][:300]
    return body[:300].strip() or "(empty body)"
