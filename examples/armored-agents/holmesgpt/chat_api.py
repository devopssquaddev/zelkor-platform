"""HolmesGPT-compatible POST /api/chat on the agent's Aegra (custom route, tenant auth applies).

conversation_id <-> Aegra thread. A new conversation may seed HolmesGPT's conversation_history; an
existing one continues from the thread. Fields the shim cannot honour return 422 instead of being
ignored: streaming, HolmesGPT's own tool approval (Zelkor approvals gate writes), per-request model.
"""
from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request

app = FastAPI(title="HolmesGPT chat shim")

_SELF = "http://127.0.0.1:8000"
_REJECT_WHEN_SET = ("model", "tool_decisions", "frontend_tools", "frontend_tool_results", "images",
                    "response_format", "behavior_controls")


def unsupported(body: dict[str, Any]) -> list[str]:
    bad = [k for k in ("stream", "enable_tool_approval") if body.get(k)]
    bad += [k for k in _REJECT_WHEN_SET if body.get(k)]
    if body.get("conversation_id") and body.get("conversation_history"):
        bad.append("conversation_history")
    return sorted(bad)


@app.post("/api/chat")
async def chat(request: Request) -> dict[str, Any]:
    body = await request.json()
    if not isinstance(body, dict) or not isinstance(body.get("ask"), str) or not body["ask"].strip():
        raise HTTPException(422, "ask is required")
    bad = unsupported(body)
    if bad:
        raise HTTPException(422, f"not supported on Zelkor: {', '.join(bad)}")
    graph_id = os.getenv("ZELKOR_GRAPH_ID", "holmesgpt")
    headers = {"Authorization": request.headers.get("authorization", "")}
    run_input: dict[str, Any] = {"messages": [{"role": "user", "content": body["ask"]}]}
    timeout = float(os.getenv("HOLMES_TURN_TIMEOUT", "900")) + 60
    async with httpx.AsyncClient(base_url=_SELF, headers=headers, timeout=timeout) as c:
        thread_id = body.get("conversation_id")
        if not thread_id:
            r = await c.post("/threads", json={"metadata": {"graph_id": graph_id}})
            r.raise_for_status()
            thread_id = r.json()["thread_id"]
            if body.get("conversation_history"):
                run_input["holmes_history"] = body["conversation_history"]
        r = await c.post(f"/threads/{thread_id}/runs/wait", json={"assistant_id": graph_id, "input": run_input})
    if r.status_code == 404:
        raise HTTPException(404, "conversation not found")
    r.raise_for_status()
    return answer(r.json() or {}, thread_id)


def answer(values: dict[str, Any], thread_id: str) -> dict[str, Any]:
    """HolmesGPT's ChatResponse from the run's final state. runs/wait answers 200 for a failed run too."""
    err = values.get("__error__")
    if err:
        raise HTTPException(502, f"HolmesGPT run failed: {err.get('message') if isinstance(err, dict) else err}")
    last = (values.get("messages") or [{}])[-1]
    if last.get("type") != "ai":
        raise HTTPException(502, "HolmesGPT run ended without an answer")
    return {
        "analysis": last.get("content", ""),
        "conversation_history": values.get("holmes_history") or [],
        "tool_calls": (last.get("additional_kwargs") or {}).get("holmes_tool_calls") or [],
        "conversation_id": thread_id,
    }
