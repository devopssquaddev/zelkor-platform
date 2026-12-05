"""H2 zelkor-sidecar app mode: workload identity for runtime: app (no runs, no cluster)."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "images" / "sidecar"))
sys.path.insert(0, str(ROOT / "images" / "aegra"))

httpx = pytest.importorskip("httpx")
pytest.importorskip("starlette")
from starlette.testclient import TestClient  # noqa: E402

from zelkor_sidecar.egress import Egress, EgressConfig  # noqa: E402
from zelkor_sidecar.runs import RunSlot  # noqa: E402
from zelkor_sidecar.tracing import Tracing  # noqa: E402


class _Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


class Upstream:
    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
        if request.url.host == "gw":
            body = json.loads(request.content or b"{}")
            return httpx.Response(200, json={"id": "c1", "model": body.get("model"), "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "pong"}}]})
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Stream(b'{"items": []}'))


def _app_egress(upstream: Upstream, **cfg) -> TestClient:
    config = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="", consumer_key="app-key",
                          http_apis={"kube-prod": "http://rel-api-kube-prod"}, app_mode=True,
                          app_id="holmes", app_tenant="tenant-ops", **cfg)
    http = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    return TestClient(Egress(RunSlot(), Tracing(tracer=None), config, http=http).app())


def test_llm_works_without_a_run_and_uses_the_app_key():
    up = Upstream()
    r = _app_egress(up).post("/v1/chat/completions", json={"model": "m", "messages": []},
                             headers={"authorization": "Bearer stolen", "x-zelkor-caller": "other-app",
                                      "x-tenant-id": "tenant-b"})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "pong"
    (sent,) = up.requests
    assert str(sent.url) == "http://gw/v1/chat/completions"
    assert sent.headers["authorization"] == "Bearer app-key"
    assert "x-zelkor-caller" not in sent.headers and "x-tenant-id" not in sent.headers


def test_max_tokens_clamp_applies_in_app_mode():
    up = Upstream()
    _app_egress(up, max_tokens=100).post("/v1/chat/completions",
                                         json={"model": "m", "max_tokens": 5000, "messages": []})
    assert json.loads(up.requests[0].content)["max_tokens"] == 100


def test_http_api_relay_without_a_run_keeps_path_query_and_method():
    up = Upstream()
    r = _app_egress(up).get("/api/kube-prod/api/v1/namespaces/default/pods?limit=5",
                            headers={"authorization": "Bearer whatever"})
    assert r.status_code == 200
    (sent,) = up.requests
    assert str(sent.url) == "http://rel-api-kube-prod/api/v1/namespaces/default/pods?limit=5"
    assert sent.method == "GET" and sent.headers["authorization"] == "Bearer app-key"


def test_unknown_api_is_refused_before_upstream():
    up = Upstream()
    assert _app_egress(up).get("/api/other/x").status_code == 404
    assert not up.requests


def test_agent_routes_and_mcp_are_not_served_in_app_mode():
    client = _app_egress(Upstream())
    assert client.post("/run/active/v1/chat/completions", json={}).status_code == 404
    assert client.post("/run/active/mcp", json={}).status_code == 404
    assert client.post("/mcp", json={}).status_code == 404


def test_concurrent_requests_do_not_wait_for_each_other():
    up = Upstream()
    client = _app_egress(up)
    results = []

    def call():
        results.append(client.post("/v1/chat/completions", json={"model": "m", "messages": []}).status_code)

    threads = [threading.Thread(target=call) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert results == [200] * 20


def test_agent_mode_still_refuses_without_a_run():
    config = EgressConfig(llm_upstream="http://gw/v1", mcp_upstream="", consumer_key="ck")
    up = Upstream()
    client = TestClient(Egress(RunSlot(), Tracing(tracer=None), config,
                               http=httpx.AsyncClient(transport=httpx.MockTransport(up))).app())
    assert client.post("/run/active/v1/chat/completions", json={}).status_code == 409
    assert client.post("/v1/chat/completions", json={}).status_code == 404
    assert not up.requests


def test_app_mode_from_env(monkeypatch):
    monkeypatch.setenv("ZELKOR_SIDECAR_MODE", "app")
    monkeypatch.setenv("ZELKOR_APP_ID", "holmes")
    monkeypatch.setenv("ZELKOR_APP_TENANT", "tenant-ops")
    cfg = EgressConfig.from_env()
    assert cfg.app_mode is True and cfg.app_id == "holmes" and cfg.app_tenant == "tenant-ops"
    monkeypatch.setenv("ZELKOR_SIDECAR_MODE", "")
    assert EgressConfig.from_env().app_mode is False


def test_app_mode_health_server_reports_upstream_readiness():
    from zelkor_sidecar.main import app_health

    state = {"ok": True}

    async def ready() -> bool:
        return state["ok"]

    client = TestClient(app_health(ready))
    assert client.get("/health").status_code == 200
    assert client.get("/live").status_code == 200
    assert client.get("/ready").status_code == 200
    state["ok"] = False
    assert client.get("/ready").status_code == 503
    assert client.get("/v1/chat/completions").status_code == 404  # health only, never a proxy


def test_app_mode_needs_no_store_bridge_or_tenant_jwt(monkeypatch):
    from zelkor_sidecar import main

    monkeypatch.setenv("ZELKOR_SIDECAR_MODE", "app")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("ZELKOR_RUNTIME", raising=False)
    assert main.sidecar_mode() == "app"
    monkeypatch.setenv("ZELKOR_SIDECAR_MODE", "")
    assert main.sidecar_mode() == "agent"
