"""Tool-using agents through the NeMo hop (A8).

F1: NeMo 0.24.1 validates chat messages with ``extra="forbid"`` and answered 422 to fields LiteLLM
clients send and OpenAI accepts (``cache_control`` on content parts, ``name`` on tool messages,
``provider_specific_fields``, extra keys on tool calls).
F2: NeMo turns only the trailing tool messages into events, so a past tool exchange followed by a
new user message reached the model broken (it re-answered the previous question).
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "images" / "guardrails"))

import message_content as mc  # noqa: E402


def _norm(messages: list) -> list:
    raw = mc.normalize(json.dumps({"model": "m", "messages": messages}).encode())
    return json.loads(raw)["messages"] if raw is not None else messages


def _call(cid: str, name: str = "kubectl_get") -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": "{}"}}


def test_litellm_fields_are_reduced_to_openai_fields():
    out = _norm([
        {"role": "system", "content": [{"type": "text", "text": "You are Holmes.",
                                        "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "Why is checkout down?", "provider_specific_fields": {}},
        {"role": "assistant", "content": None, "provider_specific_fields": None,
         "tool_calls": [dict(_call("c1"), index=0, provider_specific_fields={})]},
        {"role": "tool", "tool_call_id": "c1", "name": "kubectl_get", "content": "CrashLoopBackOff"},
    ])
    assert out == [
        {"role": "system", "content": "You are Holmes."},
        {"role": "user", "content": "Why is checkout down?"},
        {"role": "assistant", "content": None, "tool_calls": [_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "CrashLoopBackOff"},
    ]


def test_mixed_content_parts_keep_their_type_and_lose_cache_control():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}
    out = _norm([{"role": "user", "content": [
        {"type": "text", "text": "What is this?", "cache_control": {"type": "ephemeral"}},
        dict(image, cache_control={"type": "ephemeral"})]}])
    assert out[0]["content"] == [{"type": "text", "text": "What is this?"}, image]


def test_past_tool_turns_become_question_and_answer():
    out = _norm([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Is checkout healthy?"},
        {"role": "assistant", "content": "Checking pods.", "tool_calls": [_call("c1")]},
        {"role": "tool", "tool_call_id": "c1", "content": "2/2 Running"},
        {"role": "assistant", "content": "Yes, 2/2 pods run."},
        {"role": "user", "content": "And payments?"},
        {"role": "assistant", "content": None, "tool_calls": [_call("c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": "0/1 CrashLoopBackOff"},
    ])
    assert out == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Is checkout healthy?"},
        {"role": "assistant", "content": "Checking pods."},
        {"role": "assistant", "content": "Yes, 2/2 pods run."},
        {"role": "user", "content": "And payments?"},
        {"role": "assistant", "content": None, "tool_calls": [_call("c2")]},
        {"role": "tool", "tool_call_id": "c2", "content": "0/1 CrashLoopBackOff"},
    ]


def test_clean_requests_pass_through_unchanged():
    msgs = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [_call("c1")]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]
    assert mc.normalize(json.dumps({"model": "m", "messages": msgs}).encode()) is None


def test_normalized_holmesgpt_request_passes_the_nemo_schema():
    schema = pytest.importorskip("nemoguardrails.server.schemas.openai")
    messages = _norm([
        {"role": "system", "content": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "tool_calls": [dict(_call("c1"), index=0)]},
        {"role": "tool", "tool_call_id": "c1", "name": "kubectl_get", "content": "r"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": [{"type": "text", "text": "q2", "cache_control": {"type": "ephemeral"}}]},
    ])
    schema.OpenAIChatCompletionRequest.model_validate({"model": "m", "messages": messages})
