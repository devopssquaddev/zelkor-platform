"""Self-check only the tool results of the current turn, not every tool result in the history.

NeMo 0.24.1 (``LLMRails._get_events_for_messages``) puts every ``tool`` message of the request
into the ``UserToolMessages`` event when tool input rails exist. Each one runs the tool input rail
again, about ten Colang events each, and the runtime stops at 300 events with "Too many events."
(HTTP 500): an agent with about 27 tool results in its history could no longer call the model.
Older results were checked on the turns that added them, so only the trailing tool messages (the
answers to the last assistant ``tool_calls``) are kept.
"""
from __future__ import annotations

import logging
from typing import Any

_log = logging.getLogger("zelkor-nemo")
_PATCHED = "_zelkor_tool_batch"


def trailing_tool_count(messages: list) -> int:
    """How many messages at the end of the request are ``tool`` messages."""
    n = 0
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            break
        n += 1
    return n


def trim(events: list, messages: list) -> list:
    """Keep only the current turn's tool messages in each ``UserToolMessages`` event."""
    keep = trailing_tool_count(messages)
    for event in events:
        if isinstance(event, dict) and event.get("type") == "UserToolMessages":
            tool_messages = event.get("tool_messages") or []
            if keep and len(tool_messages) > keep:
                _log.debug("tool input rail checks %d of %d tool messages", keep, len(tool_messages),
                           extra={"event": "tool_batch"})
                event["tool_messages"] = tool_messages[-keep:]
    return events


def install(rails_module: Any = None) -> bool:
    """Wrap ``LLMRails._get_events_for_messages`` once. False if NeMo is not importable."""
    if rails_module is None:
        try:
            import nemoguardrails.rails.llm.llmrails as rails_module
        except Exception:
            _log.exception("tool batch patch skipped; NeMo is not importable")
            return False
    cls = getattr(rails_module, "LLMRails", None)
    original = getattr(cls, "_get_events_for_messages", None)
    if original is None:
        return False
    if getattr(cls, _PATCHED, False):
        return True

    def _get_events_for_messages(self, messages, state):  # type: ignore[no-untyped-def]
        return trim(original(self, messages, state), messages or [])

    cls._get_events_for_messages = _get_events_for_messages
    setattr(cls, _PATCHED, True)
    _log.info("NeMo tool batch patch applied", extra={"event": "tool_batch"})
    return True
