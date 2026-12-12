"""Render the HolmesGPT overlay (agent chart) and its platform overlay (CE chart)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parents[2]
AGENT_CHART = ROOT / "charts" / "zelkor-agent"
PLATFORM_CHART = ROOT / "charts" / "zelkor-platform"
PLATFORM_REQUIRED = [
    "postgresql.auth.password=t", "clickhouse.auth.password=t", "seaweedfs.auth.accessKey=t",
    "seaweedfs.auth.secretKey=t", "platform.telemetry.langfuse.nextauthSecret=t",
    "platform.telemetry.langfuse.salt=test-salt-1234567890",
    "platform.telemetry.langfuse.encryptionKey=" + "0123456789abcdef" * 4,
    "platform.telemetry.langfuse.nextauthUrl=https://langfuse.example.com",
    "gateway.hosts.aiGateway=ai-gateway.example.com", "platform.tenants.jwt.issuer=https://issuer.example",
    "platform.tenants.jwt.audiences[0]=zelkor",
    "platform.tenants.jwt.remoteJwksUri=https://issuer.example/.well-known/jwks.json",
    "platform.tenants.jwt.jwksEgressCIDRs[0]=203.0.113.0/24",
    "gateway.envoyProxy.enabled=true", "workspace.models.providers.openai.apiKey=sk-test",
]


def _helm(chart: Path, release: str, *args: str) -> list[dict]:
    try:
        res = subprocess.run(["helm", "template", release, str(chart), *args], capture_output=True, text=True,
                             check=False)
    except FileNotFoundError:
        pytest.skip("helm not installed")
    if res.returncode != 0:
        pytest.fail(res.stderr or res.stdout)
    return [d for d in yaml.safe_load_all(res.stdout) if d]


def _agent(*extra: str) -> dict:
    docs = _helm(AGENT_CHART, "holmesgpt", "-f", str(HERE / "values.yaml"), "--set", "platform.releaseName=zp",
                 "--set", "sharedRoute.host=agents.example.com", "--set", "auth.issuer=https://issuer.example",
                 "--set", "auth.audiences[0]=zelkor", *extra)
    return next(d for d in docs if d["kind"] == "Deployment")


def _env(dep: dict) -> dict:
    c = dep["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value") for e in c["env"]}


def test_agent_runs_on_gvisor_with_no_cluster_credential():
    dep = _agent("--set", "platform.httpApis[0]=kube-local")  # zelkor deploy fills it from the platform
    spec = dep["spec"]["template"]["spec"]
    assert spec["runtimeClassName"] == "gvisor"
    assert spec["automountServiceAccountToken"] is False  # no Kubernetes token either: reads go through the relay
    env = _env(dep)
    assert env["ZELKOR_API_KUBE_LOCAL_URL"] == "http://zp-api-kube-local"  # A8/F3: set by the agent chart
    assert env["ZELKOR_GRAPH_ID"] == "holmesgpt"
    assert not any("KUBE" in k and k not in ("HOLMES_KUBE_APIS", "ZELKOR_API_KUBE_LOCAL_URL") for k in env)


def test_local_overlay_names_the_relay_and_the_gated_backend():
    env = _env(_agent("-f", str(HERE / "values-local.yaml")))
    assert (env["HOLMES_KUBE_APIS"], env["HOLMES_WRITE_BACKEND"], env["HOLMES_MODEL"]) == (
        "kube-local", "k8s", "holmes-default")


def test_platform_overlay_relay_is_read_only():
    sets = [a for s in PLATFORM_REQUIRED for a in ("--set", s)]
    docs = _helm(PLATFORM_CHART, "zp", "-f", str(HERE / "platform" / "platform-values.yaml"), *sets)
    route = next(d for d in docs if d["kind"] == "HTTPRoute" and d["metadata"]["name"].endswith("-api-kube-local"))
    assert route["metadata"]["name"] == "zp-zelkor-platform-api-kube-local"
    policy = next(d for d in docs if d["kind"] == "SecurityPolicy" and d["metadata"]["name"].endswith("-api-kube-local"))
    rules = yaml.safe_dump(policy["spec"])
    assert "secrets" in rules and "portforward" in rules and "GET" in rules
    assert "holmes-default" in yaml.safe_dump(docs)
