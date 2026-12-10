"""Loopback egress on 127.0.0.1:8001 for the runtime container (CE-14).

``/run/active/v1/*`` → AI Gateway ``/v1``: consumer key, ``max_tokens`` cap, NeMo tools
stream rewrite, Langfuse/trace headers. ``/run/active/api/{name}/*`` → the gateway's
``{release}-api-{name}`` relay (CE-15a-4): consumer key only; the gateway injects the API
credential and enforces method/path rules. ``/run/active/mcp`` → MCP gateway: the run's
verified JWT replaces whatever the runtime sent, ``tools/list`` is filtered and
``tools/call`` outside the agent's tool scope is refused before upstream, model-supplied
``tenant_id`` is stripped, every call becomes a TOOL span (+ CE-13 sandbox stamp) and an
``agent_step`` log with a 30 s wait beat. No active run → every request is refused.

App mode (H2, ``ZELKOR_SIDECAR_MODE=app``, ``runtime: app``): ``/v1/*`` and ``/api/{name}/*``
without a run. Each request gets its own context (app id, tenant from release values) and one
trace span, so concurrent requests never wait; the per-app consumer key never enters the app
container. No MCP and no ``/run/active`` routes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .runs import RunContext, RunSlot
from .tracing import Tracing, set_span_error

logger = logging.getLogger("zelkor-sidecar")

HOP_HEADERS = {"host", "content-length", "connection", "keep-alive", "transfer-encoding",
               "te", "trailer", "upgrade", "proxy-authorization", "proxy-authenticate"}
# Identity headers the runtime must never set itself (claimToHeaders, Langfuse identity).
SPOOFABLE_PREFIXES = ("x-tenant-id", "x-zelkor-", "authorization", "traceparent", "tracestate", "baggage")
MAX_TRACKED_SESSIONS = 256
MCP_PASS_HEADERS = ("content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id")
WAIT_BEAT_S = 30.0


def _truthy(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class EgressConfig:
    llm_upstream: str
    mcp_upstream: str
    consumer_key: str = ""
    max_tokens: int = 0
    nemo_tools_no_stream: bool = False
    tool_prefixes: Tuple[str, ...] = ()
    tool_allow_all: bool = False
    timeout_s: float = 600.0
    http_apis: Dict[str, str] = field(default_factory=dict)
    app_mode: bool = False
    app_id: str = ""
    app_tenant: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "EgressConfig":
        prefixes = tuple(p.strip() for p in os.getenv("ZELKOR_TOOL_PREFIXES", "").split(",") if p.strip())
        return cls(
            llm_upstream=os.getenv("ZELKOR_LLM_UPSTREAM", "").rstrip("/"),
            mcp_upstream=os.getenv("ZELKOR_MCP_UPSTREAM", "").rstrip("/"),
            consumer_key=os.getenv("ZELKOR_CONSUMER_KEY", ""),
            max_tokens=int(os.getenv("ZELKOR_MAX_TOKENS", "0") or 0),
            nemo_tools_no_stream=_truthy(os.getenv("ZELKOR_NEMO_TOOLS_NO_STREAM", "false")),
            tool_prefixes=prefixes,
            tool_allow_all=_truthy(os.getenv("ZELKOR_TOOL_ALLOW_ALL", "false")),
            http_apis=parse_http_apis(os.getenv("ZELKOR_API_UPSTREAMS", "")),
            app_mode=os.getenv("ZELKOR_SIDECAR_MODE", "").strip().lower() == "app",
            app_id=os.getenv("ZELKOR_APP_ID", "").strip(),
            app_tenant=os.getenv("ZELKOR_APP_TENANT", "").strip(),
        )


class UpstreamProbe:
    """CE-21: readiness needs the gateway upstreams reachable.

    The pod runs without DNS; names resolve from /etc/hosts (hostAliases). A recreated Service
    leaves a stale entry, so the sidecar says which upstream it cannot reach instead of failing
    every run silently. One ERROR per transition to unreachable, one INFO on recovery; results
    are cached so a probe storm does not open a connection per request.
    """

    def __init__(self, cfg: "EgressConfig", *, cache_s: float = 10.0, timeout_s: float = 2.0,
                 connect=None, resolve=None, clock=time.monotonic) -> None:
        self.targets = {name: url for name, url in (("llm", cfg.llm_upstream), ("mcp", cfg.mcp_upstream)) if url}
        self.cache_s, self.timeout_s, self.clock = cache_s, timeout_s, clock
        self._connect = connect or self._tcp_connect
        self._resolve = resolve or self._getaddrinfo
        self._checked_at = -1e9
        self._ok = True
        self._down: set = set()

    @staticmethod
    async def _getaddrinfo(host: str, port: int) -> str:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return infos[0][4][0] if infos else ""

    async def _tcp_connect(self, ip: str, port: int) -> None:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), self.timeout_s)
        writer.close()

    async def _reachable(self, name: str, url: str) -> bool:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        ip = ""
        try:
            ip = await self._resolve(host, port)
            await self._connect(ip, port)
        except Exception as exc:  # noqa: BLE001 - any failure means not reachable
            if name not in self._down:
                self._down.add(name)
                logger.error("upstream unreachable", extra={
                    "event": "upstream_unreachable", "upstream": name, "host": host, "ip": ip or "unresolved",
                    "exc_type": type(exc).__name__,
                    "hint": "host entries may be stale: run zelkor deploy (or delete the pod on K8s >= 1.36)"})
            return False
        if name in self._down:
            self._down.discard(name)
            logger.info("upstream reachable again", extra={"event": "upstream_reachable", "upstream": name})
        return True

    async def check(self) -> bool:
        now = self.clock()
        if now - self._checked_at < self.cache_s:
            return self._ok
        results = [await self._reachable(n, u) for n, u in self.targets.items()]
        self._ok, self._checked_at = all(results), now
        return self._ok


def parse_http_apis(raw: str) -> Dict[str, str]:
    """``name=http://{release}-api-{name},...`` → {name: base URL}."""
    out: Dict[str, str] = {}
    for item in raw.split(","):
        name, _, url = item.strip().partition("=")
        if name.strip() and url.strip():
            out[name.strip()] = url.strip().rstrip("/")
    return out


def tool_in_scope(name: str, cfg: EgressConfig) -> bool:
    """CE-9 scope, now server-side: allow-all, or ``<prefix>__`` match. Empty scope = none."""
    if cfg.tool_allow_all:
        return True
    return any(name.startswith(f"{p}__") for p in cfg.tool_prefixes)


def clamp_max_tokens(payload: Dict[str, Any], cap: int) -> None:
    """ZELKOR_MAX_TOKENS: set when absent, lower when above the cap; never raise it."""
    if cap <= 0:
        return
    if "max_completion_tokens" in payload:
        value = payload["max_completion_tokens"]
        payload["max_completion_tokens"] = cap if not isinstance(value, int) else min(value, cap)
        return
    value = payload.get("max_tokens")
    payload["max_tokens"] = cap if not isinstance(value, int) else min(value, cap)


def normalize_messages(payload: Dict[str, Any]) -> None:
    """Drop fields some runtimes add that the OpenAI chat schema does not allow.

    ``name`` on ``role: tool`` messages (CrewAI) is rejected by strict upstreams (422).
    """
    for msg in payload.get("messages") or []:
        if isinstance(msg, dict) and msg.get("role") == "tool":
            msg.pop("name", None)


def completion_to_sse(completion: Dict[str, Any]) -> bytes:
    """Re-stream one chat.completion as OpenAI-style chunks (+ [DONE])."""
    base = {"id": completion.get("id", f"chatcmpl-{uuid.uuid4().hex}"),
            "object": "chat.completion.chunk", "created": completion.get("created", int(time.time())),
            "model": completion.get("model", "")}
    out = []
    for choice in completion.get("choices") or []:
        msg = choice.get("message") or {}
        delta: Dict[str, Any] = {"role": msg.get("role", "assistant")}
        if msg.get("content") is not None:
            delta["content"] = msg["content"]
        if msg.get("tool_calls"):
            delta["tool_calls"] = [dict(tc, index=i) for i, tc in enumerate(msg["tool_calls"])]
        out.append({**base, "choices": [{"index": choice.get("index", 0), "delta": delta, "finish_reason": None}]})
        out.append({**base, "choices": [{"index": choice.get("index", 0), "delta": {},
                                         "finish_reason": choice.get("finish_reason", "stop")}]})
    if completion.get("usage"):
        out.append({**base, "choices": [], "usage": completion["usage"]})
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in out) + "data: [DONE]\n\n"
    return body.encode("utf-8")


def parse_sse(raw: bytes) -> List[Tuple[str, str]]:
    """(event, data) pairs from an SSE body."""
    events, event, data = [], "message", []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line:
            if data:
                events.append((event, "\n".join(data)))
            event, data = "message", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if data:
        events.append((event, "\n".join(data)))
    return events


def tool_error_type(message: Dict[str, Any]) -> str:
    """error.type for a failed tools/call: the backend's _meta["zelkor.error"] class, else
    SDK input validation, else a JSON-RPC error or a generic tool error."""
    if "error" in message:
        return "jsonrpc_error"
    result = message.get("result") if isinstance(message.get("result"), dict) else {}
    kind = (result.get("_meta") or {}).get("zelkor.error") if isinstance(result.get("_meta"), dict) else None
    if kind:
        return str(kind)
    text = "".join(str(b.get("text", "")) for b in result.get("content") or [] if isinstance(b, dict))
    return "invalid_arguments" if text.startswith("Input validation error") else "tool_error"


def stamp_completion(span: Any, completion: Dict[str, Any]) -> None:
    """GenAI response attributes from a chat.completion (or a merged stream summary)."""
    if not isinstance(completion, dict):
        return
    if completion.get("model"):
        span.set_attribute("gen_ai.response.model", str(completion["model"]))
    if completion.get("id"):
        span.set_attribute("gen_ai.response.id", str(completion["id"]))
    reasons = [str(c["finish_reason"]) for c in completion.get("choices") or []
               if isinstance(c, dict) and c.get("finish_reason")]
    if reasons:
        span.set_attribute("gen_ai.response.finish_reasons", reasons)
    usage = completion.get("usage") or {}
    if isinstance(usage, dict):
        if isinstance(usage.get("prompt_tokens"), int):
            span.set_attribute("gen_ai.usage.input_tokens", usage["prompt_tokens"])
        if isinstance(usage.get("completion_tokens"), int):
            span.set_attribute("gen_ai.usage.output_tokens", usage["completion_tokens"])


class StreamSummary:
    """Folds relayed chat.completion.chunk SSE bytes into one completion-shaped summary
    (id, model, finish reasons, usage when the caller asked for it). Bytes pass unchanged."""

    def __init__(self) -> None:
        self._buf = b""
        self.summary: Dict[str, Any] = {"choices": []}

    def feed(self, chunk: bytes) -> None:
        self._buf += chunk
        while b"\n\n" in self._buf:
            event, self._buf = self._buf.split(b"\n\n", 1)
            for _name, data in parse_sse(event + b"\n\n"):
                if data.strip() == "[DONE]":
                    continue
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                for key in ("id", "model"):
                    if obj.get(key) and not self.summary.get(key):
                        self.summary[key] = obj[key]
                for choice in obj.get("choices") or []:
                    if isinstance(choice, dict) and choice.get("finish_reason"):
                        self.summary["choices"].append({"finish_reason": choice["finish_reason"]})
                if isinstance(obj.get("usage"), dict):
                    self.summary["usage"] = obj["usage"]


def render_sse(events: List[Tuple[str, str]]) -> bytes:
    return "".join(f"event: {e}\ndata: {d}\n\n" for e, d in events).encode("utf-8")


def _run_headers(ctx: RunContext) -> Dict[str, str]:
    """G5: the run's thread and run id for MCP backends (an approval result returns to the thread)."""
    return {k: v for k, v in (("x-zelkor-thread-id", ctx.thread_id), ("x-zelkor-run-id", ctx.run_id)) if v}


def _clean_headers(headers: Dict[str, str], allowed: Optional[Tuple[str, ...]] = None) -> Dict[str, str]:
    out = {}
    for key, value in headers.items():
        low = key.lower()
        if low in HOP_HEADERS or low.startswith(SPOOFABLE_PREFIXES):
            continue
        if allowed is not None and low not in allowed:
            continue
        out[low] = value
    return out


class Egress:
    def __init__(self, slot: RunSlot, tracing: Tracing, cfg: EgressConfig, *, http: Any = None) -> None:
        self.slot = slot
        self.tracing = tracing
        self.cfg = cfg
        self._http = http
        # Runtime MCP session id -> {run, upstream, init}. The gateway binds a session to the
        # bearer that opened it, while runtimes such as OpenCode keep one session across runs.
        self._sessions: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    def _context(self) -> Optional[RunContext]:
        """The identity a proxied call runs under: the active run, or (app mode) a fresh
        per-request context, so app requests are concurrent and never need a run."""
        if not self.cfg.app_mode:
            return self.slot.active
        return RunContext(tenant_id=self.cfg.app_tenant or self.cfg.app_id, bearer="",
                          graph_id=self.cfg.app_id, thread_id="", run_id=f"req-{uuid.uuid4().hex[:12]}",
                          runtime="app", standalone=True)

    async def client(self):
        if self._http is None:
            import httpx

            self._http = httpx.AsyncClient(timeout=httpx.Timeout(self.cfg.timeout_s, connect=10.0))
        return self._http

    # -- MCP --------------------------------------------------------------------------

    def _trace_headers(self, ctx: RunContext, span: Any = None) -> Dict[str, str]:
        """W3C trace context only for the MCP gateway (no baggage or identity headers)."""
        return {k: v for k, v in self.tracing.propagation_headers(ctx, span).items()
                if k in ("traceparent", "tracestate")}

    async def _upstream_session(self, http, ctx: RunContext, sid: str) -> str:
        """Upstream session for this runtime session in the current run (reopened per run)."""
        entry = self._sessions.get(sid)
        if entry is None:
            return sid  # opened before this sidecar started: pass through unchanged
        if entry["run"] == ctx.run_id:
            return entry["upstream"]
        base = {"authorization": ctx.bearer, "content-type": "application/json",
                "accept": "application/json, text/event-stream", **self._trace_headers(ctx)}
        init = {"jsonrpc": "2.0", "id": f"zelkor-reinit-{uuid.uuid4().hex[:8]}", "method": "initialize",
                "params": entry["init"]}
        resp = await http.post(self.cfg.mcp_upstream, content=json.dumps(init).encode(), headers=base)
        new = resp.headers.get("mcp-session-id")
        if resp.status_code >= 400 or not new:
            logger.warning("MCP session reopen failed", extra={
                "event": "mcp_session", "run_id": ctx.run_id, "status": "error",
                "deny_reason": f"http {resp.status_code}"})
            return entry["upstream"]
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        await http.post(self.cfg.mcp_upstream, content=json.dumps(note).encode(),
                        headers={**base, "mcp-session-id": new})
        entry.update(run=ctx.run_id, upstream=new)
        logger.info("MCP session reopened for run", extra={"event": "mcp_session", "run_id": ctx.run_id})
        return new

    def _remember_session(self, ctx: RunContext, sid: str, init_params: Dict[str, Any]) -> None:
        self._sessions[sid] = {"run": ctx.run_id, "upstream": sid, "init": init_params}
        while len(self._sessions) > MAX_TRACKED_SESSIONS:
            self._sessions.popitem(last=False)

    def _rewrite_request(self, ctx: RunContext, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return a JSON-RPC error to send back instead of forwarding, or None to forward."""
        if msg.get("method") != "tools/call":
            return None
        params = msg.setdefault("params", {})
        name = str(params.get("name") or "")
        if not tool_in_scope(name, self.cfg):
            logger.warning("tool outside agent scope", extra={
                "event": "tools_call", "tool": name, "tenant_id": ctx.tenant_id, "status": "denied",
                "deny_reason": "agent_scope"})
            return {"jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32001, "message": f"tool {name} is not in this agent's tool scope"}}
        args = params.get("arguments")
        if isinstance(args, dict):
            args.pop("tenant_id", None)
        return None

    def _filter_tools(self, result: Dict[str, Any]) -> None:
        tools = result.get("tools")
        if isinstance(tools, list):
            result["tools"] = [t for t in tools if tool_in_scope(str(t.get("name", "")), self.cfg)]

    def _stamp(self, span: Any, result: Any) -> None:
        if not span.is_recording():
            return
        try:
            from opentelemetry import trace
            from sandbox_trace import stamp_sandbox_execution_span  # flat copy from images/aegra

            payload = result.get("content") if isinstance(result, dict) else result
            with trace.use_span(span, end_on_exit=False):
                stamp_sandbox_execution_span(payload)
        except Exception:  # noqa: BLE001 — stamping must never break the call
            logger.debug("sandbox stamp skipped", exc_info=True)

    async def mcp(self, request):
        from starlette.responses import JSONResponse, Response, StreamingResponse

        if request.method == "GET":
            # No server-initiated stream (MCP allows 405). Answering 409 here between runs made
            # OpenCode mark the MCP server failed for good; results come back on POST responses.
            return Response(status_code=405, headers={"allow": "POST, DELETE"})
        ctx = self.slot.active
        if ctx is None:
            if request.method == "DELETE":  # session close between runs: nothing to send upstream
                sid = request.headers.get("mcp-session-id")
                if sid:
                    self._sessions.pop(sid, None)
                return Response(status_code=204)
            return JSONResponse({"error": "no active run"}, status_code=409)
        if not self.cfg.mcp_upstream:
            return JSONResponse({"error": "MCP upstream not configured"}, status_code=503)
        http = await self.client()
        headers = _clean_headers(dict(request.headers), MCP_PASS_HEADERS)
        headers["authorization"] = ctx.bearer
        headers.update(_run_headers(ctx))
        runtime_sid = headers.get("mcp-session-id")
        if runtime_sid:
            headers["mcp-session-id"] = await self._upstream_session(http, ctx, runtime_sid)
            if request.method == "DELETE":
                self._sessions.pop(runtime_sid, None)

        if request.method != "POST":  # DELETE session during a run: pass through
            upstream = http.build_request(request.method, self.cfg.mcp_upstream, headers=headers)
            resp = await http.send(upstream, stream=True)
            import httpx

            async def relay():
                try:
                    async for chunk in resp.aiter_raw():
                        yield chunk
                except httpx.TransportError as exc:  # upstream dropped the stream: end it, do not 500
                    logger.warning("MCP stream closed by upstream: %s", type(exc).__name__,
                                   extra={"event": "mcp_stream", "run_id": ctx.run_id})
                finally:
                    await resp.aclose()

            return StreamingResponse(relay(), status_code=resp.status_code,
                                     headers=_clean_headers(dict(resp.headers)),
                                     background=None)

        body = json.loads(await request.body() or b"{}")
        batch = body if isinstance(body, list) else [body]
        for msg in batch:
            denied = self._rewrite_request(ctx, msg) if isinstance(msg, dict) else None
            if denied is not None:
                return JSONResponse(denied if not isinstance(body, list) else [denied])
        calls = {m.get("id"): m for m in batch if isinstance(m, dict) and m.get("method") == "tools/call"}
        lists = {m.get("id") for m in batch if isinstance(m, dict) and m.get("method") == "tools/list"}

        spans = {}
        started = time.monotonic()
        for mid, msg in calls.items():
            name = str(msg["params"].get("name") or "")
            ctx.tool_names.append(name)
            key = f"tool-{mid}-{uuid.uuid4().hex[:8]}"
            ctx.emit("custom", {"kind": "tool", "name": name, "phase": "start"}, key + "-start")
            logger.info("tool start", extra={"event": "agent_step", "kind": "tool", "phase": "start",
                                             "tool": name, "tenant_id": ctx.tenant_id, "run_id": ctx.run_id})
            cm = self.tracing.child(ctx, name, observation_type="tool",
                                    attrs={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name})
            spans[mid] = (cm, cm.__enter__(), name, key)

        # the gateway's MCP spans join this run (one call: under its tool span)
        headers.update(self._trace_headers(ctx, next(iter(spans.values()))[1] if len(spans) == 1 else None))
        payload = json.dumps(body).encode("utf-8")
        send = asyncio.create_task(http.post(self.cfg.mcp_upstream, content=payload, headers=headers))
        ended = asyncio.ensure_future(ctx.ended.wait())
        while calls:
            done, _ = await asyncio.wait({send, ended}, timeout=WAIT_BEAT_S, return_when=asyncio.FIRST_COMPLETED)
            if send in done:
                break
            if ended in done:  # the run timed out or ended: its tool call must not run on
                send.cancel()
                return self._cancelled_tools(ctx, spans, started)
            for _mid, (_cm, _span, name, key) in spans.items():
                elapsed = int(time.monotonic() - started)
                ctx.emit("custom", {"kind": "tool", "name": name, "phase": "wait", "elapsed_s": elapsed},
                         f"{key}-wait-{elapsed}")
                logger.info("tool wait", extra={"event": "agent_step", "kind": "tool", "phase": "wait",
                                                "tool": name, "elapsed_s": elapsed, "run_id": ctx.run_id})
        ended.cancel()
        resp = await send
        raw = resp.content
        ctype = resp.headers.get("content-type", "")

        def visit(message: Dict[str, Any]) -> None:
            mid = message.get("id")
            result = message.get("result")
            if mid in lists and isinstance(result, dict):
                self._filter_tools(result)
            if mid in spans:
                cm, span, name, key = spans.pop(mid)
                is_error = "error" in message or bool(isinstance(result, dict) and result.get("isError"))
                if isinstance(result, dict) and result.get("isError"):
                    text = "".join(str(b.get("text", "")) for b in result.get("content") or [] if isinstance(b, dict))
                    logger.warning("MCP tool %s failed: %s", name, text.replace("\n", " ")[:200],
                                   extra={"event": "tools_call", "tool": name, "run_id": ctx.run_id, "status": "error"})
                if "error" in message:
                    err = message.get("error") or {}
                    logger.warning("tool error from MCP gateway", extra={
                        "event": "tools_call", "tool": name, "run_id": ctx.run_id, "status": "error",
                        "deny_reason": f"{err.get('code')}: {str(err.get('message'))[:200]}"})
                self._stamp(span, result)
                span.set_attribute("langfuse.observation.metadata.mcp.tool", name)
                if is_error:
                    span.set_attribute("error.type", tool_error_type(message))
                    set_span_error(span, f"tool {name} failed")
                cm.__exit__(None, None, None)
                ctx.emit("custom", {"kind": "tool", "name": name, "phase": "end", "is_error": is_error},
                         key + "-end")
                logger.info("tool end", extra={"event": "agent_step", "kind": "tool", "phase": "end",
                                               "tool": name, "is_error": is_error, "run_id": ctx.run_id,
                                               "elapsed_s": round(time.monotonic() - started, 3)})

        if "text/event-stream" in ctype:
            events = []
            for event, data in parse_sse(raw):
                try:
                    obj = json.loads(data)
                except ValueError:
                    events.append((event, data))
                    continue
                for message in obj if isinstance(obj, list) else [obj]:
                    if isinstance(message, dict):
                        visit(message)
                events.append((event, json.dumps(obj)))
            raw = render_sse(events)
        elif "json" in ctype and raw:
            obj = json.loads(raw)
            for message in obj if isinstance(obj, list) else [obj]:
                if isinstance(message, dict):
                    visit(message)
            raw = json.dumps(obj).encode("utf-8")
        if spans:
            logger.warning("no MCP response for tools/call", extra={
                "event": "tools_call", "run_id": ctx.run_id, "status": "error",
                "deny_reason": f"http {resp.status_code} {ctype or '-'} {len(raw)}B"})
        for mid in list(spans):  # no response for a call: gateway refusal or transport error
            cm, span, name, key = spans.pop(mid)
            # 403 is the MCPRoute authorization deny (workspace.tools.policy.deny)
            span.set_attribute("error.type", "permission_denied" if resp.status_code == 403 else "transport_error")
            set_span_error(span, f"tool {name}: http {resp.status_code}")
            cm.__exit__(None, None, None)
            ctx.emit("custom", {"kind": "tool", "name": name, "phase": "end", "is_error": True}, key + "-end")
        out_headers = {k: v for k, v in resp.headers.items()
                       if k.lower() in ("content-type", "mcp-session-id", "mcp-protocol-version")}
        inits = [m for m in batch if isinstance(m, dict) and m.get("method") == "initialize"]
        if runtime_sid:
            out_headers["mcp-session-id"] = runtime_sid  # the runtime keeps its own id
        elif inits and out_headers.get("mcp-session-id") and resp.status_code < 400:
            self._remember_session(ctx, out_headers["mcp-session-id"], inits[0].get("params") or {})
        return Response(raw, status_code=resp.status_code, headers=out_headers)

    def _cancelled_tools(self, ctx, spans, started):
        from starlette.responses import JSONResponse

        out = []
        for mid, (cm, span, name, key) in spans.items():
            span.set_attribute("error.type", "run_ended")
            set_span_error(span, f"tool {name}: run ended before the call returned")
            cm.__exit__(None, None, None)
            logger.warning("tool cancelled: run ended", extra={
                "event": "tools_call", "tool": name, "run_id": ctx.run_id, "status": "error",
                "elapsed_s": round(time.monotonic() - started, 3)})
            out.append({"jsonrpc": "2.0", "id": mid,
                        "error": {"code": -32001, "message": "run ended (timeout); tool call cancelled"}})
        return JSONResponse(out if len(out) != 1 else out[0])

    # -- LLM --------------------------------------------------------------------------

    async def llm(self, request):
        from starlette.responses import JSONResponse, Response, StreamingResponse

        ctx = self._context()
        if ctx is None:
            return JSONResponse({"error": "no active run"}, status_code=409)
        if not self.cfg.llm_upstream:
            return JSONResponse({"error": "LLM upstream not configured"}, status_code=503)
        tail = request.path_params.get("path", "")
        url = f"{self.cfg.llm_upstream}/{tail}"
        raw = await request.body()
        rewrite = False
        model = ""
        if raw and tail.endswith("chat/completions"):
            payload = json.loads(raw)
            model = str(payload.get("model") or "")
            clamp_max_tokens(payload, self.cfg.max_tokens)
            normalize_messages(payload)
            if payload.get("stream") and payload.get("tools") and self.cfg.nemo_tools_no_stream:
                payload["stream"] = False
                payload.pop("stream_options", None)
                rewrite = True
            raw = json.dumps(payload).encode("utf-8")
        http = await self.client()
        chat_attrs = {"gen_ai.operation.name": "chat"}
        if model:
            chat_attrs["gen_ai.request.model"] = model
        # Entered by hand: a streamed reply is relayed after this handler returns, so the span
        # ends in relay()'s finally (with the stream's usage), not when the response object exists.
        cm = self.tracing.child(ctx, f"chat {model}".strip(), observation_type="generation",
                                attrs=chat_attrs)
        span = cm.__enter__()
        streaming = False
        try:
            headers = _clean_headers(dict(request.headers), ("content-type", "accept"))
            headers["authorization"] = f"Bearer {self.cfg.consumer_key}" if self.cfg.consumer_key else ""
            headers.update(self.tracing.propagation_headers(ctx, span))
            headers = {k: v for k, v in headers.items() if v}
            upstream = http.build_request(request.method, url, content=raw, headers=headers)
            resp = await http.send(upstream, stream=True)
            ctype = resp.headers.get("content-type", "")
            if rewrite and resp.status_code < 400 and "json" in ctype:
                completion = json.loads(await resp.aread())
                await resp.aclose()
                stamp_completion(span, completion)
                return Response(completion_to_sse(completion), media_type="text/event-stream")
            if "text/event-stream" in ctype:
                summary = StreamSummary()
                status = resp.status_code

                async def relay():
                    try:
                        async for chunk in resp.aiter_raw():
                            summary.feed(chunk)
                            yield chunk
                    finally:
                        await resp.aclose()
                        stamp_completion(span, summary.summary)
                        if status >= 400:
                            set_span_error(span, f"upstream {status}")
                        cm.__exit__(None, None, None)

                streaming = True
                return StreamingResponse(relay(), status_code=resp.status_code, media_type="text/event-stream")
            body = await resp.aread()
            await resp.aclose()
            if resp.status_code >= 400:
                    set_span_error(span, f"upstream {resp.status_code}")
            elif "json" in ctype:
                try:
                    stamp_completion(span, json.loads(body))
                except ValueError:
                    pass
            return Response(body, status_code=resp.status_code,
                            headers={"content-type": ctype or "application/json"})
        finally:
            if not streaming:
                cm.__exit__(None, None, None)

    # -- HTTP APIs (CE-15a-4) -----------------------------------------------------------

    async def api(self, request):
        from starlette.responses import JSONResponse, StreamingResponse

        ctx = self._context()
        if ctx is None:
            return JSONResponse({"error": "no active run"}, status_code=409)
        name = request.path_params["name"]
        base = self.cfg.http_apis.get(name)
        if not base:
            return JSONResponse({"error": f"unknown HTTP API {name!r}"}, status_code=404)
        url = f"{base}/{request.path_params.get('path', '')}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        http = await self.client()
        cm = self.tracing.child(ctx, f"http {request.method} {name}", observation_type="span",
                                attrs={"http.request.method": request.method, "zelkor.http_api": name})
        span = cm.__enter__()
        try:
            headers = _clean_headers(dict(request.headers))
            if self.cfg.consumer_key:
                headers["authorization"] = f"Bearer {self.cfg.consumer_key}"
            headers.update(self._trace_headers(ctx, span))
            upstream = http.build_request(request.method, url, content=await request.body(), headers=headers)
            resp = await http.send(upstream, stream=True)
        except Exception:
            cm.__exit__(None, None, None)
            raise
        span.set_attribute("http.response.status_code", resp.status_code)
        if resp.status_code >= 400:
            set_span_error(span, f"upstream {resp.status_code}")
        # api/method in the message: the shared JSON formatter keeps only its context keys
        logger.info("http_api %s %s", request.method, name,
                    extra={"event": "http_api", "status": resp.status_code, "run_id": ctx.run_id})

        async def relay():
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()
                cm.__exit__(None, None, None)

        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in HOP_HEADERS}
        return StreamingResponse(relay(), status_code=resp.status_code, headers=out_headers)

    def app(self):
        from starlette.applications import Starlette
        from starlette.routing import Route

        api_methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
        if self.cfg.app_mode:
            return Starlette(routes=[
                Route("/v1/{path:path}", self.llm, methods=["GET", "POST"]),
                Route("/api/{name}/{path:path}", self.api, methods=api_methods),
            ])
        return Starlette(routes=[
            Route("/run/active/v1/{path:path}", self.llm, methods=["GET", "POST"]),
            Route("/run/active/mcp", self.mcp, methods=["GET", "POST", "DELETE"]),
            Route("/run/active/api/{name}/{path:path}", self.api,
                  methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]),
        ])
