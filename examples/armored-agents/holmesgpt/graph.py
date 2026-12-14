"""Aegra 0-arg factory: one unmodified HolmesGPT turn per run, in HolmesGPT's own venv.

Reads: HolmesGPT's kubectl toolsets -> loopback forwarders -> read-only `kube-<name>` relays.
Writes: HolmesGPT's MCP toolset -> platform /mcp with this run's JWT and thread id -> the gated
Kubernetes MCP backend (Zelkor Pro approvals). An approval's outcome arrives as a new run on the
thread; HolmesGPT continues from the stored conversation.
"""
import asyncio
import json
import logging
import os
from typing import Annotated, Any, TypedDict

logger = logging.getLogger("zelkor-holmesgpt")

PROMPT = """You run inside Zelkor. Kubernetes reads use kubectl; writes use the {backend}__* tools.
A write tool may answer "pending approval <id>": tell the user the change waits for a human approval and
stop. Do not retry it and do not try another way to make the change.
A later message "Approval <id> ..." carries the outcome. If the change ran, verify it with kubectl reads.
If it was denied or expired, report that and call no write tool again in this turn: only a new request
from the user may ask for the change again.
To restart a Deployment, call {backend}__resources_create_or_update with only apiVersion, kind,
metadata.name, metadata.namespace and spec.template.metadata.annotations
"kubectl.kubernetes.io/restartedAt" set to the current UTC time."""


OUTCOME_PREFIX = "[Zelkor approvals] Approval "


def kube_apis() -> list[str]:
    return [n.strip() for n in os.getenv("HOLMES_KUBE_APIS", "").split(",") if n.strip()]


def model_id() -> str:
    """HolmesGPT uses LiteLLM: a gateway model id becomes openai/<id> on the gateway's /v1."""
    raw = (os.getenv("HOLMES_MODEL") or os.getenv("DEFAULT_LLM_MODEL") or "").strip()
    if not raw:
        raise RuntimeError("set HOLMES_MODEL or DEFAULT_LLM_MODEL")
    return raw if raw.startswith("openai/") else f"openai/{raw}"


def last_ask(messages: list[Any]) -> str:
    for m in reversed(messages):
        role = getattr(m, "type", None) or (m.get("role") if isinstance(m, dict) else None)
        if role in ("human", "user"):
            content = getattr(m, "content", None) if not isinstance(m, dict) else m.get("content")
            return content if isinstance(content, str) else json.dumps(content)
    raise ValueError("no user message in the run input")


def turn_request(ask: str, history: list[dict], write_headers: dict[str, str]) -> dict[str, Any]:
    backend = os.getenv("HOLMES_WRITE_BACKEND", "").strip()
    write = None
    # An approval outcome (approved, denied, expired) is reported or verified with reads, never written again.
    if backend and write_headers.get("Authorization") and not ask.startswith(OUTCOME_PREFIX):
        write = {"url": os.environ["MCP_URL"], "backend": backend, "headers": write_headers}
    return {
        "ask": ask,
        "history": history,
        "model": model_id(),
        "api_base": os.environ["OPENAI_BASE_URL"],
        "prompt": PROMPT.format(backend=backend or "k8s") if write else "Kubernetes reads use kubectl. You cannot change anything.",
        "write": write,
    }


def trace_headers() -> dict[str, str]:
    """W3C traceparent and Langfuse identity of the current run, from the Aegra image's trace wrap."""
    try:
        import trace_wrap
    except ImportError:
        return {}
    headers: dict[str, str] = {}
    trace_wrap.inject_traceparent(headers)
    return headers


def turn_env(kubeconfig: str, trace: dict[str, str]) -> dict[str, str]:
    """Only what HolmesGPT needs: no database, Valkey or Langfuse credentials reach the subprocess.

    The subprocess has no OTel: HolmesGPT's EXTRA_HEADERS puts the run's trace on every model call."""
    env = {k: os.environ[k] for k in ("PATH", "OPENAI_API_KEY", "ZELKOR_LOG_LEVEL") if k in os.environ}
    env.update({"HOME": "/tmp", "KUBECONFIG": kubeconfig, "ENABLE_TELEMETRY": "false"})
    if trace:
        env["EXTRA_HEADERS"] = json.dumps(trace)
    return env


async def run_turn(request: dict[str, Any], kubeconfig: str, trace: dict[str, str]) -> dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        os.getenv("HOLMES_PYTHON", "/opt/holmes/bin/python"), os.getenv("HOLMES_TURN", "/opt/holmes/holmes_turn.py"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=turn_env(kubeconfig, trace))
    timeout = float(os.getenv("HOLMES_TURN_TIMEOUT", "900"))
    try:
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(request).encode()), timeout)
    except TimeoutError:
        proc.kill()
        raise RuntimeError(f"HolmesGPT turn exceeded {timeout:.0f}s") from None
    if proc.returncode != 0:
        tail = err.decode(errors="replace").strip().splitlines()[-1:] or ["no stderr"]
        raise RuntimeError(f"HolmesGPT turn failed ({proc.returncode}): {tail[0][:300]}")
    return json.loads(out)


def graph() -> Any:
    from langchain_core.messages import AIMessage
    from langchain_core.runnables import RunnableConfig
    from langgraph.graph import END, START, StateGraph
    from langgraph.graph.message import add_messages
    from mcp_inject import inbound_authorization, run_headers

    import kube_relay

    names = kube_apis()
    kubeconfig = "/dev/null"
    if names:
        kubeconfig = kube_relay.start(names, os.environ.get("OPENAI_API_KEY", ""))

    class State(TypedDict, total=False):
        messages: Annotated[list, add_messages]
        holmes_history: list[dict]

    async def holmes(state: State, config: RunnableConfig) -> dict[str, Any]:
        trace = trace_headers()
        headers = {**trace, **run_headers(config)}
        bearer = inbound_authorization(config)
        if bearer:
            headers["Authorization"] = bearer
        request = turn_request(last_ask(state.get("messages") or []), state.get("holmes_history") or [], headers)
        out = await run_turn(request, kubeconfig, trace)
        logger.info("holmes turn", extra={"event": "turn", "tool_calls": len(out["tool_calls"])})
        reply = AIMessage(content=out["analysis"], additional_kwargs={"holmes_tool_calls": out["tool_calls"]})
        return {"messages": [reply], "holmes_history": out["messages"]}

    builder = StateGraph(State)
    builder.add_node("holmes", holmes)
    builder.add_edge(START, "holmes")
    builder.add_edge("holmes", END)
    return builder.compile()
