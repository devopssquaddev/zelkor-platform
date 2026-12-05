"""G4a: virtual model -> ordered backends with fallback (Helm render, no cluster)."""
from __future__ import annotations

import json

import pytest

from tests.test_helm_ai_gateway_providers import _docs, _helm, _named

FULL = "zelkor-platform"
PROVIDERS = (
    "--set", "workspace.models.providers.openai.apiKey=sk-test",
    "--set", "workspace.models.providers.anthropic.apiKey=sk-ant-test",
)
NO_INTERCEPT = ("--set", "workspace.policies.nemo.intercept.enabled=false")
TEAM = (
    "--set-json",
    'workspace.models.virtualModels=[{"name":"team-default","models":["gpt-4.1-mini","claude-sonnet-4-5"]}]',
)


def _rule(route: dict, model: str) -> dict:
    for rule in route["spec"]["rules"]:
        for match in rule.get("matches") or []:
            if any(h["name"] == "x-ai-eg-model" and h["value"] == model for h in match["headers"]):
                return rule
    raise AssertionError(f"no rule for {model}")


def _fail(*args: str) -> str:
    return _helm(*args, check=False)


def test_virtual_model_routes_to_ordered_backends_with_real_ids():
    docs = _docs(_helm(*PROVIDERS, *NO_INTERCEPT, *TEAM))
    rule = _rule(_named(docs, "AIGatewayRoute", f"{FULL}-aigateway-route"), "team-default")
    assert rule["backendRefs"] == [
        {"name": f"{FULL}-backend-openai", "modelNameOverride": "gpt-4.1-mini", "priority": 0},
        {"name": f"{FULL}-backend-anthropic", "modelNameOverride": "claude-sonnet-4-5", "priority": 1},
    ]


def test_virtual_rule_precedes_provider_regex():
    """A virtual name that a provider regex also matches must still hit its own rule (same header count)."""
    vm = ("--set-json", 'workspace.models.virtualModels=[{"name":"gpt-team","models":["claude-sonnet-4-5"]}]')
    route = _named(_docs(_helm(*PROVIDERS, *NO_INTERCEPT, *vm)), "AIGatewayRoute", f"{FULL}-aigateway-route")
    values = [m["headers"][0]["value"] for r in route["spec"]["rules"] for m in r.get("matches") or []]
    assert values.index("gpt-team") < next(i for i, v in enumerate(values) if v.startswith("^"))


def test_intercept_sends_virtual_name_to_nemo_and_falls_back_on_nemo_route():
    docs = _docs(_helm(*PROVIDERS, *TEAM))
    agent = _rule(_named(docs, "AIGatewayRoute", f"{FULL}-aigateway-route"), "team-default")
    assert agent["backendRefs"] == [{"name": f"{FULL}-backend-nemo"}]
    nemo_route = _named(docs, "AIGatewayRoute", f"{FULL}-aigateway-nemo-route")
    first = nemo_route["spec"]["rules"][0]
    assert first["matches"][0]["headers"] == [
        {"type": "Exact", "name": "x-zelkor-guardrails-bypass", "value": "1"},
        {"type": "Exact", "name": "x-ai-eg-model", "value": "team-default"},
    ]
    assert [b["priority"] for b in first["backendRefs"]] == [0, 1]


@pytest.mark.parametrize("intercept,route", [((), "aigateway-nemo-route"), (NO_INTERCEPT, "aigateway-route")])
def test_fallback_retry_shares_the_rate_limit_policy(intercept, route):
    btp = _named(_docs(_helm(*PROVIDERS, *intercept, *TEAM)), "BackendTrafficPolicy", f"{FULL}-aigateway-ratelimit")
    assert btp["spec"]["targetRefs"][0]["name"] == f"{FULL}-{route}"
    assert btp["spec"]["rateLimit"]["global"]["rules"][0]["limit"]["requests"] == 50
    retry = btp["spec"]["retry"]
    assert retry["numRetries"] == 1
    assert retry["numAttemptsPerPriority"] == 1
    assert retry["retryOn"]["httpStatusCodes"] == [429, 500, 502, 503, 504]
    assert "retriable-status-codes" in retry["retryOn"]["triggers"]
    assert "perRetry" not in retry


def test_fallback_without_rate_limit_still_renders_the_policy():
    btp = _named(
        _docs(_helm(*PROVIDERS, *TEAM, "--set", "workspace.models.rateLimit.enabled=false",
                    "--set", "workspace.models.fallback.perTryTimeout=45s")),
        "BackendTrafficPolicy", f"{FULL}-aigateway-ratelimit",
    )
    assert "rateLimit" not in btp["spec"]
    assert btp["spec"]["retry"]["perRetry"] == {"timeout": "45s"}


def test_no_virtual_models_means_no_retry():
    btp = _named(_docs(_helm(*PROVIDERS)), "BackendTrafficPolicy", f"{FULL}-aigateway-ratelimit")
    assert "retry" not in btp["spec"]
    single = ("--set-json", 'workspace.models.virtualModels=[{"name":"alias","models":["gpt-4.1-mini"]}]')
    btp = _named(_docs(_helm(*PROVIDERS, *single)), "BackendTrafficPolicy", f"{FULL}-aigateway-ratelimit")
    assert "retry" not in btp["spec"]


def test_virtual_model_can_be_the_default_model():
    docs = _docs(_helm(*PROVIDERS, *TEAM, "--set", "workspace.models.defaultModel=team-default"))
    assert "team-default" in json.dumps(_named(docs, "ConfigMap", f"{FULL}-nemo-config")["data"])


def test_default_model_naming_a_virtual_model_that_a_regex_matches():
    vm = ("--set-json", 'workspace.models.virtualModels=[{"name":"gpt-4-team","models":["claude-sonnet-4-5"]}]')
    docs = _docs(_helm(*PROVIDERS, *NO_INTERCEPT, *vm, "--set", "workspace.models.defaultModel=gpt-4-team"))
    rule = _rule(_named(docs, "AIGatewayRoute", f"{FULL}-aigateway-route"), "gpt-4-team")
    assert rule["backendRefs"][0]["name"] == f"{FULL}-backend-anthropic"


def test_model_without_provider_fails():
    vm = ("--set-json", 'workspace.models.virtualModels=[{"name":"x","models":["gemini-2.0-flash"]}]')
    assert 'model "gemini-2.0-flash" matches no enabled provider' in _fail(*PROVIDERS, *vm)


def test_name_clashing_with_a_catalog_id_fails():
    vm = ("--set-json", 'workspace.models.virtualModels=[{"name":"openai/gpt-4o-mini","models":["gpt-4.1-mini"]}]')
    assert "already a model id" in _fail(*PROVIDERS, *vm)


def test_duplicate_names_fail():
    vm = ("--set-json", 'workspace.models.virtualModels=[{"name":"a","models":["gpt-4.1-mini"]},'
          '{"name":"a","models":["claude-sonnet-4-5"]}]')
    assert "already a model id" in _fail(*PROVIDERS, *vm)


def test_bad_per_try_timeout_fails():
    assert "perTryTimeout" in _fail(*PROVIDERS, *TEAM, "--set", "workspace.models.fallback.perTryTimeout=1h")
