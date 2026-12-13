"""CLI unit tests: env file, init, shape detection, paid fail-closed (no cluster)."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "cli" / "src"))
sys.path.insert(0, str(ROOT / "images" / "aegra-deep"))

from zelkor.detect import (  # noqa: E402
    DetectError,
    agent_deployment_name,
    customer_dockerfile,
    detect,
    should_attach_as_default,
)
from zelkor.envfile import Env, add_env, resolve_env  # noqa: E402
from zelkor.extra_backends import extra_backend_overlay_snippet, missing_extra_registrations  # noqa: E402
from zelkor.main import (  # noqa: E402
    UPGRADE,
    PlatformInfo,
    auth_values,
    default_llm_model_from,
    agent_default_holders,
    cmd_undeploy,
    deploy_agent,
    deploy_from_values,
    fill_empty,
    format_run_progress,
    helm_argv,
    in_cluster_openai_base_url,
    kube_argv,
    main,
    bind_worker_to_agent_namespace,
    env_for_namespace,
    rewrite_in_cluster_url,
    merge_catalog_values,
    _deploy_ready,
    _wait_agent_rollout,
    _pod_wait_summary,
    _prune_stale_agent_pods,
)
from zelkor import token_cmd  # noqa: E402


def test_detect_deploy_first(tmp_path):
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    shape = detect(tmp_path)
    assert shape.kind == "deploy-first"
    assert shape.graph_id == "desk"
    assert shape.mcp_inject is True


def test_detect_tools_json_disables_mode_b(tmp_path):
    (tmp_path / "agent.json").write_text('{"name": "agent"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    (tmp_path / "tools.json").write_text(
        '[{"name": "acme", "url": "http://acme.svc:8080"}]',
        encoding="utf-8",
    )
    shape = detect(tmp_path)
    assert shape.mcp_inject is False
    assert shape.mcp_servers[0]["name"] == "acme"


def test_detect_graphs_map_wins(tmp_path):
    (tmp_path / "agent.json").write_text('{"name": "agent"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    (tmp_path / "langgraph.json").write_text(
        '{"graphs": {"fraud": "./fraud.py:graph"}}',
        encoding="utf-8",
    )
    shape = detect(tmp_path)
    assert shape.kind == "code-first"
    assert shape.graph_id == "fraud"
    assert shape.mcp_inject is True


def test_detect_neither_errors(tmp_path):
    with pytest.raises(DetectError):
        detect(tmp_path)


def test_customer_dockerfile_from_deep_image():
    text = customer_dockerfile("ghcr.io/devopssquaddev/zelkor-aegra-deep:dev")
    assert text.startswith("FROM ghcr.io/devopssquaddev/zelkor-aegra-deep:dev")
    assert "COPY --chown=1000:1000 . /app/" in text
    assert "USER 1000" in text
    assert "localhost" not in text


def test_detect_finserve_coder_is_deploy_first():
    root = ROOT / "examples" / "finserve" / "coder"
    shape = detect(root)
    assert shape.kind == "deploy-first"
    assert shape.graph_id == "finserve-coder"
    assert shape.wants_sandbox is True
    assert shape.mcp_inject is True
    assert not (root / "langgraph.json").exists()
    df = (ROOT / "images" / "example-finserve-coder" / "Dockerfile").read_text()
    assert "zelkor-aegra-deep" in df
    lg = json.loads((ROOT / "images" / "example-finserve-coder" / "langgraph.json").read_text())
    assert "zelkor_deep_factory.py:graph" in lg["graphs"]["finserve-coder"]
    assert "zelkor-example-finserve-coder" in (ROOT / "scripts" / "build-images.sh").read_text()
    assert "SANDBOX_WORKER_URLS" not in (ROOT / "examples" / "finserve" / "chart" / "values.yaml").read_text()
    assert "SANDBOX_WORKER_URLS" not in (ROOT / "examples" / "finserve" / "chart" / "values-local.yaml").read_text()


def test_should_attach_as_default_skips_existing_workers():
    assert should_attach_as_default([], "desk") is True
    assert should_attach_as_default(["desk-zelkor-agent-route"], "desk") is True
    assert should_attach_as_default(["finserve-desk-zelkor-agent-route"], "agent") is False


def test_redeploying_the_default_agent_keeps_the_default():
    routes = ["rt-pydantic-zelkor-agent-route", "rt-crewai-zelkor-agent-route"]
    # rt-pydantic holds the catch-all; redeploying it must not drop the default (404 on "/")
    assert should_attach_as_default(routes, "rt-pydantic", ["rt-pydantic"]) is True
    assert should_attach_as_default(routes, "rt-crewai", ["rt-pydantic"]) is False
    assert should_attach_as_default(routes, "rt-crewai") is False  # Aegra front door keeps `/`


def test_without_a_front_door_the_next_deploy_takes_an_unheld_default():
    # perimeter: the default holder was undeployed and nothing restores `/`
    routes = ["rt-crewai-zelkor-agent-route"]
    assert should_attach_as_default(routes, "rt-crewai", [], front_door=False) is True
    assert should_attach_as_default(routes, "rt-crewai", ["rt-pydantic"], front_door=False) is False


def test_double_claim_resolves_to_the_other_holder_on_redeploy():
    assert should_attach_as_default([], "a", ["a", "b"]) is False
    assert should_attach_as_default([], "b", ["b"]) is True


def _helm_values_runner(releases: list[dict], values: dict[str, str], seen: list[list[str]],
                        *, all_namespaces_rc: int = 0, namespace_rc: int = 0):
    def runner(argv, **_kwargs):
        seen.append(list(argv))
        if "helm" in argv and "list" in argv:
            rc = all_namespaces_rc if "-A" in argv else namespace_rc
            return SimpleNamespace(returncode=rc, stdout=json.dumps(releases) if rc == 0 else "", stderr="forbidden")
        if "helm" in argv and "get" in argv and "values" in argv:
            return SimpleNamespace(returncode=0, stdout=values.get(argv[argv.index("values") + 1], ""), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return runner


ZELKOR_ENV = Env(name="local", kube_context="kind-zelkor", namespace="zelkor")
OURS = "platform:\n  releaseName: zelkor-platform\n  namespace: zelkor\n"


def test_default_holders_come_from_helm_values_in_every_namespace():
    releases = [
        {"name": "zelkor-platform", "namespace": "zelkor", "chart": "zelkor-platform-2.4.4"},
        {"name": "rt-pydantic", "namespace": "agents-a", "chart": "zelkor-agent-2.4.4"},
        {"name": "rt-crewai", "namespace": "zelkor", "chart": "zelkor-agent-2.4.4"},
        {"name": "elsewhere", "namespace": "other", "chart": "zelkor-agent-2.4.4"},
        {"name": "twin", "namespace": "zelkor2", "chart": "zelkor-agent-2.4.4"},
        {"name": "broken", "namespace": "zelkor", "chart": "zelkor-agent-2.4.4"},
        {"name": "finserve", "namespace": "zelkor", "chart": "finserve-2.4.4"},
    ]
    values = {
        "rt-pydantic": OURS + "sharedRoute:\n  asDefault: true\n",
        "rt-crewai": OURS + "sharedRoute:\n  asDefault: false\n",
        "elsewhere": "platform:\n  releaseName: other-platform\nsharedRoute:\n  asDefault: true\n",
        # same platform release name, other platform namespace: holds another agents host
        "twin": "platform:\n  releaseName: zelkor-platform\nsharedRoute:\n  asDefault: true\n",
        "broken": "platform: zelkor-platform\nsharedRoute: [1]\n",
        "finserve": "desk:\n  sharedRoute:\n    asDefault: true\n",
    }
    seen: list[list[str]] = []
    holders = agent_default_holders(ZELKOR_ENV, "zelkor-platform", runner=_helm_values_runner(releases, values, seen))
    assert holders == ["rt-pydantic"]
    get_pydantic = next(a for a in seen if "get" in a and "rt-pydantic" in a)
    assert get_pydantic[get_pydantic.index("-n") + 1] == "agents-a"


def test_default_holders_fall_back_to_the_platform_namespace_when_rbac_is_scoped():
    releases = [{"name": "desk", "namespace": "zelkor", "chart": "zelkor-agent-2.4.4"}]
    seen: list[list[str]] = []
    runner = _helm_values_runner(releases, {"desk": OURS + "sharedRoute:\n  asDefault: true\n"}, seen,
                                 all_namespaces_rc=1)
    assert agent_default_holders(ZELKOR_ENV, "zelkor-platform", runner=runner) == ["desk"]
    assert any("list" in a and "-A" not in a for a in seen)


def test_unknown_default_holders_stop_the_deploy():
    runner = _helm_values_runner([], {}, [], all_namespaces_rc=1, namespace_rc=1)
    with pytest.raises(RuntimeError, match="which agent serves"):
        agent_default_holders(ZELKOR_ENV, "zelkor-platform", runner=runner)


def _gw_route(name: str, ns: str, gateway: str = "zelkor-platform-gateway", gw_ns: str = "default") -> dict:
    return {"metadata": {"name": name, "namespace": ns, "labels": {"zelkor.io/workload-type": "agent"}},
            "spec": {"parentRefs": [{"name": gateway, "namespace": gw_ns}]}}


def _aegra_runner(seen: list[list[str]], releases: list[dict], agent_values: str, routes: list[dict],
                  *, routes_all_namespaces_rc: int = 0):
    aegra = {"items": [{"metadata": {"name": "zelkor-platform-aegra"},
                        "spec": {"template": {"spec": {"containers": [{"env": [
                            {"name": "DATABASE_URL", "value": "postgresql://x"}]}]}}}}]}

    def runner(argv, **_kwargs):
        seen.append(list(argv))
        stdout, rc = "", 0
        if "helm" in argv and "list" in argv:
            stdout = json.dumps([{"name": "zelkor-platform", "namespace": "default",
                                  "chart": "zelkor-platform-2.4.4"}] + releases)
        elif "helm" in argv and "get" in argv and "values" in argv and "zelkor-platform" in argv:
            stdout = ("gateway:\n  hosts:\n    agents: agents.example\n"
                      "platform:\n  tenants:\n    jwt:\n      issuer: https://issuer.example\n"
                      "      audiences:\n      - zelkor\n")
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = agent_values
        elif "get" in argv and "deploy" in argv:
            stdout = json.dumps(aegra)
        elif "get" in argv and "httproute" in argv:
            if "-A" in argv and routes_all_namespaces_rc:
                rc = routes_all_namespaces_rc
            else:
                stdout = json.dumps({"items": routes if "-A" in argv else [r for r in routes
                                     if r["metadata"]["namespace"] == "default"]})
        elif "get" in argv and "svc" in argv:
            stdout = json.dumps({"items": []})
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr="")
    return runner


def _project(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")


def _aegra_deploy_commands(tmp_path, monkeypatch, releases: list[dict], agent_values: str,
                           routes: Optional[list[dict]] = None, **runner_kw) -> list[str]:
    """`zelkor deploy` of `desk` against a mocked Aegra platform; returns the helm/kubectl commands."""
    _project(tmp_path, monkeypatch)
    seen: list[list[str]] = []
    if routes is None:
        routes = [_gw_route("rt-crewai-zelkor-agent-route", "agents-b")]
    try:
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform", all_tools=True,
                     runner=_aegra_runner(seen, releases, agent_values, routes, **runner_kw))
    except RuntimeError:
        pass  # the mocked rollout never reports ready; the upgrades already ran
    return [" ".join(a) for a in seen]


HOLDER = [{"name": "desk", "namespace": "default", "chart": "zelkor-agent-2.4.4"}]
DESK_HOLDS = "platform:\n  releaseName: zelkor-platform\n  namespace: default\nsharedRoute:\n  asDefault: true\n"


def test_redeploying_the_default_holder_skips_the_platform_upgrade(tmp_path, monkeypatch):
    cmds = _aegra_deploy_commands(tmp_path, monkeypatch, HOLDER, DESK_HOLDS)
    assert any("upgrade --install desk" in c for c in cmds)
    assert not any("attachDefaultRoute=false" in c for c in cmds)


def test_agent_routes_in_other_namespaces_keep_the_front_door(tmp_path, monkeypatch):
    # rt-crewai lives in agents-b: a first deploy of desk must not take `/` from the Aegra front door
    cmds = _aegra_deploy_commands(tmp_path, monkeypatch, [], "")
    assert any("get httproute -A" in c for c in cmds)
    assert any("upgrade --install desk" in c for c in cmds)
    assert not any("attachDefaultRoute=false" in c for c in cmds)


def test_another_platforms_agent_routes_do_not_block_the_first_agent(tmp_path, monkeypatch):
    routes = [_gw_route("x-zelkor-agent-route", "zelkor2", gateway="zelkor-platform-gateway", gw_ns="zelkor2")]
    cmds = _aegra_deploy_commands(tmp_path, monkeypatch, [], "", routes=routes)
    assert sum("attachDefaultRoute=false" in c for c in cmds) == 1


def test_scoped_rbac_route_listing_falls_back_to_the_platform_namespace(tmp_path, monkeypatch):
    routes = [_gw_route("rt-crewai-zelkor-agent-route", "default")]
    cmds = _aegra_deploy_commands(tmp_path, monkeypatch, [], "", routes=routes, routes_all_namespaces_rc=1)
    assert any(c.endswith("get httproute -o json") for c in cmds)
    # the namespaced listing still sees rt-crewai, so desk does not take `/` from Aegra
    assert not any("attachDefaultRoute=false" in c for c in cmds)


def test_first_agent_takes_the_front_door_once(tmp_path, monkeypatch):
    cmds = _aegra_deploy_commands(tmp_path, monkeypatch, [], "", routes=[])
    assert sum("attachDefaultRoute=false" in c for c in cmds) == 1


def _default_route_values(tmp_path, as_default: bool) -> Path:
    f = tmp_path / "values.yaml"
    f.write_text(f"graphId: desk\nruntime: aegra\nimage:\n  repository: ghcr.io/acme/desk\n  tag: '1'\n"
                 f"sharedRoute:\n  asDefault: {str(as_default).lower()}\n", encoding="utf-8")
    return f


def _catalog_commands(tmp_path, monkeypatch, releases: list[dict], agent_values: str) -> list[str]:
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    seen: list[list[str]] = []
    try:
        deploy_from_values(values_path=_default_route_values(tmp_path, True),
                           env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                           agent_chart=ROOT / "charts" / "zelkor-agent",
                           platform_chart=ROOT / "charts" / "zelkor-platform", skip_build=True,
                           runner=_aegra_runner(seen, releases, agent_values, []))
    except RuntimeError as exc:
        if "already serves" in str(exc):
            raise
    return [" ".join(a) for a in seen]


def test_catalog_entry_cannot_claim_a_held_default(tmp_path, monkeypatch):
    other = [{"name": "rt-pydantic", "namespace": "default", "chart": "zelkor-agent-2.4.4"}]
    with pytest.raises(RuntimeError, match="rt-pydantic already serves"):
        _catalog_commands(tmp_path, monkeypatch, other, DESK_HOLDS)


def test_catalog_redeploy_of_the_holder_skips_the_platform_upgrade(tmp_path, monkeypatch):
    cmds = _catalog_commands(tmp_path, monkeypatch, HOLDER, DESK_HOLDS)
    assert any("upgrade --install desk" in c for c in cmds)
    assert not any("attachDefaultRoute=false" in c for c in cmds)


def test_undeploy_leaves_the_front_door_alone_while_another_release_holds_it(tmp_path, monkeypatch, capsys):
    _project(tmp_path, monkeypatch)
    releases = HOLDER + [{"name": "rt-pydantic", "namespace": "default", "chart": "zelkor-agent-2.4.4"}]
    seen: list[list[str]] = []
    code = cmd_undeploy(tmp_path, Env(name="local", kube_context="kind-zelkor", namespace="default"),
                        platform_chart=ROOT / "charts" / "zelkor-platform",
                        runner=_aegra_runner(seen, releases, DESK_HOLDS, []))
    assert code == 0
    assert not any("attachDefaultRoute=true" in " ".join(a) for a in seen)
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["restored_default"] is False


def test_agent_deployment_name_matches_helm_fullname():
    assert agent_deployment_name("agent") == "agent-zelkor-agent"
    assert agent_deployment_name("desk") == "desk-zelkor-agent"
    assert agent_deployment_name("zelkor-agent") == "zelkor-agent"
    assert agent_deployment_name("my-zelkor-agent") == "my-zelkor-agent"


def test_missing_extra_registrations_detects_unregistered_tools():
    values = {"workspace": {"tools": {"extraBackends": [{"name": "one", "service": {"name": "one", "port": 8080}}]}}}
    missing = missing_extra_registrations(({"name": "two", "url": "http://two:8080"},), values)
    assert len(missing) == 1
    assert missing[0]["name"] == "two"
    snippet = extra_backend_overlay_snippet("acme", "http://acme-mcp:8080")
    assert "        service:\n" in snippet and "          name: acme\n" in snippet
    assert "          name: acme-mcp\n" not in snippet
    assert "expose acme-mcp as a Service named 'acme'" in snippet
    tavily = extra_backend_overlay_snippet("tavily", "https://mcp.tavily.com/mcp")
    assert "fqdn:" in tavily
    assert "hostname: mcp.tavily.com" in tavily
    assert "port: 443" in tavily
    assert "path: /mcp" in tavily
    assert "service:" not in tavily


def test_deploy_agent_fails_when_tools_json_extra_not_on_platform(tmp_path):
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    (tmp_path / "tools.json").write_text('[{"name": "acme", "url": "http://acme:8080"}]', encoding="utf-8")
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")

    def runner(argv, **_kwargs):
        stdout = ""
        if "helm" in argv and "list" in argv:
            stdout = '[{"name": "zelkor-platform", "chart": "zelkor-platform-2.2.1", "status": "deployed"}]'
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = "workspace:\n  tools:\n    extraBackends: []\n"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    with pytest.raises(RuntimeError, match="does not mutate the platform"):
        deploy_agent(
            root=tmp_path,
            env=env,
            push=False,
            skip_build=True,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            runner=runner,
        )


def test_env_add_list_use(tmp_path):
    store = tmp_path / "envs.yaml"
    add_env(Env(name="staging", kube_context="staging-eks", namespace="zelkor"), store_path=store)
    env = resolve_env(name="staging", store_path=store)
    assert env.kube_context == "staging-eks"
    assert env.namespace == "zelkor"
    text = store.read_text(encoding="utf-8")
    assert "localhost" not in text
    assert "dev-key" not in text


def test_init_writes_deploy_first(tmp_path):
    assert main(["init", str(tmp_path)]) == 0
    agent = json.loads((tmp_path / "agent.json").read_text(encoding="utf-8"))
    assert agent["name"] == "agent"
    assert "servicenow" not in (tmp_path / "AGENTS.md").read_text().lower()
    assert not (tmp_path / "tools.json").exists()


def test_paid_verbs_fail_closed():
    for verb in ("login", "team", "budget", "audit", "whoami", "license"):
        code = main([verb])
        assert code == 2


def test_undeploy_logs_helm_and_kubectl(tmp_path, capsys):
    store = tmp_path / "envs.yaml"
    add_env(Env(name="local", kube_context="kind-zelkor", namespace="default"), store_path=store)
    (tmp_path / "agent.json").write_text('{"name": "agent"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    seen: list[list[str]] = []

    def runner(argv, **_kwargs):
        seen.append(list(argv))
        joined = " ".join(argv)
        stdout = ""
        if "helm" in argv and "list" in argv:
            stdout = json.dumps(
                [{"name": "zelkor-platform", "chart": "zelkor-platform-1.0.0", "status": "deployed"}]
            )
        elif "helm" in argv and "get" in argv and "values" in argv and "zelkor-platform" in argv:
            stdout = "gateway:\n  hosts:\n    agents: agents.example\n"
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = "sharedRoute:\n  asDefault: true\n"
        elif "helm" in argv and "uninstall" in argv:
            stdout = ""
        elif "helm" in argv and "upgrade" in argv:
            stdout = ""
        elif "get" in argv and "deploy" in argv:
            stdout = json.dumps(
                {
                    "items": [
                        {
                            "metadata": {
                                "name": "zelkor-platform-aegra",
                                "labels": {"app.kubernetes.io/component": "aegra"},
                            },
                            "spec": {
                                "template": {
                                    "spec": {
                                        "containers": [
                                            {
                                                "env": [
                                                    {"name": "DATABASE_URL", "value": "postgresql://x"},
                                                    {"name": "OPENAI_BASE_URL", "value": "http://gw/v1"},
                                                    {"name": "MCP_URL", "value": "http://mcp:8080"},
                                                    {"name": "OPENAI_API_KEY", "value": "k"},
                                                ]
                                            }
                                        ]
                                    }
                                }
                            },
                        }
                    ]
                }
            )
        elif "get" in argv and "svc" in argv:
            stdout = json.dumps({"items": []})
        elif "get" in argv and "httproute" in argv:
            stdout = json.dumps({"items": []})
        elif "logs" in argv:
            stdout = "ready\n"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    platform_chart = str(ROOT / "charts" / "zelkor-platform")
    assert (
        main(
            [
                "--store",
                str(store),
                "--env",
                "local",
                "--platform-chart",
                platform_chart,
                "undeploy",
                str(tmp_path),
            ],
            runner=runner,
        )
        == 0
    )
    joined = [" ".join(a) for a in seen]
    assert any("uninstall" in j and " agent " in f" {j} " for j in joined)
    # the schema-valid V2 key (aegra.* is a V1 key the chart rejects), same as deploy flips
    assert any("workload.agents.attachDefaultRoute=true" in j for j in joined)
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1])["restored_default"] is True

    seen.clear()
    assert (
        main(
            [
                "--store",
                str(store),
                "--env",
                "local",
                "logs",
                "--no-follow",
                "--tail",
                "20",
                str(tmp_path),
            ],
            runner=runner,
        )
        == 0
    )
    log_cmd = " ".join(seen[-1])
    assert "logs" in log_cmd
    assert "deployment/agent-zelkor-agent" in log_cmd
    assert "--tail" in log_cmd
    assert "-f" not in seen[-1]
    assert "ready" in capsys.readouterr().out


def test_version_without_env(capsys):
    assert main(["version"]) == 0
    out = capsys.readouterr().out
    assert "zelkor" in out


def test_doctor_status_mocked_kube(tmp_path, capsys):
    store = tmp_path / "envs.yaml"
    add_env(Env(name="local", kube_context="kind-zelkor", namespace="default"), store_path=store)

    def runner(argv, **kwargs):
        joined = " ".join(argv)
        stdout = ""
        if "helm" in argv and "list" in argv:
            stdout = json.dumps(
                [{"name": "zelkor-platform", "chart": "zelkor-platform-1.0.0", "status": "deployed"}]
            )
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = "gateway:\n  hosts:\n    agents: agents.example\n"
        elif "get" in argv and "deploy" in argv:
            stdout = json.dumps(
                {
                    "items": [
                        {
                            "metadata": {
                                "name": "zelkor-platform-aegra",
                                "labels": {"app.kubernetes.io/component": "aegra"},
                            },
                            "spec": {
                                "template": {
                                    "spec": {
                                        "containers": [
                                            {
                                                "env": [
                                                    {"name": "DATABASE_URL", "value": "postgresql://x"},
                                                    {"name": "OPENAI_BASE_URL", "value": "http://gw/v1"},
                                                    {"name": "MCP_URL", "value": "http://mcp:8080"},
                                                    {"name": "OPENAI_API_KEY", "value": "k"},
                                                ]
                                            }
                                        ]
                                    }
                                }
                            },
                        }
                    ]
                }
            )
        elif "get" in argv and "svc" in argv:
            stdout = json.dumps({"items": []})
        elif "get" in argv and "httproute" in argv:
            stdout = json.dumps(
                {
                    "items": [
                        {
                            "metadata": {"name": "zelkor-platform-aegra-route"},
                            "spec": {"hostnames": ["agents.example"], "parentRefs": [{"name": "zelkor-platform-gateway"}]},
                        }
                    ]
                }
            )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    assert main(["--store", str(store), "--env", "local", "doctor"], runner=runner) == 0
    out = capsys.readouterr().out
    assert "CE license: n/a" in out
    assert main(["--store", str(store), "--env", "local", "status"], runner=runner) == 0


def test_default_llm_model_from_nemo_when_aegra_env_empty():
    assert default_llm_model_from({}, {"guardrails": {"nemo": {"model": "gpt-oss:20b"}}}) == "gpt-oss:20b"
    assert default_llm_model_from({"DEFAULT_LLM_MODEL": "openai/gpt-4o-mini"}, {"guardrails": {"nemo": {"model": "gpt-oss:20b"}}}) == "openai/gpt-4o-mini"
    assert default_llm_model_from({}, {"aiGateway": {"defaultModel": "qwen3:8b"}}) == "qwen3:8b"
    assert default_llm_model_from({}, {"guardrails": {"nemo": {"model": "gpt-oss:20b"}}, "aiGateway": {"defaultModel": "qwen3:8b"}}) == "gpt-oss:20b"
    assert default_llm_model_from({}, {"langfuse": {"surfaces": {"llmConnection": {"models": ["gpt-oss:20b"]}}}}) == "gpt-oss:20b"
    assert default_llm_model_from({}, {"workspace": {"models": {"defaultModel": "gpt-oss:20b"}}}) == "gpt-oss:20b"


def test_in_cluster_openai_base_url_uses_ai_gateway_service():
    def runner(argv, **_kwargs):
        stdout = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "zelkor-platform-ai-gateway"},
                        "spec": {"ports": [{"port": 80}]},
                    }
                ]
            }
        )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    assert in_cluster_openai_base_url(env, runner=runner) == "http://zelkor-platform-ai-gateway:80/v1"


def test_rewrite_in_cluster_url_adds_platform_ns():
    assert (
        rewrite_in_cluster_url("postgresql://u:p@zelkor-platform-postgresql:5432/aegra", "zelkor")
        == "postgresql://u:p@zelkor-platform-postgresql.zelkor.svc.cluster.local:5432/aegra"
    )
    assert (
        rewrite_in_cluster_url("http://already.zelkor.svc:80", "zelkor")
        == "http://already.zelkor.svc.cluster.local:80"
    )


def test_bind_worker_urls_use_ai_gateway_fqdn_not_envoy():
    info = PlatformInfo(release="zelkor-platform", mcp_url="http://zelkor-platform-mcp")
    bind_worker_to_agent_namespace(info, "gptr", "zelkor")
    assert info.openai_base_url == "http://zelkor-platform-ai-gateway.zelkor.svc.cluster.local:80/v1"
    assert "envoy-gateway-system" not in info.openai_base_url
    assert info.mcp_url == "http://zelkor-platform-mcp.zelkor.svc.cluster.local"
    same = PlatformInfo(release="zelkor-platform", openai_base_url="http://zelkor-platform-ai-gateway:80/v1")
    bind_worker_to_agent_namespace(same, "zelkor", "zelkor")
    assert same.openai_base_url == "http://zelkor-platform-ai-gateway:80/v1"


def test_env_for_namespace_keeps_context():
    env = Env(name="demo", kube_context="k3s", namespace="zelkor", kubeconfig="/tmp/kc")
    other = env_for_namespace(env, "gptr")
    assert other.namespace == "gptr"
    assert other.kube_context == "k3s"
    assert env_for_namespace(env, "zelkor") is env


def test_auth_values_copy_platform_jwt_contract():
    info = PlatformInfo(
        jwt_issuer="https://issuer.example",
        jwt_audiences=["zelkor"],
        jwt_jwks_configmap="zelkor-platform-tenant-jwks",
        jwt_tenant_claims=["tenant_id", "sub"],
    )
    auth = auth_values(info)
    assert auth["issuer"] == "https://issuer.example"
    assert auth["audiences"] == ["zelkor"]
    assert auth["jwksConfigMap"] == "zelkor-platform-tenant-jwks"
    assert auth["tenantClaims"] == ["tenant_id", "sub"]


def test_upgrade_text_constant():
    assert "Pro" in UPGRADE


def _no_aegra_runner(captured: dict, *, platform_extra: str = "", top_extra: str = "",
                     envoy_host_network: bool = True):
    """A platform with NO Aegra deployment (perimeter shape): the tenant-JWT contract lives only
    in the platform's own Helm values (Finding A) — an Aegra-shaped mock would hide that."""
    import yaml as _yaml

    def runner(argv, **_kwargs):
        captured.setdefault("commands", []).append(list(argv))
        if "helm" in argv and "upgrade" in argv and "-f" in argv:
            captured["overlay"] = _yaml.safe_load(Path(argv[argv.index("-f") + 1]).read_text(encoding="utf-8"))
        stdout = ""
        if "helm" in argv and "list" in argv:
            stdout = json.dumps([{"name": "zelkor-platform", "chart": "zelkor-platform-2.5.0", "status": "deployed"}])
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = (
                "gateway:\n  hosts:\n    agents: agents.example\n"
                f"{top_extra}"
                "platform:\n  tenants:\n    jwt:\n"
                "      issuer: https://local.zelkor.invalid\n"
                "      audiences:\n      - zelkor\n"
                f"{platform_extra}"
            )
        elif "get" in argv and "nodes" in argv:
            stdout = "172.22.0.2 10.244.0.0/24\n"
        elif "get" in argv and "pods" in argv and any("owning-gateway-namespace" in a for a in argv):
            stdout = "true" if envoy_host_network else "false"
        elif "get" in argv and "deploy" in argv:
            stdout = json.dumps({"items": []})  # perimeter: no Aegra
        elif "get" in argv and ("svc" in argv or "httproute" in argv):
            stdout = json.dumps({"items": []})
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    return runner


def _deploy_overlay(tmp_path, monkeypatch, *, egress_only: bool,
                    platform_extra: str = "", top_extra: str = "",
                    envoy_host_network: bool = True) -> dict:
    """Run `zelkor deploy` on a deploy-first project against a mocked no-Aegra platform; return the overlay."""
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    captured: dict = {}
    runner = _no_aegra_runner(captured, platform_extra=platform_extra, top_extra=top_extra,
                              envoy_host_network=envoy_host_network)
    try:
        deploy_agent(
            root=tmp_path, env=env, push=False, skip_build=True,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            runner=runner, egress_only=egress_only, all_tools=True,
        )
    except RuntimeError:
        pass  # the mocked rollout never reports ready; the overlay is captured at helm upgrade
    assert "overlay" in captured, "helm upgrade was not reached"
    return captured["overlay"]


def _egress_only_overlay(tmp_path, monkeypatch, *, platform_extra: str = "", top_extra: str = "") -> dict:
    return _deploy_overlay(tmp_path, monkeypatch, egress_only=True,
                           platform_extra=platform_extra, top_extra=top_extra)


PERIMETER = "profile: perimeter\n"


def _assert_stateless_wrap(ov: dict) -> None:
    assert ov["runtime"] == "a2a"
    assert ov["sidecar"]["stateless"] is True
    assert ov["platform"]["databaseUrl"] == "" and ov["platform"]["valkeyUrl"] == ""
    assert ov["security"]["networkPolicies"]["enabled"] is True


def test_plain_deploy_on_perimeter_platform_wraps_statelessly(tmp_path, monkeypatch):
    # P0: the CLI reads the platform's profile; the user does not need to know --egress-only.
    ov = _deploy_overlay(tmp_path, monkeypatch, egress_only=False, top_extra=PERIMETER)
    _assert_stateless_wrap(ov)
    # perimeter forces NetworkPolicies on, so kind's hostNetwork Envoy sources are allowed in
    assert ov["security"]["networkPolicies"]["hostNetworkGatewayCIDRs"] == ["10.244.0.1/32", "172.22.0.2/32"]


def test_nodeport_envoy_on_kind_gets_no_node_cidrs(tmp_path, monkeypatch):
    # Current kind-config runs Envoy as a NodePort pod: namespace selectors match it, no node exception.
    ov = _deploy_overlay(tmp_path, monkeypatch, egress_only=False, top_extra=PERIMETER,
                         envoy_host_network=False)
    assert ov["security"]["networkPolicies"]["enabled"] is True
    assert "hostNetworkGatewayCIDRs" not in ov["security"]["networkPolicies"]


def test_langgraph_project_on_perimeter_fails_before_any_upgrade(tmp_path, monkeypatch):
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "langgraph.json").write_text('{"graphs": {"desk": "./agent.py:graph"}}', encoding="utf-8")
    (tmp_path / "agent.py").write_text("graph = None\n", encoding="utf-8")
    captured: dict = {}
    with pytest.raises(RuntimeError, match="profile=perimeter") as err:
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform", all_tools=True,
                     runner=_no_aegra_runner(captured, top_extra=PERIMETER))
    assert "--runtime" not in str(err.value)  # names no flag the user never passed
    assert not any("upgrade" in c for c in captured["commands"])


def test_explicit_egress_only_on_langgraph_project_explains_the_wrap(tmp_path):
    (tmp_path / "langgraph.json").write_text('{"graphs": {"desk": "./agent.py:graph"}}', encoding="utf-8")
    (tmp_path / "agent.py").write_text("graph = None\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="--egress-only runs the agent behind the stateless sidecar"):
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, egress_only=True, all_tools=True, runner=_no_cluster,
                     agent_chart=ROOT / "charts" / "zelkor-agent", platform_chart=ROOT / "charts" / "zelkor-platform")


def _catalog_values(tmp_path, runtime: str = "") -> Path:
    values = tmp_path / "values.yaml"
    values.write_text("graphId: researcher\n" + (f"runtime: {runtime}\n" if runtime else "")
                      + "image:\n  repository: ghcr.io/acme/researcher\n  tag: '1.0.0'\n", encoding="utf-8")
    return values


def test_deploy_f_on_perimeter_platform_wraps_statelessly(tmp_path, monkeypatch):
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    captured: dict = {}
    try:
        deploy_from_values(values_path=_catalog_values(tmp_path, "a2a"),
                           env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                           agent_chart=ROOT / "charts" / "zelkor-agent",
                           platform_chart=ROOT / "charts" / "zelkor-platform",
                           runner=_no_aegra_runner(captured, top_extra=PERIMETER))
    except RuntimeError:
        pass
    _assert_stateless_wrap(captured["overlay"])


def test_deploy_f_honours_egress_only_on_full(tmp_path, monkeypatch):
    # `deploy -f --egress-only` used to drop the flag silently.
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    captured: dict = {}
    try:
        deploy_from_values(values_path=_catalog_values(tmp_path, "a2a"), egress_only=True,
                           env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                           agent_chart=ROOT / "charts" / "zelkor-agent",
                           platform_chart=ROOT / "charts" / "zelkor-platform",
                           runner=_no_aegra_runner(captured))
    except RuntimeError:
        pass
    _assert_stateless_wrap(captured["overlay"])


def test_deploy_f_aegra_catalog_entry_on_perimeter_fails_clearly(tmp_path, monkeypatch):
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    captured: dict = {}
    with pytest.raises(RuntimeError, match="profile=perimeter"):
        deploy_from_values(values_path=_catalog_values(tmp_path),
                           env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                           agent_chart=ROOT / "charts" / "zelkor-agent",
                           platform_chart=ROOT / "charts" / "zelkor-platform",
                           runner=_no_aegra_runner(captured, top_extra=PERIMETER))
    assert not any("upgrade" in c for c in captured["commands"])


OTLP_VALUES = "  telemetry:\n    otlp:\n      endpoint: http://otel-collector.monitoring.svc:4318\n      headers: x-team=abc\n"


def test_deploy_agent_egress_only_routes_traces_via_platform_relay(tmp_path, monkeypatch):
    # CE-15a-3: the sidecar exports through the platform's OTLP relay; the agent overlay never
    # carries the collector address/headers and opens no collector egress.
    ov = _egress_only_overlay(tmp_path, monkeypatch, platform_extra=OTLP_VALUES)
    assert ov["platform"]["otlp"] is True
    assert not {"otlpEndpoint", "otlpHeaders"} & set(ov["platform"])
    assert "otlpCollectorCIDRs" not in ov["security"]["networkPolicies"]


def test_deploy_agent_egress_only_without_relay_sets_no_otlp(tmp_path, monkeypatch):
    assert "otlp" not in _egress_only_overlay(tmp_path, monkeypatch)["platform"]
    # no AI gateway -> no consumer key -> the platform renders no relay
    ov = _egress_only_overlay(tmp_path, monkeypatch, platform_extra=OTLP_VALUES,
                              top_extra="aiGateway:\n  enabled: false\n")
    assert "otlp" not in ov["platform"]


def test_deploy_agent_egress_only_overlay(tmp_path, monkeypatch):
    ov = _egress_only_overlay(tmp_path, monkeypatch)
    assert ov["runtime"] == "a2a"  # egress-only promotes aegra -> a2a (needs a sidecar bridge)
    assert ov["sidecar"]["stateless"] is True
    assert ov["platform"]["databaseUrl"] == ""
    assert ov["platform"]["valkeyUrl"] == ""
    assert ov["security"]["networkPolicies"]["enabled"] is True
    # Finding A: the sidecar's tenant-JWT contract is wired from platform values,
    # not from a (non-existent in perimeter) Aegra deployment.
    assert ov["auth"]["issuer"] == "https://local.zelkor.invalid"
    assert ov["auth"]["audiences"] == ["zelkor"]
    assert ov["auth"]["jwksConfigMap"] == "zelkor-platform-tenant-jwks"


def test_deploy_agent_egress_only_without_jwt_contract_fails_clearly(tmp_path):
    # Perimeter with no Aegra AND no tenant-JWT in platform values: the egress-only
    # wrap must stop with guidance, not let the sidecar fail-close at startup (Finding A).
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")

    def runner(argv, **_kwargs):
        stdout = ""
        if "helm" in argv and "list" in argv:
            stdout = json.dumps([{"name": "zelkor-platform", "chart": "zelkor-platform-2.5.0", "status": "deployed"}])
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = "gateway:\n  hosts:\n    agents: agents.example\n"  # no platform.tenants.jwt
        elif "get" in argv and ("deploy" in argv or "svc" in argv or "httproute" in argv):
            stdout = json.dumps({"items": []})
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    with pytest.raises(RuntimeError, match="tenant-JWT contract"):
        deploy_agent(
            root=tmp_path, env=env, push=False, skip_build=True,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            runner=runner, egress_only=True, all_tools=True,
        )


def test_deploy_agent_rejects_approval_threshold_on_ce(tmp_path):
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    env = Env(name="prod", kube_context="k3s", namespace="zelkor")
    with pytest.raises(RuntimeError, match="Pro"):
        deploy_agent(
            root=tmp_path,
            env=env,
            push=False,
            skip_build=True,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            approval_threshold="0.5",
            runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}", stderr=""),
        )


def test_deploy_agent_requires_registry_off_kind(tmp_path, monkeypatch):
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    monkeypatch.delenv("ZELKOR_IMAGE_REGISTRY", raising=False)
    env = Env(name="prod", kube_context="k3s", namespace="zelkor")
    with pytest.raises(RuntimeError, match="ZELKOR_IMAGE_REGISTRY"):
        deploy_agent(
            root=tmp_path,
            env=env,
            push=False,
            skip_build=True,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}", stderr=""),
        )


def _discover_runner(captured: dict | None = None):
    captured = captured if captured is not None else {}

    def runner(argv, **_kwargs):
        captured.setdefault("commands", []).append(list(argv))
        if captured is not None and "upgrade" in argv and "--install" in argv:
            idx = argv.index("-f")
            captured["values"] = Path(argv[idx + 1]).read_text(encoding="utf-8")
            captured["argv"] = list(argv)
        stdout = ""
        if "helm" in argv and "list" in argv:
            stdout = json.dumps(
                [{"name": "zelkor-platform", "chart": "zelkor-platform-2.2.1", "status": "deployed"}]
            )
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = "gateway:\n  hosts:\n    agents: agents.example.com\n"
        elif "get" in argv and "deploy" in argv and "-l" not in argv:
            stdout = json.dumps(
                {
                    "kind": "Deployment",
                    "metadata": {"generation": 1},
                    "spec": {"replicas": 1},
                    "status": {
                        "observedGeneration": 1,
                        "updatedReplicas": 1,
                        "availableReplicas": 1,
                    },
                }
            )
        elif "get" in argv and "deploy" in argv:
            stdout = json.dumps(
                {
                    "items": [
                        {
                            "metadata": {
                                "name": "zelkor-platform-aegra",
                                "labels": {"app.kubernetes.io/component": "aegra"},
                            },
                            "spec": {
                                "template": {
                                    "spec": {
                                        "containers": [
                                            {
                                                "env": [
                                                    {"name": "DATABASE_URL", "value": "postgresql://x"},
                                                    {"name": "OPENAI_BASE_URL", "value": "http://gw/v1"},
                                                    {"name": "MCP_URL", "value": "http://mcp:8080"},
                                                    {"name": "OPENAI_API_KEY", "value": "cluster-consumer"},
                                                    {"name": "REDIS_URL", "value": "redis://valkey:6379"},
                                                ]
                                            }
                                        ]
                                    }
                                }
                            },
                        }
                    ]
                }
            )
        elif "get" in argv and "rs" in argv:
            stdout = json.dumps({"items": []})
        elif "get" in argv and "svc" in argv:
            stdout = json.dumps({"items": []})
        elif "get" in argv and "httproute" in argv:
            stdout = json.dumps({"items": []})
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    return runner


def test_merge_catalog_values_file_wins():
    file_values = {
        "graphId": "gpt-researcher",
        "runtimeClassName": "gvisor",
        "image": {"repository": "ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher", "tag": "2.2.1"},
        "extraEnv": [{"name": "FOO", "value": "bar"}],
        "platform": {"releaseName": ""},
        "sharedRoute": {"host": ""},
    }
    discovered = {
        "platform": {"releaseName": "zelkor-platform", "consumerKey": "cluster-consumer"},
        "sharedRoute": {"host": "agents.example.com", "asDefault": True},
        "auth": {"issuer": "https://issuer.example"},
    }
    merged = merge_catalog_values(file_values, discovered)
    assert merged["graphId"] == "gpt-researcher"
    assert merged["runtimeClassName"] == "gvisor"
    assert merged["image"]["repository"].endswith("zelkor-armored-gpt-researcher")
    assert merged["extraEnv"] == [{"name": "FOO", "value": "bar"}]
    assert merged["platform"]["releaseName"] == "zelkor-platform"
    assert merged["sharedRoute"]["host"] == "agents.example.com"
    assert "asDefault" not in merged["sharedRoute"]
    assert merged["auth"]["issuer"] == "https://issuer.example"


def test_deploy_ready_false_on_progress_deadline_without_replicas():
    dep = {
        "kind": "Deployment",
        "metadata": {"generation": 2},
        "spec": {"replicas": 1},
        "status": {
            "observedGeneration": 2,
            "updatedReplicas": 0,
            "availableReplicas": 0,
            "conditions": [{"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}],
        },
    }
    assert _deploy_ready(dep) is False
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    calls = {"deploy": 0}

    def runner(argv, **_kwargs):
        if "rs" in argv:
            return SimpleNamespace(returncode=0, stdout='{"items":[]}', stderr="")
        if "pods" in argv:
            return SimpleNamespace(returncode=0, stdout='{"items":[]}', stderr="")
        if "delete" in argv:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "logs" in argv:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        calls["deploy"] += 1
        if calls["deploy"] == 1:
            return SimpleNamespace(returncode=0, stdout=json.dumps(dep), stderr="")
        ready = dict(dep)
        ready["status"] = {
            "observedGeneration": 2,
            "updatedReplicas": 1,
            "availableReplicas": 1,
            "conditions": [{"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}],
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(ready), stderr="")

    _wait_agent_rollout(env, "gpt-researcher", runner=runner, timeout_sec=5)
    assert calls["deploy"] >= 2


def test_prune_stale_agent_pods_deletes_old_hash():
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    deleted: list[str] = []

    def runner(argv, **_kwargs):
        if "rs" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "annotations": {"deployment.kubernetes.io/revision": "7"},
                                    "labels": {"pod-template-hash": "oldhash"},
                                }
                            },
                            {
                                "metadata": {
                                    "annotations": {"deployment.kubernetes.io/revision": "8"},
                                    "labels": {"pod-template-hash": "newhash"},
                                }
                            },
                        ]
                    }
                ),
                stderr="",
            )
        if "get" in argv and "pods" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "name": "gpt-researcher-zelkor-agent-oldhash-a",
                                    "labels": {"pod-template-hash": "oldhash"},
                                }
                            },
                            {
                                "metadata": {
                                    "name": "gpt-researcher-zelkor-agent-newhash-b",
                                    "labels": {"pod-template-hash": "newhash"},
                                }
                            },
                        ]
                    }
                ),
                stderr="",
            )
        if "delete" in argv:
            deleted.append(argv[argv.index("pod") + 1] if "pod" in argv else "")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    _prune_stale_agent_pods(env, "gpt-researcher", runner=runner)
    assert deleted == ["gpt-researcher-zelkor-agent-oldhash-a"]


def test_pod_wait_summary_skips_stale_hash():
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")

    def runner(argv, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "items": [
                        {
                            "metadata": {
                                "name": "old-dev",
                                "labels": {"pod-template-hash": "7644b84487"},
                            },
                            "status": {
                                "phase": "Pending",
                                "containerStatuses": [
                                    {
                                        "state": {
                                            "waiting": {
                                                "reason": "ImagePullBackOff",
                                                "message": "zelkor-armored-gpt-researcher:dev",
                                            }
                                        }
                                    }
                                ],
                            },
                        },
                        {
                            "metadata": {
                                "name": "new-220",
                                "labels": {"pod-template-hash": "859c9c7f89"},
                            },
                            "status": {"phase": "Running", "containerStatuses": []},
                        },
                    ]
                }
            ),
            stderr="",
        )

    text = _pod_wait_summary(env, "gpt-researcher", runner=runner, template_hash="859c9c7f89")
    assert "new-220" in text
    assert "old-dev" not in text
    assert ":dev" not in text


def test_wait_agent_rollout_logs_current_pod(caplog):
    import logging

    caplog.set_level(logging.INFO)
    dep = {
        "kind": "Deployment",
        "metadata": {"generation": 2},
        "spec": {"replicas": 1},
        "status": {
            "observedGeneration": 2,
            "updatedReplicas": 1,
            "availableReplicas": 0,
            "conditions": [{"type": "Progressing", "status": "True", "reason": "ReplicaSetUpdated"}],
        },
    }
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    calls = {"deploy": 0}

    def runner(argv, **_kwargs):
        if "rs" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "annotations": {"deployment.kubernetes.io/revision": "10"},
                                    "labels": {"pod-template-hash": "5bd684f8b5"},
                                }
                            }
                        ]
                    }
                ),
                stderr="",
            )
        if "logs" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout="Graph factory 'graph' accepts 2 parameters but neither is annotated\n",
                stderr="",
            )
        if "pods" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "name": "gpt-researcher-zelkor-agent-5bd684f8b5-xxw7w",
                                    "labels": {"pod-template-hash": "5bd684f8b5"},
                                },
                                "status": {"phase": "Running", "containerStatuses": []},
                            }
                        ]
                    }
                ),
                stderr="",
            )
        if "delete" in argv:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        calls["deploy"] += 1
        if calls["deploy"] == 1:
            return SimpleNamespace(returncode=0, stdout=json.dumps(dep), stderr="")
        ready = dict(dep)
        ready["status"] = {
            "observedGeneration": 2,
            "updatedReplicas": 1,
            "availableReplicas": 1,
            "conditions": [{"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}],
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(ready), stderr="")

    _wait_agent_rollout(env, "gpt-researcher", runner=runner, timeout_sec=5)
    joined = "\n".join(r.message for r in caplog.records)
    assert "pod logs gpt-researcher-zelkor-agent-5bd684f8b5-xxw7w" in joined
    assert "Graph factory" in joined


def test_kube_argv_sets_request_timeout():
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    kube = kube_argv(env, "get", "ns")
    helm = helm_argv(env, "list", "-o", "json")
    assert kube[:3] == ["kubectl", "--request-timeout", "30s"]
    assert helm[:3] == ["helm", "--kube-context", "kind-zelkor"]
    assert "--request-timeout" not in helm
    assert "--context" in kube and "kind-zelkor" in kube


def test_fill_empty_keeps_set_values():
    assert fill_empty({"host": "mine"}, {"host": "theirs", "gatewayName": "gw"}) == {
        "host": "mine",
        "gatewayName": "gw",
    }


def test_deploy_from_values_skips_docker(tmp_path):
    values = tmp_path / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "runtimeClassName: gvisor",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
                "extraEnv: []",
                "platform:",
                "  releaseName: ''",
                "sharedRoute:",
                "  host: ''",
            ]
        ),
        encoding="utf-8",
    )
    env = Env(name="prod", kube_context="k3s", namespace="zelkor")
    captured: dict = {}
    result = deploy_from_values(
        values_path=values,
        env=env,
        agent_chart=ROOT / "charts" / "zelkor-agent",
        platform_chart=ROOT / "charts" / "zelkor-platform",
        runner=_discover_runner(captured),
    )
    assert result["graph_id"] == "gpt-researcher"
    assert result["release"] == "gpt-researcher"
    joined = "\n".join(" ".join(c) for c in captured.get("commands") or [])
    assert "docker" not in joined
    dumped = captured["values"]
    assert "gpt-researcher" in dumped
    assert "gvisor" in dumped
    assert "zelkor-armored-gpt-researcher" in dumped
    assert "agents.example.com" in dumped
    assert "zelkor-platform" in dumped
    assert "cluster-consumer" not in dumped  # key by reference, not a literal


def test_deploy_from_values_fails_when_sibling_tools_json_missing_extra(tmp_path):
    values = tmp_path / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "tools.json").write_text(
        '{"servers": [{"name": "tavily", "url": "https://mcp.tavily.com/mcp"}]}',
        encoding="utf-8",
    )
    env = Env(name="prod", kube_context="k3s", namespace="zelkor")
    with pytest.raises(RuntimeError, match="does not mutate the platform"):
        deploy_from_values(
            values_path=values,
            env=env,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            runner=_discover_runner(),
        )


def test_deploy_from_values_builds_and_kind_loads(tmp_path, monkeypatch):
    values = tmp_path / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    monkeypatch.delenv("ZELKOR_SKIP_BUILD", raising=False)
    monkeypatch.delenv("KIND_CLUSTER", raising=False)
    captured: dict = {}
    result = deploy_from_values(
        values_path=values,
        env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
        agent_chart=ROOT / "charts" / "zelkor-agent",
        platform_chart=ROOT / "charts" / "zelkor-platform",
        runner=_discover_runner(captured),
    )
    assert result["image"].endswith(":2.2.1")
    cmds = captured.get("commands") or []
    build = next(c for c in cmds if c[:2] == ["docker", "build"])
    assert "--progress=plain" in build
    assert str(tmp_path / "Dockerfile") in build
    assert "ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher:2.2.1" in build
    assert any(a.startswith("ZELKOR_AEGRA_DEEP_IMAGE=") for a in build)
    assert str((ROOT / "charts" / "zelkor-agent").resolve().parent.parent) in build
    load = next(c for c in cmds if c[:2] == ["kind", "load"])
    assert "ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher:2.2.1" in load
    assert "zelkor" in load
    assert not any(c[:2] == ["docker", "push"] for c in cmds)


def test_deploy_from_values_skip_build_env(tmp_path, monkeypatch):
    values = tmp_path / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    monkeypatch.setenv("ZELKOR_SKIP_BUILD", "1")
    captured: dict = {}
    deploy_from_values(
        values_path=values,
        env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
        agent_chart=ROOT / "charts" / "zelkor-agent",
        platform_chart=ROOT / "charts" / "zelkor-platform",
        runner=_discover_runner(captured),
    )
    joined = "\n".join(" ".join(c) for c in captured.get("commands") or [])
    assert "docker" not in joined
    assert "kind load" not in joined


def test_deploy_from_values_pushes_off_kind(tmp_path, monkeypatch):
    values = tmp_path / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    monkeypatch.delenv("ZELKOR_SKIP_BUILD", raising=False)
    monkeypatch.setenv("ZELKOR_IMAGE_REGISTRY", "ghcr.io/devopssquaddev")
    captured: dict = {}
    deploy_from_values(
        values_path=values,
        env=Env(name="prod", kube_context="k3s", namespace="zelkor"),
        agent_chart=ROOT / "charts" / "zelkor-agent",
        platform_chart=ROOT / "charts" / "zelkor-platform",
        runner=_discover_runner(captured),
    )
    cmds = captured.get("commands") or []
    assert any(c[:2] == ["docker", "build"] for c in cmds)
    assert any(c[:2] == ["docker", "push"] for c in cmds)
    assert not any(c[:2] == ["kind", "load"] for c in cmds)


def test_deploy_from_values_keeps_values_tag(tmp_path, monkeypatch):
    values = tmp_path / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ZELKOR_IMAGE_TAG", "dev")
    captured: dict = {}
    result = deploy_from_values(
        values_path=values,
        env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
        agent_chart=ROOT / "charts" / "zelkor-agent",
        platform_chart=ROOT / "charts" / "zelkor-platform",
        runner=_discover_runner(captured),
    )
    assert result["image"].endswith(":2.2.1")
    assert ":dev" not in result["image"]
    assert "2.2.1" in captured["values"]


def test_deploy_from_values_rejects_approval_threshold(tmp_path):
    values = tmp_path / "values.yaml"
    values.write_text(
        "graphId: gpt-researcher\nimage:\n  repository: ghcr.io/example/agent\n",
        encoding="utf-8",
    )
    env = Env(name="prod", kube_context="k3s", namespace="zelkor")
    with pytest.raises(RuntimeError, match="Pro"):
        deploy_from_values(
            values_path=values,
            env=env,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            approval_threshold="0.5",
            runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}", stderr=""),
        )


def test_cli_deploy_f_skips_docker_and_detect(tmp_path, capsys, caplog):
    store = tmp_path / "envs.yaml"
    add_env(Env(name="prod", kube_context="k3s", namespace="zelkor"), store_path=store)
    values = tmp_path / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "runtimeClassName: gvisor",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
            ]
        ),
        encoding="utf-8",
    )
    captured: dict = {}
    code = main(
        [
            "--store",
            str(store),
            "--env",
            "prod",
            "--chart",
            str(ROOT / "charts" / "zelkor-agent"),
            "--platform-chart",
            str(ROOT / "charts" / "zelkor-platform"),
            "deploy",
            "-f",
            str(values),
            str(tmp_path),
        ],
        runner=_discover_runner(captured),
    )
    assert code == 0
    joined = "\n".join(" ".join(c) for c in captured.get("commands") or [])
    assert "docker" not in joined
    out = capsys.readouterr().out
    assert "gpt-researcher" in out
    assert "discover platform" in caplog.text
    assert "helm upgrade --install" in caplog.text


def test_cli_deploy_f_builds_on_kind(tmp_path, monkeypatch, capsys, caplog):
    store = tmp_path / "envs.yaml"
    add_env(Env(name="local", kube_context="kind-zelkor", namespace="default"), store_path=store)
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    values = overlay / "values.yaml"
    values.write_text(
        "\n".join(
            [
                "graphId: gpt-researcher",
                "image:",
                "  repository: ghcr.io/devopssquaddev/zelkor-armored-gpt-researcher",
                "  tag: '2.2.1'",
            ]
        ),
        encoding="utf-8",
    )
    (overlay / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    monkeypatch.delenv("ZELKOR_SKIP_BUILD", raising=False)
    monkeypatch.delenv("KIND_CLUSTER", raising=False)
    captured: dict = {}
    code = main(
        [
            "--store",
            str(store),
            "--env",
            "local",
            "--chart",
            str(ROOT / "charts" / "zelkor-agent"),
            "--platform-chart",
            str(ROOT / "charts" / "zelkor-platform"),
            "deploy",
            "-f",
            str(values),
            str(tmp_path),
        ],
        runner=_discover_runner(captured),
    )
    assert code == 0
    cmds = captured.get("commands") or []
    assert any(c[:2] == ["docker", "build"] for c in cmds)
    assert any(c[:2] == ["kind", "load"] for c in cmds)
    assert "building " in caplog.text
    assert "run docker" in caplog.text
    capsys.readouterr()


def test_cli_deploy_overlay_has_no_sandbox_worker_urls():
    text = (ROOT / "cli" / "src" / "zelkor" / "main.py").read_text(encoding="utf-8")
    assert "SANDBOX_WORKER_URLS" not in text
    assert "sandbox_worker_urls" not in text


def test_token_mint_reads_issuer_audiences_and_ttl_from_cluster(monkeypatch, capsys):
    import base64

    import jwt as pyjwt

    from tests.helpers.jwt_keys import generate_rsa_keypair

    kp = generate_rsa_keypair("1")

    def fake_run(cmd, **_kwargs):
        target = " ".join(cmd)
        if " secret " in f" {target} " and "tenant-jwt-signing" in target:
            stdout = json.dumps(
                {
                    "data": {
                        "privateKey": base64.b64encode(kp.private_pem).decode(),
                        "kid": base64.b64encode(b"1").decode(),
                    }
                }
            )
        elif " configmap " in f" {target} " and "tenant-jwks" in target:
            stdout = json.dumps(
                {
                    "metadata": {"annotations": {"zelkor.io/token-ttl": "24h"}},
                    "data": {"jwks": json.dumps(kp.jwks)},
                }
            )
        elif " configmap " in f" {target} " and "tenant-jwt" in target and "tenant-jwks" not in target:
            stdout = json.dumps(
                {
                    "data": {
                        "AUTH_JWT_ISSUER": "https://local.zelkor.invalid",
                        "AUTH_JWT_AUDIENCES": json.dumps(["zelkor"]),
                    }
                }
            )
        else:
            return SimpleNamespace(returncode=1, stdout="", stderr=f"unexpected kubectl: {target}")
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(token_cmd.subprocess, "run", fake_run)
    args = SimpleNamespace(
        release="zelkor-platform",
        namespace="default",
        kubeconfig="",
        context="",
        tenant="Bank_Alpha",
        issuer="",
        audience="",
        ttl="",
        out="",
    )
    monkeypatch.setenv("KUBECONTEXT", "kind-zelkor")
    monkeypatch.delenv("KUBE_CONTEXT", raising=False)
    assert token_cmd.cmd_token_mint(args) == 0
    token = capsys.readouterr().out.strip()
    assert token.startswith("eyJ")
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert claims["iss"] == "https://local.zelkor.invalid"
    assert claims["aud"] == ["zelkor"]
    assert claims["tenant_id"] == "Bank_Alpha"


def test_token_mint_works_in_perimeter_without_tenant_jwt_configmap(monkeypatch, capsys):
    # Perimeter runs no Aegra, so {release}-tenant-jwt ConfigMap is absent. Minting must still
    # succeed when --issuer/--audience are supplied, not hard-fail on the missing CM (Finding C).
    import base64

    from tests.helpers.jwt_keys import generate_rsa_keypair

    kp = generate_rsa_keypair("1")

    def fake_run(cmd, **_kwargs):
        target = " ".join(cmd)
        if " secret " in f" {target} " and "tenant-jwt-signing" in target:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"data": {"privateKey": base64.b64encode(kp.private_pem).decode(),
                          "kid": base64.b64encode(b"1").decode()}}))
        if " configmap " in f" {target} " and "tenant-jwks" in target:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"metadata": {"annotations": {}}, "data": {"jwks": json.dumps(kp.jwks)}}))
        if " configmap " in f" {target} " and "tenant-jwt" in target and "tenant-jwks" not in target:
            return SimpleNamespace(returncode=1, stdout="",
                                   stderr='configmaps "zelkor-platform-tenant-jwt" not found')
        return SimpleNamespace(returncode=1, stdout="", stderr=f"unexpected kubectl: {target}")

    monkeypatch.setattr(token_cmd.subprocess, "run", fake_run)
    args = SimpleNamespace(release="zelkor-platform", namespace="default", kubeconfig="", context="",
                           tenant="tenant-a", issuer="https://local.zelkor.invalid", audience="zelkor",
                           ttl="", out="")
    monkeypatch.setenv("KUBECONTEXT", "kind-zelkor")
    monkeypatch.delenv("KUBE_CONTEXT", raising=False)
    assert token_cmd.cmd_token_mint(args) == 0
    assert capsys.readouterr().out.strip().startswith("eyJ")  # a JWT was printed


def test_token_mint_uses_default_namespace_when_unset(monkeypatch):
    seen_ns: list[str] = []

    def fake_run(cmd, **_kwargs):
        if "-n" in cmd:
            seen_ns.append(cmd[cmd.index("-n") + 1])
        return SimpleNamespace(returncode=1, stdout="", stderr="fail")

    monkeypatch.setattr(token_cmd.subprocess, "run", fake_run)
    args = SimpleNamespace(
        release="zelkor-platform",
        namespace="",
        kubeconfig="",
        context="kind-zelkor",
        tenant="t",
        issuer="https://issuer.example",
        audience="zelkor",
        ttl="1h",
        out="",
    )
    with pytest.raises(RuntimeError):
        token_cmd.cmd_token_mint(args)
    assert seen_ns and seen_ns[0] == "default"


def test_format_run_progress_events_and_custom():
    assert (
        format_run_progress(
            {
                "event": "events",
                "data": {"event": "on_tool_start", "name": "deep_research", "data": {"input": {"q": "secret"}}},
            }
        )
        == "agent: tool deep_research"
    )
    assert "secret" not in (
        format_run_progress(
            {
                "event": "events",
                "data": {"event": "on_chain_start", "name": "researcher", "data": {"input": "secret"}},
            }
        )
        or ""
    )
    assert format_run_progress({"event": "events", "data": {"event": "on_chain_start", "name": "RunnableSequence"}}) is None
    assert (
        format_run_progress({"event": "custom", "data": {"kind": "tool", "name": "deep_research", "phase": "wait", "elapsed_s": 30}})
        == "agent: tool deep_research wait 30s"
    )
    assert format_run_progress({"event": "updates", "data": {"researcher": {"messages": [{"content": "secret"}]}}}) is None



# --- CE-9: explicit MCP tool scope on `zelkor deploy` ----------------------------


def _code_first(tmp_path, source: str = "graph = None\n"):
    (tmp_path / "langgraph.json").write_text('{"graphs": {"desk": "./agent.py:graph"}}', encoding="utf-8")
    (tmp_path / "agent.py").write_text(source, encoding="utf-8")
    return detect(tmp_path, "")


def test_tool_scope_requires_a_choice_for_mode_b(tmp_path):
    from zelkor.main import mcp_tool_scope

    shape = _code_first(tmp_path)
    with pytest.raises(RuntimeError, match="--tools .*--all-tools"):
        mcp_tool_scope(shape, tools="", all_tools=False)


def test_tool_scope_prefixes_and_all(tmp_path):
    from zelkor.main import mcp_tool_scope

    shape = _code_first(tmp_path)
    assert mcp_tool_scope(shape, tools="postgres, sandbox", all_tools=False) == {
        "mcpInjectToolPrefixes": "postgres,sandbox"
    }
    assert mcp_tool_scope(shape, tools="", all_tools=True) == {"mcpInjectAllowAll": True}
    with pytest.raises(RuntimeError, match="not both"):
        mcp_tool_scope(shape, tools="postgres", all_tools=True)
    with pytest.raises(RuntimeError, match="prefix"):
        mcp_tool_scope(shape, tools="postgres__query", all_tools=False)


def test_tool_scope_accepts_graph_declared_tools(tmp_path):
    from zelkor.main import mcp_tool_scope

    shape = _code_first(tmp_path, 'MCP_INJECT_TOOLS = ("postgres__query",)\ngraph = None\n')
    assert mcp_tool_scope(shape, tools="", all_tools=False) == {}


def test_tool_scope_skips_projects_without_mode_b(tmp_path):
    from zelkor.main import mcp_tool_scope

    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    (tmp_path / "tools.json").write_text('[{"name": "zelkor", "url": "http://mcp:8080"}]', encoding="utf-8")
    shape = detect(tmp_path, "")
    assert shape.mcp_inject is False
    assert mcp_tool_scope(shape, tools="", all_tools=False) == {}


def test_deploy_agent_fails_fast_without_tool_scope(tmp_path):
    _code_first(tmp_path)
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")

    def runner(argv, **_kwargs):
        raise AssertionError(f"must not touch the cluster: {argv}")

    with pytest.raises(RuntimeError, match="--all-tools"):
        deploy_agent(
            root=tmp_path,
            env=env,
            push=False,
            skip_build=True,
            agent_chart=ROOT / "charts" / "zelkor-agent",
            platform_chart=ROOT / "charts" / "zelkor-platform",
            runner=runner,
        )


# --- CE-14: --runtime ---------------------------------------------------------------


def _deploy_first(tmp_path):
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Be brief.\n", encoding="utf-8")
    return tmp_path


def test_runtime_base_images_follow_chart_version(monkeypatch):
    from zelkor.main import runtime_base_image

    for var in ("ZELKOR_DEEP_IMAGE", "ZELKOR_RUNTIME_IMAGE"):
        monkeypatch.delenv(var, raising=False)
    assert runtime_base_image("aegra", "pydantic-ai", "2.4.0") == "ghcr.io/devopssquaddev/zelkor-aegra-deep:2.4.0"
    assert runtime_base_image("a2a", "pydantic-ai", "2.4.0") == "ghcr.io/devopssquaddev/zelkor-runtime-pydantic-ai:2.4.0"
    assert runtime_base_image("a2a", "crewai", "2.4.0") == "ghcr.io/devopssquaddev/zelkor-runtime-crewai:2.4.0"
    assert runtime_base_image("opencode", "pydantic-ai", "2.4.0") == "ghcr.io/devopssquaddev/zelkor-runtime-opencode:2.4.0"
    with pytest.raises(RuntimeError, match="a2a-framework"):
        runtime_base_image("a2a", "langflow", "2.4.0")


def test_build_context_for_sidecar_runtime_has_no_langgraph_json(tmp_path):
    from zelkor.main import _write_build_context

    src, dest = tmp_path / "src", tmp_path / "ctx"
    src.mkdir()
    dest.mkdir()
    _deploy_first(src)
    _write_build_context(src, dest, "deploy-first", "desk", base_image="ghcr.io/x/zelkor-runtime-opencode:2.4.0",
                         runtime="opencode")
    assert (dest / "Dockerfile").read_text().startswith("FROM ghcr.io/x/zelkor-runtime-opencode:2.4.0")
    assert not (dest / "langgraph.json").exists()
    assert (dest / "AGENTS.md").exists()


def test_byo_a2a_dockerfile_is_kept(tmp_path):
    from zelkor.main import _write_build_context

    src, dest = tmp_path / "src", tmp_path / "ctx"
    src.mkdir()
    dest.mkdir()
    (src / "Dockerfile").write_text("FROM my-a2a-agent:1\n", encoding="utf-8")
    _write_build_context(src, dest, "deploy-first", "desk", base_image="unused", runtime="a2a")
    assert (dest / "Dockerfile").read_text() == "FROM my-a2a-agent:1\n"


def _no_cluster(argv, **_kwargs):
    raise AssertionError(f"must not touch the cluster: {argv}")


def test_sidecar_runtime_needs_deploy_first_project(tmp_path):
    (tmp_path / "langgraph.json").write_text('{"graphs": {"desk": "./agent.py:graph"}}', encoding="utf-8")
    (tmp_path / "agent.py").write_text("graph = None\n", encoding="utf-8")
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    with pytest.raises(RuntimeError, match="deploy-first project"):
        deploy_agent(root=tmp_path, env=env, push=False, skip_build=True, runtime="opencode",
                     agent_chart=ROOT / "charts" / "zelkor-agent", platform_chart=ROOT / "charts" / "zelkor-platform",
                     runner=_no_cluster)


def test_sidecar_runtime_requires_tool_scope_even_with_tools_json(tmp_path):
    _deploy_first(tmp_path)
    (tmp_path / "tools.json").write_text('[{"name": "zelkor", "url": "http://mcp/mcp"}]', encoding="utf-8")
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    with pytest.raises(RuntimeError, match="--all-tools"):
        deploy_agent(root=tmp_path, env=env, push=False, skip_build=True, runtime="a2a",
                     agent_chart=ROOT / "charts" / "zelkor-agent", platform_chart=ROOT / "charts" / "zelkor-platform",
                     runner=_no_cluster)


def test_unknown_runtime_is_rejected(tmp_path):
    _deploy_first(tmp_path)
    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    with pytest.raises(RuntimeError, match="--runtime must be one of"):
        deploy_agent(root=tmp_path, env=env, push=False, skip_build=True, runtime="hermes",
                     agent_chart=ROOT / "charts" / "zelkor-agent", platform_chart=ROOT / "charts" / "zelkor-platform",
                     runner=_no_cluster)


def test_cli_parses_runtime_flags(monkeypatch):
    import zelkor.main as m

    seen = {}

    def fake_deploy(**kwargs):
        seen.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(m, "deploy_agent", fake_deploy)
    monkeypatch.setattr(m, "_env_from_args", lambda args, **_k: Env(name="l", kube_context="kind-zelkor", namespace="default"))
    rc = m.main(["deploy", "--runtime", "a2a", "--a2a-framework", "crewai", "--tools", "postgres", "."])
    assert rc == 0
    assert (seen["runtime"], seen["a2a_framework"], seen["tool_prefixes"]) == ("a2a", "crewai", "postgres")


@pytest.mark.parametrize("flags, named", [
    (["--tools", "postgres,sandbox"], "--tools (set platform.mcpInjectToolPrefixes"),
    (["--graph-id", "rt-x"], "--graph-id (set graphId"),
    (["--runtime", "a2a", "--timeout", "60s"], "--timeout (set workload.intent.timeout"),
])
def test_deploy_values_file_refuses_flags_it_would_drop(monkeypatch, tmp_path, capsys, flags, named):
    """demohetzner 2026-11-19: `deploy -f v.yaml --tools postgres,sandbox` redeployed rt-pydantic
    with no tool scope; the values-file path never read --tools. Refuse instead of dropping it."""
    import zelkor.main as m

    called = []
    monkeypatch.setattr(m, "deploy_from_values", lambda **k: called.append(k) or {"ok": True})
    monkeypatch.setattr(m, "_env_from_args", lambda args, **_k: Env(name="l", kube_context="kind-zelkor", namespace="default"))
    values = tmp_path / "v.yaml"
    values.write_text("graphId: rt-x\nruntime: a2a\n", encoding="utf-8")
    assert m.main(["deploy", "-f", str(values), *flags, str(ROOT / "examples" / "runtimes" / "pydantic-ai")]) == 2
    assert not called
    assert named in capsys.readouterr().err


def test_deploy_values_file_alone_still_deploys(monkeypatch, tmp_path):
    import zelkor.main as m

    called = []
    monkeypatch.setattr(m, "deploy_from_values", lambda **k: called.append(k) or {"ok": True})
    monkeypatch.setattr(m, "_env_from_args", lambda args, **_k: Env(name="l", kube_context="kind-zelkor", namespace="default"))
    values = tmp_path / "v.yaml"
    values.write_text("graphId: rt-x\n", encoding="utf-8")
    assert m.main(["deploy", "-f", str(values), "--namespace", "agents", "--egress-only", str(ROOT / "examples" / "runtimes" / "pydantic-ai")]) == 0
    assert called and called[0]["agent_namespace"] == "agents" and called[0]["egress_only"] is True


def test_kind_node_cidrs_and_np_values():
    from zelkor.main import _np_values, kind_node_cidrs

    def runner(argv, **_kwargs):
        assert "nodes" in argv
        # InternalIP <space> podCIDR per node; host->local-pod traffic leaves from the podCIDR gateway
        return SimpleNamespace(returncode=0, stdout="172.22.0.2 10.244.0.0/24\n172.22.0.3 10.244.1.0/24\nbogus\n",
                               stderr="")

    env = Env(name="local", kube_context="kind-zelkor", namespace="default")
    assert kind_node_cidrs(env, runner=runner) == ["10.244.0.1/32", "10.244.1.1/32", "172.22.0.2/32", "172.22.0.3/32"]
    info = PlatformInfo(release="zelkor-platform")
    info.network_policies_enabled = True
    assert _np_values(info) == {"networkPolicies": {"enabled": True}}
    info.gateway_host_cidrs = ["172.22.0.2/32"]
    assert _np_values(info)["networkPolicies"]["hostNetworkGatewayCIDRs"] == ["172.22.0.2/32"]


def test_runtime_deploy_off_kind_builds_from_runtime_base_and_pushes(tmp_path, monkeypatch):
    """`zelkor deploy --runtime opencode` on a real cluster: build FROM the runtime base, push, no kind load."""
    _deploy_first(tmp_path)
    monkeypatch.delenv("ZELKOR_SKIP_BUILD", raising=False)
    monkeypatch.delenv("ZELKOR_RUNTIME_IMAGE", raising=False)
    captured: dict = {}
    built: dict = {}
    real = _discover_runner(captured)

    def runner(argv, **kwargs):
        if argv[:2] == ["docker", "build"]:
            built["dockerfile"] = (Path(argv[-1]) / "Dockerfile").read_text(encoding="utf-8")
        return real(argv, **kwargs)

    deploy_agent(root=tmp_path, env=Env(name="prod", kube_context="k3s", namespace="zelkor"), push=True,
                 runtime="opencode", tool_prefixes="postgres,sandbox", image_registry="registry.example.com/team",
                 agent_chart=ROOT / "charts" / "zelkor-agent", platform_chart=ROOT / "charts" / "zelkor-platform",
                 runner=runner)
    cmds = captured.get("commands") or []
    pushes = [c for c in cmds if c[:2] == ["docker", "push"]]
    assert built["dockerfile"].startswith("FROM ghcr.io/devopssquaddev/zelkor-runtime-opencode:")
    assert pushes and pushes[0][2].startswith("registry.example.com/team/zelkor-agent-desk:")
    assert not any(c[:2] == ["kind", "load"] for c in cmds)
    import yaml

    values = yaml.safe_load(captured["values"])
    assert values["runtime"] == "opencode"
    # The gateway key goes by reference, never as a literal in Helm values / the pod spec.
    assert values["platform"]["releaseName"] and "consumerKey" not in values["platform"]
    assert values["image"]["repository"] == "registry.example.com/team/zelkor-agent-desk"


def test_discovered_worker_values_reference_the_consumer_key():
    from zelkor.main import discovered_worker_values

    platform = discovered_worker_values(PlatformInfo(release="zelkor-platform"))["platform"]
    assert platform["releaseName"] == "zelkor-platform"
    assert "consumerKey" not in platform


def _contract_runner(configmaps: dict[str, dict], values: str = "", aegra_env: list | None = None,
                     chart: str = "zelkor-platform-2.5.0"):
    """Platform discovery mock: helm values, named ConfigMaps (contract, tenant-jwt), optional Aegra."""

    def runner(argv, **_kwargs):
        stdout, rc = "", 0
        if "helm" in argv and "list" in argv:
            stdout = json.dumps([{"name": "zelkor-platform", "chart": chart, "status": "deployed"}])
        elif "helm" in argv and "get" in argv and "values" in argv:
            stdout = values
        elif "get" in argv and "configmap" in argv:
            name = argv[argv.index("configmap") + 1]
            if name in configmaps:
                stdout = json.dumps({"data": configmaps[name]})
            else:
                rc = 1
        elif "get" in argv and "deploy" in argv:
            items = []
            if aegra_env is not None:
                items = [{"metadata": {"name": "zelkor-platform-aegra"},
                          "spec": {"template": {"spec": {"containers": [{"env": aegra_env}]}}}}]
            stdout = json.dumps({"items": items})
        elif "get" in argv and ("svc" in argv or "httproute" in argv):
            stdout = json.dumps({"items": []})
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr="")

    return runner


JWT_CM = {"AUTH_JWT_ISSUER": "https://idp.example", "AUTH_JWT_AUDIENCES": '["zelkor","api"]',
          "AUTH_TENANT_CLAIMS": '["org_id"]', "AUTH_JWKS_PATH": "/etc/zelkor/tenant-jwks",
          "TENANT_ORG_MAPPINGS": '{"acme": "tenant-a"}'}


def test_discover_reads_the_platform_contract_not_aegra_or_user_values():
    # P1: one mode-neutral source. Helm user values are empty here; nothing may come from them.
    from zelkor.main import discover_platform

    contract = {"CONTRACT_VERSION": "v2.1", "PROFILE": "perimeter", "RELEASE": "zelkor-platform",
                "AGENTS_HOST": "agents.example", "NETWORK_POLICIES": "true",
                "GATEWAY_NAME": "shared-gw", "GATEWAY_NAMESPACE": "edge",
                "TENANT_JWT_CONFIGMAP": "zelkor-platform-tenant-jwt",
                "TENANT_JWKS_CONFIGMAP": "corp-jwks"}
    info = discover_platform(Env(name="prod", kube_context="k3s", namespace="zelkor"),
                             runner=_contract_runner({"zelkor-platform-contract": contract,
                                                      "zelkor-platform-tenant-jwt": JWT_CM}))
    assert info.profile == "perimeter"
    assert info.agents_host == "agents.example"
    assert info.network_policies_enabled is True
    assert (info.gateway_name, info.gateway_namespace) == ("shared-gw", "edge")
    assert info.jwt_issuer == "https://idp.example"
    assert info.jwt_audiences == ["zelkor", "api"]
    assert info.jwt_tenant_claims == ["org_id"]
    assert auth_values(info)["jwksConfigMap"] == "corp-jwks"
    assert auth_values(info)["orgMappings"] == {"acme": "tenant-a"}


def test_discover_finds_ce_inside_the_pro_umbrella():
    # Zelkor Pro installs CE as the subchart of one release: CE values sit under zelkor-platform:.
    from zelkor.main import discover_platform

    import yaml

    values = yaml.safe_dump({"global": {"imagePullSecrets": [{"name": "ghcr-pro"}]}, "pro": {"approvals": {}},
                             "zelkor-platform": {"workspace": {"tools": {"httpApis": [{"name": "kube-local"}]},
                                                               "models": {"virtualModels": [{"name": "v"}]}}}})
    info = discover_platform(Env(name="prod", kube_context="k3s", namespace="zelkor"),
                             runner=_contract_runner({"zelkor-platform-contract": {"CONTRACT_VERSION": "v2.1"}},
                                                     values=values, chart="zelkor-pro-0.1.0"))
    assert info.release == "zelkor-platform"
    assert info.http_apis == ["kube-local"]
    assert info.helm_values["workspace"]["models"]["virtualModels"] == [{"name": "v"}]
    assert info.image_pull_secrets == [{"name": "ghcr-pro"}]
    assert info.umbrella is True


def test_discover_remote_jwks_hands_the_agent_the_uri_not_a_missing_configmap():
    from zelkor.main import discover_platform

    contract = {"CONTRACT_VERSION": "v2.1", "PROFILE": "full", "TENANT_JWT_CONFIGMAP": "zelkor-platform-tenant-jwt"}
    jwt = {**JWT_CM, "AUTH_JWKS_URI": "https://idp.example/jwks"}
    jwt.pop("AUTH_JWKS_PATH")
    info = discover_platform(Env(name="prod", kube_context="k3s", namespace="zelkor"),
                             runner=_contract_runner({"zelkor-platform-contract": contract,
                                                      "zelkor-platform-tenant-jwt": jwt}))
    auth = auth_values(info)
    assert auth["jwksUri"] == "https://idp.example/jwks"
    assert not auth.get("jwksConfigMap")


def test_discover_contract_wins_over_aegra_env_for_the_jwks_configmap():
    # Aegra's env has no JWKS ConfigMap name; the old path hard-coded {release}-tenant-jwks.
    from zelkor.main import discover_platform

    contract = {"CONTRACT_VERSION": "v2.1", "PROFILE": "full", "TENANT_JWT_CONFIGMAP": "zelkor-platform-tenant-jwt",
                "TENANT_JWKS_CONFIGMAP": "corp-jwks"}
    aegra = [{"name": "AUTH_JWT_ISSUER", "value": "https://idp.example"},
             {"name": "AUTH_JWT_AUDIENCES", "value": '["zelkor"]'},
             {"name": "DATABASE_URL", "value": "postgresql://x"}]
    info = discover_platform(Env(name="prod", kube_context="k3s", namespace="zelkor"),
                             runner=_contract_runner({"zelkor-platform-contract": contract,
                                                      "zelkor-platform-tenant-jwt": JWT_CM}, aegra_env=aegra))
    assert info.profile == "full"
    assert info.database_url == "postgresql://x"  # Aegra still supplies worker datastore wiring
    assert auth_values(info)["jwksConfigMap"] == "corp-jwks"


def test_default_agent_on_a_platform_without_aegra_never_upgrades_the_platform(tmp_path, monkeypatch):
    # attachDefaultRoute only moves Aegra's catch-all route; with no Aegra there is nothing to move.
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    captured: dict = {}
    try:
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, all_tools=True, agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform",
                     runner=_no_aegra_runner(captured, top_extra=PERIMETER))
    except RuntimeError:
        pass
    assert captured["overlay"]["sharedRoute"]["asDefault"] is True
    upgrades = [c for c in captured["commands"] if "upgrade" in c]
    platform = [c for c in upgrades if c[c.index("upgrade") + 1] == "zelkor-platform"]
    # The only platform upgrade registers the agent's own gateway key; the route never moves.
    assert upgrades and all("workload.agents.attachDefaultRoute=false" not in c for c in platform), platform
    assert all(any(a.startswith("workspace.models.appConsumers=") for a in c) for c in platform), platform


def test_undeploy_default_agent_without_aegra_restores_nothing(tmp_path, capsys):
    store = tmp_path / "envs.yaml"
    add_env(Env(name="local", kube_context="kind-zelkor", namespace="default"), store_path=store)
    (tmp_path / "agent.json").write_text('{"name": "agent"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    captured: dict = {}
    base = _no_aegra_runner(captured, top_extra=PERIMETER)

    def runner(argv, **kwargs):
        if "helm" in argv and "get" in argv and "values" in argv and "zelkor-platform" not in argv:
            captured.setdefault("commands", []).append(list(argv))
            return SimpleNamespace(returncode=0, stdout="sharedRoute:\n  asDefault: true\n", stderr="")
        return base(argv, **kwargs)

    assert main(["--store", str(store), "--env", "local", "--platform-chart",
                 str(ROOT / "charts" / "zelkor-platform"), "undeploy", str(tmp_path)], runner=runner) == 0
    assert not any("upgrade" in c for c in captured["commands"])
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["restored_default"] is False


def test_doctor_passes_on_a_perimeter_platform(tmp_path, capsys):
    # No database and no Aegra env is the perimeter's normal state, not a failure.
    store = tmp_path / "envs.yaml"
    add_env(Env(name="local", kube_context="kind-zelkor", namespace="default"), store_path=store)
    contract = {"CONTRACT_VERSION": "v2.1", "PROFILE": "perimeter", "AGENTS_HOST": "agents.example",
                "MCP_SERVICE": "zelkor-platform-mcp.default.svc.cluster.local:80",
                "TENANT_JWT_CONFIGMAP": "zelkor-platform-tenant-jwt"}
    base = _contract_runner({"zelkor-platform-contract": contract, "zelkor-platform-tenant-jwt": JWT_CM})

    def runner(argv, **kwargs):
        if "get" in argv and "svc" in argv:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"items": [
                {"metadata": {"name": "zelkor-platform-ai-gateway"}, "spec": {"ports": [{"port": 80}]}}]}))
        return base(argv, **kwargs)

    assert main(["--store", str(store), "--env", "local", "doctor"], runner=runner) == 0
    out = capsys.readouterr().out
    assert "DATABASE_URL: n/a (perimeter)" in out
    assert "MCP_URL: ok" in out


def test_logs_show_every_container_of_the_agent_pod(tmp_path):
    # Sidecar runtimes (every perimeter agent) run sidecar + agent; the first container alone
    # hides the agent's own logs.
    from zelkor.main import cmd_logs

    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    seen: list[list[str]] = []

    def runner(argv, **_kwargs):
        seen.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="[]" if "list" in argv else "line\n", stderr="")

    assert cmd_logs(tmp_path, Env(name="local", kube_context="kind-zelkor", namespace="default"),
                    follow=False, runner=runner, agent_namespace="default") == 0
    (logs,) = [a for a in seen if "logs" in a]
    assert "--all-containers=true" in logs and "--prefix=true" in logs


def test_token_mint_targets_the_selected_env(tmp_path, monkeypatch):
    # Like every other verb: namespace/context come from --env, not a hard-coded "default".
    store = tmp_path / "envs.yaml"
    add_env(Env(name="prod", kube_context="k3s", namespace="zelkor"), store_path=store)
    seen = {}
    monkeypatch.setattr("zelkor.main.cmd_token_mint", lambda a: seen.update(ns=a.namespace, ctx=a.context) or 0)
    assert main(["--store", str(store), "--env", "prod", "token", "mint",
                 "--release", "zelkor-platform", "--tenant", "tenant-a"]) == 0
    assert seen == {"ns": "zelkor", "ctx": "k3s"}
    assert main(["--store", str(store), "--env", "prod", "token", "mint", "--release", "zelkor-platform",
                 "--tenant", "tenant-a", "--namespace", "other", "--context", "kind-x"]) == 0
    assert seen == {"ns": "other", "ctx": "kind-x"}  # explicit flags still win


HTTP_APIS = ("workspace:\n  tools:\n    httpApis:\n"
             "    - name: github\n      url: https://api.github.com\n"
             "      rules:\n      - action: Allow\n"
             "    - name: billing\n      url: http://billing.internal:8080\n"
             "      rules:\n      - action: Allow\n")


def test_deploy_agent_gets_the_platform_http_apis(tmp_path, monkeypatch):
    # CE-15a-4: every agent can call the platform's API relays by name: sidecar-wrapped agents
    # (--egress-only on full; plain deploy on perimeter) and, since A8/F3, Aegra-runtime agents.
    for egress_only, top in ((True, HTTP_APIS), (False, PERIMETER + HTTP_APIS)):
        ov = _deploy_overlay(tmp_path, monkeypatch, egress_only=egress_only, top_extra=top)
        assert ov["platform"]["httpApis"] == ["github", "billing"]
    ov = _deploy_overlay(tmp_path, monkeypatch, egress_only=False, top_extra=HTTP_APIS)
    assert ov["runtime"] == "aegra" and ov["platform"]["httpApis"] == ["github", "billing"]


def test_deploy_agent_without_http_apis_sets_none(tmp_path, monkeypatch):
    assert "httpApis" not in _egress_only_overlay(tmp_path, monkeypatch)["platform"]


def test_deploy_f_gets_the_platform_http_apis(tmp_path, monkeypatch):
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    captured: dict = {}
    try:
        deploy_from_values(values_path=_catalog_values(tmp_path, "a2a"), egress_only=True,
                           env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                           agent_chart=ROOT / "charts" / "zelkor-agent",
                           platform_chart=ROOT / "charts" / "zelkor-platform",
                           runner=_no_aegra_runner(captured, top_extra=HTTP_APIS))
    except RuntimeError:
        pass
    assert captured["overlay"]["platform"]["httpApis"] == ["github", "billing"]


# --- H1 runtime: app --------------------------------------------------------------------------

def _app_overlay(tmp_path, monkeypatch, *, top_extra: str = "", **kwargs) -> tuple[dict, dict]:
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    captured: dict = {}
    try:
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform",
                     runner=_no_aegra_runner(captured, top_extra=top_extra), runtime="app",
                     graph_id_flag="Holmes", app_port=5050, **kwargs)
    except RuntimeError:
        pass  # the mocked rollout never reports ready; the overlay is captured at helm upgrade
    assert "overlay" in captured, "helm upgrade was not reached"
    return captured["overlay"], captured


@pytest.mark.parametrize("top_extra", ["", PERIMETER])
def test_app_deploy_builds_own_dockerfile_without_sidecar(tmp_path, monkeypatch, top_extra):
    ov, captured = _app_overlay(tmp_path, monkeypatch, top_extra=top_extra)
    assert ov["runtime"] == "app" and ov["app"] == {"port": 5050}
    assert ov["graphId"] == "holmes"
    assert ov["image"]["repository"].endswith("/zelkor-app-holmes")
    assert "sidecar" not in ov and "auth" not in ov
    assert set(ov["platform"]) >= {"releaseName", "openaiBaseUrl"}
    assert not {"databaseUrl", "valkeyUrl", "mcpUrl"} & set(ov["platform"])
    assert ov["security"]["networkPolicies"]["enabled"] is True  # on every profile
    (build,) = [c for c in captured["commands"] if c[:2] == ["docker", "build"]]
    assert build[-1] == str(tmp_path)  # the project's own Dockerfile, no generated one


@pytest.mark.parametrize(("kwargs", "flag"), [
    ({"tool_prefixes": "postgres"}, "--tools"),
    ({"all_tools": True}, "--all-tools"),
    ({"max_tokens": 100}, "--max-tokens"),
    ({"run_timeout": "60s"}, "--timeout"),
    ({"egress_only": True}, "--egress-only"),
])
def test_app_deploy_refuses_agent_only_flags(tmp_path, kwargs, flag):
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match=flag):
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, runtime="app", app_port=5050, runner=_no_cluster,
                     agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform", **kwargs)


@pytest.mark.parametrize(("port", "dockerfile", "message"), [
    (0, True, "--port"),
    (5050, False, "Dockerfile"),
])
def test_app_deploy_needs_port_and_dockerfile(tmp_path, port, dockerfile, message):
    if dockerfile:
        (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match=message):
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, runtime="app", app_port=port, runner=_no_cluster,
                     agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform")


def test_deploy_f_app_on_perimeter_is_not_wrapped(tmp_path, monkeypatch):
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    values = tmp_path / "values.yaml"
    values.write_text("graphId: holmes\nruntime: app\napp:\n  port: 5050\n"
                      "image:\n  repository: ghcr.io/acme/holmes\n  digest: sha256:" + "a" * 64 + "\n",
                      encoding="utf-8")
    captured: dict = {}
    try:
        deploy_from_values(values_path=values,
                           env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                           agent_chart=ROOT / "charts" / "zelkor-agent",
                           platform_chart=ROOT / "charts" / "zelkor-platform",
                           runner=_no_aegra_runner(captured, top_extra=PERIMETER))
    except RuntimeError:
        pass
    ov = captured["overlay"]
    assert ov["runtime"] == "app"
    assert not (ov.get("sidecar") or {}).get("stateless")
    assert ov["security"]["networkPolicies"]["enabled"] is True


def test_app_deploy_exports_traces_through_the_otlp_relay(tmp_path, monkeypatch):
    otlp = "  telemetry:\n    otlp:\n      endpoint: http://collector.obs:4318\n"
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    captured: dict = {}
    try:
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform", runtime="app", app_port=5050,
                     runner=_no_aegra_runner(captured, top_extra=PERIMETER, platform_extra=otlp))
    except RuntimeError:
        pass
    assert captured["overlay"]["platform"]["otlp"] is True


# --- H2 app identity ---------------------------------------------------------------------------

def _platform_upgrades(captured: dict) -> list:
    return [c for c in captured["commands"] if "helm" in c and "upgrade" in c and "zelkor-platform" in c
            and "-f" not in c]


def test_app_identity_registers_the_consumer_and_enables_the_sidecar(tmp_path, monkeypatch):
    ov, captured = _app_overlay(tmp_path, monkeypatch, app_identity=True)
    assert ov["app"]["identity"] == {"sidecar": True, "consumer": "holmes"}
    (up,) = _platform_upgrades(captured)
    assert "--reuse-values" in up
    assert up[up.index("--set-json") + 1] == 'workspace.models.appConsumers=["holmes"]'


def test_app_identity_keeps_existing_consumers_and_skips_upgrade_when_present(tmp_path, monkeypatch):
    present = "  models:\n    appConsumers:\n    - holmes\n"
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    captured: dict = {}
    try:
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform", runtime="app", app_port=5050,
                     graph_id_flag="holmes", app_identity=True,
                     runner=_no_aegra_runner(captured, top_extra="workspace:\n" + present))
    except RuntimeError:
        pass
    assert not _platform_upgrades(captured)


def test_app_identity_flag_needs_runtime_app(tmp_path):
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="--app-identity"):
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, app_identity=True, runner=_no_cluster,
                     agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform")


def test_deploy_f_app_identity_registers_the_consumer(tmp_path, monkeypatch):
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    values = tmp_path / "values.yaml"
    values.write_text("graphId: holmes\nruntime: app\napp:\n  port: 5050\n  identity:\n    sidecar: true\n"
                      "image:\n  repository: ghcr.io/acme/holmes\n  digest: sha256:" + "a" * 64 + "\n",
                      encoding="utf-8")
    captured: dict = {}
    try:
        deploy_from_values(values_path=values,
                           env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                           agent_chart=ROOT / "charts" / "zelkor-agent",
                           platform_chart=ROOT / "charts" / "zelkor-platform",
                           runner=_no_aegra_runner(captured))
    except RuntimeError:
        pass
    (up,) = _platform_upgrades(captured)
    assert up[up.index("--set-json") + 1] == 'workspace.models.appConsumers=["holmes"]'
    assert captured["overlay"]["app"]["identity"]["consumer"] == "holmes"


# --- Own gateway key per agent (requirements_pro_budgets_routing.md § Identity) ---

PLATFORM_KEYS = {"agents": "YWdlbnRz", "app-desk": "ZGVzaw==", "app-other": "b3RoZXI="}


def _keyed_runner(captured: dict, *, top_extra: str = ""):
    """No-Aegra platform whose consumer Secret holds the shared key and two app keys; records applies."""
    import yaml as _yaml
    base = _no_aegra_runner(captured, top_extra=top_extra)

    def runner(argv, **kwargs):
        if "get" in argv and "secret" in argv and "zelkor-platform-ai-gateway-consumer" in argv:
            captured.setdefault("commands", []).append(list(argv))
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"metadata": {"name": "zelkor-platform-ai-gateway-consumer"}, "data": PLATFORM_KEYS}))
        if "apply" in argv and "-f" in argv:
            captured.setdefault("applied", []).append(
                _yaml.safe_load(Path(argv[argv.index("-f") + 1]).read_text(encoding="utf-8")))
        return base(argv, **kwargs)

    return runner


def _deploy_desk(tmp_path, monkeypatch, *, agent_namespace: str = "") -> dict:
    monkeypatch.setattr("zelkor.main.ROLLOUT_WAIT_SEC", 0.0, raising=False)
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    captured: dict = {}
    try:
        deploy_agent(root=tmp_path, env=Env(name="local", kube_context="kind-zelkor", namespace="default"),
                     push=False, skip_build=True, all_tools=True, agent_chart=ROOT / "charts" / "zelkor-agent",
                     platform_chart=ROOT / "charts" / "zelkor-platform", agent_namespace=agent_namespace,
                     runner=_keyed_runner(captured, top_extra=PERIMETER))
    except RuntimeError:
        pass
    assert "overlay" in captured, "helm upgrade was not reached"
    return captured


def test_every_agent_deploy_registers_its_own_gateway_key(tmp_path, monkeypatch):
    captured = _deploy_desk(tmp_path, monkeypatch)
    platform = captured["overlay"]["platform"]
    assert platform["consumer"] == "desk" and "consumerSecret" not in platform  # platform namespace
    assert "consumerKey" not in platform
    (up,) = _platform_upgrades(captured)
    assert up[up.index("--set-json") + 1] == 'workspace.models.appConsumers=["desk"]'


def test_app_without_identity_sidecar_also_gets_its_own_key(tmp_path, monkeypatch):
    ov, captured = _app_overlay(tmp_path, monkeypatch)
    assert ov["platform"]["consumer"] == "holmes"
    (up,) = _platform_upgrades(captured)
    assert up[up.index("--set-json") + 1] == 'workspace.models.appConsumers=["holmes"]'


def test_other_namespace_gets_only_the_agents_own_key(tmp_path, monkeypatch):
    captured = _deploy_desk(tmp_path, monkeypatch, agent_namespace="team-a")
    secrets = [o for o in captured.get("applied", []) if (o or {}).get("kind") == "Secret"]
    assert [s["metadata"]["name"] for s in secrets] == ["desk-ai-gateway-key"]
    (own,) = secrets
    assert own["metadata"]["namespace"] == "team-a"
    assert own["data"] == {"app-desk": PLATFORM_KEYS["app-desk"]}  # no `agents`, no other app's key
    assert captured["overlay"]["platform"]["consumerSecret"] == "desk-ai-gateway-key"


def _undeploy(tmp_path, capsys, *, other_holder: bool) -> tuple[dict, dict]:
    store = tmp_path / "envs.yaml"
    add_env(Env(name="local", kube_context="kind-zelkor", namespace="default"), store_path=store)
    (tmp_path / "agent.json").write_text('{"name": "desk"}', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("hi\n", encoding="utf-8")
    captured: dict = {}
    base = _no_aegra_runner(captured, top_extra=PERIMETER + "workspace:\n  models:\n    appConsumers:\n"
                                                           "    - desk\n    - other\n")
    agent_values = "platform:\n  releaseName: zelkor-platform\n  consumer: desk\n"

    def runner(argv, **kwargs):
        if "helm" in argv and "list" in argv and "-A" in argv:
            captured.setdefault("commands", []).append(list(argv))
            rels = [{"name": "zelkor-platform", "namespace": "default", "chart": "zelkor-platform-2.5.0"}]
            if other_holder:
                rels.append({"name": "desk", "namespace": "team-b", "chart": "zelkor-agent-2.5.0"})
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(rels))
        if "helm" in argv and "get" in argv and "values" in argv and "zelkor-platform" not in argv:
            captured.setdefault("commands", []).append(list(argv))
            return SimpleNamespace(returncode=0, stdout=agent_values, stderr="")
        return base(argv, **kwargs)

    assert main(["--store", str(store), "--env", "local", "--platform-chart",
                 str(ROOT / "charts" / "zelkor-platform"), "undeploy", "--namespace", "default",
                 str(tmp_path)], runner=runner) == 0
    return captured, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_undeploy_revokes_the_agents_key(tmp_path, capsys):
    captured, out = _undeploy(tmp_path, capsys, other_holder=False)
    assert out["revoked_key"] == "app-desk"
    (up,) = _platform_upgrades(captured)
    assert up[up.index("--set-json") + 1] == 'workspace.models.appConsumers=["other"]'
    assert any(c[-3:] == ["secret", "desk-ai-gateway-key", "--ignore-not-found"] for c in captured["commands"])


def test_undeploy_keeps_a_key_another_release_still_holds(tmp_path, capsys):
    captured, out = _undeploy(tmp_path, capsys, other_holder=True)
    assert out["revoked_key"] == ""
    assert not _platform_upgrades(captured)


def _key(tmp_path, capsys, *args, developers=("bob",), status=0):
    store = tmp_path / "envs.yaml"
    add_env(Env(name="local", kube_context="kind-zelkor", namespace="default"), store_path=store)
    captured: dict = {}
    listed = "".join(f"    - {d}\n" for d in developers)
    base = _no_aegra_runner(captured, top_extra=PERIMETER + "workspace:\n  models:\n    developerConsumers:\n"
                                                           + (listed or "    []\n"))

    def runner(argv, **kwargs):
        if "get" in argv and "secret" in argv and "zelkor-platform-ai-gateway-developers" in argv:
            captured.setdefault("commands", []).append(list(argv))
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"data": {"dev-alice": "YWxpY2Uta2V5", "dev-bob": "Ym9iLWtleQ=="}}))
        return base(argv, **kwargs)

    assert main(["--store", str(store), "--env", "local", "--platform-chart",
                 str(ROOT / "charts" / "zelkor-platform"), "key", *args], runner=runner) == status
    out = capsys.readouterr().out.strip()
    return captured, (json.loads(out.splitlines()[-1]) if out else None)


def test_key_create_registers_the_developer_and_prints_the_key_once(tmp_path, capsys):
    captured, out = _key(tmp_path, capsys, "create", "alice")
    assert out == {"client_id": "dev-alice", "key": "alice-key"}
    (up,) = _platform_upgrades(captured)
    assert "--reuse-values" in up
    assert up[up.index("--set-json") + 1] == 'workspace.models.developerConsumers=["bob", "alice"]'


def test_key_create_for_an_existing_developer_skips_the_upgrade(tmp_path, capsys):
    captured, out = _key(tmp_path, capsys, "create", "dev-bob")
    assert out == {"client_id": "dev-bob", "key": "bob-key"}
    assert not _platform_upgrades(captured)


def test_key_revoke_removes_only_that_developer(tmp_path, capsys):
    captured, out = _key(tmp_path, capsys, "revoke", "bob", developers=("alice", "bob"))
    assert out == {"revoked_key": "dev-bob"}
    (up,) = _platform_upgrades(captured)
    assert up[up.index("--set-json") + 1] == 'workspace.models.developerConsumers=["alice"]'


def test_key_revoke_unknown_and_bad_names_fail_without_upgrade(tmp_path, capsys):
    captured, _ = _key(tmp_path, capsys, "revoke", "carol", status=1)
    assert not _platform_upgrades(captured)
    captured, _ = _key(tmp_path, capsys, "create", "Alice_Smith", status=1)
    assert not _platform_upgrades(captured)


def test_key_list_prints_ids_only(tmp_path, capsys):
    _, out = _key(tmp_path, capsys, "list", developers=("alice", "bob"))
    assert out == {"keys": ["dev-alice", "dev-bob"]}


def _pro_chart(tmp_path):
    chart = tmp_path / "zelkor-pro"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: zelkor-pro\nversion: 0.1.0\n")
    return chart


def test_platform_upgrade_on_pro_prefixes_ce_keys_and_uses_the_pro_chart(tmp_path):
    from zelkor.main import ensure_app_consumer

    calls = []
    info = PlatformInfo(release="zelkor-platform", umbrella=True)
    ensure_app_consumer(Env(name="prod", kube_context="k3s", namespace="zelkor"), info, "holmesgpt",
                        platform_chart=_pro_chart(tmp_path),
                        runner=lambda argv, **_: calls.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    (argv,) = calls
    assert str(tmp_path / "zelkor-pro") in argv and "--reuse-values" in argv
    assert 'zelkor-platform.workspace.models.appConsumers=["holmesgpt"]' in argv


def test_platform_upgrade_on_pro_refuses_the_ce_chart():
    # helm upgrade <pro release> <CE chart> --reuse-values would replace Zelkor Pro with bare CE.
    from zelkor.main import ensure_app_consumer

    calls = []
    with pytest.raises(RuntimeError, match="Zelkor Pro"):
        ensure_app_consumer(Env(name="prod", kube_context="k3s", namespace="zelkor"),
                            PlatformInfo(release="zelkor-platform", umbrella=True), "holmesgpt",
                            platform_chart=ROOT / "charts" / "zelkor-platform", runner=lambda argv, **_: calls.append(argv))
    assert calls == []
