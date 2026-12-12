"""One HolmesGPT turn, run by graph.py in HolmesGPT's own venv. JSON request on stdin, JSON result on stdout.

Request: {ask, history, model, api_base, prompt, write: {url, backend, headers} | null}.
Result:  {analysis, messages, tool_calls: [{tool_name, status}]}.
The LLM key comes from OPENAI_API_KEY (this agent's gateway key); kubectl reads use KUBECONFIG
(credential-free, loopback relays). Upstream code is called as-is: Config -> build_chat_messages -> call.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any, Iterable

# Built-in toolsets left on. Everything else (bash, internet, connectivity_check, ...) is off.
ENABLED = frozenset({"kubernetes/core", "kubernetes/logs"})
# Writes only through the gated Kubernetes MCP backend; reads go through kubectl and the relay.
WRITE_TOOLS = ("resources_create_or_update", "resources_delete", "resources_scale", "pods_delete")


def toolset_settings(builtin_names: Iterable[str]) -> dict[str, dict[str, bool]]:
    return {name: {"enabled": name in ENABLED} for name in builtin_names}


def mcp_servers(write: dict[str, Any] | None) -> dict[str, Any]:
    if not write:
        return {}
    backend = write["backend"]
    return {
        f"{backend}-write": {
            "description": "Kubernetes writes. Each call may wait for human approval.",
            "config": {"mode": "streamable-http", "url": write["url"], "headers": dict(write["headers"])},
            "allowed_tools": [f"{backend}__{t}" for t in WRITE_TOOLS],
        }
    }


# OpenAI chat message fields per role, as NeMo's request schema accepts them (it forbids anything else).
_FIELDS = {"system": {"role", "content", "name"}, "developer": {"role", "content", "name"},
           "user": {"role", "content", "name"}, "tool": {"role", "content", "tool_call_id"},
           "assistant": {"role", "content", "name", "tool_calls", "function_call", "refusal"}}


def strict_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        keep = _FIELDS.get(m.get("role"))
        if keep is None:
            out.append(m)
            continue
        msg = {k: v for k, v in m.items() if k in keep}
        if msg.get("tool_calls"):
            msg["tool_calls"] = [{"id": c["id"], "type": c.get("type", "function"),
                                  "function": {"name": c["function"]["name"], "arguments": c["function"]["arguments"]}}
                                 for c in msg["tool_calls"]]
        out.append(msg)
    return out


def flatten_past_tool_turns(messages: list[dict]) -> list[dict]:
    """Earlier turns as question and answer only; the current turn (after the last user message) intact.
    NeMo 0.24.1 maps only the trailing tool messages to events, so a past tool exchange followed by a new
    user message reached the model broken and it re-answered the previous question."""
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    past = [m for m in messages[:last_user]
            if m.get("role") != "tool" and not (m.get("role") == "assistant" and m.get("tool_calls"))]
    return past + messages[last_user:] if last_user >= 0 else messages


def without_cache_hints(completion: Any) -> Any:
    """LiteLLM call shaped for the gateway's OpenAI path (NeMo intercept), which rejects unknown fields: no
    cache_control injection (HolmesGPT asks for it on every non-Gemini model) and plain OpenAI messages."""
    def call(*args: Any, **kwargs: Any) -> Any:
        kwargs.pop("cache_control_injection_points", None)
        if isinstance(kwargs.get("messages"), list):
            kwargs["messages"] = flatten_past_tool_turns(strict_messages(kwargs["messages"]))
        return completion(*args, **kwargs)
    return call


def turn_output(result: Any) -> dict[str, Any]:
    calls = [{"tool_name": c.tool_name, "status": str(getattr(c.result.status, "value", c.result.status))}
             for c in (result.tool_calls or [])]
    return {"analysis": result.result or "", "messages": result.messages or [], "tool_calls": calls}


def main() -> int:
    # HolmesGPT prints to stdout; the result must be the only thing there. Everything else goes to stderr.
    result_out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    logging.basicConfig(level=os.getenv("ZELKOR_LOG_LEVEL", "INFO"), stream=sys.stderr)
    req = json.load(sys.stdin)
    import litellm

    litellm.completion = without_cache_hints(litellm.completion)
    from holmes.config import Config
    from holmes.core.conversations import build_chat_messages
    from holmes.core.tools import ToolsetTag
    from holmes.core.toolset_manager import PrerequisiteCacheMode
    from holmes.plugins.toolsets import load_builtin_toolsets

    config = Config(
        model=req["model"],
        api_base=req["api_base"],
        api_key=os.environ["OPENAI_API_KEY"],
        toolsets=toolset_settings(t.name for t in load_builtin_toolsets()),
        mcp_servers=mcp_servers(req.get("write")),
    )
    ai = config.create_toolcalling_llm(toolset_tag_filter=[ToolsetTag.CORE], enable_all_toolsets_possible=False,
                                       prerequisite_cache=PrerequisiteCacheMode.DISABLED)
    messages = build_chat_messages(req["ask"], req.get("history") or None, ai=ai, config=config,
                                   additional_system_prompt=req.get("prompt") or None)
    json.dump(turn_output(ai.call(messages)), result_out, default=str)
    result_out.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
