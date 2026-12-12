"""Make OpenAI chat requests from any agent fit NeMo 0.24.1 before NeMo reads them.

1. A message without ``content`` gets ``content: null``. OpenAI lets an assistant ``tool_calls``
   message omit it; NeMo builds its history cache key with ``msg["content"]`` and answered 500.
2. Each message keeps only the fields NeMo's OpenAI schema allows for its role (it forbids extras
   and answered 422): no ``cache_control`` on content parts, no ``name`` on tool messages, no
   ``provider_specific_fields``, tool calls as ``id``/``type``/``function``. Text-only part lists
   become one string. LiteLLM clients (HolmesGPT, ...) send these; OpenAI accepts them.
3. Tool exchanges before the last user message become question and answer. NeMo turns only the
   trailing tool messages into events, so an earlier exchange reached the model broken and it
   re-answered the previous question. The current turn stays intact.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

_log = logging.getLogger("zelkor-nemo")
_PATH = "/v1/chat/completions"
_PATCHED = "_zelkor_message_content"


# Fields NeMo's OpenAI request schema accepts, per message role and per content part type.
_FIELDS = {
    "developer": {"role", "content", "name"},
    "system": {"role", "content", "name"},
    "user": {"role", "content", "name"},
    "assistant": {"role", "content", "name", "tool_calls", "function_call", "refusal"},
    "tool": {"role", "content", "tool_call_id"},
    "function": {"role", "content", "name"},
    "context": {"role", "content"},
}
_PART_FIELDS = {
    "text": {"type", "text", "prompt_cache_breakpoint"},
    "image_url": {"type", "image_url", "prompt_cache_breakpoint"},
    "file": {"type", "file", "prompt_cache_breakpoint"},
    "refusal": {"type", "refusal"},
}


def _content(content: Any) -> Any:
    if not isinstance(content, list):
        return content
    parts = []
    for part in content:
        keep = _PART_FIELDS.get(part.get("type")) if isinstance(part, dict) else None
        parts.append({k: v for k, v in part.items() if k in keep} if keep else part)
    if parts and all(isinstance(p, dict) and p.get("type") == "text" and set(p) <= {"type", "text"}
                     for p in parts):
        return "\n\n".join(str(p.get("text", "")) for p in parts)
    return parts


def _tool_call(call: Any) -> Any:
    if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
        return call
    fn = call["function"]
    return {"id": call.get("id"), "type": call.get("type") or "function",
            "function": {"name": fn.get("name"), "arguments": fn.get("arguments")}}


def _strict(msg: dict) -> dict:
    keep = _FIELDS.get(msg.get("role"))
    if keep is None:
        return msg
    out = {k: v for k, v in msg.items() if k in keep}
    if "content" in out:
        out["content"] = _content(out["content"])
    if isinstance(out.get("tool_calls"), list):
        out["tool_calls"] = [_tool_call(c) for c in out["tool_calls"]]
    return out


def _flatten_past_tool_turns(messages: list) -> list:
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    past = []
    for msg in messages[:last_user] if last_user > 0 else []:
        role = msg.get("role")
        if role in ("tool", "function"):
            continue
        if role == "assistant" and (msg.get("tool_calls") or msg.get("function_call")):
            if msg.get("content") in (None, "", []):
                continue
            msg = {k: v for k, v in msg.items() if k not in ("tool_calls", "function_call")}
        past.append(msg)
    return past + messages[last_user:] if last_user > 0 else messages


def normalize(raw: bytes) -> Optional[bytes]:
    """The request body made to fit NeMo (see the module docstring); None when nothing changed
    (or the body is not a JSON chat request)."""
    try:
        body = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeError, json.JSONDecodeError):
        return None
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        return None
    fixed = [_strict(dict(m, content=m.get("content"))) for m in messages]
    fixed = _flatten_past_tool_turns(fixed)
    if fixed == messages:
        return None
    _log.debug("chat request normalized for NeMo: %d -> %d message(s)", len(messages), len(fixed),
               extra={"event": "message_content"})
    body["messages"] = fixed
    return json.dumps(body).encode("utf-8")


class NormalizeChatRequest:
    """ASGI middleware: rewrite the chat request body with :func:`normalize`."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") != _PATH:
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        raw = b"".join(chunks)
        fixed = normalize(raw)
        if fixed is not None:
            raw = fixed
            scope = dict(scope, headers=[(k, v) for k, v in scope.get("headers", [])
                                         if k.lower() != b"content-length"]
                         + [(b"content-length", str(len(raw)).encode())])
        sent = False

        async def replay() -> dict:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}

        await self.app(scope, replay, send)


def install(api_module: Any = None) -> bool:
    """Add the middleware to NeMo's server app once. False if NeMo is not importable."""
    if api_module is None:
        try:
            import nemoguardrails.server.api as api_module
        except Exception:
            _log.exception("message content patch skipped; NeMo server is not importable")
            return False
    if getattr(api_module, _PATCHED, False):
        return True
    app = getattr(api_module, "app", None)
    if app is None or not hasattr(app, "add_middleware"):
        return False
    app.add_middleware(NormalizeChatRequest)
    setattr(api_module, _PATCHED, True)
    _log.info("NeMo message content patch applied", extra={"event": "message_content"})
    return True
