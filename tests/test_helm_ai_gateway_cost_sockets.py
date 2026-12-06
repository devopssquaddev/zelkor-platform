"""G3 CE sockets: extra CEL request costs and extra global rate-limit rules (Helm render, no cluster)."""
from __future__ import annotations

import json

from tests.test_helm_ai_gateway_providers import _docs, _helm, _kinds, _named

FULL = "zelkor-platform"
PROVIDER = ("--set", "workspace.models.providers.openai.apiKey=sk-test")
COST = ("--set-json", 'workspace.models.requestCosts=[{"metadataKey":"llm_cost_micro_usd",'
        '"cel":"uint(double(input_tokens) * 0.5)"}]')
RULE = {
    "clientSelectors": [{"headers": [{"name": "x-zelkor-origin-caller", "type": "Exact", "value": "app-a"}]}],
    "limit": {"requests": 5000000, "unit": "Day"},
    "cost": {"request": {"from": "Number", "number": 0},
             "response": {"from": "Metadata",
                          "metadata": {"namespace": "io.envoy.ai_gateway", "key": "llm_cost_micro_usd"}}},
}
EXTRA = ("--set-json", "workspace.models.rateLimit.extraRules=" + json.dumps([RULE]))


def test_request_cost_lands_on_both_ai_routes_and_in_the_access_log():
    docs = _docs(_helm(*PROVIDER, *COST))
    for name in ("aigateway-route", "aigateway-nemo-route"):
        costs = _named(docs, "AIGatewayRoute", f"{FULL}-{name}")["spec"]["llmRequestCosts"]
        assert costs[-1] == {"metadataKey": "llm_cost_micro_usd", "type": "CEL",
                             "cel": "uint(double(input_tokens) * 0.5)"}
        assert [c["metadataKey"] for c in costs[:3]] == ["llm_input_token", "llm_output_token", "llm_total_token"]
    proxy = _kinds(docs, "EnvoyProxy")[0]
    llm_log = next(log for log in json.loads(json.dumps(proxy))["spec"]["telemetry"]["accessLog"]["settings"]
                   if log.get("format", {}).get("json", {}).get("event") == "llm_access")
    fields = llm_log["format"]["json"]
    assert fields["llm_cost_micro_usd"] == "%DYNAMIC_METADATA(io.envoy.ai_gateway:llm_cost_micro_usd)%"
    assert fields["origin_caller"] == "%REQ(X-ZELKOR-ORIGIN-CALLER)%"


def test_no_request_costs_keeps_the_three_token_entries():
    route = _named(_docs(_helm(*PROVIDER)), "AIGatewayRoute", f"{FULL}-aigateway-route")
    assert len(route["spec"]["llmRequestCosts"]) == 3


def test_bad_request_costs_fail():
    builtin = ("--set-json", 'workspace.models.requestCosts=[{"metadataKey":"llm_total_token","cel":"1"}]')
    assert "already used" in _helm(*PROVIDER, *builtin, check=False)
    no_cel = ("--set-json", 'workspace.models.requestCosts=[{"metadataKey":"x","cel":" "}]')
    assert "needs cel" in _helm(*PROVIDER, *no_cel, check=False)


def test_extra_rules_precede_the_request_cap():
    btp = _named(_docs(_helm(*PROVIDER, *COST, *EXTRA)), "BackendTrafficPolicy", f"{FULL}-aigateway-ratelimit")
    rules = btp["spec"]["rateLimit"]["global"]["rules"]
    assert rules[0] == RULE
    assert rules[1]["shared"] is True and rules[1]["limit"] == {"requests": 50, "unit": "Minute"}


def test_extra_rules_render_without_the_request_cap():
    docs = _docs(_helm(*PROVIDER, *EXTRA, "--set", "workspace.models.rateLimit.enabled=false"))
    btp = _named(docs, "BackendTrafficPolicy", f"{FULL}-aigateway-ratelimit")
    assert btp["spec"]["rateLimit"]["global"]["rules"] == [RULE]
