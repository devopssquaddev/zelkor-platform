"""zelkor CLI — one packager for every agent."""
from __future__ import annotations

import argparse
import base64
import dataclasses
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse, urlunparse

import yaml

from zelkor import __version__
from zelkor.detect import (
    DetectError,
    agent_deployment_name,
    customer_dockerfile,
    deploy_first_langgraph,
    detect,
    helm_release_name,
    mcp_servers_from_tools,
    should_attach_as_default,
)
from zelkor.envfile import Env, add_env, list_envs, load_store, remove_env, resolve_env
from zelkor.extra_backends import format_missing_extras_error, missing_extra_registrations
from zelkor.token_cmd import cmd_token_jwks, cmd_token_mint
from zelkor.verify_cmd import cmd_verify
from zelkor.hosts_check import check_agent_hosts

PAID = frozenset({"login", "license", "whoami", "team", "budget", "audit"})
UPGRADE = "This command requires Zelkor Pro or Enterprise. Community Edition does not apply it."
PERIMETER = "perimeter"  # platform profile with no Aegra / datastores: agents run behind a stateless sidecar
PERIMETER_NO_AEGRA = (
    "This platform runs profile=perimeter: it has no Aegra agent runtime and no database, so the "
    "agent runs behind the stateless sidecar. That needs a deploy-first project (agent.json + "
    "AGENTS.md) or your own Dockerfile serving A2A. LangGraph projects need profile=full."
)

logger = logging.getLogger("zelkor-cli")

RunFn = Callable[..., subprocess.CompletedProcess]


@dataclass
class PlatformInfo:
    release: str = ""
    chart_version: str = ""
    database_url: str = ""
    openai_base_url: str = ""
    mcp_url: str = ""
    redis_url: str = ""
    agents_host: str = ""
    gateway_name: str = ""
    gateway_namespace: str = ""
    jwt_issuer: str = ""
    jwt_audiences: list[str] = field(default_factory=list)
    jwt_jwks_configmap: str = ""
    jwt_jwks_uri: str = ""
    jwt_org_mappings: dict[str, Any] = field(default_factory=dict)
    jwt_tenant_claims: list[str] = field(default_factory=lambda: ["tenant_id", "org_id", "sub"])
    default_llm_model: str = ""
    langfuse_base_url: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    otel_targets: str = ""
    agent_route_names: list[str] = field(default_factory=list)  # every namespace
    image_pull_secrets: list[dict[str, str]] = field(default_factory=list)
    helm_values: dict[str, Any] = field(default_factory=dict)
    umbrella: bool = False  # Zelkor Pro release: CE is its zelkor-platform subchart
    profile: str = ""  # platform `profile` value: "" / "full" / "perimeter"
    aegra_present: bool = False  # Aegra host (and its catch-all agents route) exists
    mcp_service: str = ""  # contract MCP_SERVICE (host:port of the MCP gateway)
    network_policies_enabled: bool = False
    gateway_host_cidrs: list[str] = field(default_factory=list)
    http_apis: list[str] = field(default_factory=list)  # CE-15a-4 relays {release}-api-{name}
    agent_hosts_configmap: str = ""  # CE-21 contract AGENT_HOSTS_CONFIGMAP (empty: platform predates it)
    host_aliases: list[dict[str, Any]] = field(default_factory=list)  # CE-21 [{ip, hostnames}]


def find_chart(start: Path, chart_name: str, explicit: str = "", env_key: str = "") -> Path:
    if explicit:
        path = Path(explicit)
        if (path / "Chart.yaml").is_file():
            return path
        raise FileNotFoundError(f"chart not found: {explicit}")
    env_val = os.getenv(env_key, "").strip() if env_key else ""
    if env_val:
        path = Path(env_val)
        if (path / "Chart.yaml").is_file():
            return path
        raise FileNotFoundError(f"{env_key} is not a chart: {env_val}")
    cur = start.resolve()
    for parent in [cur, *cur.parents]:
        cand = parent / "charts" / chart_name
        if (cand / "Chart.yaml").is_file():
            return cand
    raise FileNotFoundError(f"charts/{chart_name} not found from {start}")


KUBE_REQUEST_TIMEOUT = os.getenv("ZELKOR_KUBE_TIMEOUT", "30s").strip() or "30s"
KUBE_RUN_TIMEOUT_SEC = float(os.getenv("ZELKOR_KUBE_RUN_TIMEOUT_SEC", "45"))
HELM_UPGRADE_TIMEOUT_SEC = float(os.getenv("ZELKOR_HELM_UPGRADE_TIMEOUT_SEC", "180"))


def _argv_for_log(argv: list[str]) -> str:
    text = " ".join(argv)
    return text if len(text) <= 240 else text[:237] + "..."


def _flush_logs() -> None:
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except ValueError:
            pass
    for handler in logger.handlers:
        try:
            handler.flush()
        except ValueError:
            pass
    try:
        sys.stderr.flush()
    except Exception:
        pass


def _stream_child(argv: list[str]) -> bool:
    return bool(argv) and argv[0] in {"docker", "kind"}


def _run(
    argv: list[str],
    *,
    runner: Optional[RunFn] = None,
    check: bool = True,
    capture: bool = True,
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess:
    if _stream_child(argv):
        capture = False
    line = _argv_for_log(argv)
    if capture:
        logger.debug("run %s", line)
    else:
        logger.info("run %s", line)
        _flush_logs()
    fn = runner or subprocess.run
    kw: dict[str, Any] = {"text": True, "check": False}
    if timeout is not None:
        kw["timeout"] = timeout
    if capture:
        kw["capture_output"] = True
    else:
        kw["stdout"] = sys.stderr
        kw["stderr"] = sys.stderr
    started = time.monotonic()
    try:
        res = fn(argv, **kw)
    except TypeError:
        res = fn(argv, capture_output=capture, text=True, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{' '.join(argv)} timed out after {timeout}s") from exc
    elapsed = time.monotonic() - started
    if not capture:
        logger.info("done %s elapsed=%.1fs rc=%s", argv[0] if argv else "cmd", elapsed, res.returncode)
        _flush_logs()
    if check and res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"{' '.join(argv)} failed: {err}")
    return res


def kube_argv(env: Env, *args: str) -> list[str]:
    cmd = ["kubectl", "--request-timeout", KUBE_REQUEST_TIMEOUT, "--context", env.kube_context, "-n", env.namespace]
    if env.kubeconfig:
        cmd[1:1] = ["--kubeconfig", env.kubeconfig]
    cmd.extend(args)
    return cmd


def helm_argv(env: Env, *args: str) -> list[str]:
    cmd = ["helm", "--kube-context", env.kube_context, "-n", env.namespace]
    if env.kubeconfig:
        cmd[1:1] = ["--kubeconfig", env.kubeconfig]
    cmd.extend(args)
    return cmd


def _container_env(deploy: dict[str, Any]) -> dict[str, str]:
    spec = (((deploy.get("spec") or {}).get("template") or {}).get("spec") or {})
    containers = spec.get("containers") or []
    if not containers:
        return {}
    out: dict[str, str] = {}
    for item in containers[0].get("env") or []:
        name = item.get("name")
        if name and "value" in item:
            out[str(name)] = str(item.get("value") or "")
    return out


def kind_node_cidrs(env: Env, *, runner: Optional[RunFn] = None) -> list[str]:
    """Kind only: /32 sources of a hostNetwork Envoy (agent ingress NetworkPolicy).

    Per node: its InternalIP, and the first host of its podCIDR (kindnet routes host to
    local-pod traffic with that source address).
    """
    out = _run(
        kube_argv(env, "get", "nodes", "-o",
                  "jsonpath={range .items[*]}{.status.addresses[?(@.type=='InternalIP')].address}"
                  " {.spec.podCIDR}{'\\n'}{end}"),
        runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    cidrs = set()
    for line in (getattr(out, "stdout", "") or "").splitlines():
        for token in line.split():
            try:
                if "/" in token:
                    net = ipaddress.ip_network(token, strict=False)
                    if net.version == 4 and net.num_addresses > 2:
                        cidrs.add(f"{net.network_address + 1}/32")
                else:
                    addr = ipaddress.ip_address(token)
                    if addr.version == 4:
                        cidrs.add(f"{addr}/32")
            except ValueError:
                continue
    return sorted(cidrs)


def envoy_host_network(env: Env, gateway_namespace: str, *, runner: Optional[RunFn] = None) -> bool:
    """True when the platform's Envoy dataplane pods run hostNetwork (legacy kind clusters)."""
    out = _run(
        kube_argv(env, "get", "pods", "-A", "-l",
                  f"gateway.envoyproxy.io/owning-gateway-namespace={gateway_namespace}",
                  "-o", "jsonpath={.items[*].spec.hostNetwork}"),
        runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    return "true" in (getattr(out, "stdout", "") or "").split()


def _np_values(info: "PlatformInfo") -> dict[str, Any]:
    np: dict[str, Any] = {"enabled": info.network_policies_enabled}
    if info.gateway_host_cidrs:
        np["hostNetworkGatewayCIDRs"] = list(info.gateway_host_cidrs)
    return {"networkPolicies": np}


def discover_platform(env: Env, runner: Optional[RunFn] = None) -> PlatformInfo:
    logger.info(
        "discover platform env=%s context=%s namespace=%s",
        env.name,
        env.kube_context,
        env.namespace,
    )
    info = PlatformInfo()
    logger.info("helm list")
    listed = _run(
        helm_argv(env, "list", "-o", "json"),
        runner=runner,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    releases = json.loads(listed.stdout or "[]")
    umbrella = False
    for rel in releases:
        chart = str(rel.get("chart") or "")
        # Zelkor Pro: one release, CE as its zelkor-platform subchart (same object names).
        if chart.startswith("zelkor-platform") or chart.startswith("zelkor-pro-"):
            info.release = str(rel.get("name") or "")
            info.chart_version = chart.split("-")[-1] if "-" in chart else chart
            umbrella = chart.startswith("zelkor-pro-")
            break
    info.umbrella = umbrella
    if not info.release:
        raise RuntimeError("zelkor-platform Helm release not found in this env")
    logger.info("found platform release=%s chart=%s", info.release, info.chart_version)
    logger.info("helm get values %s", info.release)
    values_raw = _run(
        helm_argv(env, "get", "values", info.release, "-o", "yaml"),
        runner=runner,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    values = yaml.safe_load(values_raw.stdout or "") or {}
    if umbrella and isinstance(values, dict):
        values = {**(values.get("zelkor-platform") or {}), "global": values.get("global") or {}}
    if isinstance(values, dict):
        info.helm_values = values
    info.image_pull_secrets = list((values.get("global") or {}).get("imagePullSecrets") or [])
    info.gateway_namespace = env.namespace
    # The platform's discovery contract (ADR 04 v2.1) is the source for both profiles: effective
    # values, and a key only when its component exists. Helm user values / Aegra env below are
    # fallbacks for platforms older than 2.5, which publish no such keys.
    contract = _configmap_data(env, CONTRACT_CONFIGMAP, runner=runner)
    tools = ((values.get("workspace") or {}).get("tools") or {}) if isinstance(values, dict) else {}
    info.http_apis = [str(a.get("name")) for a in (tools.get("httpApis") or [])
                      if isinstance(a, dict) and a.get("name")]
    if contract.get("PROFILE"):
        info.profile = contract["PROFILE"].strip().lower()
        info.http_apis = [n.strip() for n in contract.get("HTTP_APIS", "").split(",") if n.strip()]
        info.agent_hosts_configmap = contract.get("AGENT_HOSTS_CONFIGMAP", "")
        info.aegra_present = bool(contract.get("AEGRA_FRONTDOOR_SERVICE"))
        info.mcp_service = contract.get("MCP_SERVICE", "")
        info.agents_host = contract.get("AGENTS_HOST", "")
        info.network_policies_enabled = contract.get("NETWORK_POLICIES") == "true"
        info.gateway_name = contract.get("GATEWAY_NAME", "")
        info.gateway_namespace = contract.get("GATEWAY_NAMESPACE") or env.namespace
        jwt_cm = contract.get("TENANT_JWT_CONFIGMAP", "")
        if jwt_cm:
            _jwt_from_env_map(info, _configmap_data(env, jwt_cm, runner=runner))
            info.jwt_jwks_configmap = contract.get("TENANT_JWKS_CONFIGMAP", "")
    else:
        hosts = ((values.get("gateway") or {}).get("hosts") or {})
        info.agents_host = str(hosts.get("agents") or hosts.get("aegra") or "")
        info.profile = str(values.get("profile") or "").strip().lower()
        # Effective, not user-set: profile=perimeter forces NetworkPolicies on at render time.
        info.network_policies_enabled = info.profile == PERIMETER or bool(
            ((values.get("security") or {}).get("networkPolicies") or {}).get("enabled")
        )
    # Only a hostNetwork Envoy reaches agent pods from node addresses; a NodePort Envoy (current
    # kind-config) is a normal pod the namespace selectors already match.
    if (info.network_policies_enabled and _is_kind(env)
            and envoy_host_network(env, info.gateway_namespace or env.namespace, runner=runner)):
        info.gateway_host_cidrs = kind_node_cidrs(env, runner=runner)
    logger.info("agents host=%s", info.agents_host or "(empty)")
    logger.info("get aegra deployment")
    deploys = _run(
        kube_argv(env, "get", "deploy", "-l", "app.kubernetes.io/component=aegra", "-o", "json"),
        runner=runner,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    items = (json.loads(deploys.stdout or "{}") or {}).get("items") or []
    for dep in items:
        labels = (dep.get("metadata") or {}).get("labels") or {}
        if labels.get("zelkor.io/workload-type") == "agent":
            continue
        info.aegra_present = True
        env_map = _container_env(dep)
        info.database_url = env_map.get("DATABASE_URL", "")
        info.openai_base_url = env_map.get("OPENAI_BASE_URL", "")
        info.mcp_url = env_map.get("MCP_URL", "")
        info.redis_url = env_map.get("REDIS_URL", "")
        if not info.jwt_issuer:  # pre-2.5 platform: no contract JWT keys
            _jwt_from_env_map(info, env_map)
        info.default_llm_model = default_llm_model_from(env_map, values)
        info.langfuse_base_url = env_map.get("LANGFUSE_BASE_URL", "")
        info.langfuse_public_key = env_map.get("LANGFUSE_PUBLIC_KEY", "")
        info.langfuse_secret_key = env_map.get("LANGFUSE_SECRET_KEY", "")
        info.otel_targets = env_map.get("OTEL_TARGETS", "")
        name = (dep.get("metadata") or {}).get("name") or ""
        if name and not info.gateway_name:
            info.gateway_name = f"{str(name).rsplit('-aegra', 1)[0]}-gateway"
        break
    logger.info("get httproutes")
    # -A: agents deployed with --agent-namespace register routes outside the platform namespace.
    # Namespace-scoped RBAC cannot list across namespaces: fall back to the platform namespace.
    routes = _run(kube_argv(env, "get", "httproute", "-A", "-o", "json"),
                  runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC)
    if routes.returncode != 0:
        logger.warning("cannot list HTTPRoutes in all namespaces; using namespace %s", env.namespace)
        routes = _run(kube_argv(env, "get", "httproute", "-o", "json"),
                      runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC)
    agent_routes: list[tuple[str, str, list[dict[str, Any]]]] = []
    if routes.returncode == 0:
        for route in (json.loads(routes.stdout or "{}") or {}).get("items") or []:
            labels = (route.get("metadata") or {}).get("labels") or {}
            rname = str((route.get("metadata") or {}).get("name") or "")
            rns = str((route.get("metadata") or {}).get("namespace") or env.namespace)
            refs = (route.get("spec") or {}).get("parentRefs") or []
            if labels.get("zelkor.io/workload-type") == "agent" or rname.endswith("-zelkor-agent-route"):
                agent_routes.append((rname, rns, refs))
            if not info.gateway_name and rns == env.namespace and refs:
                info.gateway_name = str(refs[0].get("name") or "")
                info.gateway_namespace = str(refs[0].get("namespace") or env.namespace)
    # Pre-2.5 perimeter platform: no contract and no Aegra, so the tenant-JWT contract
    # only exists in the platform's Helm values (Finding A).
    if not info.jwt_issuer:
        jwt = (((values.get("platform") or {}).get("tenants") or {}).get("jwt") or {})
        info.jwt_issuer = str(jwt.get("issuer") or "")
        auds = jwt.get("audiences") or []
        info.jwt_audiences = [str(a) for a in auds] if isinstance(auds, list) else []
        claims = jwt.get("tenantClaims") or []
        if isinstance(claims, list) and claims:
            info.jwt_tenant_claims = [str(c) for c in claims]
        info.jwt_jwks_uri = str(jwt.get("remoteJwksUri") or "").strip()
        info.jwt_jwks_configmap = str(jwt.get("jwksConfigMap") or "").strip()
    if not info.jwt_jwks_uri and not info.jwt_jwks_configmap:
        info.jwt_jwks_configmap = f"{info.release}-tenant-jwks"
    if not info.gateway_name:
        info.gateway_name = f"{info.release}-gateway"
    # Only routes on this platform's Gateway: another platform's agents do not hold this agents host.
    gw_ns = info.gateway_namespace or env.namespace
    info.agent_route_names = [
        rname for rname, rns, refs in agent_routes
        if any(str(r.get("name") or "") == info.gateway_name and str(r.get("namespace") or rns) == gw_ns
               for r in refs)
    ]
    cluster_gw = in_cluster_openai_base_url(env, runner=runner)
    if cluster_gw:
        info.openai_base_url = cluster_gw
    if not info.default_llm_model:
        info.default_llm_model = default_llm_model_from({}, values)
    logger.info(
        "discover done release=%s gateway=%s model=%s",
        info.release,
        info.gateway_name or "(none)",
        info.default_llm_model or "(none)",
    )
    return info


def in_cluster_openai_base_url(env: Env, runner: Optional[RunFn] = None) -> str:
    """Use *-ai-gateway Service DNS so Host matches AIGatewayRoute (not Envoy data-plane FQDN)."""
    svcs = _run(
        kube_argv(env, "get", "svc", "-l", "app.kubernetes.io/component=ai-gateway", "-o", "json"),
        runner=runner,
        check=False,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    if svcs.returncode != 0:
        return ""
    for svc in (json.loads(svcs.stdout or "{}") or {}).get("items") or []:
        sname = str((svc.get("metadata") or {}).get("name") or "")
        if not sname.endswith("-ai-gateway"):
            continue
        ports = (svc.get("spec") or {}).get("ports") or []
        port = ports[0].get("port") if ports else 80
        return f"http://{sname}:{port}/v1"
    return ""


def default_llm_model_from(env_map: dict[str, str], values: dict[str, Any]) -> str:
    direct = (env_map.get("DEFAULT_LLM_MODEL") or "").strip()
    if direct:
        return direct
    nemo = str(((values.get("guardrails") or {}).get("nemo") or {}).get("model") or "").strip()
    if nemo:
        return nemo
    gateway_default = str((values.get("aiGateway") or {}).get("defaultModel") or "").strip()
    if gateway_default:
        return gateway_default
    workspace_default = str(
        (((values.get("workspace") or {}).get("models") or {}).get("defaultModel") or "")
    ).strip()
    if workspace_default:
        return workspace_default
    models = (((values.get("langfuse") or {}).get("surfaces") or {}).get("llmConnection") or {}).get("models") or []
    if isinstance(models, list) and models:
        return str(models[0] or "").strip()
    return ""


def _truthy(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def auth_values(info: PlatformInfo) -> dict[str, Any]:
    """Copy live platform JWT contract onto the worker. Do not invent secrets."""
    out: dict[str, Any] = {
        "issuer": info.jwt_issuer,
        "audiences": info.jwt_audiences,
        "tenantClaims": info.jwt_tenant_claims,
    }
    if info.jwt_jwks_uri:
        out["jwksUri"] = info.jwt_jwks_uri  # remote JWKS: there is no JWKS ConfigMap to mount
    else:
        out["jwksConfigMap"] = info.jwt_jwks_configmap
    if info.jwt_org_mappings:
        out["orgMappings"] = info.jwt_org_mappings
    return out


CONTRACT_CONFIGMAP = "zelkor-platform-contract"


def _configmap_data(env: Env, name: str, *, runner: Optional[RunFn] = None) -> dict[str, str]:
    """A ConfigMap's data in the platform namespace, or {} when it is absent."""
    res = _run(kube_argv(env, "get", "configmap", name, "-o", "json"),
               runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC)
    if res.returncode != 0:
        return {}
    try:
        data = (json.loads(res.stdout or "{}") or {}).get("data") or {}
    except json.JSONDecodeError:
        return {}
    return {str(k): str(v) for k, v in data.items()}


def _json_or_csv(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _jwt_from_env_map(info: PlatformInfo, env_map: dict[str, str]) -> None:
    """The AUTH_* tenant-JWT keys, as published in {release}-tenant-jwt and on Aegra's env."""
    info.jwt_issuer = env_map.get("AUTH_JWT_ISSUER", "")
    info.jwt_audiences = _json_or_csv(env_map.get("AUTH_JWT_AUDIENCES", ""))
    claims = _json_or_csv(env_map.get("AUTH_TENANT_CLAIMS", ""))
    if claims:
        info.jwt_tenant_claims = claims
    info.jwt_jwks_uri = env_map.get("AUTH_JWKS_URI", "").strip()
    try:
        mappings = json.loads(env_map.get("TENANT_ORG_MAPPINGS") or "{}")
    except json.JSONDecodeError:
        mappings = {}
    info.jwt_org_mappings = mappings if isinstance(mappings, dict) else {}


RUNTIMES = ("aegra", "a2a", "opencode", "app")
APP_FLAG_REFUSALS = (
    ("tool_prefixes", "--tools"), ("all_tools", "--all-tools"), ("max_tokens", "--max-tokens"),
    ("run_timeout", "--timeout"), ("egress_only", "--egress-only"),
)
A2A_FRAMEWORKS = ("pydantic-ai", "crewai")


def _sidecar_shape(runtime: str, shape: Any, root: Path, *, refusal: str = "") -> Any:
    """A non-Aegra runtime runs behind the sidecar: deploy-first project (or own A2A Dockerfile)."""
    byo = runtime == "a2a" and (root / "Dockerfile").is_file()
    if shape.kind != "deploy-first" and not byo:
        raise RuntimeError(refusal or (
            f"--runtime {runtime} needs a deploy-first project (agent.json + AGENTS.md)"
            + (" or your own Dockerfile serving A2A" if runtime == "a2a" else "")
        ))
    # The sidecar enforces the tool scope for every non-Aegra runtime.
    return dataclasses.replace(shape, mcp_inject=True)


def _apply_stateless_wrap(overlay: dict[str, Any], info: PlatformInfo) -> None:
    """Stateless (no-DB) sidecar wrap with pod egress locked to the gateway.

    Used on profile=perimeter (derived) and by an explicit --egress-only on a full platform.
    """
    if not info.jwt_issuer:
        raise RuntimeError(
            "the stateless sidecar needs the platform tenant-JWT contract, but none was found. "
            "Set platform.tenants.jwt.{issuer,audiences} on the platform release "
            "(the lab overlay profiles/values-local-perimeter.yaml already does)."
        )
    overlay.setdefault("sidecar", {})["stateless"] = True
    platform = overlay.setdefault("platform", {})
    platform["databaseUrl"] = ""
    platform["valkeyUrl"] = ""
    overlay.setdefault("security", {}).setdefault("networkPolicies", {})["enabled"] = True
    # CE-15a-3: Langfuse is off in perimeter. When the platform has a BYO OTLP collector it
    # renders an OTLP relay on the gateway (needs the AI gateway's consumer key); the sidecar
    # exports there, so the pod's egress stays gateway + DNS and the collector stays private.
    if platform_otlp_relay(info):
        platform["otlp"] = True


def platform_otlp_relay(info: PlatformInfo) -> bool:
    """True when the platform renders the OTLP relay on the gateway (BYO OTLP endpoint + AI gateway)."""
    hv = info.helm_values
    otlp = (((hv.get("platform") or {}).get("telemetry") or {}).get("otlp") or {})
    ai_gateway_on = (hv.get("aiGateway") or {}).get("enabled", True) is not False
    return bool(str(otlp.get("endpoint") or "").strip()) and ai_gateway_on


HOST_MAP_WAIT_SEC = float(os.getenv("ZELKOR_HOST_MAP_WAIT_SEC", "120"))


def host_aliases_from_map(data: dict[str, str]) -> list[dict[str, Any]]:
    """CE-21 host map (hostname -> IP) as pod hostAliases, one entry per IP, stable order."""
    by_ip: dict[str, list[str]] = {}
    for host, ip in data.items():
        if host and ip:
            by_ip.setdefault(ip.strip(), []).append(host.strip())
    return [{"ip": ip, "hostnames": sorted(names)} for ip, names in sorted(by_ip.items())]


def load_host_aliases(env: Env, info: PlatformInfo, *, runner: Optional[RunFn] = None,
                      wait_sec: Optional[float] = None, sleep=time.sleep) -> None:
    """CE-21: fill info.host_aliases from the platform host map, waiting for its writer Job.

    A platform that publishes no AGENT_HOSTS_CONFIGMAP predates CE-21 (or turned lockdown off):
    the agent keeps DNS and nothing is waited for.
    """
    if not info.agent_hosts_configmap:
        return
    deadline = time.monotonic() + (HOST_MAP_WAIT_SEC if wait_sec is None else wait_sec)
    while True:
        data = _configmap_data(env, info.agent_hosts_configmap, runner=runner)
        if data:
            info.host_aliases = host_aliases_from_map(data)
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"host map {info.agent_hosts_configmap} not written yet; check the platform Job "
                f"{info.release}-agent-hosts-<revision> (kubectl -n {env.namespace} logs job/...)"
            )
        logger.info("waiting for host map %s", info.agent_hosts_configmap)
        sleep(5)


def _apply_host_aliases(overlay: dict[str, Any], info: PlatformInfo) -> None:
    if info.host_aliases:
        overlay.setdefault("platform", {})["hostAliases"] = list(info.host_aliases)


def _apply_http_apis(overlay: dict[str, Any], info: PlatformInfo) -> None:
    """CE-15a-4: the agent may call every platform HTTP API relay (credential stays in the gateway);
    sidecar-wrapped agents through the sidecar, Aegra-runtime agents directly with their consumer key."""
    if info.http_apis:
        overlay.setdefault("platform", {})["httpApis"] = list(info.http_apis)


def runtime_base_image(runtime: str, a2a_framework: str, tag: str) -> str:
    """Base image a deploy-first project builds FROM (CE-14). Tag follows Chart appVersion."""
    if runtime == "aegra":
        return _deep_base_image(tag)
    if runtime == "a2a":
        if a2a_framework not in A2A_FRAMEWORKS:
            raise RuntimeError(f"--a2a-framework must be one of {', '.join(A2A_FRAMEWORKS)}")
        default = f"ghcr.io/devopssquaddev/zelkor-runtime-{a2a_framework}:{tag}"
    else:
        default = f"ghcr.io/devopssquaddev/zelkor-runtime-{runtime}:{tag}"
    return os.getenv("ZELKOR_RUNTIME_IMAGE", "").strip() or default


def _write_build_context(src: Path, dest: Path, shape_kind: str, graph_id: str, *,
                         base_image: str, runtime: str = "aegra") -> None:
    ignore = {".git", ".zelkor", "__pycache__", ".venv", ".pytest_cache"}
    for item in src.iterdir():
        if item.name in ignore:
            continue
        target = dest / item.name
        if item.is_dir():
            shutil.copytree(item, target, ignore=shutil.ignore_patterns(*ignore, "*.pyc"))
        else:
            shutil.copy2(item, target)
    if runtime == "a2a" and (src / "Dockerfile").is_file():
        return  # BYO A2A image: the project's own Dockerfile serves A2A on 127.0.0.1:8080
    (dest / "Dockerfile").write_text(customer_dockerfile(base_image), encoding="utf-8")
    if shape_kind == "deploy-first" and runtime == "aegra":
        (dest / "langgraph.json").write_text(
            json.dumps(deploy_first_langgraph(graph_id), indent=2),
            encoding="utf-8",
        )


def _is_kind(env: Env) -> bool:
    return env.kube_context.startswith("kind-") or os.getenv("KIND_CLUSTER", "") != ""


def _skip_build() -> bool:
    return _truthy(os.getenv("ZELKOR_SKIP_BUILD", ""))


def _chart_repo_root(agent_chart: Path) -> Path:
    return agent_chart.resolve().parent.parent


def _chart_app_version(agent_chart: Path) -> str:
    chart = yaml.safe_load((agent_chart / "Chart.yaml").read_text(encoding="utf-8")) or {}
    return str(chart.get("appVersion") or "dev").strip().strip('"')


def _kind_cluster_name(env: Env) -> str:
    return os.getenv("KIND_CLUSTER") or env.kube_context.removeprefix("kind-")


def _deep_base_image(tag: str) -> str:
    return os.getenv("ZELKOR_DEEP_IMAGE", "").strip() or f"ghcr.io/devopssquaddev/zelkor-aegra-deep:{tag}"


def _build_catalog_image(
    *,
    env: Env,
    image_ref: str,
    dockerfile: Path,
    context: Path,
    tag: str,
    runner: Optional[RunFn],
    push: bool,
) -> None:
    deep = _deep_base_image(tag)
    logger.info("building %s dockerfile=%s context=%s base=%s", image_ref, dockerfile, context, deep)
    logger.info("docker build first pull can take several minutes; layer progress follows")
    _run(
        [
            "docker",
            "build",
            "--progress=plain",
            "-f",
            str(dockerfile),
            "-t",
            image_ref,
            "--build-arg",
            f"ZELKOR_AEGRA_DEEP_IMAGE={deep}",
            str(context),
        ],
        runner=runner,
    )
    logger.info("built %s", image_ref)
    if push:
        logger.info("push %s", image_ref)
        _run(["docker", "push", image_ref], runner=runner)
    elif _is_kind(env):
        cluster = _kind_cluster_name(env)
        logger.info("kind load %s cluster=%s", image_ref, cluster)
        _run(["kind", "load", "docker-image", image_ref, "--name", cluster], runner=runner)
        logger.info("kind-loaded %s; kubelet will not pull this tag", image_ref)


def _require_registered_extras(info: PlatformInfo, servers: tuple[dict[str, str], ...] | list[dict[str, str]]) -> None:
    if not servers:
        return
    missing = missing_extra_registrations(servers, info.helm_values)
    if missing:
        raise RuntimeError(format_missing_extras_error(missing))


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def fill_empty(dst: Any, src: Any) -> Any:
    if not isinstance(dst, dict) or not isinstance(src, dict):
        return src if _is_empty(dst) else dst
    out = dict(dst)
    for key, val in src.items():
        cur = out.get(key)
        if key not in out or _is_empty(cur):
            out[key] = val
        elif isinstance(cur, dict) and isinstance(val, dict):
            out[key] = fill_empty(cur, val)
    return out


_FILE_WINS = frozenset({"graphId", "image", "runtimeClassName", "extraEnv"})


def env_for_namespace(env: Env, namespace: str) -> Env:
    ns = (namespace or "").strip() or env.namespace
    if ns == env.namespace:
        return env
    return Env(name=env.name, kube_context=env.kube_context, namespace=ns, kubeconfig=env.kubeconfig)


def rewrite_in_cluster_url(url: str, platform_ns: str) -> str:
    if not url or not platform_ns:
        return url
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not host or host.endswith(".svc.cluster.local"):
        return url
    if host.endswith(".svc"):
        new_host = f"{host}.cluster.local"
    elif "." not in host:
        new_host = f"{host}.{platform_ns}.svc.cluster.local"
    else:
        return url
    auth = ""
    if parsed.username is not None:
        auth = parsed.username
        if parsed.password is not None:
            auth += f":{parsed.password}"
        auth += "@"
    port = parsed.port
    netloc = f"{auth}{new_host}:{port}" if port else f"{auth}{new_host}"
    return urlunparse(parsed._replace(netloc=netloc))


def bind_worker_to_agent_namespace(info: PlatformInfo, agent_ns: str, platform_ns: str) -> PlatformInfo:
    if not agent_ns or agent_ns == platform_ns:
        return info
    rel = info.release
    info.openai_base_url = f"http://{rel}-ai-gateway.{platform_ns}.svc.cluster.local:80/v1"
    info.mcp_url = rewrite_in_cluster_url(info.mcp_url, platform_ns) or f"http://{rel}-mcp.{platform_ns}.svc.cluster.local"
    info.langfuse_base_url = f"http://{rel}-langfuse.{platform_ns}.svc.cluster.local:3000"
    info.database_url = rewrite_in_cluster_url(info.database_url, platform_ns)
    info.redis_url = rewrite_in_cluster_url(info.redis_url, platform_ns)
    return info


def fill_langfuse_from_secret(env: Env, info: PlatformInfo, runner: Optional[RunFn] = None) -> None:
    if info.langfuse_public_key and info.langfuse_secret_key:
        return
    name = f"{info.release}-langfuse-otel"
    got = _run(kube_argv(env, "get", "secret", name, "-o", "json"), runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC)
    if got.returncode != 0:
        return
    data = (json.loads(got.stdout or "{}") or {}).get("data") or {}
    def _b64(key: str) -> str:
        raw = data.get(key) or ""
        if not raw:
            return ""
        try:
            return base64.b64decode(raw).decode("utf-8")
        except Exception:
            return ""
    info.langfuse_public_key = info.langfuse_public_key or _b64("LANGFUSE_PUBLIC_KEY")
    info.langfuse_secret_key = info.langfuse_secret_key or _b64("LANGFUSE_SECRET_KEY")
    info.langfuse_base_url = info.langfuse_base_url or _b64("LANGFUSE_BASE_URL")
    info.otel_targets = info.otel_targets or _b64("OTEL_TARGETS") or info.otel_targets


def copy_verify_configmaps(
    env: Env,
    dest_ns: str,
    names: list[str],
    *,
    runner: Optional[RunFn] = None,
) -> None:
    if dest_ns == env.namespace:
        return
    dest_env = env_for_namespace(env, dest_ns)
    for name in names:
        got = _run(
            kube_argv(env, "get", "cm", name, "-o", "json"),
            runner=runner,
            check=False,
            timeout=KUBE_RUN_TIMEOUT_SEC,
        )
        if got.returncode != 0:
            logger.info("skip copy configmap %s (not in platform ns)", name)
            continue
        obj = json.loads(got.stdout or "{}") or {}
        meta = obj.setdefault("metadata", {})
        meta["namespace"] = dest_ns
        for key in ("resourceVersion", "uid", "creationTimestamp", "managedFields", "selfLink"):
            meta.pop(key, None)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(obj, fh)
            path = fh.name
        try:
            _run(
                kube_argv(dest_env, "apply", "-f", path),
                runner=runner,
                timeout=KUBE_RUN_TIMEOUT_SEC,
            )
        finally:
            Path(path).unlink(missing_ok=True)


def copy_named_secrets(
    env: Env,
    dest_ns: str,
    names: list[str],
    *,
    runner: Optional[RunFn] = None,
) -> None:
    if dest_ns == env.namespace:
        return
    dest_env = env_for_namespace(env, dest_ns)
    for name in names:
        if not name:
            continue
        got = _run(
            kube_argv(env, "get", "secret", name, "-o", "json"),
            runner=runner,
            check=False,
            timeout=KUBE_RUN_TIMEOUT_SEC,
        )
        if got.returncode != 0:
            logger.info("skip copy secret %s (not in platform ns)", name)
            continue
        obj = json.loads(got.stdout or "{}") or {}
        meta = obj.setdefault("metadata", {})
        meta["namespace"] = dest_ns
        for key in ("resourceVersion", "uid", "creationTimestamp", "managedFields", "selfLink"):
            meta.pop(key, None)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(obj, fh)
            path = fh.name
        try:
            _run(
                kube_argv(dest_env, "apply", "-f", path),
                runner=runner,
                timeout=KUBE_RUN_TIMEOUT_SEC,
            )
        finally:
            Path(path).unlink(missing_ok=True)


def find_agent_release_namespace(
    env: Env, release: str, *, runner: Optional[RunFn] = None
) -> str:
    listed = _run(
        helm_argv(env, "list", "-A", "-o", "json"),
        runner=runner,
        check=False,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    if listed.returncode != 0:
        return env.namespace
    for rel in json.loads(listed.stdout or "[]"):
        if str(rel.get("name") or "") == release:
            return str(rel.get("namespace") or env.namespace)
    return env.namespace


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def agent_default_holders(env: Env, platform_release: str, *, runner: Optional[RunFn] = None) -> list[str]:
    """Agent releases of this platform (release name + namespace) whose Helm values set sharedRoute.asDefault.

    Lists every namespace; with namespace-scoped RBAC, the platform namespace only. Raises when no
    listing works: an unknown holder must not read as "nobody holds `/`".
    """
    listed = _run(helm_argv(env, "list", "-A", "-o", "json"), runner=runner, check=False,
                  timeout=KUBE_RUN_TIMEOUT_SEC)
    if listed.returncode != 0:
        logger.warning("cannot list Helm releases in all namespaces; using namespace %s", env.namespace)
        listed = _run(helm_argv(env, "list", "-o", "json"), runner=runner, check=False,
                      timeout=KUBE_RUN_TIMEOUT_SEC)
    if listed.returncode != 0:
        raise RuntimeError(
            f"cannot list Helm releases to find which agent serves `/` on the agents host: "
            f"{(listed.stderr or '').strip()}"
        )
    holders: list[str] = []
    for rel in json.loads(listed.stdout or "[]") or []:
        rel = _mapping(rel)
        name = str(rel.get("name") or "")
        rel_ns = str(rel.get("namespace") or env.namespace)
        if not name or not str(rel.get("chart") or "").startswith("zelkor-agent-"):
            continue
        got = _run(
            helm_argv(env_for_namespace(env, rel_ns), "get", "values", name, "-o", "yaml"),
            runner=runner,
            check=False,
            timeout=KUBE_RUN_TIMEOUT_SEC,
        )
        try:
            values = _mapping(yaml.safe_load(got.stdout or "")) if got.returncode == 0 else {}
        except yaml.YAMLError:
            values = {}
        platform = _mapping(values.get("platform"))
        same_platform = (str(platform.get("releaseName") or "") in ("", platform_release)
                         and str(platform.get("namespace") or rel_ns) == env.namespace)
        if _mapping(values.get("sharedRoute")).get("asDefault") and same_platform:
            holders.append(name)
    return holders


def resolve_default_route(
    env: Env,
    info: PlatformInfo,
    release: str,
    *,
    requested: Optional[bool] = None,
    runner: Optional[RunFn] = None,
) -> tuple[bool, bool]:
    """(as_default, takes_over_front_door) for deploying `release`; one rule for deploy and deploy -f.

    `requested` is a values file's explicit sharedRoute.asDefault (None = decide). A request for `/`
    that another release holds fails instead of creating a second catch-all. Platform Aegra gives up
    `/` only when this release takes it over, not on a redeploy that keeps it.
    """
    holders = agent_default_holders(env, info.release, runner=runner)
    others = [h for h in holders if h != release]
    if requested is None:
        as_default = should_attach_as_default(info.agent_route_names, release, holders,
                                              front_door=info.aegra_present)
    elif requested and others:
        raise RuntimeError(
            f"sharedRoute.asDefault: {', '.join(others)} already serves `/` on the agents host; "
            "undeploy it or set asDefault: false"
        )
    else:
        as_default = requested
    return as_default, as_default and info.aegra_present and release not in holders


def discovered_worker_values(info: PlatformInfo, *, platform_namespace: str = "") -> dict[str, Any]:
    platform: dict[str, Any] = {
        "releaseName": info.release,
        "databaseUrl": info.database_url,
        "openaiBaseUrl": info.openai_base_url,
        "mcpUrl": info.mcp_url,
        # No consumerKey literal: the chart reads {releaseName}-ai-gateway-consumer by reference, so
        # the key stays out of Helm values and the Deployment, and a rotation restarts the agent.
        "valkeyUrl": info.redis_url,
        "mcpInject": True,
    }
    if platform_namespace:
        platform["namespace"] = platform_namespace
    if info.default_llm_model:
        platform["defaultLlmModel"] = info.default_llm_model
    if info.langfuse_base_url:
        platform["langfuseBaseUrl"] = info.langfuse_base_url
    if info.langfuse_public_key:
        platform["langfusePublicKey"] = info.langfuse_public_key
    if info.langfuse_secret_key:
        platform["langfuseSecretKey"] = info.langfuse_secret_key
    if info.otel_targets:
        platform["otelTargets"] = info.otel_targets
    overlay: dict[str, Any] = {
        "sharedRoute": {
            "host": info.agents_host,
            "gatewayName": info.gateway_name,
            "gatewayNamespace": info.gateway_namespace,
        },
        "platform": platform,
        "auth": auth_values(info),
        "security": _np_values(info),
    }
    if info.image_pull_secrets:
        overlay["global"] = {"imagePullSecrets": info.image_pull_secrets}
    return overlay


def merge_catalog_values(file_values: dict[str, Any], discovered: dict[str, Any]) -> dict[str, Any]:
    kept = {key: file_values[key] for key in _FILE_WINS if key in file_values}
    rest = {key: val for key, val in file_values.items() if key not in _FILE_WINS}
    sr = rest.get("sharedRoute")
    if isinstance(sr, dict) and "asDefault" not in sr:
        disc_sr = dict((discovered.get("sharedRoute") or {}))
        disc_sr.pop("asDefault", None)
        discovered = dict(discovered)
        discovered["sharedRoute"] = disc_sr
    merged = fill_empty(rest, discovered)
    merged.update(kept)
    return merged


ROLLOUT_WAIT_SEC = float(os.getenv("ZELKOR_ROLLOUT_TIMEOUT_SEC", "180"))


def _rs_revision(rs: dict[str, Any]) -> int:
    raw = ((rs.get("metadata") or {}).get("annotations") or {}).get("deployment.kubernetes.io/revision")
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _pod_template_hash(obj: dict[str, Any]) -> str:
    return str(((obj.get("metadata") or {}).get("labels") or {}).get("pod-template-hash") or "")


def _current_template_hash(env: Env, release: str, runner: Optional[RunFn] = None) -> str:
    res = _run(
        kube_argv(env, "get", "rs", "-l", f"app.kubernetes.io/instance={release}", "-o", "json"),
        runner=runner,
        check=False,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    if res.returncode != 0:
        return ""
    best_rev = -1
    best_hash = ""
    for rs in (json.loads(res.stdout or "{}") or {}).get("items") or []:
        rev = _rs_revision(rs)
        if rev >= best_rev:
            best_rev = rev
            best_hash = _pod_template_hash(rs)
    return best_hash


def _prune_stale_agent_pods(env: Env, release: str, runner: Optional[RunFn] = None) -> None:
    current = _current_template_hash(env, release, runner=runner)
    if not current:
        return
    res = _run(
        kube_argv(env, "get", "pods", "-l", f"app.kubernetes.io/instance={release}", "-o", "json"),
        runner=runner,
        check=False,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    if res.returncode != 0:
        return
    for pod in (json.loads(res.stdout or "{}") or {}).get("items") or []:
        name = str((pod.get("metadata") or {}).get("name") or "")
        if not name or _pod_template_hash(pod) == current:
            continue
        logger.info("delete stale pod %s (not hash=%s)", name, current)
        _run(
            kube_argv(env, "delete", "pod", name, "--grace-period=0", "--force"),
            runner=runner,
            check=False,
            timeout=KUBE_RUN_TIMEOUT_SEC,
        )


def _deploy_ready(dep: dict[str, Any]) -> bool:
    spec = dep.get("spec") or {}
    status = dep.get("status") or {}
    if dep.get("kind") == "List" or "replicas" not in spec:
        return False
    desired = int(spec.get("replicas") or 0)
    if desired == 0:
        return True
    updated = int(status.get("updatedReplicas") or 0)
    available = int(status.get("availableReplicas") or 0)
    gen = int((dep.get("metadata") or {}).get("generation") or 0)
    observed = int(status.get("observedGeneration") or 0)
    return observed >= gen and updated >= desired and available >= desired


def _deploy_wait_summary(dep: dict[str, Any]) -> str:
    status = dep.get("status") or {}
    spec = dep.get("spec") or {}
    desired = spec.get("replicas")
    available = status.get("availableReplicas") or 0
    updated = status.get("updatedReplicas") or 0
    reasons = []
    for cond in status.get("conditions") or []:
        if cond.get("type") == "Progressing" and cond.get("reason"):
            reasons.append(str(cond.get("reason")))
    extra = f" {','.join(reasons)}" if reasons else ""
    return f"updated={updated}/{desired} available={available}/{desired}{extra}"


def _pod_wait_summary(
    env: Env,
    release: str,
    runner: Optional[RunFn] = None,
    *,
    template_hash: str = "",
) -> str:
    _names, summary = _current_wait_pods(env, release, runner=runner, template_hash=template_hash)
    return summary


def _current_wait_pods(
    env: Env,
    release: str,
    runner: Optional[RunFn] = None,
    *,
    template_hash: str = "",
) -> tuple[Optional[list[str]], str]:
    res = _run(
        kube_argv(env, "get", "pods", "-l", f"app.kubernetes.io/instance={release}", "-o", "json"),
        runner=runner,
        check=False,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    if res.returncode != 0:
        return None, (res.stderr or res.stdout or "get pods failed").strip()
    names: list[str] = []
    parts: list[str] = []
    for pod in (json.loads(res.stdout or "{}") or {}).get("items") or []:
        if template_hash and _pod_template_hash(pod) != template_hash:
            continue
        name = str((pod.get("metadata") or {}).get("name") or "pod")
        names.append(name)
        phase = str((pod.get("status") or {}).get("phase") or "")
        waiting = ""
        for cs in (pod.get("status") or {}).get("containerStatuses") or []:
            st = cs.get("state") or {}
            wait = st.get("waiting") or {}
            if wait.get("reason"):
                waiting = str(wait.get("reason"))
                if wait.get("message"):
                    waiting = f"{waiting}: {wait.get('message')}"
                break
        parts.append(f"{name} {phase} {waiting}".strip())
    return names, "; ".join(parts) or "no pods"


def _clip_log_text(text: str, *, max_chars: int = 2000) -> str:
    text = text.strip()
    if len(text) <= max_chars:
        return text
    return "…\n" + text[-max_chars:]


def _pod_log_snippet(env: Env, pod: str, runner: Optional[RunFn] = None) -> str:
    argv = kube_argv(env, "logs", pod, "--tail", "40")
    res = _run(argv, runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC)
    text = (res.stdout or "").strip()
    if not text:
        prev = _run(
            kube_argv(env, "logs", pod, "--previous", "--tail", "40"),
            runner=runner,
            check=False,
            timeout=KUBE_RUN_TIMEOUT_SEC,
        )
        text = (prev.stdout or prev.stderr or res.stderr or "").strip()
    elif res.returncode != 0 and not text:
        text = (res.stderr or "").strip()
    return _clip_log_text(text) if text else "(no logs yet)"


def _log_rollout_heartbeat(
    env: Env,
    *,
    name: str,
    summary: str,
    release: str,
    template_hash: str,
    runner: Optional[RunFn] = None,
) -> None:
    names, pods = _current_wait_pods(env, release, runner=runner, template_hash=template_hash)
    logger.info("waiting rollout deployment/%s %s pods=%s", name, summary, pods)
    if names is None:
        return
    for pod in names:
        snippet = _pod_log_snippet(env, pod, runner=runner)
        logger.info("pod logs %s\n%s", pod, snippet)


def _wait_agent_rollout(
    env: Env,
    release: str,
    *,
    runner: Optional[RunFn] = None,
    timeout_sec: Optional[float] = None,
) -> None:
    """Poll Available replicas. Do not use `kubectl rollout status` — it exits
    immediately on a leftover ProgressDeadlineExceeded from a prior RS."""
    wait_for = ROLLOUT_WAIT_SEC if timeout_sec is None else timeout_sec
    name = agent_deployment_name(release)
    logger.info("wait rollout deployment/%s timeout=%ss", name, int(wait_for))
    _prune_stale_agent_pods(env, release, runner=runner)
    deadline = time.monotonic() + wait_for
    last_log = 0.0
    while True:
        dep_res = _run(
            kube_argv(env, "get", "deploy", name, "-o", "json"),
            runner=runner,
            check=False,
            timeout=KUBE_RUN_TIMEOUT_SEC,
        )
        summary = "get deploy failed"
        current_hash = _current_template_hash(env, release, runner=runner)
        if dep_res.returncode == 0:
            dep = json.loads(dep_res.stdout or "{}") or {}
            if _deploy_ready(dep):
                logger.info("rollout ready deployment/%s", name)
                return
            summary = _deploy_wait_summary(dep)
        else:
            summary = (dep_res.stderr or dep_res.stdout or summary).strip()
        now = time.monotonic()
        if now >= deadline:
            names, pods = _current_wait_pods(env, release, runner=runner, template_hash=current_hash)
            snippets = []
            for pod in names or []:
                snippets.append(f"{pod}: {_pod_log_snippet(env, pod, runner=runner)}")
            extra = ("\n" + "\n".join(snippets)) if snippets else ""
            raise RuntimeError(
                f"deployment/{name} not ready within {wait_for:.0f}s ({summary}); pods: {pods}{extra}"
            )
        if last_log == 0.0 or now - last_log >= 10:
            _log_rollout_heartbeat(
                env,
                name=name,
                summary=summary,
                release=release,
                template_hash=current_hash,
                runner=runner,
            )
            last_log = now
        remaining = deadline - now
        time.sleep(0 if runner is not None else min(2.0, remaining))


def _helm_upgrade_agent(
    *,
    env: Env,
    release: str,
    overlay: dict[str, Any],
    agent_chart: Path,
    platform_chart: Path,
    platform_release: str,
    as_default: bool,
    runner: Optional[RunFn] = None,
    agent_namespace: str = "",
    platform_umbrella: bool = False,
) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        yaml.safe_dump(overlay, fh)
        values_file = fh.name
    try:
        agent_env = env_for_namespace(env, agent_namespace)
        logger.info("helm upgrade --install %s namespace=%s", release, agent_env.namespace)
        _run(
            helm_argv(
                agent_env,
                "upgrade",
                "--install",
                release,
                str(agent_chart),
                "-f",
                values_file,
            ),
            runner=runner,
            capture=False,
            timeout=HELM_UPGRADE_TIMEOUT_SEC,
        )
        if as_default:
            logger.info("helm upgrade platform %s attachDefaultRoute=false", platform_release)
            plat_args = platform_upgrade_argv(env, platform_release, platform_chart, platform_umbrella,
                                              ("--set", "workload.agents.attachDefaultRoute=false"))
            _run(plat_args, runner=runner, capture=False, timeout=HELM_UPGRADE_TIMEOUT_SEC)
        _wait_agent_rollout(agent_env, release, runner=runner)
    finally:
        Path(values_file).unlink(missing_ok=True)


_TOOL_PREFIX_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_SKIP_SCAN_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__"}


def _graph_declares_tools(root: Path) -> bool:
    """True when a graph module sets MCP_INJECT_TOOLS / MCP_INJECT_PREFIXES itself."""
    for path in root.rglob("*.py"):
        if _SKIP_SCAN_DIRS.intersection(path.relative_to(root).parts):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "MCP_INJECT_TOOLS" in text or "MCP_INJECT_PREFIXES" in text:
            return True
    return False


def mcp_tool_scope(shape: Any, *, tools: str, all_tools: bool,
                   graph_may_declare: bool = True) -> dict[str, Any]:
    """CE-9: Mode B agents bind tools only by explicit scope. Returns agent `platform` values."""
    prefixes = [p.strip() for p in (tools or "").split(",") if p.strip()]
    if prefixes and all_tools:
        raise RuntimeError("pass --tools or --all-tools, not both")
    if not getattr(shape, "mcp_inject", False):
        return {}
    for prefix in prefixes:
        if not _TOOL_PREFIX_RE.match(prefix):
            raise RuntimeError(
                f"--tools takes MCP backend prefixes such as postgres,sandbox (got {prefix!r})"
            )
    if prefixes:
        return {"mcpInjectToolPrefixes": ",".join(prefixes)}
    if all_tools:
        return {"mcpInjectAllowAll": True}
    if graph_may_declare and _graph_declares_tools(shape.root):
        return {}
    raise RuntimeError(
        "this agent binds platform MCP tools (Mode B) but declares none. "
        "Pass --tools <prefix,...> (for example --tools postgres,sandbox) or --all-tools, "
        "or set MCP_INJECT_TOOLS in the graph module"
    )


def deploy_agent(
    *,
    root: Path,
    env: Env,
    push: bool,
    graph_id_flag: str = "",
    agent_chart: Path,
    platform_chart: Path,
    runner: Optional[RunFn] = None,
    skip_build: bool = False,
    run_timeout: str = "",
    max_tokens: int = 0,
    approval_threshold: str = "",
    image_registry: str = "",
    agent_namespace: str = "",
    tool_prefixes: str = "",
    all_tools: bool = False,
    runtime: str = "aegra",
    a2a_framework: str = "pydantic-ai",
    egress_only: bool = False,
    app_port: int = 0,
    app_identity: bool = False,
) -> dict[str, Any]:
    if approval_threshold:
        raise RuntimeError(UPGRADE)
    runtime = (runtime or "aegra").strip().lower()
    if app_identity and runtime != "app":
        raise RuntimeError("--app-identity needs --runtime app (agents already run behind the sidecar)")
    if runtime == "app":
        given = {"tool_prefixes": tool_prefixes, "all_tools": all_tools, "max_tokens": max_tokens,
                 "run_timeout": run_timeout, "egress_only": egress_only}
        refused = [flag for key, flag in APP_FLAG_REFUSALS if given[key]]
        if refused:
            raise RuntimeError(f"--runtime app does not take {', '.join(refused)} (an app gets no MCP tools, "
                               "run limits or sidecar; its egress is always locked to the gateway)")
        return _deploy_app(root=root, env=env, push=push, name=graph_id_flag, port=app_port,
                           agent_chart=agent_chart, platform_chart=platform_chart, runner=runner,
                           skip_build=skip_build, image_registry=image_registry,
                           agent_namespace=agent_namespace, identity=app_identity)
    stateless_refusal = ""
    if egress_only and runtime == "aegra":
        runtime = "a2a"  # the stateless (no-DB) sidecar wrap requires a non-aegra bridge
        stateless_refusal = (
            "--egress-only runs the agent behind the stateless sidecar, which needs a deploy-first "
            "project (agent.json + AGENTS.md) or your own Dockerfile serving A2A"
        )
    if runtime not in RUNTIMES:
        raise RuntimeError(f"--runtime must be one of {', '.join(RUNTIMES)}")
    registry = (image_registry or os.getenv("ZELKOR_IMAGE_REGISTRY", "")).strip().rstrip("/")
    if not _is_kind(env) and not registry:
        raise RuntimeError(
            "Set ZELKOR_IMAGE_REGISTRY or pass --registry when deploying to a non-kind cluster"
        )
    if not registry:
        registry = "ghcr.io/devopssquaddev"
    shape = detect(root, graph_id_flag)
    if runtime != "aegra":
        shape = _sidecar_shape(runtime, shape, root, refusal=stateless_refusal)
    tool_scope = mcp_tool_scope(shape, tools=tool_prefixes, all_tools=all_tools,
                                graph_may_declare=runtime == "aegra")
    release = helm_release_name(shape.graph_id)
    logger.info("detect kind=%s graph_id=%s skip_build=%s", shape.kind, shape.graph_id, skip_build)
    info = discover_platform(env, runner=runner)
    if info.profile == PERIMETER and not egress_only:
        # The platform decides, not a flag: no Aegra / DB, so wrap statelessly.
        logger.info("platform profile=perimeter: stateless sidecar, egress locked to the gateway")
        egress_only = True
        if runtime == "aegra":
            runtime = "a2a"
            shape = _sidecar_shape(runtime, shape, root, refusal=PERIMETER_NO_AEGRA)
            tool_scope = mcp_tool_scope(shape, tools=tool_prefixes, all_tools=all_tools,
                                        graph_may_declare=False)
    agent_ns = (agent_namespace or "").strip() or env.namespace
    fill_langfuse_from_secret(env, info, runner=runner)
    bind_worker_to_agent_namespace(info, agent_ns, env.namespace)
    if agent_ns != env.namespace:
        copy_verify_configmaps(
            env,
            agent_ns,
            [f"{info.release}-tenant-jwks", f"{info.release}-tenant-jwt"],
            runner=runner,
        )
        copy_named_secrets(env, agent_ns, [str(item.get("name") or "") for item in info.image_pull_secrets],
                           runner=runner)
    _require_registered_extras(info, shape.mcp_servers)
    as_default, takes_over_front_door = resolve_default_route(env, info, release, runner=runner)
    # Its own gateway key (x-zelkor-caller: app-<release>), not the shared `agents` key.
    agent_key = provide_agent_key(env, info, release=release, consumer=release, agent_ns=agent_ns,
                                  platform_chart=platform_chart, runner=runner)
    tag = os.getenv("ZELKOR_IMAGE_TAG") or ("dev" if not push else time.strftime("%Y%m%d%H%M%S"))
    image_repo = f"{registry}/zelkor-agent-{release}"
    image_ref = f"{image_repo}:{tag}"
    if not skip_build:
        with tempfile.TemporaryDirectory(prefix="zelkor-build-") as tmp:
            ctx = Path(tmp)
            _write_build_context(root, ctx, shape.kind, shape.graph_id,
                                 base_image=runtime_base_image(runtime, a2a_framework,
                                                               _chart_app_version(agent_chart)),
                                 runtime=runtime)
            logger.info("building %s", image_ref)
            logger.info("docker build first pull can take several minutes; layer progress follows")
            _run(["docker", "build", "--progress=plain", "-t", image_ref, str(ctx)], runner=runner)
            logger.info("built %s", image_ref)
        if push:
            logger.info("push %s", image_ref)
            _run(["docker", "push", image_ref], runner=runner)
        elif _is_kind(env):
            cluster = _kind_cluster_name(env)
            logger.info("kind load %s cluster=%s", image_ref, cluster)
            _run(["kind", "load", "docker-image", image_ref, "--name", cluster], runner=runner)
    overlay: dict[str, Any] = {
        "graphId": shape.graph_id,
        "runtime": runtime,
        # Lab override (internal labs run :dev images); released installs use the chart tag.
        **({"sidecar": {"image": {"tag": os.environ["ZELKOR_SIDECAR_TAG"]}}}
           if runtime != "aegra" and os.getenv("ZELKOR_SIDECAR_TAG") else {}),
        "image": {"repository": image_repo, "tag": tag},
        "aegraConfig": "",
        "sharedRoute": {
            "host": info.agents_host,
            "gatewayName": info.gateway_name,
            "gatewayNamespace": info.gateway_namespace,
            "asDefault": as_default,
        },
        "platform": {
            "namespace": env.namespace,
            "releaseName": info.release,
            **agent_key,  # own gateway key, by reference (never a literal in Helm values)
            "databaseUrl": info.database_url,
            "openaiBaseUrl": info.openai_base_url,
            "mcpUrl": info.mcp_url,
            "valkeyUrl": info.redis_url,
            "mcpInject": shape.mcp_inject,
            **tool_scope,
            **({"defaultLlmModel": info.default_llm_model} if info.default_llm_model else {}),
            **({"langfuseBaseUrl": info.langfuse_base_url} if info.langfuse_base_url else {}),
            **({"langfusePublicKey": info.langfuse_public_key} if info.langfuse_public_key else {}),
            **({"langfuseSecretKey": info.langfuse_secret_key} if info.langfuse_secret_key else {}),
            **({"otelTargets": info.otel_targets} if info.otel_targets else {}),
        },
        "auth": auth_values(info),
        "security": _np_values(info),
    }
    if egress_only:
        _apply_stateless_wrap(overlay, info)
    _apply_http_apis(overlay, info)
    load_host_aliases(env, info, runner=runner)
    _apply_host_aliases(overlay, info)
    if run_timeout or max_tokens or approval_threshold:
        overlay["workload"] = {
            "intent": {
                "timeout": run_timeout,
                "maxTokens": max_tokens,
                "approval": {
                    "enabled": bool(approval_threshold),
                    "threshold": approval_threshold,
                },
            }
        }
    if info.image_pull_secrets:
        overlay["global"] = {"imagePullSecrets": info.image_pull_secrets}
    _helm_upgrade_agent(
        env=env,
        release=release,
        overlay=overlay,
        agent_chart=agent_chart,
        platform_chart=platform_chart,
        platform_release=info.release,
        platform_umbrella=info.umbrella,
        as_default=takes_over_front_door,
        runner=runner,
        agent_namespace=agent_ns,
    )
    return {"release": release, "graph_id": shape.graph_id, "as_default": as_default, "image": image_ref}


def platform_upgrade_argv(env: Env, release: str, chart: Path, umbrella: bool, *sets: tuple[str, str]) -> list[str]:
    """helm upgrade of the platform release with --reuse-values; sets are (flag, "key=value") on CE keys.

    On Zelkor Pro the release is the umbrella: CE keys live under zelkor-platform:, and the chart must be
    the Pro chart (the CE chart would replace Pro with bare CE).
    """
    if umbrella:
        meta = yaml.safe_load((Path(chart) / "Chart.yaml").read_text(encoding="utf-8")) or {}
        if meta.get("name") != "zelkor-pro":
            raise RuntimeError(f"platform release {release} is Zelkor Pro: pass --platform-chart <zelkor-pro chart> "
                               "(or ZELKOR_PLATFORM_CHART); the CE chart would replace Pro")
    argv = helm_argv(env, "upgrade", release, str(chart), "--reuse-values")
    for flag, kv in sets:
        argv += [flag, f"zelkor-platform.{kv}" if umbrella else kv]
    return argv


def ensure_app_consumer(env: Env, info: PlatformInfo, consumer: str, *, platform_chart: Path,
                        runner: Optional[RunFn]) -> None:
    """H2: list the app in the platform's workspace.models.appConsumers (its own gateway key)."""
    models = _mapping(_mapping(info.helm_values.get("workspace")).get("models"))
    current = [str(c) for c in (models.get("appConsumers") or [])]
    if consumer in current:
        return
    wanted = json.dumps([*current, consumer])
    logger.info("helm upgrade platform %s appConsumers += %s", info.release, consumer)
    _run(platform_upgrade_argv(env, info.release, platform_chart, info.umbrella,
                               ("--set-json", f"workspace.models.appConsumers={wanted}")),
         runner=runner, capture=False, timeout=HELM_UPGRADE_TIMEOUT_SEC)


DEVELOPER_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")


def cmd_key(env: Env, action: str, name: str, *, platform_chart: Optional[Path],
            runner: Optional[RunFn] = None) -> int:
    """Developer gateway keys (client id dev-<name>): create (idempotent, prints the key), list, revoke.

    The keys live in the platform's developer Secret. The AI gateway route accepts them, and so do relays
    (workspace.tools.httpApis) whose consumers list them. Rotate with revoke + create (a removed key is
    gone from the Secret, so create generates a new one).
    """
    info = discover_platform(env, runner=runner)
    models = _mapping(_mapping(info.helm_values.get("workspace")).get("models"))
    current = [str(c) for c in (models.get("developerConsumers") or [])]
    if action == "list":
        print(json.dumps({"keys": [f"dev-{c}" for c in current]}))
        return 0
    name = name.removeprefix("dev-")
    if not DEVELOPER_NAME.match(name):
        print(f"developer name {name!r}: want a DNS label (a-z, 0-9, -; at most 40 chars)", file=sys.stderr)
        return 1
    if action == "revoke" and name not in current:
        print(f"no developer key dev-{name}", file=sys.stderr)
        return 1
    wanted = [c for c in current if c != name] if action == "revoke" else (current if name in current
                                                                         else [*current, name])
    if wanted != current:
        if platform_chart is None:
            print("platform chart not found: pass --platform-chart or set ZELKOR_PLATFORM_CHART", file=sys.stderr)
            return 1
        logger.info("helm upgrade platform %s developerConsumers %s dev-%s", info.release,
                    "-=" if action == "revoke" else "+=", name)
        _run(platform_upgrade_argv(env, info.release, platform_chart, info.umbrella,
                                   ("--set-json", f"workspace.models.developerConsumers={json.dumps(wanted)}")),
             runner=runner, capture=False, timeout=HELM_UPGRADE_TIMEOUT_SEC)
    if action == "revoke":
        print(json.dumps({"revoked_key": f"dev-{name}"}))
        return 0
    got = _run(kube_argv(env, "get", "secret", f"{info.release}-ai-gateway-developers", "-o", "json"),
               runner=runner, timeout=KUBE_RUN_TIMEOUT_SEC)
    data = _mapping(_mapping(json.loads(got.stdout or "{}")).get("data"))
    key = data.get(f"dev-{name}")
    if not key:
        print(f"platform Secret {info.release}-ai-gateway-developers has no key dev-{name}", file=sys.stderr)
        return 1
    # The key goes to stdout only; use it as the OpenAI-compatible API key against the AI gateway.
    print(json.dumps({"client_id": f"dev-{name}", "key": base64.b64decode(key).decode()}))
    return 0


def agent_key_secret_name(release: str) -> str:
    """Per-agent copy of the agent's own gateway key in a namespace other than the platform's."""
    return f"{release}-ai-gateway-key"


def provide_agent_key(env: Env, info: PlatformInfo, *, release: str, consumer: str, agent_ns: str,
                      platform_chart: Path, runner: Optional[RunFn]) -> dict[str, str]:
    """Give the agent its own gateway key (client id app-<consumer>); return its platform.* values.

    In the platform namespace the chart reads that one key from the platform Secret. In another
    namespace it gets a Secret holding only its own key, never the whole consumer Secret (which
    holds every other agent's key and the shared `agents` key).
    """
    ensure_app_consumer(env, info, consumer, platform_chart=platform_chart, runner=runner)
    values = {"consumer": consumer}
    if agent_ns == env.namespace:
        return values
    key = f"app-{consumer}"
    got = _run(kube_argv(env, "get", "secret", f"{info.release}-ai-gateway-consumer", "-o", "json"),
               runner=runner, timeout=KUBE_RUN_TIMEOUT_SEC)
    data = _mapping(_mapping(json.loads(got.stdout or "{}")).get("data"))
    if not data.get(key):
        raise RuntimeError(f"platform Secret {info.release}-ai-gateway-consumer has no key {key}; "
                           "re-run the deploy (the platform upgrade may not have finished)")
    name = agent_key_secret_name(release)
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {"name": name, "namespace": agent_ns,
                     "labels": {"app.kubernetes.io/part-of": "zelkor", "zelkor.io/agent-release": release}},
        "data": {key: data[key]},
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(secret, fh)
        path = fh.name
    try:
        _run(kube_argv(env_for_namespace(env, agent_ns), "apply", "-f", path),
             runner=runner, timeout=KUBE_RUN_TIMEOUT_SEC)
    finally:
        Path(path).unlink(missing_ok=True)
    return {**values, "consumerSecret": name}


def release_consumer(values: dict[str, Any], release: str) -> str:
    """The appConsumers entry an agent release holds a key for ("" = shared `agents` key)."""
    app = _mapping(values.get("app"))
    if str(values.get("runtime") or "") == "app" and _mapping(app.get("identity")).get("sidecar"):
        return str(_mapping(app.get("identity")).get("consumer") or release)
    return str(_mapping(values.get("platform")).get("consumer") or "")


def consumer_holders(env: Env, platform_release: str, consumer: str, *,
                     runner: Optional[RunFn] = None) -> list[str]:
    """Agent releases (any namespace) of this platform that hold the key app-<consumer>."""
    listed = _run(helm_argv(env, "list", "-A", "-o", "json"), runner=runner, check=False,
                  timeout=KUBE_RUN_TIMEOUT_SEC)
    if listed.returncode != 0:
        raise RuntimeError(f"cannot list Helm releases to check who still uses key app-{consumer}: "
                           f"{(listed.stderr or '').strip()}")
    holders = []
    for rel in json.loads(listed.stdout or "[]") or []:
        rel = _mapping(rel)
        name, rel_ns = str(rel.get("name") or ""), str(rel.get("namespace") or env.namespace)
        if not name or not str(rel.get("chart") or "").startswith("zelkor-agent-"):
            continue
        got = _run(helm_argv(env_for_namespace(env, rel_ns), "get", "values", name, "-o", "yaml"),
                   runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC)
        try:
            values = _mapping(yaml.safe_load(got.stdout or "")) if got.returncode == 0 else {}
        except yaml.YAMLError:
            values = {}
        if (str(_mapping(values.get("platform")).get("releaseName") or "") in ("", platform_release)
                and release_consumer(values, name) == consumer):
            holders.append(f"{rel_ns}/{name}")
    return holders


def _deploy_app(
    *,
    root: Path,
    env: Env,
    push: bool,
    name: str,
    port: int,
    agent_chart: Path,
    platform_chart: Path,
    runner: Optional[RunFn],
    skip_build: bool,
    image_registry: str,
    agent_namespace: str,
    identity: bool = False,
) -> dict[str, Any]:
    """H1 runtime app: build the project's own Dockerfile and run it with no sidecar.

    The app reaches only the AI Gateway (consumer key), the HTTP-API relays and the OTLP relay.
    Works on full and perimeter platforms alike: it needs no database.
    """
    if not 1 <= port <= 65535:
        raise RuntimeError("--runtime app needs --port (the port your app serves HTTP on)")
    if not (root / "Dockerfile").is_file():
        raise RuntimeError(f"--runtime app builds your own Dockerfile: none found in {root}")
    release = helm_release_name(name or root.resolve().name)
    registry = (image_registry or os.getenv("ZELKOR_IMAGE_REGISTRY", "")).strip().rstrip("/")
    if not _is_kind(env) and not registry:
        raise RuntimeError(
            "Set ZELKOR_IMAGE_REGISTRY or pass --registry when deploying to a non-kind cluster"
        )
    registry = registry or "ghcr.io/devopssquaddev"
    info = discover_platform(env, runner=runner)
    agent_ns = (agent_namespace or "").strip() or env.namespace
    bind_worker_to_agent_namespace(info, agent_ns, env.namespace)
    if agent_ns != env.namespace:
        copy_named_secrets(env, agent_ns, [str(item.get("name") or "") for item in info.image_pull_secrets],
                           runner=runner)
    # Its own gateway key: held by the identity sidecar (H2) or by the app itself (H1).
    agent_key = provide_agent_key(env, info, release=release, consumer=release, agent_ns=agent_ns,
                                  platform_chart=platform_chart, runner=runner)
    tag = os.getenv("ZELKOR_IMAGE_TAG") or ("dev" if not push else time.strftime("%Y%m%d%H%M%S"))
    image_repo = f"{registry}/zelkor-app-{release}"
    image_ref = f"{image_repo}:{tag}"
    if not skip_build:
        logger.info("building %s from %s/Dockerfile", image_ref, root)
        _run(["docker", "build", "--progress=plain", "-t", image_ref, str(root)], runner=runner)
        if push:
            logger.info("push %s", image_ref)
            _run(["docker", "push", image_ref], runner=runner)
        elif _is_kind(env):
            cluster = _kind_cluster_name(env)
            logger.info("kind load %s cluster=%s", image_ref, cluster)
            _run(["kind", "load", "docker-image", image_ref, "--name", cluster], runner=runner)
    overlay: dict[str, Any] = {
        "graphId": release,
        "runtime": "app",
        "app": {"port": port, **({"identity": {"sidecar": True, "consumer": release}} if identity else {})},
        **({"sidecar": {"image": {"tag": os.environ["ZELKOR_SIDECAR_TAG"]}}}
           if identity and os.getenv("ZELKOR_SIDECAR_TAG") else {}),
        "image": {"repository": image_repo, "tag": tag},
        "sharedRoute": {"gatewayName": info.gateway_name, "gatewayNamespace": info.gateway_namespace},
        "platform": {
            "namespace": env.namespace,
            "releaseName": info.release,
            **agent_key,
            "openaiBaseUrl": info.openai_base_url,
            **({"defaultLlmModel": info.default_llm_model} if info.default_llm_model else {}),
            **({"otlp": True} if platform_otlp_relay(info) else {}),
        },
        "security": _np_values(info),
    }
    # An app's egress is always locked to the gateway, on any platform profile.
    overlay["security"].setdefault("networkPolicies", {})["enabled"] = True
    _apply_http_apis(overlay, info)
    load_host_aliases(env, info, runner=runner)
    _apply_host_aliases(overlay, info)
    if info.image_pull_secrets:
        overlay["global"] = {"imagePullSecrets": info.image_pull_secrets}
    _helm_upgrade_agent(
        env=env,
        release=release,
        overlay=overlay,
        agent_chart=agent_chart,
        platform_chart=platform_chart,
        platform_release=info.release,
        platform_umbrella=info.umbrella,
        as_default=False,
        runner=runner,
        agent_namespace=agent_ns,
    )
    return {"release": release, "runtime": "app", "image": image_ref}


def _merge_values_files(paths: list[Path]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for path in paths:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise RuntimeError(f"{path} must be a YAML mapping")
        merged = fill_empty(data, merged)
    return merged


# Flags `deploy -f` cannot apply: the values file is the whole agent config. Each maps to its key.
_VALUES_FILE_KEYS = {
    "graph_id": ("--graph-id", "graphId"),
    "tools": ("--tools", "platform.mcpInjectToolPrefixes"),
    "all_tools": ("--all-tools", "platform.mcpInjectAllowAll"),
    "timeout": ("--timeout", "workload.intent.timeout"),
    "max_tokens": ("--max-tokens", "workload.intent.maxTokens"),
    "runtime": ("--runtime", "runtime"),
    "a2a_framework": ("--a2a-framework", "image"),
    "port": ("--port", "app.port"),
    "app_identity": ("--app-identity", "app.identity.sidecar"),
}
_FLAG_DEFAULTS = {"runtime": "aegra", "a2a_framework": "pydantic-ai", "max_tokens": 0, "port": 0}


def values_file_conflicts(args: argparse.Namespace) -> list[str]:
    """Flags passed with `deploy -f` that it would drop; refused, never silently ignored."""
    out = []
    for dest, (flag, key) in _VALUES_FILE_KEYS.items():
        value = getattr(args, dest, None)
        if value not in (None, "", False, _FLAG_DEFAULTS.get(dest, "")):
            out.append(f"{flag} (set {key} in the values file)")
    return out


def deploy_from_values(
    *,
    values_path: Path,
    env: Env,
    agent_chart: Path,
    platform_chart: Path,
    runner: Optional[RunFn] = None,
    approval_threshold: str = "",
    extra_values: Optional[list[Path]] = None,
    image_registry: str = "",
    skip_build: Optional[bool] = None,
    agent_namespace: str = "",
    egress_only: bool = False,
) -> dict[str, Any]:
    if approval_threshold:
        raise RuntimeError(UPGRADE)
    paths = [values_path, *(extra_values or [])]
    file_values = _merge_values_files(paths)
    if not isinstance(file_values, dict):
        raise RuntimeError(f"{values_path} must be a YAML mapping")
    graph_id = str(file_values.get("graphId") or "").strip()
    if not graph_id:
        raise RuntimeError("values file must set graphId")
    image = dict(file_values.get("image") or {})
    repo = str(image.get("repository") or "").strip()
    if not repo:
        raise RuntimeError("values file must set image.repository")
    digest = str(image.get("digest") or "").strip()
    tag = str(image.get("tag") or "").strip() or _chart_app_version(agent_chart)
    image["tag"] = tag
    file_values = dict(file_values)
    file_values["image"] = image
    logger.info("deploy -f %s graph_id=%s image=%s:%s", values_path, graph_id, repo, tag)
    info = discover_platform(env, runner=runner)
    file_runtime = str(file_values.get("runtime") or "aegra").strip().lower()
    # H1: an app has no sidecar and no database; its egress is locked by its own NetworkPolicy.
    stateless = (egress_only or info.profile == PERIMETER) and file_runtime != "app"
    if stateless and file_runtime == "aegra":
        raise RuntimeError(
            PERIMETER_NO_AEGRA if info.profile == PERIMETER else
            "--egress-only runs the agent behind the stateless sidecar; set runtime: a2a or opencode "
            "in the values file"
        )
    dockerfile = values_path.parent / "Dockerfile"
    skip = _skip_build() if skip_build is None else skip_build
    if dockerfile.is_file() and not skip and not digest:
        if not _is_kind(env):
            registry = (image_registry or os.getenv("ZELKOR_IMAGE_REGISTRY", "")).strip().rstrip("/")
            if not registry:
                raise RuntimeError(
                    "Set ZELKOR_IMAGE_REGISTRY or pass --registry when deploying to a non-kind cluster"
                )
        image_ref = f"{repo}:{tag}"
        _build_catalog_image(
            env=env,
            image_ref=image_ref,
            dockerfile=dockerfile,
            context=_chart_repo_root(agent_chart),
            tag=tag,
            runner=runner,
            push=not _is_kind(env),
        )
        if _is_kind(env):
            image["pullPolicy"] = "Never"
            file_values = dict(file_values)
            file_values["image"] = image
            logger.info("image.pullPolicy=Never after kind load")
    agent_ns = (agent_namespace or "").strip() or env.namespace
    fill_langfuse_from_secret(env, info, runner=runner)
    bind_worker_to_agent_namespace(info, agent_ns, env.namespace)
    app_identity = _mapping(_mapping(file_values.get("app")).get("identity"))
    file_platform = _mapping(file_values.get("platform"))
    agent_key: dict[str, str] = {}
    if not file_platform.get("consumerKey"):  # an explicit literal key opts out of per-agent keys
        if file_runtime == "app" and app_identity.get("sidecar"):
            consumer = str(app_identity.get("consumer") or helm_release_name(graph_id))
            file_values = dict(file_values)
            file_values["app"] = {**_mapping(file_values.get("app")),
                                  "identity": {**app_identity, "consumer": consumer}}
        else:
            consumer = str(file_platform.get("consumer") or helm_release_name(graph_id))
        agent_key = provide_agent_key(env, info, release=helm_release_name(graph_id), consumer=consumer,
                                      agent_ns=agent_ns, platform_chart=platform_chart, runner=runner)
    if agent_ns != env.namespace:
        copy_verify_configmaps(
            env,
            agent_ns,
            [f"{info.release}-tenant-jwks", f"{info.release}-tenant-jwt"],
            runner=runner,
        )
        copy_named_secrets(env, agent_ns, [str(item.get("name") or "") for item in info.image_pull_secrets],
                           runner=runner)
    _require_registered_extras(info, mcp_servers_from_tools(values_path.parent))
    overlay = merge_catalog_values(
        file_values, discovered_worker_values(info, platform_namespace=env.namespace)
    )
    overlay.setdefault("platform", {}).update(agent_key)
    if stateless:
        _apply_stateless_wrap(overlay, info)
    if file_runtime == "app":
        overlay.setdefault("security", {}).setdefault("networkPolicies", {})["enabled"] = True
        if platform_otlp_relay(info):
            overlay.setdefault("platform", {})["otlp"] = True
    _apply_http_apis(overlay, info)
    load_host_aliases(env, info, runner=runner)
    _apply_host_aliases(overlay, info)
    release = helm_release_name(graph_id)
    # A catalog entry is a worker unless its file asks for `/`.
    as_default, takes_over_front_door = resolve_default_route(
        env, info, release, requested=bool(_mapping(overlay.get("sharedRoute")).get("asDefault")), runner=runner
    )
    _helm_upgrade_agent(
        env=env,
        release=release,
        overlay=overlay,
        agent_chart=agent_chart,
        platform_chart=platform_chart,
        platform_release=info.release,
        platform_umbrella=info.umbrella,
        as_default=takes_over_front_door,
        runner=runner,
        agent_namespace=agent_ns,
    )
    if digest:
        ref = f"{repo}@{digest}"
    else:
        ref = f"{repo}:{tag}"
    return {"release": release, "graph_id": graph_id, "as_default": as_default, "image": ref}


def cmd_undeploy(
    root: Path,
    env: Env,
    *,
    graph_id_flag: str = "",
    platform_chart: Path,
    runner: Optional[RunFn] = None,
    agent_namespace: str = "",
) -> int:
    shape = detect(root, graph_id_flag)
    release = helm_release_name(shape.graph_id)
    agent_ns = (agent_namespace or "").strip() or find_agent_release_namespace(env, release, runner=runner)
    agent_env = env_for_namespace(env, agent_ns)
    logger.info("undeploy release=%s namespace=%s", release, agent_env.namespace)
    info = discover_platform(env, runner=runner)
    got = _run(
        helm_argv(agent_env, "get", "values", release, "-o", "yaml"),
        runner=runner,
        check=False,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    if got.returncode != 0:
        print(f"agent release {release} not found", file=sys.stderr)
        return 1
    values = _mapping(yaml.safe_load(got.stdout or ""))
    as_default = bool(_mapping(values.get("sharedRoute")).get("asDefault"))
    # Aegra takes `/` back only when no other release still holds it (same rule as deploy).
    restore = as_default and info.aegra_present and not [
        h for h in agent_default_holders(env, info.release, runner=runner) if h != release
    ]
    consumer = release_consumer(values, release)
    logger.info("helm uninstall %s", release)
    _run(helm_argv(agent_env, "uninstall", release), runner=runner, capture=False, timeout=KUBE_RUN_TIMEOUT_SEC)
    _run(kube_argv(agent_env, "delete", "secret", agent_key_secret_name(release), "--ignore-not-found"),
         runner=runner, check=False, timeout=KUBE_RUN_TIMEOUT_SEC)
    # Revoke its gateway key unless another release (same name, other namespace) still holds it.
    models = _mapping(_mapping(info.helm_values.get("workspace")).get("models"))
    current = [str(c) for c in (models.get("appConsumers") or [])]
    revoke = bool(consumer) and consumer in current
    if revoke:
        try:
            revoke = not consumer_holders(env, info.release, consumer, runner=runner)
        except RuntimeError as exc:  # unknown holders: keep the key rather than break another agent
            logger.warning("keeping gateway key app-%s: %s", consumer, exc)
            revoke = False
    restored = restore
    sets: list[str] = []
    if restored:
        sets += ["--set", "workload.agents.attachDefaultRoute=true"]
    if revoke:
        sets += ["--set-json", f"workspace.models.appConsumers={json.dumps([c for c in current if c != consumer])}"]
    if sets:
        _run(
            helm_argv(env, "upgrade", info.release, str(platform_chart), "--reuse-values", *sets),
            runner=runner,
            capture=False,
            timeout=HELM_UPGRADE_TIMEOUT_SEC,
        )
    print(json.dumps({"release": release, "uninstalled": True, "restored_default": restored,
                      "revoked_key": f"app-{consumer}" if revoke else ""}))
    return 0


def cmd_logs(
    root: Path,
    env: Env,
    *,
    graph_id_flag: str = "",
    follow: bool = True,
    tail: str = "",
    runner: Optional[RunFn] = None,
    agent_namespace: str = "",
) -> int:
    shape = detect(root, graph_id_flag)
    release = helm_release_name(shape.graph_id)
    agent_ns = (agent_namespace or "").strip() or find_agent_release_namespace(env, release, runner=runner)
    agent_env = env_for_namespace(env, agent_ns)
    deploy = f"deployment/{agent_deployment_name(release)}"
    # Every container, prefixed: sidecar runtimes (all perimeter agents) run sidecar + agent.
    argv = kube_argv(agent_env, "logs", deploy, "--all-containers=true", "--prefix=true")
    if follow:
        argv.append("-f")
    if tail:
        argv.extend(["--tail", str(tail)])
    logger.info("logs deploy=%s", deploy)
    res = _run(argv, runner=runner, capture=not follow, check=True)
    if not follow and res.stdout:
        sys.stdout.write(res.stdout if res.stdout.endswith("\n") else res.stdout + "\n")
    return 0


def cmd_init(root: Path) -> int:
    logger.info("init directory=%s", root)
    agent = root / "agent.json"
    md = root / "AGENTS.md"
    if agent.exists() or md.exists():
        print("agent.json or AGENTS.md already exists", file=sys.stderr)
        return 1
    agent.write_text(json.dumps({"name": "agent", "description": ""}, indent=2) + "\n", encoding="utf-8")
    md.write_text("# Agent\n\nYou are a helpful assistant running on Zelkor.\n", encoding="utf-8")
    print(f"wrote {agent} and {md}")
    return 0


def cmd_env(args: argparse.Namespace, store_path: Path | None) -> int:
    logger.info("env %s", args.env_cmd)
    if args.env_cmd == "add":
        add_env(
            Env(name=args.name, kube_context=args.kube_context, namespace=args.namespace, kubeconfig=args.kubeconfig or ""),
            store_path=store_path,
        )
        print(f"env {args.name} added")
        return 0
    if args.env_cmd == "list":
        data = load_store(store_path)
        current = data.get("current") or ""
        for env in list_envs(store_path):
            mark = "*" if env.name == current else " "
            print(f"{mark} {env.name}  {env.kube_context}  {env.namespace}")
        return 0
    if args.env_cmd == "use":
        data = load_store(store_path)
        envs = (data.get("envs") or {})
        if args.name not in envs:
            print(f"unknown env {args.name}", file=sys.stderr)
            return 1
        data["current"] = args.name
        from zelkor.envfile import save_store

        save_store(data, store_path)
        print(f"using {args.name}")
        return 0
    if args.env_cmd == "remove":
        remove_env(args.name, store_path=store_path)
        print(f"removed {args.name}")
        return 0
    return 1


def cmd_status(env: Env, runner: Optional[RunFn] = None, agent_namespace: str = "") -> int:
    logger.info("status env=%s namespace=%s", env.name, env.namespace)
    listed = _run(helm_argv(env, "list", "-A", "-o", "json"), runner=runner, timeout=KUBE_RUN_TIMEOUT_SEC)
    print("Helm releases:")
    for rel in json.loads(listed.stdout or "[]"):
        chart = str(rel.get("chart") or "")
        ns = str(rel.get("namespace") or "")
        if agent_namespace and ns not in (env.namespace, agent_namespace):
            continue
        if "zelkor-agent" in chart or str(rel.get("name") or "").endswith("zelkor-agent"):
            print(f"  {rel.get('name')}  {ns}  {chart}  {rel.get('status')}")
        if chart.startswith("zelkor-platform") or chart.startswith("zelkor-pro-"):
            print(f"  {rel.get('name')}  {ns}  {chart}  {rel.get('status')}")
    routes = _run(
        ["kubectl", "--request-timeout", KUBE_REQUEST_TIMEOUT, "--context", env.kube_context, "get", "httproute", "-A", "-o", "json"]
        + (["--kubeconfig", env.kubeconfig] if env.kubeconfig else []),
        runner=runner,
        check=False,
        timeout=KUBE_RUN_TIMEOUT_SEC,
    )
    print("HTTPRoutes:")
    if routes.returncode == 0:
        for route in (json.loads(routes.stdout or "{}") or {}).get("items") or []:
            hosts = (route.get("spec") or {}).get("hostnames") or []
            name = (route.get("metadata") or {}).get("name")
            rns = (route.get("metadata") or {}).get("namespace")
            print(f"  {rns}/{name}  {', '.join(hosts)}")
    return 0


def cmd_doctor(env: Env, runner: Optional[RunFn] = None) -> int:
    logger.info("doctor env=%s namespace=%s", env.name, env.namespace)
    info = discover_platform(env, runner=runner)
    perimeter = info.profile == PERIMETER
    checks = [
        # perimeter has no database by design: nothing to check, nothing missing
        ("DATABASE_URL", perimeter or bool(info.database_url)),
        ("OPENAI_BASE_URL", bool(info.openai_base_url)),
        ("MCP_URL", bool(info.mcp_url or info.mcp_service)),
        ("Agents host", bool(info.agents_host)),
        ("CE license", True),
    ]
    failed = 0
    for label, ok in checks:
        status = "ok" if ok else "missing"
        if label == "CE license":
            status = "n/a"
        elif label == "DATABASE_URL" and perimeter:
            status = "n/a (perimeter)"
        print(f"{label}: {status}")
        if not ok:
            failed += 1
    return 1 if failed else 0


def cmd_version(env: Optional[Env], runner: Optional[RunFn] = None) -> int:
    print(f"zelkor {__version__}")
    if env is None:
        return 0
    try:
        info = discover_platform(env, runner=runner)
        print(f"platform chart {info.chart_version or info.release}")
    except Exception as exc:
        print(f"platform: {exc}", file=sys.stderr)
    return 0


def _chunk_field(chunk: object, key: str):
    if isinstance(chunk, dict):
        return chunk.get(key)
    return getattr(chunk, key, None)


_PROGRESS_START = {
    "on_chain_start": "node",
    "on_chat_model_start": "model",
    "on_llm_start": "model",
    "on_tool_start": "tool",
}
_SKIP_PROGRESS = frozenset(
    {
        "LangGraph",
        "RunnableSequence",
        "RunnableLambda",
        "RunnableParallel",
        "RunnableEach",
        "ChannelWrite",
        "ChannelRead",
        "Pregel",
        "__start__",
        "__end__",
    }
)


def format_run_progress(chunk: object) -> str | None:
    """One stderr line for node/model/tool start. No event payloads."""
    event = _chunk_field(chunk, "event")
    data = _chunk_field(chunk, "data")
    if not isinstance(data, dict):
        data = {}
    if event == "custom":
        kind = str(data.get("kind") or "")
        name = str(data.get("name") or "").strip()
        if not kind or not name:
            return None
        phase = str(data.get("phase") or "start")
        if phase == "wait":
            return f"agent: {kind} {name} wait {int(data.get('elapsed_s') or 0)}s"
        return f"agent: {kind} {name}"
    lc_event = event if event in _PROGRESS_START else data.get("event")
    name = str(data.get("name") or _chunk_field(chunk, "name") or "").strip()
    if lc_event not in _PROGRESS_START:
        return None
    if not name or name in _SKIP_PROGRESS or name.startswith("Runnable") or name.startswith("Channel"):
        return None
    return f"agent: {_PROGRESS_START[lc_event]} {name}"


def cmd_run(
    root: Path,
    env: Env,
    *,
    message: str,
    url: str,
    auth: str,
    graph_id_flag: str = "",
    runner: Optional[RunFn] = None,
) -> int:
    shape = detect(root, graph_id_flag)
    logger.info("run graph_id=%s", shape.graph_id)
    info = discover_platform(env, runner=runner)
    base = url or os.getenv("ZELKOR_AGENTS_URL") or os.getenv("ZELKOR_AEGRA_URL") or (
        f"http://{info.agents_host}" if info.agents_host else ""
    )
    if not base:
        print("no agents URL; pass --url or set ZELKOR_AGENTS_URL", file=sys.stderr)
        return 1
    token = auth or os.getenv("ZELKOR_AUTH_TOKEN") or os.getenv("AEGRA_AUTH_TOKEN") or ""
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    from urllib.parse import urlparse

    parsed = urlparse(base)
    if info.agents_host and parsed.hostname != info.agents_host:
        headers["Host"] = info.agents_host
    headers["X-Graph-ID"] = shape.graph_id
    try:
        from langgraph_sdk import get_sync_client

        logger.info("run stream url=%s graph_id=%s", base, shape.graph_id)
        client = get_sync_client(url=base, headers=headers)
        thread = client.threads.create()
        errored = False
        for chunk in client.runs.stream(
            thread["thread_id"],
            shape.graph_id,
            input={"messages": [{"role": "human", "content": message}]},
            stream_mode=["events", "updates"],
        ):
            line = format_run_progress(chunk)
            if line:
                print(line, file=sys.stderr)
            stream_event = _chunk_field(chunk, "event")
            if stream_event in ("updates", "error"):
                print(chunk)
            if stream_event == "error" or (isinstance(chunk, dict) and chunk.get("event") == "error"):
                errored = True
        if errored:
            return 1
    except ImportError:
        print("langgraph-sdk is required for zelkor run", file=sys.stderr)
        return 1
    return 0


def _store_path(args: argparse.Namespace) -> Path | None:
    raw = getattr(args, "store", "") or os.getenv("ZELKOR_ENV_FILE", "")
    return Path(raw) if raw else None


def _env_from_args(args: argparse.Namespace, *, prefer_local: bool = False) -> Env:
    return resolve_env(
        name=getattr(args, "env", "") or "",
        prefer_local=prefer_local,
        store_path=_store_path(args),
    )


def _boot_logging() -> None:
    try:
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    common = Path(__file__).resolve().parents[3] / "images" / "common"
    if (common / "zelkor_logging.py").is_file() and str(common) not in sys.path:
        sys.path.insert(0, str(common))
    try:
        from zelkor_logging import configure_logging
    except ImportError:
        logging.basicConfig(
            level=getattr(logging, os.getenv("ZELKOR_LOG_LEVEL", "INFO").upper(), logging.INFO)
        )
        return
    if not os.getenv("ZELKOR_LOG_FORMAT"):
        os.environ["ZELKOR_LOG_FORMAT"] = "text" if sys.stderr.isatty() else "json"
    configure_logging("zelkor-cli", stream=sys.stderr)


def main(argv: Optional[list[str]] = None, runner: Optional[RunFn] = None) -> int:
    _boot_logging()
    parser = argparse.ArgumentParser(prog="zelkor", description="One packager for every Zelkor agent")
    parser.add_argument("--env", default="", help="named env (kubecontext + namespace)")
    parser.add_argument("--store", default="", help=argparse.SUPPRESS)
    parser.add_argument("--chart", default="", help="path to charts/zelkor-agent")
    parser.add_argument("--platform-chart", default="", help="path to charts/zelkor-platform")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="scaffold deploy-first agent.json + AGENTS.md")
    p_init.add_argument("directory", nargs="?", default=".")

    sub.add_parser("dev", help="build and helm upgrade without registry push")
    sub.add_parser("deploy", help="build, push, helm upgrade")
    p_run = sub.add_parser("run", help="Agent Protocol create-run + stream")
    p_run.add_argument("directory", nargs="?", default=".")
    p_run.add_argument("--input", default="hello", dest="message")
    p_run.add_argument("--url", default="")
    p_run.add_argument("--auth", default="")
    p_run.add_argument("--graph-id", default="")
    p_undeploy = sub.add_parser("undeploy", help="helm uninstall the agent release")
    p_undeploy.add_argument("--graph-id", default="")
    p_undeploy.add_argument("--namespace", default="", help="agent release namespace (default: discover)")
    p_undeploy.add_argument("directory", nargs="?", default=".")
    p_logs = sub.add_parser("logs", help="follow the agent Deployment")
    p_logs.add_argument("--graph-id", default="")
    p_logs.add_argument("--namespace", default="", help="agent release namespace (default: discover)")
    p_logs.add_argument("--tail", default="")
    p_logs.add_argument("--follow", dest="follow", action="store_true", default=True)
    p_logs.add_argument("--no-follow", dest="follow", action="store_false")
    p_logs.add_argument("directory", nargs="?", default=".")
    p_status = sub.add_parser("status", help="agent Helm releases and HTTPRoutes")
    p_status.add_argument("--namespace", default="", help="filter agent releases to this namespace")
    sub.add_parser("doctor", help="check discovered platform endpoints")
    sub.add_parser("version", help="CLI and platform chart version")
    p_verify = sub.add_parser("verify", help="cosign-verify the Zelkor images a Helm release runs")
    p_verify.add_argument("release", help="Helm release name (platform or agent)")
    p_verify.add_argument("--namespace", default="", help="release namespace (default: the env namespace)")
    p_verify.add_argument("--hosts", action="store_true",
                          help="check agent pods without DNS (host map, pod hostAliases, HTTP API routes) "
                               "instead of image signatures; release = the platform release")

    p_token = sub.add_parser("token", help="mint RS256 tokens from cluster signing key")
    token_sub = p_token.add_subparsers(dest="token_cmd", required=True)
    p_mint = token_sub.add_parser("mint", help="mint a tenant JWT")
    p_mint.add_argument("--release", required=True)
    p_mint.add_argument("--tenant", required=True)
    p_mint.add_argument("--namespace", default="")
    p_mint.add_argument("--kubeconfig", default="")
    p_mint.add_argument("--context", default="")
    p_mint.add_argument("--issuer", default="")
    p_mint.add_argument("--audience", default="")
    p_mint.add_argument("--ttl", default="")
    p_mint.add_argument("--out", default="")
    p_jwks = token_sub.add_parser("jwks", help="write public JWKS to a file")
    p_jwks.add_argument("--release", required=True)
    p_jwks.add_argument("--out", required=True)
    p_jwks.add_argument("--env-file", default="")
    p_jwks.add_argument("--namespace", default="")
    p_jwks.add_argument("--kubeconfig", default="")
    p_jwks.add_argument("--context", default="")

    p_key = sub.add_parser("key", help="developer gateway keys (client id dev-<name>)")
    key_sub = p_key.add_subparsers(dest="key_cmd", required=True)
    for action, text in (("create", "add a key (or print the existing one)"), ("revoke", "remove a key")):
        key_sub.add_parser(action, help=text).add_argument("name", help="developer name, e.g. alice (key dev-alice)")
    key_sub.add_parser("list", help="list developer keys (ids only)")
    p_env = sub.add_parser("env", help="named kubecontext targets")
    env_sub = p_env.add_subparsers(dest="env_cmd", required=True)
    p_add = env_sub.add_parser("add")
    p_add.add_argument("name")
    p_add.add_argument("--kube-context", required=True)
    p_add.add_argument("--namespace", required=True)
    p_add.add_argument("--kubeconfig", default="")
    env_sub.add_parser("list")
    p_use = env_sub.add_parser("use")
    p_use.add_argument("name")
    p_rm = env_sub.add_parser("remove")
    p_rm.add_argument("name")

    for paid in sorted(PAID):
        paid_p = sub.add_parser(paid, help="Pro/Enterprise")
        paid_p.add_argument("rest", nargs=argparse.REMAINDER)

    for p in (sub.choices["dev"], sub.choices["deploy"]):
        p.add_argument("--graph-id", default="")
        p.add_argument("--namespace", default="", help="agent Helm namespace (env stays the platform ns)")
        p.add_argument("--timeout", default="", help="workload.intent.timeout (Envoy/Aegra)")
        p.add_argument("--max-tokens", type=int, default=0, help="workload.intent.maxTokens")
        p.add_argument("--approval-threshold", default="", help="workload.intent.approval.threshold (Pro)")
        p.add_argument("--registry", default="", help="container registry for agent image (required off kind)")
        p.add_argument(
            "--tools",
            default="",
            help="MCP backend prefixes the agent may bind (Mode B), e.g. postgres,sandbox",
        )
        p.add_argument("--runtime", default="aegra", choices=list(RUNTIMES),
                       help="agent runtime: aegra (LangGraph / Deep Agents), a2a (any A2A server), opencode, "
                            "or app (any container that calls an LLM; builds your Dockerfile, needs --port)")
        p.add_argument("--port", type=int, default=0, help="--runtime app: the port your app serves HTTP on")
        p.add_argument("--app-identity", action="store_true",
                       help="--runtime app: own gateway key held by a sidecar (the app holds no key)")
        p.add_argument("--a2a-framework", default="pydantic-ai", choices=["pydantic-ai", "crewai"],
                       help="base image for a deploy-first --runtime a2a project")
        p.add_argument(
            "--all-tools",
            action="store_true",
            help="bind every tool the MCP gateway lists for the tenant (natives and extras)",
        )
        p.add_argument(
            "--egress-only",
            action="store_true",
            help="wrap the agent behind a stateless (no-DB) sidecar and lock pod egress to the gateway "
                 "(automatic on a profile=perimeter platform; opt-in on full)",
        )
        p.add_argument("directory", nargs="?", default=".")
    sub.choices["deploy"].add_argument(
        "-f",
        "--values",
        action="append",
        default=[],
        dest="values_files",
        help="zelkor-agent values overlay (repeatable; builds sibling Dockerfile unless ZELKOR_SKIP_BUILD=1)",
    )

    # `zelkor status --env staging` works as well as `zelkor --env staging status`; after the
    # command it overrides the global flag (SUPPRESS keeps the global value when absent).
    for sub_parser in sub.choices.values():
        sub_parser.add_argument("--env", default=argparse.SUPPRESS, help="named env (overrides the global --env)")

    args = parser.parse_args(argv)
    logger.info("cli cmd=%s", args.cmd)
    if args.cmd in PAID:
        print(UPGRADE, file=sys.stderr)
        return 2
    if args.cmd == "token":
        try:  # same target as every other verb unless the flags say otherwise
            env = _env_from_args(args)
            if hasattr(args, "namespace") and not args.namespace:
                args.namespace = env.namespace
            if hasattr(args, "context") and not args.context:
                args.context = env.kube_context
            if hasattr(args, "kubeconfig") and not args.kubeconfig:
                args.kubeconfig = env.kubeconfig
        except KeyError:
            pass
        if args.token_cmd == "mint":
            return cmd_token_mint(args)
        if args.token_cmd == "jwks":
            return cmd_token_jwks(args)
        return 2
    if args.cmd == "init":
        return cmd_init(Path(args.directory))
    if args.cmd == "env":
        return cmd_env(args, _store_path(args))
    if args.cmd == "version":
        try:
            env = _env_from_args(args)
        except KeyError:
            env = None
        return cmd_version(env, runner=runner)

    try:
        env = _env_from_args(args, prefer_local=args.cmd == "dev")
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    logger.info("using env=%s context=%s namespace=%s", env.name, env.kube_context, env.namespace)

    if args.cmd == "key":
        try:
            platform_chart = find_chart(Path(".").resolve(), "zelkor-platform", args.platform_chart,
                                        "ZELKOR_PLATFORM_CHART")
        except FileNotFoundError:
            platform_chart = None  # only needed when the key list changes
        return cmd_key(env, args.key_cmd, getattr(args, "name", ""), platform_chart=platform_chart, runner=runner)
    if args.cmd == "status":
        return cmd_status(env, runner=runner, agent_namespace=getattr(args, "namespace", "") or "")
    if args.cmd == "doctor":
        return cmd_doctor(env, runner=runner)
    if args.cmd == "verify":
        target = env_for_namespace(env, args.namespace) if args.namespace else env
        if args.hosts:
            return check_agent_hosts(args.release, target.namespace, kubectl=kube_argv(target),
                                     runner=runner or subprocess.run, contract_configmap=CONTRACT_CONFIGMAP)
        return cmd_verify(
            args.release,
            target.namespace,
            kubectl=kube_argv(target),
            helm=helm_argv(target),
            runner=runner or subprocess.run,
        )
    if args.cmd == "undeploy":
        try:
            platform_chart = find_chart(
                Path(args.directory).resolve(),
                "zelkor-platform",
                args.platform_chart,
                "ZELKOR_PLATFORM_CHART",
            )
            return cmd_undeploy(
                Path(args.directory).resolve(),
                env,
                graph_id_flag=args.graph_id,
                platform_chart=platform_chart,
                runner=runner,
                agent_namespace=getattr(args, "namespace", "") or "",
            )
        except (FileNotFoundError, DetectError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if args.cmd == "logs":
        try:
            return cmd_logs(
                Path(args.directory).resolve(),
                env,
                graph_id_flag=args.graph_id,
                follow=args.follow,
                tail=args.tail,
                runner=runner,
                agent_namespace=getattr(args, "namespace", "") or "",
            )
        except DetectError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if args.cmd == "run":
        return cmd_run(
            Path(args.directory),
            env,
            message=args.message,
            url=args.url,
            auth=args.auth,
            graph_id_flag=args.graph_id,
            runner=runner,
        )

    root = Path(args.directory).resolve()
    try:
        agent_chart = find_chart(root, "zelkor-agent", args.chart, "ZELKOR_AGENT_CHART")
        platform_chart = find_chart(root, "zelkor-platform", args.platform_chart, "ZELKOR_PLATFORM_CHART")
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        if args.cmd == "deploy" and getattr(args, "values_files", None):
            conflicts = values_file_conflicts(args)
            if conflicts:
                print("zelkor deploy -f takes the agent config from the values file; not applied: "
                      + ", ".join(conflicts), file=sys.stderr)
                return 2
            files = [Path(p).resolve() for p in args.values_files]
            result = deploy_from_values(
                values_path=files[0],
                extra_values=files[1:],
                env=env,
                agent_chart=agent_chart,
                platform_chart=platform_chart,
                runner=runner,
                approval_threshold=getattr(args, "approval_threshold", "") or "",
                image_registry=getattr(args, "registry", "") or "",
                agent_namespace=getattr(args, "namespace", "") or "",
                egress_only=bool(getattr(args, "egress_only", False)),
            )
        else:
            result = deploy_agent(
                root=root,
                env=env,
                push=args.cmd == "deploy",
                graph_id_flag=args.graph_id,
                agent_chart=agent_chart,
                platform_chart=platform_chart,
                runner=runner,
                skip_build=os.getenv("ZELKOR_SKIP_BUILD", "").strip().lower() in {"1", "true", "yes"},
                run_timeout=getattr(args, "timeout", "") or "",
                max_tokens=int(getattr(args, "max_tokens", 0) or 0),
                approval_threshold=getattr(args, "approval_threshold", "") or "",
                image_registry=getattr(args, "registry", "") or "",
                agent_namespace=getattr(args, "namespace", "") or "",
                tool_prefixes=getattr(args, "tools", "") or "",
                all_tools=bool(getattr(args, "all_tools", False)),
                runtime=getattr(args, "runtime", "aegra") or "aegra",
                a2a_framework=getattr(args, "a2a_framework", "pydantic-ai") or "pydantic-ai",
                egress_only=bool(getattr(args, "egress_only", False)),
                app_port=int(getattr(args, "port", 0) or 0),
                app_identity=bool(getattr(args, "app_identity", False)),
            )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except DetectError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
