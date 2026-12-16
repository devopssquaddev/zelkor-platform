"""Idempotent Langfuse CE-3 surface seed (no inline Helm Python)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from base64 import b64encode
from typing import Any, Dict, List, Optional

try:
    import bcrypt
except ImportError:  # unit tests import helpers without the hasher
    bcrypt = None  # type: ignore[assignment]

try:
    import psycopg
except ImportError:  # unit tests import helpers without the binary driver
    psycopg = None  # type: ignore[assignment]

logger = logging.getLogger("zelkor-langfuse-seed")

LANGFUSE_HOST = os.getenv("LANGFUSE_HOST", "").rstrip("/")
PUBLIC_KEY = os.getenv("LANGFUSE_PUBLIC_KEY", "")
SECRET_KEY = os.getenv("LANGFUSE_SECRET_KEY", "")
CONNECTION_NAME = os.getenv("LANGFUSE_CONNECTION_NAME", "zelkor-ai-gateway")
AI_GATEWAY_BASE_URL = os.getenv("AI_GATEWAY_BASE_URL", "").rstrip("/")
CONSUMER_KEY = os.getenv("AI_GATEWAY_CONSUMER_KEY", "")
CUSTOM_MODELS = [m.strip() for m in os.getenv("LANGFUSE_CUSTOM_MODELS", "").split(",") if m.strip()]
SEED_CONNECTION = os.getenv("SEED_LLM_CONNECTION", "").lower() in ("1", "true", "yes")
SEED_TOOLS = os.getenv("SEED_MCP_TOOLS", "").lower() in ("1", "true", "yes")
SEED_EVALS = os.getenv("SEED_CODE_EVALUATORS", "").lower() in ("1", "true", "yes")


def eval_sampling() -> float:
    raw = (os.getenv("SEED_CODE_EVAL_SAMPLING") or "0.1").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 0.1
    return min(1.0, max(0.0, value))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PROJECT_ID = os.getenv("LANGFUSE_PROJECT_ID", "").strip()
ORG_ID = os.getenv("LANGFUSE_ORG_ID", "").strip()
LANGFUSE_SALT = os.getenv("LANGFUSE_SALT", "").strip()
VALKEY_HOST = os.getenv("VALKEY_HOST", "").strip()
VALKEY_PORT = int(os.getenv("VALKEY_PORT", "6379") or "6379")
VALKEY_PASSWORD = os.getenv("VALKEY_PASSWORD", "")
EXTRA_PROJECTS_RAW = os.getenv("LANGFUSE_EXTRA_PROJECTS", "").strip()
# surfaces.modelPrices (USD per 1M tokens) and workspace.models.virtualModels, both JSON arrays.
MODEL_PRICES_RAW = os.getenv("LANGFUSE_MODEL_PRICES", "").strip()
VIRTUAL_MODELS_RAW = os.getenv("LANGFUSE_VIRTUAL_MODELS", "").strip()
SEED_ADMIN = os.getenv("SEED_ADMIN", "").lower() in ("1", "true", "yes")
SEED_INIT = os.getenv("SEED_INIT", "").lower() in ("1", "true", "yes")
ORG_NAME = os.getenv("LANGFUSE_ORG_NAME", "").strip()
PROJECT_NAME = os.getenv("LANGFUSE_PROJECT_NAME", "").strip()
INIT_USER_EMAIL = os.getenv("LANGFUSE_INIT_USER_EMAIL", "").strip()
# Cold Langfuse (Prisma + ClickHouse) exceeds the old 60s window.
HEALTH_ATTEMPTS = int(os.getenv("LANGFUSE_HEALTH_ATTEMPTS", "180"))
INIT_SETTLE_SEC = float(os.getenv("LANGFUSE_INIT_SETTLE_SEC", "2"))
ADMIN_EMAIL = os.getenv("LANGFUSE_ADMIN_EMAIL", "").strip()
ADMIN_PASSWORD = os.getenv("LANGFUSE_ADMIN_PASSWORD", "")
ADMIN_NAME = os.getenv("LANGFUSE_ADMIN_NAME", "Admin").strip() or "Admin"
MCP_URL = os.getenv("MCP_URL", "").rstrip("/")


def mcp_streamable_http_url() -> str:
    """POST target for MCP streamable HTTP (job may set MCP_URL with or without /mcp suffix)."""
    base = MCP_URL.rstrip("/")
    if not base:
        return ""
    if base.endswith("/mcp"):
        return base
    return f"{base}/mcp"
TOOL_NAME_OK = re.compile(r"^[a-zA-Z0-9._-]+$")
MCP_TENANT = os.getenv("MCP_SEED_TENANT", "seed")
MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "").strip()
NATIVE_PREFIXES = ("postgres__", "qdrant__", "sandbox__", "aigateway__")


def parse_extra_projects(raw: str) -> List[Dict[str, str]]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError as exc:
        raise ValueError(f"LANGFUSE_EXTRA_PROJECTS is not valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError("LANGFUSE_EXTRA_PROJECTS must be a JSON array")
    out: List[Dict[str, str]] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"LANGFUSE_EXTRA_PROJECTS[{idx}] must be an object")
        pid = str(item.get("id") or "").strip()
        public_key = str(item.get("publicKey") or item.get("public_key") or "").strip()
        secret_key = str(item.get("secretKey") or item.get("secret_key") or "").strip()
        name = str(item.get("name") or pid).strip()
        if not pid or not public_key or not secret_key:
            raise ValueError(
                f"LANGFUSE_EXTRA_PROJECTS[{idx}] requires id, publicKey, and secretKey"
            )
        out.append(
            {
                "id": pid,
                "name": name,
                "publicKey": public_key,
                "secretKey": secret_key,
            }
        )
    return out


def managed_projects() -> List[Dict[str, str]]:
    """init ∪ extraProjects. Armor seed loops this list."""
    extras = parse_extra_projects(EXTRA_PROJECTS_RAW)
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    if PROJECT_ID and PUBLIC_KEY and SECRET_KEY:
        out.append(
            {
                "id": PROJECT_ID,
                "name": PROJECT_ID,
                "publicKey": PUBLIC_KEY,
                "secretKey": SECRET_KEY,
            }
        )
        seen.add(PUBLIC_KEY)
    for proj in extras:
        if proj["publicKey"] in seen:
            continue
        seen.add(proj["publicKey"])
        out.append(proj)
    return out


def display_secret_key(secret: str) -> str:
    if len(secret) < 10:
        return secret[:3] + "..."
    return secret[:6] + "..." + secret[-4:]


def fast_hashed_secret_key(secret: str, salt: str) -> str:
    """Langfuse `createShaHash`: sha256(secret + sha256(salt).hexdigest())."""
    inner = hashlib.sha256(salt.encode("utf-8")).hexdigest()
    h = hashlib.sha256()
    h.update(secret.encode("utf-8"))
    h.update(inner.encode("utf-8"))
    return h.hexdigest()


def hashed_secret_key(secret: str) -> str:
    if bcrypt is None:
        raise RuntimeError("bcrypt is required to seed Langfuse API keys")
    return bcrypt.hashpw(secret.encode("utf-8"), bcrypt.gensalt(rounds=11)).decode("utf-8")


def extra_backend_names(raw: str) -> List[str]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [str(item.get("name") or "") for item in data if isinstance(item, dict)]


def keep_mcp_tool(name: str, extras: List[str]) -> bool:
    if name.startswith(NATIVE_PREFIXES):
        return True
    return any(name.startswith(f"{prefix}__") for prefix in extras if prefix)


def to_openai_function(tool: dict) -> dict:
    llm = to_llm_tool(tool)
    return {
        "type": "function",
        "function": {
            "name": llm["name"],
            "description": llm["description"],
            "parameters": llm["parameters"],
        },
    }


def to_llm_tool(tool: dict) -> dict:
    """Langfuse Playground LlmTool row / prompt.config.tools (flat, not OpenAI-wrapped)."""
    params = tool.get("inputSchema") or tool.get("parameters") or {"type": "object", "properties": {}}
    if not isinstance(params, dict):
        params = {"type": "object", "properties": {}}
    if params.get("type") != "object":
        params = {"type": "object", "properties": params.get("properties") or {}}
    return {
        "name": str(tool.get("name") or ""),
        "description": str(tool.get("description") or ""),
        "parameters": params,
    }


def _auth_header(public_key: str = "", secret_key: str = "") -> str:
    token = b64encode(
        f"{public_key or PUBLIC_KEY}:{secret_key or SECRET_KEY}".encode("utf-8")
    ).decode("ascii")
    return f"Basic {token}"


def _request(
    method: str,
    path: str,
    body: Optional[dict] = None,
    *,
    public_key: str = "",
    secret_key: str = "",
    auth: bool = True,
) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = _auth_header(public_key, secret_key)
    req = urllib.request.Request(
        f"{LANGFUSE_HOST}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"{method} {path} -> {exc.code}: {detail}") from exc


def wait_healthy(attempts: int | None = None) -> None:
    last = ""
    n = HEALTH_ATTEMPTS if attempts is None else attempts
    for _ in range(n):
        try:
            urllib.request.urlopen(f"{LANGFUSE_HOST}/api/public/health", timeout=5)
            logger.info("Langfuse healthy")
            return
        except Exception as exc:
            last = str(exc)
            logger.debug("Langfuse health retry: %s", exc)
            time.sleep(2)
    raise RuntimeError(f"Langfuse not healthy: {last}")


def existing_custom_models(*, public_key: str = "", secret_key: str = "") -> List[str]:
    try:
        rows = _request("GET", "/api/public/llm-connections", public_key=public_key, secret_key=secret_key)
    except Exception as exc:
        logger.info("llm-connections GET skipped (%s)", exc)
        return []
    data = rows.get("data") if isinstance(rows, dict) else rows
    if not isinstance(data, list):
        return []
    for row in data:
        if not isinstance(row, dict):
            continue
        if (row.get("provider") or row.get("name")) != CONNECTION_NAME:
            continue
        models = row.get("customModels") or row.get("custom_models") or []
        return [str(m).strip() for m in models if str(m).strip()]
    return []


def resolve_custom_models(configured: List[str], existing: List[str]) -> List[str]:
    """Helm-supplied ids win. Empty helm list must not wipe UI-added models."""
    if configured:
        return configured
    return existing


def seed_connection(project: Dict[str, str]) -> None:
    if not AI_GATEWAY_BASE_URL or not CONSUMER_KEY:
        logger.info("skip llm-connection: missing AI_GATEWAY_BASE_URL or consumer key")
        return
    models = resolve_custom_models(
        CUSTOM_MODELS,
        existing_custom_models(public_key=project["publicKey"], secret_key=project["secretKey"]),
    )
    payload = {
        "provider": CONNECTION_NAME,
        "adapter": "openai",
        "secretKey": CONSUMER_KEY,
        "baseURL": AI_GATEWAY_BASE_URL,
        "withDefaultModels": False,
        "customModels": models,
    }
    _request(
        "PUT",
        "/api/public/llm-connections",
        payload,
        public_key=project["publicKey"],
        secret_key=project["secretKey"],
    )
    logger.info(
        "seeded llm-connection %s project=%s -> %s models=%s",
        CONNECTION_NAME,
        project["id"],
        AI_GATEWAY_BASE_URL,
        models,
    )
    seed_default_eval_model(project, models)


def seed_default_eval_model(project: Dict[str, str], models: List[str]) -> None:
    """Point Langfuse's project default eval model at the seeded gateway connection.

    Langfuse 4.50 has no public API for this row. ``upsertDefaultModel`` probes
    structured output before it writes; code evaluators do not call the model,
    but a missing row leaves the eval configuration invalid.
    """
    model = models[0] if models else ""
    project_id = (project.get("id") or "").strip()
    if not model or not project_id or not DATABASE_URL:
        logger.info("skip default eval model: missing model, project, or database")
        return
    if psycopg is None:
        raise RuntimeError("psycopg is required to seed the default evaluation model")
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO default_llm_models (
                    id, created_at, updated_at, project_id, llm_api_key_id,
                    provider, adapter, model, model_params
                )
                SELECT %s, NOW(), NOW(), k.project_id, k.id, k.provider, k.adapter, %s, '{}'::jsonb
                FROM llm_api_keys k
                WHERE k.project_id = %s AND k.provider = %s
                ON CONFLICT (project_id) DO UPDATE SET
                    llm_api_key_id = EXCLUDED.llm_api_key_id,
                    provider = EXCLUDED.provider,
                    adapter = EXCLUDED.adapter,
                    model = EXCLUDED.model,
                    model_params = EXCLUDED.model_params,
                    updated_at = NOW()
                """,
                (f"defm{uuid.uuid4().hex}", model, project_id, CONNECTION_NAME),
            )
            seeded = cur.rowcount
            if seeded:
                cur.execute(
                    """
                    UPDATE evaluators
                    SET blocked_at = NULL, block_reason = NULL, block_message = NULL, updated_at = NOW()
                    WHERE project_id = %s AND block_reason = 'DEFAULT_EVAL_MODEL_MISSING'
                    """,
                    (project_id,),
                )
        conn.commit()
    if seeded:
        logger.info(
            "seeded default eval model project=%s provider=%s model=%s",
            project_id,
            CONNECTION_NAME,
            model,
        )
    else:
        logger.info(
            "skip default eval model: llm connection %s missing project=%s",
            CONNECTION_NAME,
            project_id,
        )


def mcp_tools_list() -> List[Dict[str, Any]]:
    endpoint = mcp_streamable_http_url()
    if not endpoint:
        return []

    import asyncio

    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Accept": "application/json, text/event-stream"}
    if MCP_AUTH_TOKEN:
        token = (
            MCP_AUTH_TOKEN
            if MCP_AUTH_TOKEN.lower().startswith("bearer ")
            else f"Bearer {MCP_AUTH_TOKEN}"
        )
        headers["Authorization"] = token

    async def _run() -> List[Dict[str, Any]]:
        async with httpx.AsyncClient(headers=headers, timeout=30.0) as http_client:
            async with streamable_http_client(endpoint, http_client=http_client) as streams:
                read_stream, write_stream, _ = streams
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    return [t.model_dump(mode="json") for t in result.tools]

    return asyncio.run(_run())


def load_mcp_tools() -> List[Dict[str, Any]]:
    extras = extra_backend_names(os.getenv("MCP_EXTRA_BACKENDS", "[]"))
    last = ""
    tools: List[Dict[str, Any]] = []
    for _ in range(15):
        try:
            tools = mcp_tools_list()
            break
        except Exception as exc:
            last = str(exc)
            time.sleep(2)
    else:
        raise RuntimeError(f"MCP tools/list failed: {last}")
    return [
        to_llm_tool(t)
        for t in tools
        if keep_mcp_tool(t.get("name") or "", extras) and TOOL_NAME_OK.match(t.get("name") or "")
    ]


def seed_tools_for_project(project: Dict[str, str], saved: List[Dict[str, Any]]) -> None:
    upsert_llm_tools(saved, project["id"])
    _request(
        "POST",
        "/api/public/v2/prompts",
        {
            "name": "zelkor-mcp-tools",
            "type": "text",
            "prompt": "Zelkor MCP tool catalog. Playground execution is mocked.",
            "labels": ["production"],
            "config": {"tools": saved},
        },
        public_key=project["publicKey"],
        secret_key=project["secretKey"],
    )
    logger.info("seeded %s MCP tools into project %s", len(saved), project["id"])


def upsert_llm_tools(tools: List[Dict[str, Any]], project_id: str) -> None:
    """Playground saved-tools picker reads llm_tools. 4.24 has no public tools API."""
    if not DATABASE_URL or not project_id:
        raise RuntimeError("SEED_MCP_TOOLS requires DATABASE_URL and a project id")
    if psycopg is None:
        raise RuntimeError("psycopg is required to seed Langfuse llm_tools")
    sql = """
        INSERT INTO llm_tools (id, created_at, updated_at, project_id, name, description, parameters)
        VALUES (%s, NOW(), NOW(), %s, %s, %s, %s::jsonb)
        ON CONFLICT (project_id, name) DO UPDATE SET
            description = EXCLUDED.description,
            parameters = EXCLUDED.parameters,
            updated_at = NOW()
    """
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            for tool in tools:
                cur.execute(
                    sql,
                    (
                        f"cl{uuid.uuid4().hex}",
                        project_id,
                        tool["name"],
                        tool["description"],
                        json.dumps(tool["parameters"]),
                    ),
                )
        conn.commit()


def seed_extra_projects() -> None:
    """Upsert extra Langfuse projects + API keys (SQL; 4.24 project API needs an org key)."""
    projects = parse_extra_projects(EXTRA_PROJECTS_RAW)
    if not projects:
        return
    if not DATABASE_URL or not ORG_ID or not LANGFUSE_SALT:
        raise RuntimeError("LANGFUSE_EXTRA_PROJECTS requires DATABASE_URL, LANGFUSE_ORG_ID, LANGFUSE_SALT")
    if psycopg is None:
        raise RuntimeError("psycopg is required to seed extra Langfuse projects")
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            for proj in projects:
                cur.execute(
                    """
                    INSERT INTO projects (id, org_id, name, created_at, updated_at, has_traces)
                    VALUES (%s, %s, %s, NOW(), NOW(), false)
                    ON CONFLICT (id) DO UPDATE SET
                        name = EXCLUDED.name,
                        updated_at = NOW(),
                        deleted_at = NULL
                    """,
                    (proj["id"], ORG_ID, proj["name"]),
                )
                cur.execute(
                    """
                    INSERT INTO api_keys (
                        id, created_at, note, public_key, hashed_secret_key, display_secret_key,
                        project_id, fast_hashed_secret_key, scope, is_in_app_agent_key
                    )
                    VALUES (%s, NOW(), %s, %s, %s, %s, %s, %s, 'PROJECT', false)
                    ON CONFLICT (public_key) DO UPDATE SET
                        project_id = EXCLUDED.project_id,
                        hashed_secret_key = EXCLUDED.hashed_secret_key,
                        fast_hashed_secret_key = EXCLUDED.fast_hashed_secret_key,
                        display_secret_key = EXCLUDED.display_secret_key,
                        note = EXCLUDED.note
                    """,
                    (
                        f"clkf{uuid.uuid4().hex}",
                        f"Zelkor extra project {proj['id']}",
                        proj["publicKey"],
                        hashed_secret_key(proj["secretKey"]),
                        display_secret_key(proj["secretKey"]),
                        proj["id"],
                        fast_hashed_secret_key(proj["secretKey"], LANGFUSE_SALT),
                    ),
                )
                if PROJECT_ID:
                    cur.execute(
                        """
                        INSERT INTO project_memberships (
                            project_id, user_id, created_at, updated_at, org_membership_id, role
                        )
                        SELECT %s, user_id, NOW(), NOW(), org_membership_id, role
                        FROM project_memberships
                        WHERE project_id = %s
                        ON CONFLICT (project_id, user_id) DO NOTHING
                        """,
                        (proj["id"], PROJECT_ID),
                    )
        conn.commit()
    logger.info("seeded %s extra Langfuse project(s)", len(projects))


def _lookup_user_id(email: str) -> Optional[str]:
    if not email or not DATABASE_URL or psycopg is None:
        return None
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM users WHERE lower(email) = lower(%s) LIMIT 1",
                    (email,),
                )
                row = cur.fetchone()
                return str(row[0]) if row else None
    except Exception as exc:
        logger.debug("user lookup skipped: %s", exc)
        return None


def seed_init_project_sql() -> None:
    """Postgres-first init org/project/api_keys (replaces Langfuse LANGFUSE_INIT_* env)."""
    if not SEED_INIT:
        return
    if not DATABASE_URL or not ORG_ID or not LANGFUSE_SALT:
        raise RuntimeError("SEED_INIT requires DATABASE_URL, LANGFUSE_ORG_ID, LANGFUSE_SALT")
    if not PROJECT_ID or not PUBLIC_KEY or not SECRET_KEY:
        raise RuntimeError("SEED_INIT requires LANGFUSE_PROJECT_ID, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY")
    if psycopg is None:
        raise RuntimeError("psycopg is required to seed Langfuse init project")
    extra_pks = {p["publicKey"] for p in parse_extra_projects(EXTRA_PROJECTS_RAW)}
    if PUBLIC_KEY in extra_pks:
        raise RuntimeError("langfuse.init.projectPublicKey must not match an extraProjects publicKey")
    org_name = ORG_NAME or ORG_ID
    project_name = PROJECT_NAME or PROJECT_ID
    owner_email = INIT_USER_EMAIL or ADMIN_EMAIL
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO organizations (id, name, created_at, updated_at)
                VALUES (%s, %s, NOW(), NOW())
                ON CONFLICT (id) DO UPDATE SET
                    name = EXCLUDED.name,
                    updated_at = NOW()
                """,
                (ORG_ID, org_name),
            )
            cur.execute(
                """
                INSERT INTO projects (id, org_id, name, created_at, updated_at, has_traces)
                VALUES (%s, %s, %s, NOW(), NOW(), false)
                ON CONFLICT (id) DO UPDATE SET
                    org_id = EXCLUDED.org_id,
                    name = EXCLUDED.name,
                    updated_at = NOW(),
                    deleted_at = NULL
                """,
                (PROJECT_ID, ORG_ID, project_name),
            )
            cur.execute(
                """
                INSERT INTO api_keys (
                    id, created_at, note, public_key, hashed_secret_key, display_secret_key,
                    project_id, fast_hashed_secret_key, scope, is_in_app_agent_key
                )
                VALUES (%s, NOW(), %s, %s, %s, %s, %s, %s, 'PROJECT', false)
                ON CONFLICT (public_key) DO UPDATE SET
                    project_id = EXCLUDED.project_id,
                    hashed_secret_key = EXCLUDED.hashed_secret_key,
                    fast_hashed_secret_key = EXCLUDED.fast_hashed_secret_key,
                    display_secret_key = EXCLUDED.display_secret_key,
                    note = EXCLUDED.note
                """,
                (
                    f"clkf{uuid.uuid4().hex}",
                    f"Zelkor init project {PROJECT_ID}",
                    PUBLIC_KEY,
                    hashed_secret_key(SECRET_KEY),
                    display_secret_key(SECRET_KEY),
                    PROJECT_ID,
                    fast_hashed_secret_key(SECRET_KEY, LANGFUSE_SALT),
                ),
            )
            user_id = _lookup_user_id(owner_email) if owner_email else None
            if user_id:
                org_membership_id = f"orgmem{uuid.uuid4().hex[:20]}"
                cur.execute(
                    """
                    INSERT INTO organization_memberships (
                        id, org_id, user_id, role, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, 'OWNER', NOW(), NOW())
                    ON CONFLICT (org_id, user_id) DO UPDATE SET
                        role = 'OWNER',
                        updated_at = NOW()
                    RETURNING id
                    """,
                    (org_membership_id, ORG_ID, user_id),
                )
                row = cur.fetchone()
                org_membership_id = str(row[0]) if row else org_membership_id
                cur.execute(
                    """
                    INSERT INTO project_memberships (
                        project_id, user_id, created_at, updated_at, org_membership_id, role
                    )
                    VALUES (%s, %s, NOW(), NOW(), %s, 'OWNER')
                    ON CONFLICT (project_id, user_id) DO UPDATE SET
                        role = 'OWNER',
                        org_membership_id = EXCLUDED.org_membership_id,
                        updated_at = NOW()
                    """,
                    (PROJECT_ID, user_id, org_membership_id),
                )
        conn.commit()
    logger.info(
        "seeded init org=%s project=%s public_key=%s",
        ORG_ID,
        PROJECT_ID,
        PUBLIC_KEY,
        extra={"event": "init_project_sql"},
    )


_TYPE_TOOL = {"type": "stringOptions", "column": "type", "operator": "any of", "value": ["TOOL"]}
_TYPE_GENERATION = {
    "type": "stringOptions",
    "column": "type",
    "operator": "any of",
    "value": ["GENERATION"],
}
_LEVEL_ERROR = {"type": "stringOptions", "column": "level", "operator": "any of", "value": ["ERROR"]}
_ROOT = {"type": "boolean", "column": "isRootObservation", "operator": "=", "value": True}
_ENV_NOT_CODE_EVAL = {
    "type": "stringOptions",
    "column": "environment",
    "operator": "none of",
    "value": ["langfuse-code-eval"],
}
_HAS_TOOL_NAMES = {
    "type": "stringObject",
    "column": "metadata",
    "key": "tool_names",
    "operator": "is set",
    "value": "",
}
_PREFIX_LINE = 'const PREFIXES = ["postgres__", "qdrant__", "sandbox__", "aigateway__"];'


def _rule(*filters: dict) -> list:
    return [_ENV_NOT_CODE_EVAL, *filters]


# filename, score name, description, rule filter
EVAL_CATALOG = (
    (
        "refusal",
        "zelkor-refusal-present",
        "Blocked GENERATION observations include platform refusal text.",
        _rule(_TYPE_GENERATION),
    ),
    (
        "mcp_prefix",
        "zelkor-mcp-prefix",
        "Agent tool observations use a native MCP prefix (postgres__/qdrant__/sandbox__/aigateway__).",
        _rule(_TYPE_TOOL),
    ),
    (
        "tenant",
        "zelkor-tenant-userid",
        "Agent traces stamp userId / tenant metadata.",
        _rule(_ROOT, _HAS_TOOL_NAMES),
    ),
    (
        "tool_succeeded",
        "zelkor-tool-succeeded",
        "TOOL observations are not in error.",
        _rule(_TYPE_TOOL, _LEVEL_ERROR),
    ),
    (
        "tool_repeat",
        "zelkor-tool-repeat",
        "A tool name is not repeated in the run.",
        _rule(_TYPE_TOOL),
    ),
    (
        "sandbox_clean",
        "zelkor-sandbox-clean",
        "TOOL observations do not set sandbox.violation.",
        _rule(_TYPE_TOOL),
    ),
    (
        "step_budget",
        "zelkor-step-budget",
        "Pregel root tool_names length is at most 25.",
        _rule(_ROOT, _HAS_TOOL_NAMES),
    ),
    (
        "tool_names",
        "zelkor-tool-names",
        "Pregel root tool_names is a JSON array of strings.",
        _rule(_ROOT, _HAS_TOOL_NAMES),
    ),
)


def evaluator_prefixes() -> List[str]:
    prefixes = list(NATIVE_PREFIXES)
    for name in extra_backend_names(os.getenv("MCP_EXTRA_BACKENDS", "[]")):
        token = f"{name}__" if name and not name.endswith("__") else name
        if token and token not in prefixes:
            prefixes.append(token)
    return prefixes


def load_evaluator_source(filename: str) -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "evaluators", f"{filename}.ts")
    with open(path, encoding="utf-8") as handle:
        src = handle.read()
    if filename == "mcp_prefix":
        src = src.replace(_PREFIX_LINE, f"const PREFIXES = {json.dumps(evaluator_prefixes())};", 1)
    return src


def _page_items(page: Any) -> tuple[List[dict], str]:
    if isinstance(page, list):
        return [row for row in page if isinstance(row, dict)], ""
    if not isinstance(page, dict):
        return [], ""
    data = page.get("data") or []
    rows = [row for row in data if isinstance(row, dict)]
    meta = page.get("meta") if isinstance(page.get("meta"), dict) else {}
    nxt = str(meta.get("nextCursor") or meta.get("next_cursor") or "")
    return rows, nxt


def _list_public(path: str, *, public_key: str, secret_key: str) -> List[dict]:
    items: List[dict] = []
    cursor = ""
    seen: set[str] = set()
    for _ in range(20):
        query = f"{path}?limit=100"
        if cursor:
            query += "&cursor=" + urllib.parse.quote(cursor, safe="")
        page = _request("GET", query, public_key=public_key, secret_key=secret_key)
        rows, nxt = _page_items(page)
        items.extend(rows)
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        cursor = nxt
    return items


def _upsert_score_configs(project: Dict[str, str]) -> None:
    existing = _request(
        "GET",
        "/api/public/score-configs?limit=100",
        public_key=project["publicKey"],
        secret_key=project["secretKey"],
    )
    names = {c.get("name") for c in (existing.get("data") or [])}
    for _filename, score_name, description, _filt in EVAL_CATALOG:
        if score_name in names:
            continue
        _request(
            "POST",
            "/api/public/score-configs",
            {"name": score_name, "dataType": "BOOLEAN", "description": description},
            public_key=project["publicKey"],
            secret_key=project["secretKey"],
        )


def _upsert_code_evaluator(
    project: Dict[str, str],
    *,
    name: str,
    description: str,
    source: str,
    existing: List[dict],
) -> str:
    match = next((row for row in existing if row.get("name") == name), None)
    body = {
        "name": name,
        "description": description,
        "type": "code",
        "sourceCode": source,
        "sourceCodeLanguage": "TYPESCRIPT",
    }
    keys = (project["publicKey"], project["secretKey"])
    if match is None:
        created = _request(
            "POST",
            "/api/public/v2/evaluators",
            body,
            public_key=keys[0],
            secret_key=keys[1],
        )
        evaluator_id = str(created.get("id") or "")
        if not evaluator_id:
            raise RuntimeError(f"evaluator {name} created without id")
        existing.append(created)
        return evaluator_id
    evaluator_id = str(match.get("id") or "")
    if match.get("sourceCode") != source or match.get("sourceCodeLanguage") != "TYPESCRIPT":
        _request(
            "PATCH",
            f"/api/public/v2/evaluators/{urllib.parse.quote(evaluator_id, safe='')}",
            {
                "type": "code",
                "sourceCode": source,
                "sourceCodeLanguage": "TYPESCRIPT",
            },
            public_key=keys[0],
            secret_key=keys[1],
        )
    return evaluator_id


def _upsert_eval_rule(
    project: Dict[str, str],
    *,
    name: str,
    evaluator_id: str,
    filters: List[dict],
    existing: List[dict],
) -> None:
    assignment = [{"evaluatorId": evaluator_id, "variableMapping": None}]
    sampling = eval_sampling()
    match = next((row for row in existing if row.get("name") == name), None)
    keys = (project["publicKey"], project["secretKey"])
    if match is None:
        created = _request(
            "POST",
            "/api/public/v2/evaluation-rules",
            {
                "name": name,
                "enabled": True,
                "sampling": sampling,
                "filter": filters,
                "evaluatorAssignments": assignment,
            },
            public_key=keys[0],
            secret_key=keys[1],
        )
        existing.append(created if isinstance(created, dict) else {"name": name})
        return
    current_ids = {
        str(item.get("evaluatorId") or "")
        for item in (match.get("evaluatorAssignments") or [])
        if isinstance(item, dict)
    }
    same_filter = json.dumps(match.get("filter") or [], sort_keys=True) == json.dumps(
        filters, sort_keys=True
    )
    try:
        current_sampling = float(match.get("sampling"))
    except (TypeError, ValueError):
        current_sampling = 1.0
    same_sampling = abs(current_sampling - sampling) < 1e-9
    if (
        match.get("enabled") is True
        and same_filter
        and same_sampling
        and current_ids == {evaluator_id}
    ):
        return
    rule_id = str(match.get("id") or "")
    _request(
        "PATCH",
        f"/api/public/v2/evaluation-rules/{urllib.parse.quote(rule_id, safe='')}",
        {
            "enabled": True,
            "sampling": sampling,
            "filter": filters,
            "evaluatorAssignments": assignment,
        },
        public_key=keys[0],
        secret_key=keys[1],
    )


def seed_evaluators(project: Dict[str, str]) -> None:
    _upsert_score_configs(project)
    keys = {"public_key": project["publicKey"], "secret_key": project["secretKey"]}
    evaluators = _list_public("/api/public/v2/evaluators", **keys)
    rules = _list_public("/api/public/v2/evaluation-rules", **keys)
    for filename, score_name, description, filters in EVAL_CATALOG:
        evaluator_id = _upsert_code_evaluator(
            project,
            name=score_name,
            description=description,
            source=load_evaluator_source(filename),
            existing=evaluators,
        )
        _upsert_eval_rule(
            project,
            name=score_name,
            evaluator_id=evaluator_id,
            filters=filters,
            existing=rules,
        )
    logger.info("seeded code evaluators project=%s count=%s", project["id"], len(EVAL_CATALOG))


def project_key_in_db(public_key: str) -> bool:
    return project_key_bound(public_key, "")


def project_key_bound(public_key: str, project_id: str) -> bool:
    """True when the init/extra public key exists and is bound to project_id (if given)."""
    if not public_key or not DATABASE_URL or psycopg is None:
        return False
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            with conn.cursor() as cur:
                if project_id:
                    cur.execute(
                        """
                        SELECT 1 FROM api_keys
                        WHERE public_key = %s AND project_id = %s
                        LIMIT 1
                        """,
                        (public_key, project_id),
                    )
                else:
                    cur.execute(
                        "SELECT 1 FROM api_keys WHERE public_key = %s LIMIT 1",
                        (public_key,),
                    )
                return cur.fetchone() is not None
    except Exception as exc:
        logger.debug("api_keys lookup skipped: %s", exc)
        return False


def _encode_resp(parts: List[str]) -> bytes:
    chunks = [f"*{len(parts)}\r\n".encode("utf-8")]
    for part in parts:
        payload = part.encode("utf-8")
        chunks.append(f"${len(payload)}\r\n".encode("utf-8"))
        chunks.append(payload)
        chunks.append(b"\r\n")
    return b"".join(chunks)


def _valkey_roundtrip(parts: List[str]) -> bytes:
    import socket

    with socket.create_connection((VALKEY_HOST, VALKEY_PORT), timeout=5) as sock:
        if VALKEY_PASSWORD:
            sock.sendall(_encode_resp(["AUTH", VALKEY_PASSWORD]))
            auth = sock.recv(256)
            if auth.startswith(b"-"):
                raise RuntimeError(f"valkey AUTH failed: {auth!r}")
        sock.sendall(_encode_resp(parts))
        chunks: List[bytes] = []
        while True:
            piece = sock.recv(4096)
            if not piece:
                break
            chunks.append(piece)
            if len(piece) < 4096:
                break
    return b"".join(chunks)


def valkey_del(key: str) -> bool:
    if not VALKEY_HOST or not key:
        return False
    try:
        reply = _valkey_roundtrip(["DEL", key])
        return reply.startswith(b":") and not reply.startswith(b":0")
    except Exception as exc:
        logger.warning("valkey DEL %s failed: %s", key, exc)
        return False


def valkey_keys(pattern: str) -> List[str]:
    if not VALKEY_HOST or not pattern:
        return []
    try:
        reply = _valkey_roundtrip(["KEYS", pattern])
    except Exception as exc:
        logger.warning("valkey KEYS %s failed: %s", pattern, exc)
        return []
    if reply.startswith(b"-"):
        return []
    text = reply.decode("utf-8", errors="replace")
    if pattern == "api-key:*":
        return list(dict.fromkeys(re.findall(r"api-key:[0-9a-f]{64}", text)))
    return list(dict.fromkeys(re.findall(r"[^\r\n\s]+", text)))


def flush_all_api_key_cache() -> int:
    """Remove Langfuse negative API-key cache entries (api-key:*)."""
    deleted = 0
    for key in valkey_keys("api-key:*"):
        if valkey_del(key):
            deleted += 1
    return deleted


def invalidate_api_key_cache(secret_key: str) -> bool:
    """Drop the hashed cache entry; fall back to flushing all api-key:* keys."""
    if not secret_key:
        return False
    if not VALKEY_HOST:
        logger.warning("VALKEY_HOST unset; cannot clear Langfuse API-key cache")
        return False
    deleted = False
    if LANGFUSE_SALT:
        cache_key = f"api-key:{fast_hashed_secret_key(secret_key, LANGFUSE_SALT)}"
        deleted = valkey_del(cache_key)
        if deleted:
            logger.info(
                "cleared Langfuse API-key negative cache",
                extra={"event": "api_key_cache_cleared"},
            )
            return True
    else:
        logger.warning("LANGFUSE_SALT unset; flushing all api-key:* cache entries")
    flushed = flush_all_api_key_cache()
    if flushed:
        logger.info(
            "cleared %s Langfuse api-key cache entries",
            flushed,
            extra={"event": "api_key_cache_flushed", "count": flushed},
        )
        return True
    if not deleted:
        logger.warning("unable to clear Langfuse API-key cache via Valkey")
    return deleted


def wait_project_api(project: Dict[str, str], attempts: int = 60) -> None:
    """Wait for Postgres key + live API auth. Flush Valkey negative cache on 401."""
    last = ""
    public_key = project["publicKey"]
    project_id = (project.get("id") or PROJECT_ID or "").strip()
    init_settled = False
    for _ in range(attempts):
        if DATABASE_URL and not project_key_bound(public_key, project_id):
            last = "api_keys row not bound to project"
            init_settled = False
            time.sleep(2)
            continue
        if not init_settled and INIT_SETTLE_SEC > 0:
            time.sleep(INIT_SETTLE_SEC)
            init_settled = True
        try:
            _request(
                "GET",
                "/api/public/llm-connections",
                public_key=public_key,
                secret_key=project["secretKey"],
            )
            return
        except Exception as exc:
            last = str(exc)
            if "401" in last and DATABASE_URL and project_key_bound(public_key, project_id):
                logger.warning(
                    "Langfuse public API returned 401 with live api_keys row; invalidating Valkey cache"
                )
                invalidate_api_key_cache(project["secretKey"])
            time.sleep(2)
    raise RuntimeError(f"Langfuse API key for project {project['id']} not live: {last}")


def _already_exists_detail(detail: str) -> bool:
    low = (detail or "").lower()
    return any(token in low for token in ("already", "exists", "taken", "duplicate", "unique"))


def _admin_exists_sql(email: str) -> bool:
    if not DATABASE_URL or psycopg is None:
        return False
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM users WHERE lower(email) = lower(%s) LIMIT 1",
                    (email,),
                )
                return cur.fetchone() is not None
    except Exception as exc:
        logger.debug("admin sql lookup skipped: %s", exc)
        return False


_ADMIN_RACE_MSG = (
    "Langfuse admin exists but Secret password does not match; "
    "possible public signup before bootstrap — reset users or reinstall"
)


def _admin_password_matches_sql(email: str, password: str) -> bool:
    if not DATABASE_URL or psycopg is None or bcrypt is None:
        return False
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT password FROM users WHERE lower(email) = lower(%s) LIMIT 1",
                    (email,),
                )
                row = cur.fetchone()
                if not row or not row[0]:
                    return False
                stored = row[0]
                if isinstance(stored, str):
                    stored = stored.encode("utf-8")
                return bcrypt.checkpw(password.encode("utf-8"), stored)
    except Exception as exc:
        logger.debug("admin password sql verify skipped: %s", exc)
        return False


def _verify_admin_login_http(email: str, password: str) -> bool:
    if not LANGFUSE_HOST:
        return False
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(
            urllib.request.Request(f"{LANGFUSE_HOST}/api/auth/csrf", method="GET"),
            timeout=20,
            context=ctx,
        ) as resp:
            csrf = json.loads(resp.read().decode("utf-8")).get("csrfToken") or ""
        if not csrf:
            return False
        body = urllib.parse.urlencode(
            {
                "csrfToken": csrf,
                "email": email,
                "password": password,
                "callbackUrl": LANGFUSE_HOST,
                "json": "true",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{LANGFUSE_HOST}/api/auth/callback/credentials",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return bool(payload.get("url"))
    except Exception as exc:
        logger.debug("admin login http verify skipped: %s", exc)
        return False


def _verify_admin_password(email: str, password: str) -> bool:
    if _admin_password_matches_sql(email, password):
        return True
    return _verify_admin_login_http(email, password)


def _confirm_admin_owns_credentials(email: str, password: str) -> None:
    if _verify_admin_password(email, password):
        return
    raise RuntimeError(_ADMIN_RACE_MSG)


def _signup(email: str, password: str, name: str) -> tuple[int, str]:
    body = json.dumps({"name": name, "email": email, "password": password}).encode("utf-8")
    req = urllib.request.Request(
        f"{LANGFUSE_HOST}/api/auth/signup",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, raw[:400]
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        return exc.code, detail


def seed_admin_user(email: str = "", password: str = "", name: str = "") -> str:
    email = (email or ADMIN_EMAIL).strip()
    password = password or ADMIN_PASSWORD
    name = (name or ADMIN_NAME).strip() or "Admin"
    if not email or not password:
        raise RuntimeError("LANGFUSE_ADMIN_EMAIL and LANGFUSE_ADMIN_PASSWORD required")
    if _admin_exists_sql(email):
        _confirm_admin_owns_credentials(email, password)
        logger.info("admin already present", extra={"event": "admin_exists", "email": email})
        return "exists"
    status, detail = _signup(email, password, name)
    if status in (200, 201):
        logger.info("admin created", extra={"event": "admin_created", "email": email})
        return "created"
    if status == 409 or _already_exists_detail(detail):
        _confirm_admin_owns_credentials(email, password)
        logger.info("admin already present", extra={"event": "admin_exists", "email": email})
        return "exists"
    raise RuntimeError(f"signup failed {status}: {detail}")


# Model prices are Langfuse model definitions owned by Zelkor: a fixed id per (project, model), so a
# re-run replaces them (PUT) and a model dropped from surfaces.modelPrices is deleted. Definitions
# made in the UI or by Langfuse are never touched. Langfuse prices new generations only.
MODEL_PRICE_ID_PREFIX = "zelkor-price-"
CACHED_INPUT_KEYS = ("input_cached_tokens", "input_cache_read", "cache_read_input_tokens")


def parse_model_prices(raw: str) -> List[Dict[str, Any]]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError as exc:
        raise ValueError(f"LANGFUSE_MODEL_PRICES is not valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError("LANGFUSE_MODEL_PRICES must be a JSON array")
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict) or not str(item.get("model") or "").strip():
            raise ValueError(f"LANGFUSE_MODEL_PRICES[{idx}] needs model, input and output")
        entry: Dict[str, Any] = {"model": str(item["model"]).strip()}
        for key in ("input", "output", "cachedInput"):
            if item.get(key) is None:
                if key == "cachedInput":
                    continue
                raise ValueError(f"LANGFUSE_MODEL_PRICES[{idx}] ({entry['model']}) needs {key}")
            try:
                value = float(item[key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"LANGFUSE_MODEL_PRICES[{idx}].{key} must be a number") from exc
            if value < 0:
                raise ValueError(f"LANGFUSE_MODEL_PRICES[{idx}].{key} cannot be negative")
            entry[key] = value
        out.append(entry)
    return out


def _per_token(entry: Dict[str, Any]) -> Dict[str, float]:
    """USD per 1M tokens -> Langfuse prices (USD per token) by usage type."""
    def per_token(usd_per_million: float) -> float:
        return float(f"{usd_per_million / 1e6:.12g}")  # 0.1 / 1e6 is 1.0000000000000001e-07

    prices = {"input": per_token(entry["input"]), "output": per_token(entry["output"])}
    if entry.get("cachedInput") is not None:
        prices.update({key: per_token(entry["cachedInput"]) for key in CACHED_INPUT_KEYS})
    return prices


def model_price_definitions(prices: List[Dict[str, Any]], virtual: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One definition per priced model, plus each virtual model whose members all have a price.

    A virtual model gets its most expensive member's price per usage type: the trace records the
    virtual name, not the member that served the call (the gateway charges the served one)."""
    by_model = {p["model"]: p for p in prices}
    entries = dict(by_model)
    for vm in virtual:
        name = str((vm or {}).get("name") or "").strip()
        members = [str(m) for m in (vm or {}).get("models") or []]
        if not name or name in by_model or not members or any(m not in by_model for m in members):
            continue
        merged: Dict[str, Any] = {"model": name}
        for key in ("input", "output", "cachedInput"):
            values = [by_model[m][key] for m in members if by_model[m].get(key) is not None]
            if values:
                merged[key] = max(values)
        entries[name] = merged
    return [{"modelName": model, "matchPattern": f"(?i)^{re.escape(model)}$", "prices": _per_token(entry)}
            for model, entry in sorted(entries.items())]


def model_price_id(project_id: str, model: str) -> str:
    digest = hashlib.sha256(f"{project_id}\0{model}".encode("utf-8")).hexdigest()[:24]
    return MODEL_PRICE_ID_PREFIX + digest


def _project_models(project: Dict[str, str]) -> List[dict]:
    items: List[dict] = []
    for page in range(1, 51):
        body = _request("GET", f"/api/public/models?limit=100&page={page}",
                        public_key=project["publicKey"], secret_key=project["secretKey"])
        rows, _ = _page_items(body)
        items.extend(rows)
        meta = body.get("meta") if isinstance(body, dict) and isinstance(body.get("meta"), dict) else {}
        if not rows or page >= int(meta.get("totalPages") or 1):
            break
    return items


def sync_model_prices(project: Dict[str, str], definitions: List[Dict[str, Any]]) -> None:
    keys = {"public_key": project["publicKey"], "secret_key": project["secretKey"]}
    wanted = {model_price_id(project["id"], d["modelName"]): d for d in definitions}
    for model_id, d in wanted.items():
        _request("PUT", f"/api/public/models/{model_id}", {
            "modelName": d["modelName"], "matchPattern": d["matchPattern"], "unit": "TOKENS",
            "pricingTiers": [{"name": "Standard", "isDefault": True, "priority": 0, "conditions": [],
                              "prices": d["prices"]}]}, **keys)
    stale = [m for m in _project_models(project)
             if not m.get("isLangfuseManaged") and str(m.get("id") or "").startswith(MODEL_PRICE_ID_PREFIX)
             and m["id"] not in wanted]
    for m in stale:
        _request("DELETE", f"/api/public/models/{m['id']}", **keys)
    logger.info("model prices: %d synced, %d removed (project %s)", len(wanted), len(stale), project["id"])


def seed_armor(projects: List[Dict[str, str]]) -> None:
    saved: List[Dict[str, Any]] = []
    if SEED_TOOLS:
        saved = load_mcp_tools()
    price_defs = model_price_definitions(parse_model_prices(MODEL_PRICES_RAW),
                                         json.loads(VIRTUAL_MODELS_RAW or "[]"))
    for project in projects:
        wait_project_api(project)
        if SEED_CONNECTION:
            seed_connection(project)
        if SEED_TOOLS:
            seed_tools_for_project(project, saved)
        if SEED_EVALS:
            seed_evaluators(project)
        # Always: an emptied list removes the definitions this seed made earlier.
        sync_model_prices(project, price_defs)


def _armor_enabled() -> bool:
    extra = parse_extra_projects(EXTRA_PROJECTS_RAW)
    return bool(
        LANGFUSE_HOST
        and PUBLIC_KEY
        and SECRET_KEY
        and (SEED_CONNECTION or SEED_TOOLS or SEED_EVALS or extra or parse_model_prices(MODEL_PRICES_RAW))
    )


def run_bootstrap() -> None:
    """Ordered Langfuse bootstrap: health → admin → SQL init → extras → armor."""
    wait_healthy()
    if SEED_ADMIN:
        seed_admin_user()
    if SEED_INIT:
        seed_init_project_sql()
    if parse_extra_projects(EXTRA_PROJECTS_RAW):
        seed_extra_projects()
    if _armor_enabled():
        seed_armor(managed_projects())


def main() -> int:
    from zelkor_logging import configure_logging

    configure_logging("zelkor-langfuse-seed")
    if not LANGFUSE_HOST:
        logger.info("skip bootstrap: LANGFUSE_HOST unset")
        return 0
    if not (SEED_ADMIN or SEED_INIT or _armor_enabled()):
        logger.info("skip bootstrap: no admin, init, or armor steps enabled")
        return 0
    run_bootstrap()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
