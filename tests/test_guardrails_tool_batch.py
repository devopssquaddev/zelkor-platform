"""NeMo 0.24.1 self-checks every tool result in the history on each turn and stops at 300 Colang
events (HTTP 500 "Too many events."). The guardrails image keeps only the current turn's tool
results in the UserToolMessages event."""
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "images" / "guardrails"))

import tool_batch as tb  # noqa: E402


def _history(turns: int, batch: int) -> list[dict]:
    """A user question, `turns` earlier tool rounds of one result each, then a batch of `batch`."""
    msgs = [{"role": "user", "content": "q"}]
    for i in range(turns):
        msgs += [{"role": "assistant", "content": None, "tool_calls": [{"id": f"old{i}"}]},
                 {"role": "tool", "content": f"old {i}", "tool_call_id": f"old{i}"}]
    msgs.append({"role": "assistant", "content": None, "tool_calls": [{"id": f"new{j}"} for j in range(batch)]})
    msgs += [{"role": "tool", "content": f"new {j}", "tool_call_id": f"new{j}"} for j in range(batch)]
    return msgs


def _nemo_events(messages: list[dict]) -> list[dict]:
    """What NeMo 0.24.1 emits for a request ending in tool messages: every tool message, grouped."""
    return [{"type": "UserToolMessages",
             "tool_messages": [{"content": m["content"], "tool_call_id": m["tool_call_id"]}
                               for m in messages if m["role"] == "tool"]}]


def test_only_the_current_batch_is_checked():
    msgs = _history(turns=30, batch=2)
    [event] = tb.trim(_nemo_events(msgs), msgs)
    assert [t["content"] for t in event["tool_messages"]] == ["new 0", "new 1"]


def test_first_tool_turn_is_unchanged():
    msgs = _history(turns=0, batch=3)
    [event] = tb.trim(_nemo_events(msgs), msgs)
    assert len(event["tool_messages"]) == 3


def test_other_events_and_requests_not_ending_in_tool_are_untouched():
    msgs = _history(turns=3, batch=1) + [{"role": "user", "content": "next"}]
    events = [{"type": "UserMessage", "text": "next"}, {"type": "UserToolMessages", "tool_messages": [1, 2]}]
    assert tb.trim([dict(e) for e in events], msgs) == events


def test_install_wraps_get_events_once():
    calls = []

    class LLMRails:
        def _get_events_for_messages(self, messages, state):
            calls.append(state)
            return _nemo_events(messages)

    module = types.SimpleNamespace(LLMRails=LLMRails)
    assert tb.install(module) and tb.install(module)
    msgs = _history(turns=40, batch=1)
    [event] = LLMRails()._get_events_for_messages(msgs, "s")
    assert [t["content"] for t in event["tool_messages"]] == ["new 0"] and calls == ["s"]


def test_real_nemo_groups_only_the_current_batch():
    llmrails = pytest.importorskip("nemoguardrails.rails.llm.llmrails")
    from nemoguardrails import RailsConfig

    config = RailsConfig.from_content(
        colang_content="define flow self check tool input\n  $x = 1\n",
        yaml_content="models: []\nrails:\n  tool_input:\n    flows:\n      - self check tool input\n")
    rails = llmrails.LLMRails(config)
    tb.install(llmrails)
    msgs = _history(turns=30, batch=2)
    events = rails._get_events_for_messages(msgs, None)
    [group] = [e for e in events if e.get("type") == "UserToolMessages"]
    assert [t["content"] for t in group["tool_messages"]] == ["new 0", "new 1"]
