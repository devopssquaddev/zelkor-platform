"""HolmesGPT wrap: relay forwarder, toolset allowlist, turn request, /api/chat shim. No upstream import."""
from __future__ import annotations

import http.server
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import holmes_turn  # noqa: E402
import kube_relay  # noqa: E402


@pytest.mark.parametrize(
    ("gateway", "relay"),
    [
        ("http://zelkor-platform-ai-gateway:80/v1", "http://zelkor-platform-api-kube-prod:80"),
        ("http://zp-ai-gateway.zelkor.svc.cluster.local:80/v1", "http://zp-api-kube-prod.zelkor.svc.cluster.local:80"),
    ],
)
def test_relay_url_sits_next_to_the_ai_gateway(gateway, relay):
    assert kube_relay.relay_url(gateway, "kube-prod") == relay


def test_relay_url_needs_a_platform_gateway_url():
    with pytest.raises(ValueError):
        kube_relay.relay_url("http://api.openai.com/v1", "kube-prod")


def test_kubeconfig_has_one_credential_free_context_per_api():
    cfg = kube_relay.kubeconfig({"kube-prod": 18080, "kube-dev": 18081})
    assert cfg["current-context"] == "kube-prod"
    assert [c["cluster"]["server"] for c in cfg["clusters"]] == ["http://127.0.0.1:18080", "http://127.0.0.1:18081"]
    assert all(u["user"] == {} for u in cfg["users"])  # the pod holds no cluster credential


class _Upstream(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def _answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _Upstream.seen.append((self.command, self.path, self.headers.get("Authorization"), self.headers.get("Host"), body))
        code = 403 if self.command == "DELETE" else 200
        out = b'{"kind":"PodList"}'
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_DELETE = do_POST = _answer

    def log_message(self, *args):
        pass


@pytest.fixture
def upstream():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Upstream.seen = []
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_forwarder_adds_the_gateway_key_and_passes_the_relay_verdict(upstream):
    port = kube_relay.serve(upstream, "consumer-key", 0)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/namespaces/a/pods?limit=5",
                                 headers={"Authorization": "Bearer forged"})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200 and json.loads(r.read())["kind"] == "PodList"
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/namespaces/a/pods/x",
                                                      method="DELETE"), timeout=5)
    assert e.value.code == 403
    (m1, p1, auth1, host1, _), (m2, _, auth2, _, _) = _Upstream.seen
    assert (m1, p1, auth1, m2, auth2) == ("GET", "/api/v1/namespaces/a/pods?limit=5", "Bearer consumer-key",
                                          "DELETE", "Bearer consumer-key")
    assert host1 == upstream.removeprefix("http://")


def test_toolsets_off_unless_allowed():
    out = holmes_turn.toolset_settings(["kubernetes/core", "kubernetes/logs", "bash", "internet",
                                        "connectivity_check", "prometheus/metrics"])
    assert {n for n, v in out.items() if v["enabled"]} == {"kubernetes/core", "kubernetes/logs"}
    assert out["bash"] == {"enabled": False}


def test_write_toolset_is_gated_backend_only_and_carries_the_run():
    servers = holmes_turn.mcp_servers({"url": "http://zp-mcp:80/mcp", "backend": "k8s",
                                       "headers": {"Authorization": "Bearer jwt", "x-zelkor-thread-id": "t1",
                                                   "x-zelkor-run-id": "r1"}})
    s = servers["k8s-write"]
    assert s["config"]["mode"] == "streamable-http" and s["config"]["url"] == "http://zp-mcp:80/mcp"
    assert s["config"]["headers"]["x-zelkor-thread-id"] == "t1"
    assert set(s["allowed_tools"]) == {"k8s__resources_create_or_update", "k8s__resources_delete",
                                       "k8s__resources_scale", "k8s__pods_delete"}  # reads: kubectl via relay
    assert holmes_turn.mcp_servers(None) == {}


def test_turn_output_keeps_history_and_tool_status():
    class R:
        result = "Waiting for approval."
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "restart web"}]
        tool_calls = [type("T", (), {"tool_name": "k8s__resources_create_or_update",
                                     "result": type("S", (), {"status": "error"})()})()]

    out = holmes_turn.turn_output(R())
    assert out == {"analysis": "Waiting for approval.", "messages": R.messages,
                   "tool_calls": [{"tool_name": "k8s__resources_create_or_update", "status": "error"}]}


def test_chat_request_rejects_fields_the_shim_does_not_honour():
    chat_api = pytest.importorskip("chat_api")
    assert chat_api.unsupported({"ask": "x", "stream": True, "enable_tool_approval": True, "model": "m"}) == [
        "enable_tool_approval", "model", "stream"]
    assert chat_api.unsupported({"ask": "x", "stream": False, "enable_tool_approval": False,
                                 "conversation_id": "t", "conversation_history": []}) == []


def test_graph_compiles_with_the_state_schema(monkeypatch):
    # LangGraph resolves the State annotations at compile time (regression: string annotations failed).
    pytest.importorskip("langgraph")
    import types

    monkeypatch.setitem(sys.modules, "mcp_inject", types.SimpleNamespace(inbound_authorization=lambda c=None: "",
                                                                         run_headers=lambda c=None: {}))
    monkeypatch.delenv("HOLMES_KUBE_APIS", raising=False)
    import graph

    assert "holmes" in graph.graph().get_graph().nodes


def test_cache_hints_are_dropped_for_the_gateway():
    # HolmesGPT always asks LiteLLM for Anthropic cache_control markers; the gateway path rejects them.
    seen = {}

    def completion(**kw):
        seen.update(kw)
        return "ok"

    assert holmes_turn.without_cache_hints(completion)(model="openai/m", messages=[],
                                                       cache_control_injection_points=[{"index": -1}]) == "ok"
    assert seen == {"model": "openai/m", "messages": []}


def test_chat_answer_surfaces_a_failed_run():
    chat_api = pytest.importorskip("chat_api")
    ok = chat_api.answer({"messages": [{"type": "human", "content": "q"},
                                       {"type": "ai", "content": "fine", "additional_kwargs": {"holmes_tool_calls": [1]}}],
                          "holmes_history": [{"role": "user"}]}, "t1")
    assert ok == {"analysis": "fine", "conversation_history": [{"role": "user"}], "tool_calls": [1], "conversation_id": "t1"}
    with pytest.raises(chat_api.HTTPException) as e:
        chat_api.answer({"__error__": {"error": "RuntimeError", "message": "HolmesGPT turn failed"}}, "t1")
    assert e.value.status_code == 502 and "HolmesGPT turn failed" in e.value.detail
    with pytest.raises(chat_api.HTTPException):  # no new answer from HolmesGPT on the thread
        chat_api.answer({"messages": [{"type": "human", "content": "q"}]}, "t1")


def test_messages_are_reduced_to_the_openai_fields_nemo_accepts():
    # NeMo's OpenAI request schema forbids extra keys; LiteLLM adds provider_specific_fields, `name` on tool
    # messages and extra keys on tool calls.
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "assistant", "content": None, "provider_specific_fields": {"x": 1},
         "tool_calls": [{"id": "c1", "type": "function", "index": 0, "provider_specific_fields": {},
                         "function": {"name": "kubectl_get", "arguments": "{}", "extra": 1}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "kubectl_get", "content": "pods"},
    ]
    assert holmes_turn.strict_messages(msgs) == [
        {"role": "system", "content": "s"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "kubectl_get", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "pods"},
    ]
    seen = {}
    holmes_turn.without_cache_hints(lambda **kw: seen.update(kw))(messages=msgs, cache_control_injection_points=[])
    assert "provider_specific_fields" not in seen["messages"][1] and "name" not in seen["messages"][2]


def test_past_turns_reach_the_model_as_question_and_answer():
    # NeMo 0.24.1 keeps only the trailing tool messages; earlier tool exchanges followed by a new user
    # message made the model re-answer the previous question. The current turn's tools stay.
    tc = {"id": "c1", "type": "function", "function": {"name": "kubectl_get", "arguments": "{}"}}
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "q1"},
            {"role": "assistant", "content": None, "tool_calls": [tc]}, {"role": "tool", "tool_call_id": "c1", "content": "r"},
            {"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"},
            {"role": "assistant", "content": None, "tool_calls": [{**tc, "id": "c2"}]},
            {"role": "tool", "tool_call_id": "c2", "content": "r2"}]
    assert holmes_turn.flatten_past_tool_turns(msgs) == [
        {"role": "system", "content": "s"}, {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"}, msgs[6], msgs[7]]
    assert holmes_turn.flatten_past_tool_turns(msgs[:6]) == [msgs[0], msgs[1], msgs[4], msgs[5]]


def test_no_write_tools_on_an_approval_outcome_turn(monkeypatch):
    # Live: after "denied" the model called the scale tool again. An outcome turn only reports or verifies.
    import graph

    monkeypatch.setenv("HOLMES_WRITE_BACKEND", "k8s")
    monkeypatch.setenv("MCP_URL", "http://zp-mcp/mcp")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://zp-ai-gateway/v1")
    monkeypatch.setenv("DEFAULT_LLM_MODEL", "m")
    headers = {"Authorization": "Bearer jwt"}
    head = "[Zelkor approvals] Approval 1f for `k8s` tool `resources_scale`"
    for ask in (f"{head} was denied by generic:C5. It was not executed.",
                f"{head} expired without a decision. It was not executed.",
                f"{head} was approved by static:x and executed once; the call succeeded. Do not call it again."):
        assert graph.turn_request(ask, [], headers)["write"] is None
    assert graph.turn_request("Restart checkout", [], headers)["write"]["backend"] == "k8s"
