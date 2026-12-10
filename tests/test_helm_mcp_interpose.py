"""G5 Helm render: workspace.tools.interpose socket, MCP_BACKEND_UPSTREAMS, run headers, EnvoyProxy on the Gateway."""
from __future__ import annotations

import json

from tests.test_helm_mcproute import _mcproute
from tests.test_helm_values_schema import _docs, _helm

RUN_HEADERS = {"x-zelkor-thread-id", "x-zelkor-run-id"}
PROXY = "approvals.zelkor.svc.cluster.local"
EXTRAS = (
    "--set", "workspace.tools.extraBackends[0].name=acme",
    "--set", "workspace.tools.extraBackends[0].service.name=acme",
    "--set", "workspace.tools.extraBackends[0].service.port=9000",
    "--set", "workspace.tools.extraBackends[0].apiKey.secretRef.name=acme-key",
    "--set", "workspace.tools.extraBackends[1].name=saas",
    "--set", "workspace.tools.extraBackends[1].fqdn.hostname=mcp.example.com",
    "--set", "workspace.tools.extraBackends[1].fqdn.port=443",
    "--set", "workspace.tools.extraBackends[1].apiKey.secretRef.name=saas-key",
    "--set", "workspace.tools.extraBackends[1].apiKey.header=X-Api-Key",
)


def _interpose(*backends: str) -> tuple[str, ...]:
    out = ["--set", "workspace.tools.interpose.service=approvals", "--set", "workspace.tools.interpose.port=8000"]
    for i, b in enumerate(backends):
        out += ["--set-string", f"workspace.tools.interpose.backends[{i}]={b}"]
    return tuple(out)


def _render(*extra: str) -> list[dict]:
    r = _helm(*extra)
    assert r.returncode == 0, r.stderr
    return [d for d in _docs(r.stdout) if d]


def _refs(docs: list[dict]) -> dict[str, dict]:
    return {ref["name"]: ref for ref in _mcproute(docs)["spec"]["backendRefs"]}


def _objects(docs: list[dict], kind: str) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in docs if d.get("kind") == kind}


def _contract(docs: list[dict]) -> dict:
    return _objects(docs, "ConfigMap")["zelkor-platform-contract"]["data"]


def _headers(ref: dict) -> set[str]:
    return {h["name"] for h in ref.get("forwardHeaders") or []}


def test_default_routes_directly_and_natives_carry_run_headers():
    docs = _render(*EXTRAS)
    refs = _refs(docs)
    assert refs["postgres"]["port"] == 8080 and refs["postgres"]["path"] == "/mcp"
    assert RUN_HEADERS <= _headers(refs["postgres"])
    # extras get the run headers only when they list them (no internal ids to third parties by default)
    assert not RUN_HEADERS & _headers(refs["saas"])
    assert refs["saas"]["securityPolicy"]["apiKey"]["secretRef"]["name"] == "saas-key"
    assert "MCP_BACKEND_UPSTREAMS" not in _contract(docs)


def test_interposed_backends_route_to_the_proxy_without_credentials():
    docs = _render(*EXTRAS, *_interpose("postgres", "acme", "saas"))
    refs = _refs(docs)
    for name in ("postgres", "acme", "saas"):
        ref = refs[name]
        assert (ref["kind"], ref["port"], ref["path"]) == ("Backend", 8000, f"/mcp/{name}")
        assert RUN_HEADERS <= _headers(ref)
        assert "securityPolicy" not in ref
    assert refs["qdrant"]["path"] == "/mcp"
    backends = _objects(docs, "Backend")
    for name in ("postgres", "acme", "saas"):
        assert backends[name]["spec"]["endpoints"] == [{"fqdn": {"hostname": PROXY, "port": 8000}}]
    assert backends["qdrant"]["spec"]["endpoints"][0]["fqdn"]["port"] == 8080
    assert "saas-tls" not in _objects(docs, "BackendTLSPolicy")


def test_contract_names_real_upstreams_and_secret_refs_never_secrets():
    data = _contract(_render(*EXTRAS, *_interpose("postgres", "acme", "saas")))
    assert data["MCP_INTERPOSE_SERVICE"] == PROXY
    ups = {u["name"]: u for u in json.loads(data["MCP_BACKEND_UPSTREAMS"])}
    assert ups["postgres"]["url"] == "http://zelkor-platform-mcp-postgres.zelkor.svc.cluster.local:8080/mcp"
    assert "Authorization" in ups["postgres"]["forwardHeaders"]
    assert ups["acme"]["url"] == "http://acme.zelkor.svc.cluster.local:9000/mcp"
    assert ups["acme"]["credential"] == {"secretRef": "acme-key", "key": "apiKey",
                                         "header": "Authorization", "prefix": "Bearer "}
    assert ups["saas"]["url"] == "https://mcp.example.com:443/mcp"
    assert ups["saas"]["credential"]["header"] == "X-Api-Key" and ups["saas"]["credential"]["prefix"] == ""


def test_star_interposes_every_backend():
    refs = _refs(_render(*EXTRAS, *_interpose("*")))
    assert all(ref["path"] == f"/mcp/{name}" for name, ref in refs.items())


def test_invalid_interpose_fails_render():
    cases = [
        (_interpose("nope"), "is not an enabled native or extra backend"),
        (("--set", "workspace.tools.interpose.service=approvals", "--set-string",
          "workspace.tools.interpose.backends[0]=postgres"), "port is required"),
        (("--set-string", "workspace.tools.interpose.backends[0]=postgres"), "needs interpose.service"),
        (_interpose("*", "postgres"), "must be the only entry"),
        ((*_interpose("postgres"), "--set", "gateway.mcproute.nativeRefKind=Service"), "nativeRefKind Backend"),
    ]
    for args, msg in cases:
        r = _helm(*args)
        assert r.returncode != 0 and msg in r.stderr, (args, r.stderr[-400:])


def test_envoyproxy_is_attached_to_this_gateway_not_the_class():
    docs = _render("--set", "gateway.envoyProxy.enabled=true")
    gw = _objects(docs, "Gateway")["zelkor-platform-gateway"]
    assert gw["spec"]["infrastructure"]["parametersRef"] == {
        "group": "gateway.envoyproxy.io", "kind": "EnvoyProxy", "name": "zelkor-platform-envoy-proxy-config"}
    for gc in _objects(docs, "GatewayClass").values():
        assert "parametersRef" not in gc["spec"]
