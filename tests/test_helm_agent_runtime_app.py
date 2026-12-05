"""H1 zelkor-agent chart: runtime app — a plain LLM-calling container, no sidecar (no cluster)."""
from __future__ import annotations

import subprocess

import pytest
import yaml

from tests.test_agent_health_probes import AGENT_CHART

APP = ["--set", "runtime=app", "--set", "app.port=5050", "--set", "image.repository=ghcr.io/acme/app",
       "--set", "platform.releaseName=zelkor-platform"]
FORBIDDEN_ENV = {"DATABASE_URL", "REDIS_URL", "MCP_URL", "LANGFUSE_SECRET_KEY", "LANGFUSE_PUBLIC_KEY",
                 "AUTH_JWKS_PATH", "AUTH_JWKS_URI", "ZELKOR_CONSUMER_KEY"}


def _render(*extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "demo", str(AGENT_CHART), "--namespace", "zelkor", *extra],
                          check=False, capture_output=True, text=True)


def _docs(*extra: str) -> list[dict]:
    r = _render(*APP, *extra)
    assert r.returncode == 0, r.stderr
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def _kind(docs: list[dict], kind: str, suffix: str = "") -> dict:
    (d,) = [d for d in docs if d["kind"] == kind and d["metadata"]["name"].endswith(suffix)]
    return d


def _env(container: dict) -> dict:
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in container.get("env") or []}


def test_app_is_one_hardened_container_without_sidecar_or_datastores():
    dep = _kind(_docs(), "Deployment")
    pod = dep["spec"]["template"]
    spec = pod["spec"]
    assert [c["name"] for c in spec["containers"]] == ["app"]
    assert "initContainers" not in spec
    assert spec["runtimeClassName"] == "gvisor"
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False  # no *_SERVICE_HOST env naming platform datastores
    assert pod["metadata"]["labels"]["zelkor.io/runtime"] == "app"
    assert pod["metadata"]["labels"]["zelkor.io/datastores"] == "none"
    # still an agent workload for platform policies, DNS lockdown, S-tests and the CLI
    assert pod["metadata"]["labels"]["zelkor.io/workload-type"] == "agent"

    (app,) = spec["containers"]
    assert app["image"].startswith("ghcr.io/acme/app:")
    assert app["ports"] == [{"containerPort": 5050, "name": "http"}]
    sc = app["securityContext"]
    assert sc["readOnlyRootFilesystem"] is True and sc["runAsNonRoot"] is True
    assert sc["allowPrivilegeEscalation"] is False and sc["capabilities"]["drop"] == ["ALL"]
    assert app["volumeMounts"] == [{"name": "app-tmp", "mountPath": "/tmp"}]
    assert [v["name"] for v in spec["volumes"]] == ["app-tmp"]


def test_app_env_is_gateway_and_consumer_key_only():
    (app,) = _kind(_docs(), "Deployment")["spec"]["template"]["spec"]["containers"]
    env = _env(app)
    assert env["OPENAI_BASE_URL"] == "http://zelkor-platform-ai-gateway:80/v1"
    assert env["OPENAI_API_KEY"] == {"secretKeyRef": {"name": "zelkor-platform-ai-gateway-consumer", "key": "agents"}}
    assert not FORBIDDEN_ENV & set(env)
    assert "envFrom" not in app


def test_app_explicit_runtime_class_wins():
    spec = _kind(_docs("--set", "runtimeClassName=kata"), "Deployment")["spec"]["template"]["spec"]
    assert spec["runtimeClassName"] == "kata"


def test_service_targets_app_port():
    (port,) = _kind(_docs(), "Service")["spec"]["ports"]
    assert port == {"port": 8000, "targetPort": 5050, "name": "http"}


@pytest.mark.parametrize(("extra", "probe"), [
    ([], {"tcpSocket": {"port": 5050}}),
    (["--set", "app.healthPath=/healthz"], {"httpGet": {"path": "/healthz", "port": 5050}}),
])
def test_probes_follow_app_port(extra, probe):
    (app,) = _kind(_docs(*extra), "Deployment")["spec"]["template"]["spec"]["containers"]
    for name in ("startupProbe", "livenessProbe", "readinessProbe"):
        assert {k: v for k, v in app[name].items() if k in ("tcpSocket", "httpGet")} == probe


def test_http_apis_are_gateway_relays_called_with_the_consumer_key():
    (app,) = _kind(_docs("--set", "platform.httpApis={kube-prod,prom}"), "Deployment")["spec"]["template"]["spec"]["containers"]
    env = _env(app)
    assert env["ZELKOR_API_KUBE_PROD_URL"] == "http://zelkor-platform-api-kube-prod"
    assert env["ZELKOR_API_PROM_URL"] == "http://zelkor-platform-api-prom"


def test_otlp_goes_through_the_platform_relay():
    (app,) = _kind(_docs("--set", "platform.otlp=true"), "Deployment")["spec"]["template"]["spec"]["containers"]
    env = _env(app)
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://zelkor-platform-otlp"
    assert env["OTEL_EXPORTER_OTLP_HEADERS"] == "authorization=Bearer $(OPENAI_API_KEY)"


def test_egress_allows_gateway_only_and_ingress_hits_app_port():
    docs = _docs("--set", "security.networkPolicies.enabled=true", "--set", "security.dnsLockdown.enabled=false")
    egress = _kind(docs, "NetworkPolicy", "-egress")["spec"]["egress"]
    ports = {p["port"] for rule in egress for p in rule["ports"]}
    assert 3000 not in ports and 5432 not in ports and 6379 not in ports  # no Langfuse, no datastores
    peers = [peer for rule in egress for peer in rule["to"]]
    assert any((p.get("podSelector") or {}).get("matchLabels", {}).get("app.kubernetes.io/component") == "ai-gateway"
               for p in peers)
    ingress = _kind(docs, "NetworkPolicy", "-ingress")["spec"]["ingress"]
    assert [p["port"] for p in ingress[0]["ports"]] == [5050]


def test_no_route_by_default_even_with_shared_route_host():
    docs = _docs("--set", "sharedRoute.host=agents.example.com")
    assert not [d for d in docs if d["kind"] in ("HTTPRoute", "BackendTrafficPolicy")]


def test_opt_in_route_is_whole_host():
    route = _kind(_docs("--set", "app.httpRoute.hostname=app.example.com"), "HTTPRoute")
    assert route["spec"]["hostnames"] == ["app.example.com"]
    assert route["spec"]["parentRefs"][0]["name"] == "zelkor-platform-gateway"
    (rule,) = route["spec"]["rules"]
    assert rule["matches"] == [{"path": {"type": "PathPrefix", "value": "/"}}]


def test_app_needs_no_graph_id_or_tenant_auth():
    # APP sets neither graphId nor auth.*; aegra/sidecar runtimes would fail without them.
    assert _kind(_docs(), "Deployment")


@pytest.mark.parametrize(("extra", "message"), [
    (["--set", "runtime=app"], "app.port"),
    (["--set", "runtime=app", "--set", "app.port=80"], "image.repository"),
    (["--set", "runtime=app", "--set", "app.port=80", "--set", "image.repository=x/y"], "platform.releaseName"),
    ([*APP, "--set", "sidecar.stateless=true"], "sidecar.stateless"),
])
def test_invalid_app_shapes_fail_at_render(extra, message):
    r = _render(*extra)
    assert r.returncode != 0
    assert message in r.stderr, r.stderr


# --- H2: app.identity.sidecar ------------------------------------------------------------------

IDENTITY = ["--set", "app.identity.sidecar=true"]


def _containers(*extra):
    spec = _kind(_docs(*IDENTITY, *extra), "Deployment")["spec"]["template"]["spec"]
    return spec, {c["name"]: c for c in spec["containers"]}


def test_identity_adds_the_app_mode_sidecar_holding_the_per_app_key():
    spec, cs = _containers()
    assert list(cs) == ["sidecar", "app"]
    assert "initContainers" not in spec
    s_env = _env(cs["sidecar"])
    assert s_env["ZELKOR_SIDECAR_MODE"] == "app"
    assert s_env["ZELKOR_SIDECAR_PORT"] == "8002"
    assert s_env["ZELKOR_APP_ID"] == "demo"  # consumer defaults to the release name
    assert s_env["ZELKOR_LLM_UPSTREAM"] == "http://zelkor-platform-ai-gateway:80/v1"
    assert s_env["ZELKOR_CONSUMER_KEY"] == {"secretKeyRef": {"name": "zelkor-platform-ai-gateway-consumer",
                                                             "key": "app-demo"}}
    assert "DATABASE_URL" not in s_env and "ZELKOR_MCP_UPSTREAM" not in s_env
    assert cs["sidecar"]["readinessProbe"]["httpGet"] == {"path": "/ready", "port": 8002}
    assert not [p for p in cs["sidecar"].get("ports") or [] if p["containerPort"] == int(5050)]


def test_identity_app_holds_no_key_and_points_at_loopback():
    _, cs = _containers("--set", "platform.httpApis={kube-prod}")
    a_env = _env(cs["app"])
    assert a_env["OPENAI_BASE_URL"] == "http://127.0.0.1:8001/v1"
    assert a_env["OPENAI_API_KEY"] == "via-sidecar"
    assert a_env["ZELKOR_API_KUBE_PROD_URL"] == "http://127.0.0.1:8001/api/kube-prod"
    assert not any(isinstance(v, dict) for v in a_env.values())  # no secretKeyRef in the app
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in a_env


def test_identity_relays_and_clamp_reach_the_sidecar():
    _, cs = _containers("--set", "platform.httpApis={kube-prod}", "--set", "app.identity.maxTokens=2000",
                        "--set", "app.identity.consumer=holmes", "--set", "app.identity.tenant=ops")
    s_env = _env(cs["sidecar"])
    assert s_env["ZELKOR_API_UPSTREAMS"] == "kube-prod=http://zelkor-platform-api-kube-prod"
    assert s_env["ZELKOR_MAX_TOKENS"] == "2000"
    assert s_env["ZELKOR_APP_ID"] == "holmes" and s_env["ZELKOR_APP_TENANT"] == "ops"
    assert s_env["ZELKOR_CONSUMER_KEY"]["secretKeyRef"]["key"] == "app-holmes"


def test_identity_sidecar_exports_through_the_otlp_relay_with_its_own_key():
    _, cs = _containers("--set", "platform.otlp=true")
    s_env = _env(cs["sidecar"])
    assert s_env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://zelkor-platform-otlp"
    assert s_env["OTEL_EXPORTER_OTLP_HEADERS"] == "authorization=Bearer $(ZELKOR_CONSUMER_KEY)"


@pytest.mark.parametrize("port", ["8001", "8002"])
def test_identity_app_port_must_not_clash_with_the_sidecar(port):
    r = _render(*APP, *IDENTITY, "--set", f"app.port={port}")
    assert r.returncode != 0 and "app.port" in r.stderr, r.stderr


def test_identity_off_keeps_the_h1_shape():
    spec = _kind(_docs("--set", "app.identity.sidecar=false"), "Deployment")["spec"]["template"]["spec"]
    assert [c["name"] for c in spec["containers"]] == ["app"]
