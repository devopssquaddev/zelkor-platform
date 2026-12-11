"""Envoy dataplane Service keeps its ClusterIP: agent pods without DNS pin it in hostAliases."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_helm_ce4_production import _docs, _helm, _kinds

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "charts" / "zelkor-platform" / "templates" / "gateway" / "envoyproxy.yaml"


ON = ("--set", "gateway.envoyProxy.enabled=true")


def _envoy_service(*extra: str) -> dict:
    proc = _helm(*ON, *extra)
    assert proc.returncode == 0, proc.stderr
    proxies = _kinds(_docs(proc.stdout), "EnvoyProxy")
    assert len(proxies) == 1
    return proxies[0]["spec"]["provider"]["kubernetes"]["envoyService"]


def test_no_cluster_ip_pin_on_fresh_install():
    svc = _envoy_service()
    assert "clusterIP" not in str(svc.get("patch", {}))


def test_explicit_cluster_ip_is_patched_into_the_service():
    svc = _envoy_service("--set", "gateway.envoyProxy.service.clusterIP=10.96.20.30")
    assert svc["patch"]["type"] == "StrategicMerge"
    assert svc["patch"]["value"]["spec"]["clusterIP"] == "10.96.20.30"


def test_cluster_ip_pin_coexists_with_node_ports():
    svc = _envoy_service(
        "--set", "gateway.envoyProxy.service.clusterIP=10.96.20.30",
        "--set", "gateway.envoyProxy.service.type=NodePort",
        "--set", "gateway.envoyProxy.service.nodePorts.http=30080",
    )
    spec = svc["patch"]["value"]["spec"]
    assert spec["clusterIP"] == "10.96.20.30"
    assert spec["ports"] == [{"port": 80, "nodePort": 30080}]


@pytest.mark.parametrize("bad", ["None", "10.96.20", "not-an-ip"])
def test_cluster_ip_must_be_an_address(bad):
    proc = _helm(*ON, "--set", f"gateway.envoyProxy.service.clusterIP={bad}")
    assert proc.returncode != 0


def test_upgrade_reuses_the_live_cluster_ip():
    # helm template has no cluster, so lookup is checked in the source; live proof is the L6 upgrade.
    src = TEMPLATE.read_text()
    assert 'lookup "v1" "Service" "envoy-gateway-system"' in src
