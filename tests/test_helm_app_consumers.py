"""H2 per-app gateway identity: workspace.models.appConsumers adds app-<name> keys (no cluster).

Each key is one more client id in the consumer Secret that every gateway route (AI Gateway /v1,
HTTP-API relays, OTLP relay) already trusts, so the gateway's x-zelkor-caller names the app.
"""
from __future__ import annotations

import base64

import pytest

from tests.test_helm_ai_gateway_providers import _docs, _helm, _named

OLLAMA = ("--set", "workspace.models.providers.ollamaCloud.apiKey=ollama-key")
CONSUMER = "zelkor-platform-ai-gateway-consumer"


def _data(*extra) -> dict:
    secret = _named(_docs(_helm(*OLLAMA, *extra)), "Secret", CONSUMER)
    return {k: base64.b64decode(v).decode() for k, v in secret["data"].items()}


def test_no_app_keys_by_default():
    assert not [k for k in _data() if k.startswith("app-")]


def test_each_app_consumer_gets_its_own_key():
    data = _data("--set", "workspace.models.appConsumers={holmes,report-bot}")
    assert len(data["app-holmes"]) >= 32 and len(data["app-report-bot"]) >= 32
    assert len({data["agents"], data["app-holmes"], data["app-report-bot"]}) == 3


def test_every_gateway_route_trusts_the_consumer_secret():
    docs = _docs(_helm(*OLLAMA, "--set", "workspace.models.appConsumers={holmes}"))
    refs = [ref["name"] for d in docs if d.get("kind") == "SecurityPolicy" and "apiKeyAuth" in d["spec"]
            for ref in d["spec"]["apiKeyAuth"]["credentialRefs"]]
    assert CONSUMER in refs


@pytest.mark.parametrize("name", ["Holmes", "app_1", "-x", "a" * 60])
def test_invalid_app_consumer_names_fail(name):
    out = _helm(*OLLAMA, "--set", f"workspace.models.appConsumers={{{name}}}", check=False)
    assert out.startswith("Error") and "appConsumers" in out, out[:300]


def test_llm_access_log_names_the_calling_consumer():
    """The gateway sets x-zelkor-caller from the key (apiKeyAuth.forwardClientIDHeader, sanitized),
    so the /v1 log can attribute spend to agents vs each app without logging the key."""
    from tests import test_profile_perimeter as perim

    docs = perim._docs(perim._helm("-f", str(perim.LOCAL_PERIMETER), *perim.PROVIDER).stdout)
    ep = perim._named(docs, "EnvoyProxy", "envoy-proxy-config")
    (llm,) = [s["format"]["json"] for s in ep["spec"]["telemetry"]["accessLog"]["settings"]
              if s.get("format", {}).get("json", {}).get("event") == "llm_access"]
    assert llm["caller"] == "%REQ(X-ZELKOR-CALLER)%"
    assert not any("AUTHORIZATION" in str(v).upper() for v in llm.values())
