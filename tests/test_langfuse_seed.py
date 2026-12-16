import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "images" / "langfuse-seed"))

from seed import (  # noqa: E402
    EVAL_CATALOG,
    eval_sampling,
    extra_backend_names,
    keep_mcp_tool,
    load_evaluator_source,
    parse_extra_projects,
    managed_projects,
    fast_hashed_secret_key,
    display_secret_key,
    resolve_custom_models,
    seed_evaluators,
    to_llm_tool,
    to_openai_function,
)
import seed as seed_mod


def test_keep_native_prefixes_only_unless_extra():
    extras = extra_backend_names('[{"name":"acme-tools","url":"http://x"}]')
    assert keep_mcp_tool("postgres__query", extras)
    assert keep_mcp_tool("qdrant__upsert_document", extras)
    assert keep_mcp_tool("aigateway__call", extras)
    assert keep_mcp_tool("acme-tools__ping", extras)
    assert not keep_mcp_tool("servicenow__get", extras)
    assert not keep_mcp_tool("acme-tools__ping", [])


def test_seed_default_eval_model_upserts_gateway_connection(monkeypatch):
    executed: list[tuple[str, tuple]] = []

    class Cursor:
        rowcount = 1

        def execute(self, sql, params=None):
            executed.append((sql, params))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Conn:
        def cursor(self):
            return Cursor()

        def commit(self):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(seed_mod, "DATABASE_URL", "postgresql://db")
    monkeypatch.setattr(seed_mod, "CONNECTION_NAME", "zelkor-ai-gateway")
    monkeypatch.setattr(seed_mod, "psycopg", type("P", (), {"connect": staticmethod(lambda _url: Conn())}))
    seed_mod.seed_default_eval_model({"id": "proj-1"}, ["gpt-oss:20b"])
    assert "default_llm_models" in executed[0][0]
    assert executed[0][1][1:] == ("gpt-oss:20b", "proj-1", "zelkor-ai-gateway")
    assert "DEFAULT_EVAL_MODEL_MISSING" in executed[1][0]
    assert executed[1][1] == ("proj-1",)


def test_seed_default_eval_model_skips_without_models(monkeypatch):
    monkeypatch.setattr(seed_mod, "DATABASE_URL", "postgresql://db")
    seed_mod.seed_default_eval_model({"id": "proj-1"}, [])


def test_resolve_custom_models_does_not_wipe_existing():
    assert resolve_custom_models(["gpt-oss:20b"], ["kept"]) == ["gpt-oss:20b"]
    assert resolve_custom_models([], ["ui-added"]) == ["ui-added"]
    assert resolve_custom_models([], []) == []


def test_to_openai_function_schema():
    fn = to_openai_function(
        {
            "name": "postgres__query",
            "description": "SQL",
            "inputSchema": {"type": "object", "properties": {"sql": {"type": "string"}}},
        }
    )
    assert fn["type"] == "function"
    assert fn["function"]["name"] == "postgres__query"
    assert "sql" in fn["function"]["parameters"]["properties"]


def test_to_llm_tool_is_flat_playground_row():
    tool = to_llm_tool(
        {
            "name": "qdrant__search_documents",
            "description": "Search",
            "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
    )
    assert tool["name"] == "qdrant__search_documents"
    assert "function" not in tool
    assert tool["parameters"]["type"] == "object"
    assert "query" in tool["parameters"]["properties"]


def test_parse_extra_projects_requires_complete_entries():
    raw = json.dumps(
        [
            {
                "id": "team-a",
                "name": "Team A",
                "publicKey": "pk-lf-team-a-dev-00000000000000000000",
                "secretKey": "sk-lf-team-a-dev-00000000000000000000",
            },
            {"id": "no-keys"},
        ]
    )
    with pytest.raises(ValueError, match="requires id, publicKey, and secretKey"):
        parse_extra_projects(raw)
    assert parse_extra_projects("") == []
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_extra_projects("not-json")


def test_managed_projects_init_then_extras(monkeypatch):
    extra = json.dumps(
        [
            {
                "id": "team-a",
                "name": "Team A",
                "publicKey": "pk-extra",
                "secretKey": "sk-extra",
            }
        ]
    )
    monkeypatch.setattr(seed_mod, "PROJECT_ID", "zelkor-platform")
    monkeypatch.setattr(seed_mod, "PUBLIC_KEY", "pk-init")
    monkeypatch.setattr(seed_mod, "SECRET_KEY", "sk-init")
    monkeypatch.setattr(seed_mod, "EXTRA_PROJECTS_RAW", extra)
    ids = [p["id"] for p in managed_projects()]
    assert ids == ["zelkor-platform", "team-a"]


def test_managed_projects_skips_duplicate_init_key(monkeypatch):
    extra = json.dumps(
        [{"id": "stolen", "name": "x", "publicKey": "pk-init", "secretKey": "sk-init"}]
    )
    monkeypatch.setattr(seed_mod, "PROJECT_ID", "zelkor-platform")
    monkeypatch.setattr(seed_mod, "PUBLIC_KEY", "pk-init")
    monkeypatch.setattr(seed_mod, "SECRET_KEY", "sk-init")
    monkeypatch.setattr(seed_mod, "EXTRA_PROJECTS_RAW", extra)
    ids = [p["id"] for p in managed_projects()]
    assert ids == ["zelkor-platform"]


def test_finserve_overlay_does_not_steal_init():
    overlay = Path(__file__).resolve().parents[1] / "examples/finserve/chart/values-platform-overlay.yaml"
    raw = overlay.read_text()
    assert "projectId:" not in raw
    assert "platform.telemetry.langfuse.init" not in raw
    assert "zelkor-dev-password" not in raw
    assert "databaseUrl:" not in raw


def test_helm_langfuse_otel_secret_from_init_keys():
    import subprocess

    root = Path(__file__).resolve().parents[1]
    chart = root / "charts/zelkor-platform"
    local = root / "profiles/values-local.yaml"
    try:
        proc = subprocess.run(
            [
                "helm",
                "template",
                "zelkor-platform",
                str(chart),
                "-f",
                str(local),
                "-s",
                "templates/langfuse/secret-langfuse-keys.yaml",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        pytest.skip("helm not installed")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "name: zelkor-platform-langfuse-otel" in proc.stdout
    assert "OTEL_TARGETS: LANGFUSE" in proc.stdout
    assert "http://zelkor-platform-langfuse:3000" in proc.stdout
    assert "localhost" not in proc.stdout
    assert "dev-key" not in proc.stdout


def test_helm_langfuse_otel_secret_omitted_when_init_disabled():
    import subprocess

    root = Path(__file__).resolve().parents[1]
    chart = root / "charts/zelkor-platform"
    try:
        proc = subprocess.run(
            [
                "helm",
                "template",
                "zelkor-platform",
                str(chart),
                "--set",
                "platform.telemetry.langfuse.init.enabled=false",
                "--set",
                "postgresql.auth.password=test-pg-pass",
                "--set",
                "clickhouse.auth.password=test-ch-pass",
                "-s",
                "templates/langfuse/secret-langfuse-keys.yaml",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        pytest.skip("helm not installed")
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert "zelkor-platform-langfuse-otel" not in combined


def test_helm_langfuse_init_generates_otel_secret_when_enabled():
    import subprocess

    root = Path(__file__).resolve().parents[1]
    chart = root / "charts/zelkor-platform"
    qs = root / "profiles/values-quickstart.yaml"
    try:
        proc = subprocess.run(
            [
                "helm",
                "template",
                "zelkor-platform",
                str(chart),
                "-f",
                str(qs),
                "--set",
                "postgresql.auth.password=test-pg-pass",
                "--set",
                "clickhouse.auth.password=test-ch-pass",
                "--set",
                "seaweedfs.auth.accessKey=testaccess",
                "--set",
                "seaweedfs.auth.secretKey=testsecretkey123456789012",
                "--set",
                "valkey.auth.password=test-valkey",
                "--set",
                "gateway.hosts.langfuse=langfuse.example.com",
                "--set",
                "gateway.hosts.agents=agents.example.com",
                "--set",
                "platform.telemetry.langfuse.nextauthUrl=https://langfuse.example.com",
                "--set",
                "platform.telemetry.langfuse.salt=salt",
                "--set",
                "platform.telemetry.langfuse.nextauthSecret=nextauth",
                "--set",
                "platform.telemetry.langfuse.encryptionKey=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                "--set",
                "security.mcp.acceptUnprotectedBackends=true",
                "--set",
                "gateway.envoyProxy.enabled=true",
                "-s",
                "templates/langfuse/secret-langfuse-keys.yaml",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        pytest.skip("helm not installed")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "name: zelkor-platform-langfuse-init" in proc.stdout
    assert "name: zelkor-platform-langfuse-otel" in proc.stdout
    assert "pk-lf-" in proc.stdout
    assert "sk-lf-" in proc.stdout


def test_helm_extra_projects_on_seed_job_and_nemo():
    import subprocess
    import tempfile

    root = Path(__file__).resolve().parents[1]
    chart = root / "charts/zelkor-platform"
    local = root / "profiles/values-local.yaml"
    extra_overlay = """
platform:
  telemetry:
    langfuse:
      extraProjects:
        - id: team-a
          name: Team A
          publicKey: pk-lf-team-a-dev-00000000000000000000
          secretKey: sk-lf-team-a-dev-00000000000000000000
"""
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as fh:
            fh.write(extra_overlay)
            extra_path = fh.name
        seed = subprocess.run(
            [
                "helm",
                "template",
                "zelkor",
                str(chart),
                "-f",
                str(local),
                "-f",
                extra_path,
                "-s",
                "templates/langfuse/job-bootstrap.yaml",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        nemo = subprocess.run(
            [
                "helm",
                "template",
                "zelkor",
                str(chart),
                "-f",
                str(local),
                "-f",
                extra_path,
                "-s",
                "templates/guardrails/deployment.yaml",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        import pytest

        pytest.skip("helm not installed")
    finally:
        try:
            Path(extra_path).unlink(missing_ok=True)
        except NameError:
            pass
    if seed.returncode != 0:
        raise AssertionError(seed.stderr or seed.stdout)
    if nemo.returncode != 0:
        raise AssertionError(nemo.stderr or nemo.stdout)
    assert "LANGFUSE_EXTRA_PROJECTS" in seed.stdout
    assert "pk-lf-team-a-dev-00000000000000000000" in seed.stdout
    assert "LANGFUSE_EXTRA_OTLP" in nemo.stdout
    assert "pk-lf-team-a-dev-00000000000000000000" in nemo.stdout


def test_seed_admin_created(monkeypatch):
    monkeypatch.setattr(seed_mod, "LANGFUSE_HOST", "http://lf")
    monkeypatch.setattr(seed_mod, "_admin_exists_sql", lambda email: False)
    monkeypatch.setattr(seed_mod, "_signup", lambda e, p, n: (200, "{}"))
    assert seed_mod.seed_admin_user("a@b.c", "secret", "Admin") == "created"


def test_seed_admin_exists_http(monkeypatch):
    monkeypatch.setattr(seed_mod, "LANGFUSE_HOST", "http://lf")
    monkeypatch.setattr(seed_mod, "_admin_exists_sql", lambda email: False)
    monkeypatch.setattr(seed_mod, "_signup", lambda e, p, n: (422, '{"message":"User already exists"}'))
    monkeypatch.setattr(seed_mod, "_verify_admin_password", lambda e, p: True)
    assert seed_mod.seed_admin_user("a@b.c", "secret") == "exists"


def test_seed_admin_weak_password_fails(monkeypatch):
    monkeypatch.setattr(seed_mod, "_admin_exists_sql", lambda email: False)
    monkeypatch.setattr(
        seed_mod,
        "_signup",
        lambda e, p, n: (422, '{"message":{"name":"ZodError","message":"invalid password"}}'),
    )
    with pytest.raises(RuntimeError, match="signup failed 422"):
        seed_mod.seed_admin_user("a@b.c", "weak", "Admin")


def test_seed_admin_exists_sql(monkeypatch):
    monkeypatch.setattr(seed_mod, "_admin_exists_sql", lambda email: True)
    monkeypatch.setattr(seed_mod, "_verify_admin_password", lambda e, p: True)

    def boom(*_a, **_k):
        raise AssertionError("signup should not run")

    monkeypatch.setattr(seed_mod, "_signup", boom)
    assert seed_mod.seed_admin_user("a@b.c", "secret") == "exists"


def test_seed_admin_exists_sql_wrong_password(monkeypatch):
    monkeypatch.setattr(seed_mod, "_admin_exists_sql", lambda email: True)
    monkeypatch.setattr(seed_mod, "_verify_admin_password", lambda e, p: False)
    with pytest.raises(RuntimeError, match="public signup before bootstrap"):
        seed_mod.seed_admin_user("a@b.c", "secret")


def test_seed_admin_requires_creds():
    with pytest.raises(RuntimeError, match="LANGFUSE_ADMIN"):
        seed_mod.seed_admin_user("", "")


def test_wait_project_api_waits_for_db_then_succeeds(monkeypatch):
    hits = {"db": 0, "api": 0}

    def db(_pk: str, _pid: str) -> bool:
        hits["db"] += 1
        return hits["db"] >= 2

    def req(*_a, **_k):
        hits["api"] += 1
        return {"data": []}

    monkeypatch.setattr(seed_mod, "DATABASE_URL", "postgres://x")
    monkeypatch.setattr(seed_mod, "project_key_bound", db)
    monkeypatch.setattr(seed_mod, "INIT_SETTLE_SEC", 0)
    monkeypatch.setattr(seed_mod, "_request", req)
    monkeypatch.setattr(seed_mod.time, "sleep", lambda *_a, **_k: None)
    seed_mod.wait_project_api(
        {"id": "p", "publicKey": "pk", "secretKey": "sk"},
        attempts=5,
    )
    assert hits["db"] >= 2
    assert hits["api"] == 1


def test_wait_project_api_flushes_valkey_on_401(monkeypatch):
    flushed: list[str] = []

    def req(*_a, **_k):
        if not flushed:
            raise RuntimeError("GET /api/public/llm-connections -> 401: invalid")
        return {"data": []}

    monkeypatch.setattr(seed_mod, "DATABASE_URL", "postgres://x")
    monkeypatch.setattr(seed_mod, "project_key_bound", lambda *_a, **_k: True)
    monkeypatch.setattr(seed_mod, "INIT_SETTLE_SEC", 0)
    monkeypatch.setattr(seed_mod, "invalidate_api_key_cache", lambda sk: flushed.append(sk) or True)
    monkeypatch.setattr(seed_mod, "_request", req)
    monkeypatch.setattr(seed_mod.time, "sleep", lambda *_a, **_k: None)
    seed_mod.wait_project_api(
        {"id": "p", "publicKey": "pk", "secretKey": "sk-lf-x"},
        attempts=5,
    )
    assert flushed == ["sk-lf-x"]


def test_invalidate_api_key_cache_uses_fast_hash(monkeypatch):
    deleted: list[str] = []
    monkeypatch.setattr(seed_mod, "VALKEY_HOST", "valkey")
    monkeypatch.setattr(seed_mod, "LANGFUSE_SALT", "salt")
    monkeypatch.setattr(seed_mod, "valkey_del", lambda key: deleted.append(key) or True)
    monkeypatch.setattr(seed_mod, "flush_all_api_key_cache", lambda: 0)
    assert seed_mod.invalidate_api_key_cache("sk-lf-x")
    assert deleted == [f"api-key:{fast_hashed_secret_key('sk-lf-x', 'salt')}"]


def test_invalidate_api_key_cache_falls_back_to_flush_all(monkeypatch):
    monkeypatch.setattr(seed_mod, "VALKEY_HOST", "valkey")
    monkeypatch.setattr(seed_mod, "LANGFUSE_SALT", "salt")
    monkeypatch.setattr(seed_mod, "valkey_del", lambda _key: False)
    monkeypatch.setattr(seed_mod, "flush_all_api_key_cache", lambda: 2)
    assert seed_mod.invalidate_api_key_cache("sk-lf-x")


def test_project_key_bound_delegates_without_project_id(monkeypatch):
    monkeypatch.setattr(seed_mod, "DATABASE_URL", "")
    assert not seed_mod.project_key_bound("pk", "")
    assert not seed_mod.project_key_bound("pk", "proj")


def test_valkey_keys_parses_api_key_hashes(monkeypatch):
    reply = b"*1\r\n$74\r\napi-key:e881d47e204e5c7d88b09908d2ee3b62f6f1a5c6cd219bdb03291fa33d5af776\r\n"
    monkeypatch.setattr(seed_mod, "VALKEY_HOST", "valkey")
    monkeypatch.setattr(seed_mod, "_valkey_roundtrip", lambda _parts: reply)
    keys = seed_mod.valkey_keys("api-key:*")
    assert keys == ["api-key:e881d47e204e5c7d88b09908d2ee3b62f6f1a5c6cd219bdb03291fa33d5af776"]


def test_fast_hashed_secret_key_is_stable():
    first = fast_hashed_secret_key("sk-lf-x", "salt")
    second = fast_hashed_secret_key("sk-lf-x", "salt")
    assert first == second
    assert first != fast_hashed_secret_key("sk-lf-x", "other")
    assert display_secret_key("sk-lf-abcdef1234") == "sk-lf-...1234"


def test_run_bootstrap_order(monkeypatch):
    order: list[str] = []

    monkeypatch.setattr(seed_mod, "wait_healthy", lambda: order.append("health"))
    monkeypatch.setattr(seed_mod, "SEED_ADMIN", True)
    monkeypatch.setattr(seed_mod, "seed_admin_user", lambda: order.append("admin"))
    monkeypatch.setattr(seed_mod, "SEED_INIT", True)
    monkeypatch.setattr(seed_mod, "seed_init_project_sql", lambda: order.append("init"))
    monkeypatch.setattr(
        seed_mod,
        "parse_extra_projects",
        lambda _raw: [{"id": "x", "name": "x", "publicKey": "pk-x", "secretKey": "sk-x"}],
    )
    monkeypatch.setattr(seed_mod, "seed_extra_projects", lambda: order.append("extras"))
    monkeypatch.setattr(seed_mod, "_armor_enabled", lambda: True)
    monkeypatch.setattr(seed_mod, "seed_armor", lambda _p: order.append("armor"))
    monkeypatch.setattr(seed_mod, "managed_projects", lambda: [{"id": "init"}])
    seed_mod.run_bootstrap()
    assert order == ["health", "admin", "init", "extras", "armor"]


def test_seed_init_project_sql_requires_keys(monkeypatch):
    monkeypatch.setattr(seed_mod, "SEED_INIT", True)
    monkeypatch.setattr(seed_mod, "DATABASE_URL", "postgres://x")
    monkeypatch.setattr(seed_mod, "ORG_ID", "org")
    monkeypatch.setattr(seed_mod, "LANGFUSE_SALT", "salt")
    monkeypatch.setattr(seed_mod, "PROJECT_ID", "")
    with pytest.raises(RuntimeError, match="LANGFUSE_PROJECT_ID"):
        seed_mod.seed_init_project_sql()


def test_helm_bootstrap_wait_init_on_aegra_when_init_enabled():
    import subprocess
    import tempfile

    root = Path(__file__).resolve().parents[1]
    chart = root / "charts/zelkor-platform"
    local = root / "profiles/values-local.yaml"
    try:
        proc = subprocess.run(
            [
                "helm",
                "template",
                "zelkor",
                str(chart),
                "-f",
                str(local),
                "-s",
                "templates/aegra/deployment.yaml",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        pytest.skip("helm not installed")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    out = proc.stdout
    assert "wait-langfuse-bootstrap" in out
    assert "LANGFUSE_HOST" in out
    assert "/api/public/llm-connections" in out
    assert "envFrom:" in out
    assert "zelkor-zelkor-platform-langfuse-otel" in out
    assert "busybox:1.38.0" in out
    assert "kubectl" not in out
    assert "bitnami" not in out.lower()
    assert "langfuse-bootstrap-wait" not in out


def test_langfuse_dispatcher_follows_seed_code():
    import subprocess

    root = Path(__file__).resolve().parents[1]
    chart = root / "charts" / "zelkor-platform"
    cases = (
        (root / "profiles/values-local.yaml", True),
        (root / "profiles/values-local-fast.yaml", False),
    )
    for values, enabled in cases:
        try:
            proc = subprocess.run(
                [
                    "helm",
                    "template",
                    "zelkor",
                    str(chart),
                    "-f",
                    str(values),
                    "-s",
                    "templates/langfuse/deployment.yaml",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            pytest.skip("helm not installed")
        assert proc.returncode == 0, proc.stderr or proc.stdout
        if enabled:
            assert proc.stdout.count("LANGFUSE_CODE_EVAL_DISPATCHER") == 2
            assert 'value: "insecure-local"' in proc.stdout
            assert proc.stdout.count("QUEUE_CONSUMER_CODE_EVAL_EXECUTION_QUEUE_IS_ENABLED") == 2
        else:
            assert "LANGFUSE_CODE_EVAL_DISPATCHER" not in proc.stdout
            assert "QUEUE_CONSUMER_CODE_EVAL_EXECUTION_QUEUE_IS_ENABLED" not in proc.stdout


def test_mcp_prefix_source_bakes_extra_backend(monkeypatch):
    monkeypatch.setenv("MCP_EXTRA_BACKENDS", '[{"name":"acme-tools","url":"http://x"}]')
    src = load_evaluator_source("mcp_prefix")
    assert '"acme-tools__"' in src
    assert "postgres__" in src
    assert "function evaluate" in src


def test_eval_sampling_defaults_and_lab_override(monkeypatch):
    monkeypatch.delenv("SEED_CODE_EVAL_SAMPLING", raising=False)
    assert eval_sampling() == 0.1
    monkeypatch.setenv("SEED_CODE_EVAL_SAMPLING", "1")
    assert eval_sampling() == 1.0
    monkeypatch.setenv("SEED_CODE_EVAL_SAMPLING", "bogus")
    assert eval_sampling() == 0.1


def test_seed_evaluators_upserts_jobs_once(monkeypatch):
    monkeypatch.delenv("SEED_CODE_EVAL_SAMPLING", raising=False)
    calls = []
    stored = {"configs": [], "evaluators": [], "rules": []}

    def fake_request(method, path, body=None, **kwargs):
        calls.append((method, path, body))
        if method == "GET" and path.startswith("/api/public/score-configs"):
            return {"data": list(stored["configs"])}
        if method == "GET" and "/api/public/v2/evaluators" in path:
            return {"data": list(stored["evaluators"]), "meta": {}}
        if method == "GET" and "/api/public/v2/evaluation-rules" in path:
            return {"data": list(stored["rules"]), "meta": {}}
        if method == "POST" and path == "/api/public/score-configs":
            stored["configs"].append({"name": body["name"]})
            return {"name": body["name"]}
        if method == "POST" and path == "/api/public/v2/evaluators":
            row = {
                "id": f"ev-{body['name']}",
                "name": body["name"],
                "sourceCode": body["sourceCode"],
                "sourceCodeLanguage": body["sourceCodeLanguage"],
            }
            stored["evaluators"].append(row)
            return row
        if method == "POST" and path == "/api/public/v2/evaluation-rules":
            row = {
                "id": f"rule-{body['name']}",
                "name": body["name"],
                "enabled": True,
                "sampling": body.get("sampling"),
                "filter": body["filter"],
                "evaluatorAssignments": body["evaluatorAssignments"],
            }
            stored["rules"].append(row)
            return row
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(seed_mod, "_request", fake_request)
    project = {"id": "proj", "publicKey": "pk", "secretKey": "sk"}
    seed_evaluators(project)
    seed_evaluators(project)
    names = [item[1] for item in EVAL_CATALOG]
    created = [
        body["name"]
        for method, path, body in calls
        if method == "POST" and path == "/api/public/v2/evaluators"
    ]
    assert created == names
    rules = [
        body["name"]
        for method, path, body in calls
        if method == "POST" and path == "/api/public/v2/evaluation-rules"
    ]
    assert rules == names
    assert all(
        body["sourceCodeLanguage"] == "TYPESCRIPT"
        for method, path, body in calls
        if method == "POST" and path == "/api/public/v2/evaluators"
    )
    assert not any(method == "PATCH" for method, _path, _body in calls)
    posted_filters = [
        body["filter"]
        for method, path, body in calls
        if method == "POST" and path == "/api/public/v2/evaluation-rules"
    ]
    posted_sampling = [
        body.get("sampling")
        for method, path, body in calls
        if method == "POST" and path == "/api/public/v2/evaluation-rules"
    ]
    assert posted_sampling
    assert all(sample == 0.1 for sample in posted_sampling)
    assert posted_filters
    for filters in posted_filters:
        assert any(
            item.get("column") == "environment"
            and item.get("operator") == "none of"
            and "langfuse-code-eval" in (item.get("value") or [])
            for item in filters
        )


# --- Model prices (surfaces.modelPrices → Langfuse model definitions in every managed project) ---

PRICES = [
    {"model": "gpt-oss:120b", "input": 0.15, "output": 0.6},
    {"model": "gpt-oss:20b", "input": 0.1, "output": 0.5, "cachedInput": 0.05},
]


def test_model_price_definitions_are_per_token_with_exact_match():
    defs = {d["modelName"]: d for d in seed_mod.model_price_definitions(PRICES, [])}
    big = defs["gpt-oss:120b"]
    assert big["matchPattern"] == r"(?i)^gpt\-oss:120b$"
    assert big["prices"] == pytest.approx({"input": 0.15e-6, "output": 0.6e-6})
    small = defs["gpt-oss:20b"]["prices"]
    assert small["input"] == 1e-07  # exact, no float noise in the stored definition
    for key in ("input_cached_tokens", "input_cache_read", "cache_read_input_tokens"):
        assert small[key] == pytest.approx(0.05e-6)


def test_virtual_model_gets_the_price_of_its_most_expensive_member():
    virtual = [{"name": "holmes-default", "models": ["gpt-oss:120b", "gpt-oss:20b"]},
               {"name": "half-priced", "models": ["gpt-oss:20b", "unpriced-model"]}]
    defs = {d["modelName"]: d for d in seed_mod.model_price_definitions(PRICES, virtual)}
    assert defs["holmes-default"]["prices"] == pytest.approx(
        {"input": 0.15e-6, "output": 0.6e-6, "input_cached_tokens": 0.05e-6,
         "input_cache_read": 0.05e-6, "cache_read_input_tokens": 0.05e-6})
    assert "half-priced" not in defs  # a member without a price: no guess


def test_explicit_price_beats_virtual_expansion():
    prices = PRICES + [{"model": "holmes-default", "input": 1, "output": 2}]
    virtual = [{"name": "holmes-default", "models": ["gpt-oss:120b"]}]
    defs = {d["modelName"]: d for d in seed_mod.model_price_definitions(prices, virtual)}
    assert defs["holmes-default"]["prices"] == pytest.approx({"input": 1e-6, "output": 2e-6})


@pytest.mark.parametrize("raw", ['{"model": "x"}', '[{"model": "x", "input": 1}]',
                                 '[{"model": "x", "input": -1, "output": 1}]', '[{"input": 1, "output": 1}]'])
def test_parse_model_prices_rejects_bad_entries(raw):
    with pytest.raises(ValueError):
        seed_mod.parse_model_prices(raw)


def test_sync_model_prices_upserts_ours_and_deletes_only_our_stale_ones(monkeypatch):
    project = {"id": "proj-1", "publicKey": "pk", "secretKey": "sk"}
    stale = seed_mod.model_price_id("proj-1", "retired-model")
    listing = {"data": [
        {"id": stale, "modelName": "retired-model", "isLangfuseManaged": False},
        {"id": "user-made", "modelName": "my-finetune", "isLangfuseManaged": False},
        {"id": "builtin", "modelName": "gpt-4o", "isLangfuseManaged": True},
    ], "meta": {"page": 1, "totalPages": 1}}
    calls: list[tuple[str, str, dict | None]] = []

    def fake_request(method, path, body=None, **kw):
        assert (kw["public_key"], kw["secret_key"]) == ("pk", "sk")
        calls.append((method, path, body))
        return listing if method == "GET" else {}

    monkeypatch.setattr(seed_mod, "_request", fake_request)
    defs = seed_mod.model_price_definitions(PRICES[:1], [])
    seed_mod.sync_model_prices(project, defs)
    puts = [(p, b) for m, p, b in calls if m == "PUT"]
    assert puts == [(f"/api/public/models/{seed_mod.model_price_id('proj-1', 'gpt-oss:120b')}", {
        "modelName": "gpt-oss:120b", "matchPattern": r"(?i)^gpt\-oss:120b$", "unit": "TOKENS",
        "pricingTiers": [{"name": "Standard", "isDefault": True, "priority": 0, "conditions": [],
                          "prices": defs[0]["prices"]}]})]
    assert [p for m, p, _ in calls if m == "DELETE"] == [f"/api/public/models/{stale}"]


def test_model_price_id_differs_per_project():
    assert seed_mod.model_price_id("a", "m") != seed_mod.model_price_id("b", "m")
    assert seed_mod.model_price_id("a", "m").startswith(seed_mod.MODEL_PRICE_ID_PREFIX)


def test_seed_armor_syncs_model_prices_per_project(monkeypatch):
    synced: list[str] = []
    monkeypatch.setattr(seed_mod, "wait_project_api", lambda p: None)
    monkeypatch.setattr(seed_mod, "SEED_CONNECTION", False)
    monkeypatch.setattr(seed_mod, "SEED_TOOLS", False)
    monkeypatch.setattr(seed_mod, "SEED_EVALS", False)
    monkeypatch.setattr(seed_mod, "MODEL_PRICES_RAW", json.dumps(PRICES))
    monkeypatch.setattr(seed_mod, "VIRTUAL_MODELS_RAW", "[]")
    monkeypatch.setattr(seed_mod, "sync_model_prices", lambda p, defs: synced.append((p["id"], len(defs))))
    seed_mod.seed_armor([{"id": "init"}, {"id": "extra"}])
    assert synced == [("init", 2), ("extra", 2)]


def _render_bootstrap(*sets):
    import subprocess

    root = Path(__file__).resolve().parents[1]
    cmd = ["helm", "template", "zelkor", str(root / "charts/zelkor-platform"),
           "-f", str(root / "profiles/values-local.yaml"),
           "-s", "templates/langfuse/job-bootstrap.yaml"]
    for s in sets:
        cmd += ["--set-json", s]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        pytest.skip("helm not installed")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc.stdout


def test_helm_passes_model_prices_and_virtual_models_to_the_seed():
    out = _render_bootstrap(
        'platform.telemetry.langfuse.surfaces.modelPrices=[{"model":"gpt-oss:20b","input":0.1,"output":0.5}]')
    assert "LANGFUSE_MODEL_PRICES" in out and "gpt-oss:20b" in out
    assert "LANGFUSE_VIRTUAL_MODELS" in out


def test_helm_model_prices_default_empty():
    import yaml as _yaml

    root = Path(__file__).resolve().parents[1]
    values = _yaml.safe_load((root / "charts/zelkor-platform/values.yaml").read_text())
    assert values["platform"]["telemetry"]["langfuse"]["surfaces"]["modelPrices"] == []
