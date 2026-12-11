"""CE-14 zelkor-sidecar :8001 egress proxy + run executor (no cluster)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "images" / "sidecar"))
sys.path.insert(0, str(ROOT / "images" / "aegra"))  # sandbox_trace (flat copy in the image)

httpx = pytest.importorskip("httpx")
pytest.importorskip("starlette")
from starlette.testclient import TestClient  # noqa: E402

from zelkor_sidecar.egress import (  # noqa: E402
    Egress, EgressConfig, clamp_max_tokens, completion_to_sse, parse_sse, tool_in_scope,
)
from zelkor_sidecar.events import RuntimeEvent, ai_message  # noqa: E402
from zelkor_sidecar.runs import RunContext, RunExecutor, RunSlot  # noqa: E402
from zelkor_sidecar.store import MemoryStore  # noqa: E402
from zelkor_sidecar.tracing import Tracing  # noqa: E402

JWT = "Bearer run-jwt-tenant-a"


class _Stream(httpx.AsyncByteStream):
    """A not-yet-read body, like a real transport returns for SSE."""

    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


class Upstream:
    """Records what the sidecar forwards; answers like the MCP / AI gateways."""

    def __init__(self, *, sse=False, tools=("postgres__query", "acme__delete_all")):
        self.requests = []
        self.sse = sse
        self.tools = tools

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/mcp"):
            msg = json.loads(request.content)
            if msg["method"] == "tools/list":
                result = {"tools": [{"name": n} for n in self.tools]}
            else:
                result = {"content": [{"type": "text", "text": json.dumps({"ok": True})}], "isError": False}
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            if self.sse:
                return httpx.Response(200, headers={"content-type": "text/event-stream", "mcp-session-id": "s1"},
                                      content=f"event: message\ndata: {json.dumps(reply)}\n\n".encode())
            return httpx.Response(200, json=reply, headers={"mcp-session-id": "s1"})
        body = json.loads(request.content)
        completion = {"id": "c1", "created": 1, "model": body.get("model"),
                      "choices": [{"index": 0, "finish_reason": "tool_calls",
                                   "message": {"role": "assistant", "content": None,
                                               "tool_calls": [{"id": "t1", "type": "function",
                                                               "function": {"name": "x", "arguments": "{}"}}]}}]}
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=_Stream(b'data: {"choices": []}\n\ndata: [DONE]\n\n'))
        return httpx.Response(200, json=completion)


def _egress(upstream: Upstream, **cfg):
    slot = RunSlot()
    config = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck",
                          **cfg)
    http = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    egress = Egress(slot, Tracing(tracer=None), config, http=http)
    return TestClient(egress.app()), slot


def _activate(slot: RunSlot) -> RunContext:
    ctx = RunContext(tenant_id="tenant-a", bearer=JWT, graph_id="desk", thread_id="t1", run_id="r1")
    slot.active = ctx
    return ctx


def _rpc(method, mid=1, **params):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}


def test_no_active_run_is_refused():
    client, _ = _egress(Upstream())
    assert client.post("/run/active/mcp", json=_rpc("tools/list")).status_code == 409
    assert client.post("/run/active/v1/chat/completions", json={}).status_code == 409


def test_mcp_bearer_is_the_run_jwt_and_identity_headers_are_stripped():
    up = Upstream()
    client, slot = _egress(up, tool_prefixes=("postgres",))
    _activate(slot)
    client.post("/run/active/mcp", json=_rpc("tools/list"),
                headers={"Authorization": "Bearer runtime-forged", "X-Tenant-ID": "tenant-b",
                         "x-zelkor-langfuse-user-id": "tenant-b"})
    sent = up.requests[-1].headers
    assert sent["authorization"] == JWT
    assert "x-tenant-id" not in sent and "x-zelkor-langfuse-user-id" not in sent


def test_mcp_carries_the_run_thread_and_run_id_not_the_runtime_values():
    up = Upstream()
    client, slot = _egress(up, tool_prefixes=("postgres",))
    _activate(slot)
    client.post("/run/active/mcp", json=_rpc("tools/list"),
                headers={"x-zelkor-thread-id": "someone-elses-thread", "x-zelkor-run-id": "forged"})
    sent = up.requests[-1].headers
    assert sent["x-zelkor-thread-id"] == "t1"
    assert sent["x-zelkor-run-id"] == "r1"


def test_tools_list_is_filtered_to_scope_and_empty_scope_is_none():
    client, slot = _egress(Upstream(), tool_prefixes=("postgres",))
    _activate(slot)
    tools = client.post("/run/active/mcp", json=_rpc("tools/list")).json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["postgres__query"]
    client2, slot2 = _egress(Upstream())
    _activate(slot2)
    assert client2.post("/run/active/mcp", json=_rpc("tools/list")).json()["result"]["tools"] == []


def test_out_of_scope_tools_call_never_reaches_upstream():
    up = Upstream()
    client, slot = _egress(up, tool_prefixes=("postgres",))
    _activate(slot)
    out = client.post("/run/active/mcp", json=_rpc("tools/call", name="acme__delete_all", arguments={})).json()
    assert out["error"]["code"] == -32001
    assert up.requests == []


def test_tools_call_strips_tenant_id_and_emits_tool_events():
    up = Upstream()
    client, slot = _egress(up, tool_allow_all=True)
    ctx = _activate(slot)
    client.post("/run/active/mcp", json=_rpc("tools/call", name="postgres__query",
                                             arguments={"sql": "select 1", "tenant_id": "tenant-b"}))
    forwarded = json.loads(up.requests[-1].content)
    assert forwarded["params"]["arguments"] == {"sql": "select 1"}
    assert ctx.tool_names == ["postgres__query"]
    phases = []
    while not ctx.events.empty():
        _, event, data, _key = ctx.events.get_nowait()
        phases.append((event, data["phase"]))
    assert phases == [("custom", "start"), ("custom", "end")]


def test_sse_mcp_responses_are_filtered_too():
    client, slot = _egress(Upstream(sse=True), tool_prefixes=("postgres",))
    _activate(slot)
    r = client.post("/run/active/mcp", json=_rpc("tools/list"))
    assert r.headers["mcp-session-id"] == "s1"
    (_, data), = parse_sse(r.content)
    assert [t["name"] for t in json.loads(data)["result"]["tools"]] == ["postgres__query"]


def test_llm_gets_consumer_key_cap_and_nemo_stream_rewrite():
    up = Upstream()
    client, slot = _egress(up, max_tokens=256, nemo_tools_no_stream=True)
    _activate(slot)
    r = client.post("/run/active/v1/chat/completions", headers={"Authorization": "Bearer runtime-key"},
                    json={"model": "m", "stream": True, "tools": [{"type": "function"}], "max_tokens": 9999})
    sent = up.requests[-1]
    body = json.loads(sent.content)
    assert sent.headers["authorization"] == "Bearer ck"
    assert body["stream"] is False and body["max_tokens"] == 256
    assert r.headers["content-type"].startswith("text/event-stream")
    chunks = [json.loads(d) for _, d in parse_sse(r.content) if d != "[DONE]"]
    assert chunks[0]["choices"][0]["delta"]["tool_calls"][0]["index"] == 0
    assert r.content.endswith(b"data: [DONE]\n\n")


def test_llm_stream_without_tools_passes_through():
    up = Upstream()
    client, slot = _egress(up, nemo_tools_no_stream=True)
    _activate(slot)
    r = client.post("/run/active/v1/chat/completions", json={"model": "m", "stream": True})
    assert json.loads(up.requests[-1].content)["stream"] is True
    assert b"[DONE]" in r.content


def test_helpers():
    p = {"max_tokens": 10}
    clamp_max_tokens(p, 100)
    assert p["max_tokens"] == 10
    p = {}
    clamp_max_tokens(p, 100)
    assert p["max_tokens"] == 100
    p = {"max_completion_tokens": 500}
    clamp_max_tokens(p, 100)
    assert p == {"max_completion_tokens": 100}
    cfg = EgressConfig(llm_upstream="", mcp_upstream="", tool_prefixes=("pg",))
    assert tool_in_scope("pg__q", cfg) and not tool_in_scope("pgx__q", cfg) and not tool_in_scope("pg", cfg)
    assert completion_to_sse({"choices": []}).endswith(b"data: [DONE]\n\n")


# -- executor ------------------------------------------------------------------------


class FakeBridge:
    def __init__(self, *, error=None, hang=False, session="ses-1"):
        self.error, self.hang, self.session = error, hang, session
        self.seen = []
        self.aborted = False

    async def send_turn(self, ctx, *, history, new_messages):
        self.seen.append([m["content"] for m in history])
        ctx.emit("custom", {"kind": "tool", "name": "postgres__query", "phase": "start"}, "k1")
        if self.hang:
            await asyncio.sleep(10)
        if self.error:
            yield RuntimeEvent("error", {"message": self.error})
            return
        ctx.runtime_session_id = self.session
        yield RuntimeEvent("message", ai_message("done", "m-ai"), key="ai-1")
        yield RuntimeEvent("message", ai_message("done", "m-ai"), key="ai-1")  # replay: stored once

    async def abort(self, ctx):
        self.aborted = True


async def _drive(bridge, timeout_s=5.0):
    store = MemoryStore()
    t = await store.create_thread("tenant-a", "desk")
    await store.append_messages("tenant-a", "desk", t["thread_id"], None,
                                [{"type": "human", "content": "hi", "id": "h1"}])
    run = await store.create_run("tenant-a", "desk", t["thread_id"])
    ex = RunExecutor(store, bridge, RunSlot(), Tracing(tracer=None), timeout_s=timeout_s)
    out = []
    agen = ex.execute(tenant="tenant-a", bearer=JWT, graph_id="desk", thread_id=t["thread_id"],
                      run_id=run["run_id"], new_messages=[{"type": "human", "content": "hi"}])
    async for item in agen:
        out.append(item)
    msgs = await store.list_messages("tenant-a", "desk", t["thread_id"])
    thread = await store.get_thread("tenant-a", "desk", t["thread_id"])
    return {"msgs": msgs, "thread": thread}, t["thread_id"], out


def test_executor_merges_bridge_and_egress_events_and_persists():
    bridge = FakeBridge()
    stored, tid, out = asyncio.run(_drive(bridge))
    assert [e for e, _ in out] == ["custom", "updates"]
    assert bridge.seen == [["hi"]]
    assert [m["content"] for m in stored["msgs"]] == ["hi", "done"]  # replayed message stored once
    assert stored["thread"]["runtime_session_id"] == "ses-1"
    assert out[1][1]["agent"]["messages"][0]["content"] == "done"


def test_executor_error_and_timeout():
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(_drive(FakeBridge(error="boom")))
    bridge = FakeBridge(hang=True)
    with pytest.raises(TimeoutError):
        asyncio.run(_drive(bridge, timeout_s=1.0))
    assert bridge.aborted is True


def test_run_slot_is_one_at_a_time():
    async def go():
        slot = RunSlot()
        order = []

        async def run(tag):
            async with slot:
                order.append(f"{tag}-in")
                await asyncio.sleep(0.05)
                order.append(f"{tag}-out")

        await asyncio.gather(run("a"), run("b"))
        return order

    assert asyncio.run(go()) == ["a-in", "a-out", "b-in", "b-out"]


def test_tool_messages_lose_non_standard_name_field():
    """CrewAI sends {"role": "tool", "name": ...}; strict OpenAI-schema upstreams answer 422."""
    up = Upstream()
    client, slot = _egress(up)
    _activate(slot)
    client.post("/run/active/v1/chat/completions", json={"model": "m", "messages": [
        {"role": "user", "content": "q", "name": "alice"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function",
                                                               "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "t", "content": "ok"},
    ]})
    sent = json.loads(up.requests[-1].content)["messages"]
    assert "name" not in sent[2]
    assert sent[0]["name"] == "alice"  # only tool messages are rewritten


def _recording_tracing():
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return Tracing(tracer=provider.get_tracer("t")), exporter


def test_child_spans_carry_trace_identity():
    """Langfuse v4 events mode groups by per-span identity; children must carry it too."""
    tracing, exporter = _recording_tracing()
    ctx = RunContext(tenant_id="tenant-a", bearer=JWT, graph_id="desk", thread_id="t1", run_id="r1")
    ctx.root_span = tracing.start_root(ctx, input_text="hi")
    with tracing.child(ctx, "sandbox__execute_python", observation_type="tool"):
        pass
    tracing.end_root(ctx.root_span, ctx)
    spans = {s.name: s for s in exporter.get_finished_spans()}
    child = spans["sandbox__execute_python"]
    # CE-15a-3: standard OTel/Langfuse-v4 identity on every span (root name is the trace name).
    assert child.attributes["user.id"] == "tenant-a"
    assert child.attributes["session.id"] == "t1"
    assert spans["desk"].attributes["user.id"] == "tenant-a"
    assert spans["desk"].attributes["session.id"] == "t1"
    # Uniform contract: no Langfuse identity attributes (Langfuse reads user.id / session.id).
    for span in (child, spans["desk"]):
        for key in ("langfuse.trace.name", "langfuse.session.id", "langfuse.user.id", "zelkor.langfuse.pk"):
            assert key not in span.attributes, key
    assert child.parent.span_id == spans["desk"].context.span_id


def test_from_env_selects_otlp_exporter_without_langfuse(monkeypatch):
    # CE-15a-3: with no LANGFUSE_* but an OTLP endpoint, tracing is enabled (perimeter path).
    pytest.importorskip("opentelemetry.sdk")
    for var in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-scope-orgid=acme")
    assert Tracing.from_env().enabled is True


def test_from_env_disabled_without_any_target(monkeypatch):
    for var in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL",
                "OTEL_TARGETS", "OTEL_EXPORTER_OTLP_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    assert Tracing.from_env().enabled is False


def test_parse_otlp_headers():
    from zelkor_sidecar.tracing import _parse_otlp_headers
    assert _parse_otlp_headers("a=1, b=2") == {"a": "1", "b": "2"}
    assert _parse_otlp_headers("") == {}


class _BrokenStream(httpx.AsyncByteStream):
    """Upstream SSE that sends one event, then drops the connection mid-body."""

    async def __aiter__(self):
        yield b"event: message\ndata: {}\n\n"
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


def test_mcp_passthrough_cut_by_upstream_ends_cleanly(caplog):
    """In-run DELETE is relayed; an upstream that drops mid-body ends cleanly, not as a 500."""
    def upstream(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_BrokenStream())

    slot = RunSlot()
    cfg = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck")
    egress = Egress(slot, Tracing(tracer=None), cfg, http=httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    _activate(slot)
    with caplog.at_level("WARNING", logger="zelkor-sidecar"):
        resp = TestClient(egress.app(), raise_server_exceptions=True).delete("/run/active/mcp", headers={"mcp-session-id": "s1"})
    assert resp.status_code == 200
    assert resp.content.startswith(b"event: message")
    assert any("MCP stream closed by upstream" in r.getMessage() for r in caplog.records)


class SessionGateway:
    """MCP gateway that binds each session to the bearer that opened it (401 otherwise)."""

    def __init__(self):
        self.owner = {}
        self.seen = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        bearer = request.headers.get("authorization")
        sid = request.headers.get("mcp-session-id")
        self.seen.append((msg.get("method"), bearer, sid))
        if msg.get("method") == "initialize":
            new = f"s{len(self.owner) + 1}"
            self.owner[new] = bearer
            return httpx.Response(200, headers={"mcp-session-id": new},
                                  json={"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18"}})
        if self.owner.get(sid) != bearer:
            return httpx.Response(401)
        if "id" not in msg:  # notification
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": []}})


def test_mcp_session_from_another_run_is_reopened_with_the_current_bearer():
    gw = SessionGateway()
    slot = RunSlot()
    cfg = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck")
    client = TestClient(Egress(slot, Tracing(tracer=None), cfg,
                               http=httpx.AsyncClient(transport=httpx.MockTransport(gw))).app())
    slot.active = RunContext(tenant_id="tenant-a", bearer="Bearer A", graph_id="g", thread_id="t1", run_id="r1")
    init = client.post("/run/active/mcp", json=_rpc("initialize", protocolVersion="2025-06-18",
                                                     capabilities={}, clientInfo={"name": "rt", "version": "1"}))
    sid = init.headers["mcp-session-id"]
    assert client.post("/run/active/mcp", json=_rpc("tools/list", 2), headers={"mcp-session-id": sid}).status_code == 200

    # Same long-lived runtime session, next run belongs to another tenant.
    slot.active = RunContext(tenant_id="tenant-b", bearer="Bearer B", graph_id="g", thread_id="t2", run_id="r2")
    resp = client.post("/run/active/mcp", json=_rpc("tools/list", 3), headers={"mcp-session-id": sid})
    assert resp.status_code == 200
    assert resp.headers.get("mcp-session-id", sid) == sid  # the runtime keeps its id
    # Tenant A's session never carried tenant B's bearer; B got its own session.
    assert ("tools/list", "Bearer B", "s1") not in gw.seen
    assert ("initialize", "Bearer B", None) in gw.seen
    assert ("notifications/initialized", "Bearer B", "s2") in gw.seen
    assert gw.seen[-1] == ("tools/list", "Bearer B", "s2")


def test_mcp_get_stream_is_405_and_never_reaches_upstream():
    """No server stream (MCP allows 405). A 409 here made OpenCode mark the MCP server failed for good."""
    gw = SessionGateway()
    slot = RunSlot()
    cfg = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck")
    client = TestClient(Egress(slot, Tracing(tracer=None), cfg,
                               http=httpx.AsyncClient(transport=httpx.MockTransport(gw))).app())
    assert client.get("/run/active/mcp").status_code == 405  # no active run
    slot.active = RunContext(tenant_id="tenant-a", bearer="Bearer A", graph_id="g", thread_id="t1", run_id="r1")
    resp = client.get("/run/active/mcp", headers={"mcp-session-id": "s1"})
    assert resp.status_code == 405 and "POST" in resp.headers.get("allow", "")
    assert gw.seen == []


def test_mcp_delete_outside_a_run_is_local():
    gw = SessionGateway()
    slot = RunSlot()
    cfg = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck")
    egress = Egress(slot, Tracing(tracer=None), cfg, http=httpx.AsyncClient(transport=httpx.MockTransport(gw)))
    client = TestClient(egress.app())
    slot.active = RunContext(tenant_id="tenant-a", bearer="Bearer A", graph_id="g", thread_id="t1", run_id="r1")
    sid = client.post("/run/active/mcp", json=_rpc("initialize", protocolVersion="2025-06-18", capabilities={},
                                                    clientInfo={"name": "rt", "version": "1"})).headers["mcp-session-id"]
    slot.active = None
    seen = len(gw.seen)
    assert client.delete("/run/active/mcp", headers={"mcp-session-id": sid}).status_code == 204
    assert len(gw.seen) == seen and sid not in egress._sessions


def test_mcp_requests_carry_the_run_trace_context():
    """The MCP gateway's spans join the run's trace: tools/call is a child of the tool span,
    other MCP methods (initialize, tools/list) of the run root. Only W3C trace context goes."""
    tracing, exporter = _recording_tracing()
    up = Upstream()
    slot = RunSlot()
    config = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck",
                          tool_allow_all=True)
    client = TestClient(Egress(slot, tracing, config,
                               http=httpx.AsyncClient(transport=httpx.MockTransport(up))).app())
    ctx = _activate(slot)
    ctx.root_span = tracing.start_root(ctx, input_text="hi")
    client.post("/run/active/mcp", json=_rpc("tools/list"))
    client.post("/run/active/mcp", json=_rpc("tools/call", mid=2, name="postgres__query", arguments={}))
    tracing.end_root(ctx.root_span, ctx)
    spans = {s.name: s for s in exporter.get_finished_spans()}
    root, tool = spans["desk"], spans["postgres__query"]
    listed, called = up.requests[-2].headers, up.requests[-1].headers
    assert f"{root.context.span_id:016x}" in listed["traceparent"]
    assert f"{tool.context.span_id:016x}" in called["traceparent"]
    assert f"{root.context.trace_id:032x}" in called["traceparent"]
    # only the G5 run headers; no identity or Langfuse headers, no baggage
    run_headers = {"x-zelkor-thread-id", "x-zelkor-run-id"}
    assert not [h for h in called if (h.startswith("x-zelkor-") and h not in run_headers) or h == "baggage"], \
        dict(called)


def _traced_egress(upstream):
    tracing, exporter = _recording_tracing()
    slot = RunSlot()
    config = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck",
                          tool_allow_all=True, nemo_tools_no_stream=True)
    client = TestClient(Egress(slot, tracing, config,
                               http=httpx.AsyncClient(transport=httpx.MockTransport(upstream))).app())
    ctx = _activate(slot)
    ctx.root_span = tracing.start_root(ctx, input_text="hi")
    return client, exporter


USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


def _chat_span(exporter):
    (span,) = [s for s in exporter.get_finished_spans() if s.name.startswith("chat")]
    return span.attributes


def test_chat_span_carries_response_model_and_usage_json_and_rewrite():
    def gw(request):
        return httpx.Response(200, json={"id": "c9", "model": "m-2024", "usage": USAGE,
                                         "choices": [{"index": 0, "finish_reason": "stop",
                                                      "message": {"role": "assistant", "content": "ok"}}]})

    for body in ({"model": "m"}, {"model": "m", "stream": True, "tools": [{"type": "function"}]}):
        client, exporter = _traced_egress(gw)
        client.post("/run/active/v1/chat/completions", json=body)
        attrs = _chat_span(exporter)
        assert attrs["gen_ai.response.model"] == "m-2024" and attrs["gen_ai.response.id"] == "c9"
        assert attrs["gen_ai.usage.input_tokens"] == 11 and attrs["gen_ai.usage.output_tokens"] == 7
        assert list(attrs["gen_ai.response.finish_reasons"]) == ["stop"]


def test_stream_chat_span_ends_after_the_last_chunk_with_its_usage():
    chunks = [{"id": "c7", "model": "m-s", "choices": [{"index": 0, "delta": {"content": "o"}, "finish_reason": None}]},
              {"id": "c7", "model": "m-s", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
              {"id": "c7", "model": "m-s", "choices": [], "usage": USAGE}]
    raw = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"

    class _Split(httpx.AsyncByteStream):  # event boundaries fall inside network chunks
        async def __aiter__(self):
            data = raw.encode()
            for i in range(0, len(data), 37):
                yield data[i:i + 37]

    def gw(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Split())

    client, exporter = _traced_egress(gw)
    r = client.post("/run/active/v1/chat/completions", json={"model": "m", "stream": True})
    assert r.content == raw.encode()  # relayed byte for byte
    attrs = _chat_span(exporter)
    assert attrs["gen_ai.response.model"] == "m-s" and attrs["gen_ai.usage.output_tokens"] == 7
    assert list(attrs["gen_ai.response.finish_reasons"]) == ["stop"]


def test_failed_tool_spans_carry_error_type():
    cases = {
        "rate_limited": {"isError": True, "_meta": {"zelkor.error": "rate_limited"},
                         "content": [{"type": "text", "text": "rate limit exceeded"}]},
        "invalid_arguments": {"isError": True, "content": [{"type": "text", "text": "Input validation error: x"}]},
        "tool_error": {"isError": True, "content": [{"type": "text", "text": "boom"}]},
    }
    for expected, result in cases.items():
        def gw(request, result=result):
            msg = json.loads(request.content)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

        client, exporter = _traced_egress(gw)
        client.post("/run/active/mcp", json=_rpc("tools/call", name="postgres__query", arguments={}))
        (tool,) = [s for s in exporter.get_finished_spans() if s.name == "postgres__query"]
        assert tool.attributes["error.type"] == expected
        assert tool.status.status_code.name == "ERROR"

    client, exporter = _traced_egress(lambda request: httpx.Response(403, text="access denied"))
    client.post("/run/active/mcp", json=_rpc("tools/call", name="postgres__query", arguments={}))
    (tool,) = [s for s in exporter.get_finished_spans() if s.name == "postgres__query"]
    assert tool.attributes["error.type"] == "permission_denied"
    assert tool.status.status_code.name == "ERROR"


# Langfuse keys the sidecar may still write: the observation type (no standard TOOL /
# GENERATION source) and evaluator-filterable metadata.
ALLOWED_LANGFUSE = ("langfuse.observation.type", "langfuse.observation.metadata.")


def test_sidecar_spans_use_the_standard_attribute_set():
    def gw(request):
        if request.url.path.endswith("/mcp"):
            msg = json.loads(request.content)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                             "result": {"isError": True, "content": [{"type": "text", "text": "x"}]}})
        return httpx.Response(200, json={"id": "c1", "model": "m", "usage": USAGE,
                                         "choices": [{"index": 0, "finish_reason": "stop",
                                                      "message": {"role": "assistant", "content": "ok"}}]})

    tracing, exporter = _recording_tracing()
    tracing.public_key = "pk-lf"  # Langfuse export: still no Langfuse identity on spans
    slot = RunSlot()
    config = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck",
                          tool_allow_all=True)
    client = TestClient(Egress(slot, tracing, config,
                               http=httpx.AsyncClient(transport=httpx.MockTransport(gw))).app())
    ctx = _activate(slot)
    ctx.root_span = tracing.start_root(ctx, input_text="hi")
    client.post("/run/active/v1/chat/completions", json={"model": "m"})
    client.post("/run/active/mcp", json=_rpc("tools/call", name="postgres__query", arguments={}))
    tracing.end_root(ctx.root_span, ctx, output_text="done")
    spans = exporter.get_finished_spans()
    assert {s.name for s in spans} == {"desk", "chat m", "postgres__query"}
    for span in spans:
        stray = [k for k in span.attributes if k.startswith(("langfuse.", "zelkor.langfuse"))
                 and not k.startswith(ALLOWED_LANGFUSE)]
        assert not stray, (span.name, stray)
        assert span.attributes["user.id"] == "tenant-a" and span.attributes["session.id"] == "t1"
    root = next(s for s in spans if s.name == "desk")
    assert json.loads(root.attributes["gen_ai.prompt"]) == "hi"
    assert json.loads(root.attributes["gen_ai.completion"]) == "done"
    assert json.loads(root.attributes["langfuse.observation.metadata.tool_names"]) == ["postgres__query"]


def test_propagation_carries_identity_as_baggage_not_langfuse_headers():
    tracing, _exporter = _recording_tracing()
    tracing.public_key = "pk-lf"
    ctx = RunContext(tenant_id="tenant-a", bearer=JWT, graph_id="desk", thread_id="t1", run_id="r1")
    ctx.root_span = tracing.start_root(ctx)
    headers = tracing.propagation_headers(ctx)
    assert "traceparent" in headers and headers["x-zelkor-langfuse-pk"] == "pk-lf"
    assert not [h for h in headers if h.startswith("x-zelkor-langfuse-") and h != "x-zelkor-langfuse-pk"]
    for item in ("user.id=tenant-a", "session.id=t1", "langfuse.trace.name=desk"):
        assert item in headers["baggage"], headers["baggage"]


# -- CE-15a-4: HTTP APIs via the gateway relay ---------------------------------------------

class ApiUpstream:
    def __init__(self):
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(201, stream=_Stream(b'{"ok": true}'),
                              headers={"content-type": "application/json", "x-ratelimit-remaining": "9"})


def _api_egress(up):
    return _egress(up, http_apis={"github": "http://zp-api-github.zelkor.svc.cluster.local"})


def test_http_api_call_gets_consumer_key_never_runtime_identity():
    up = ApiUpstream()
    client, slot = _api_egress(up)
    _activate(slot)
    r = client.post("/run/active/api/github/repos/o/r/issues?state=open", json={"title": "t"},
                    headers={"Authorization": "Bearer stolen", "X-Tenant-ID": "tenant-b",
                             "x-zelkor-caller": "admin", "Accept": "application/vnd.github+json"})
    assert r.status_code == 201 and r.json() == {"ok": True}
    assert r.headers["x-ratelimit-remaining"] == "9"
    sent = up.requests[-1]
    assert str(sent.url) == "http://zp-api-github.zelkor.svc.cluster.local/repos/o/r/issues?state=open"
    assert sent.method == "POST" and json.loads(sent.content) == {"title": "t"}
    assert sent.headers["authorization"] == "Bearer ck"
    assert sent.headers["accept"] == "application/vnd.github+json"
    assert "x-tenant-id" not in sent.headers and "x-zelkor-caller" not in sent.headers


def test_http_api_unknown_name_or_no_run_never_reaches_upstream():
    up = ApiUpstream()
    client, slot = _api_egress(up)
    assert client.get("/run/active/api/github/user").status_code == 409
    _activate(slot)
    assert client.get("/run/active/api/stripe/v1/charges").status_code == 404
    assert up.requests == []


def test_http_apis_from_env(monkeypatch):
    monkeypatch.setenv("ZELKOR_API_UPSTREAMS", "github=http://a-api-github, billing=http://a-api-billing/")
    assert EgressConfig.from_env().http_apis == {"github": "http://a-api-github",
                                                "billing": "http://a-api-billing"}


def test_tool_call_is_cancelled_when_the_run_ends():
    """UAT-15: a run past its timeout must not keep its tool call (and the sandbox) running."""
    async def go():
        async def hang(request):
            await asyncio.sleep(30)
            return httpx.Response(200, json={})

        slot = RunSlot()
        cfg = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="http://mcp/mcp", consumer_key="ck",
                           tool_prefixes=("postgres",))
        egress = Egress(slot, Tracing(tracer=None), cfg, http=httpx.AsyncClient(transport=httpx.MockTransport(hang)))
        ctx = _activate(slot)
        loop = asyncio.get_running_loop()
        loop.call_later(0.2, ctx.ended.set)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=egress.app()), base_url="http://sc") as c:
            t0 = loop.time()
            r = await c.post("/run/active/mcp", json=_rpc("tools/call", name="postgres__query", arguments={}))
            return r, loop.time() - t0

    resp, took = asyncio.run(go())
    assert took < 5, f"tool call outlived its run by {took:.1f}s"
    assert resp.json()["error"]["code"] == -32001


def test_timeout_does_not_wait_for_a_runtime_that_never_confirms_the_cancel(monkeypatch):
    import zelkor_sidecar.runs as runs

    class SlowAbort(FakeBridge):
        async def abort(self, ctx):
            await asyncio.sleep(30)

    monkeypatch.setattr(runs, "ABORT_WAIT_S", 0.2)

    async def go():
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(TimeoutError):
            await _drive(SlowAbort(hang=True), timeout_s=0.5)
        return loop.time() - t0

    assert asyncio.run(go()) < 5
