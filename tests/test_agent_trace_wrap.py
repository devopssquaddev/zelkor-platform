"""Unit tests for Aegra Langfuse run-root wrap (no cluster)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_root / "images" / "common"))
sys.path.insert(0, str(_root / "images" / "aegra"))

from langfuse_keep import is_inbound_http_server  # noqa: E402
from trace_wrap import (  # noqa: E402
    ProbeFilterSpanProcessor,
    assistant_output_text,
    begin_run_tools,
    clip_io,
    disable_inbound_http_instrumentors,
    excluded_probe_paths,
    identity_headers,
    install_langfuse_export_filter,
    install_probe_span_filter,
    is_probe_span,
    openinference_span_for_run,
    record_span_io,
    reset_run_tools,
    run_identity,
    run_span_name,
    stamp_pregel_root,
    stamp_tool_span,
    user_prompt_text,
)


class _FakeSpan:
    def __init__(self, name: str = "") -> None:
        self.name = name
        self.attrs: dict = {}
        self.events: list = []

    @property
    def attributes(self) -> dict:
        return self.attrs

    def set_attribute(self, key, value) -> None:
        self.attrs[key] = value

    def add_event(self, name, attributes=None) -> None:
        self.events.append((name, attributes or {}))


def test_user_prompt_from_agent_protocol_messages():
    text = user_prompt_text(
        {"messages": [{"role": "human", "content": "What is my balance?"}]}
    )
    assert text == "What is my balance?"


def test_user_prompt_from_langchain_human_message():
    msg = MagicMock()
    msg.type = "human"
    msg.role = None
    msg.content = "hello"
    assert user_prompt_text({"messages": [msg]}) == "hello"


def test_assistant_output_last_ai_message():
    text = assistant_output_text(
        {
            "messages": [
                {"role": "human", "content": "hi"},
                {"role": "assistant", "content": "first"},
                {"role": "assistant", "content": "final"},
            ]
        }
    )
    assert text == "final"


def test_assistant_output_from_astream_values_tuple():
    chunk = ("values", {"messages": [{"role": "assistant", "content": "ok"}]})
    assert assistant_output_text(chunk) == "ok"


def test_assistant_output_from_deep_agent_node_update():
    chunk = {"agent": {"messages": [{"role": "assistant", "content": "draft ready"}]}}
    assert assistant_output_text(chunk) == "draft ready"
    streamed = ("updates", {"model": {"messages": [{"role": "assistant", "content": "ok"}]}})
    assert assistant_output_text(streamed) == "ok"


def test_assistant_output_from_langgraph_checkpoint():
    ckpt = {
        "step": 3,
        "type": "checkpoint",
        "payload": {
            "config": {"thread_id": "t"},
            "channel_values": {
                "messages": [
                    {"role": "human", "content": "hi"},
                    {"role": "assistant", "content": "policy text"},
                ]
            },
        },
    }
    assert assistant_output_text(ckpt) == "policy text"


def test_assistant_output_skips_empty_checkpoint():
    assert assistant_output_text({"step": 3, "type": "checkpoint", "payload": {"config": {}}}) == ""


def test_run_identity_and_headers():
    ident = run_identity(
        {"graph_id": "finserve-advisor", "thread_id": "th-1", "user_id": "Bank_Alpha"},
        public_key="pk-x",
    )
    assert ident["langfuse.trace.name"] == "finserve-advisor"
    assert ident["langfuse.session.id"] == "th-1"
    assert ident["langfuse.user.id"] == "Bank_Alpha"
    assert ident["zelkor.langfuse.pk"] == "pk-x"
    headers = identity_headers(ident)
    assert headers["x-zelkor-langfuse-trace-name"] == "finserve-advisor"
    assert headers["x-zelkor-langfuse-session-id"] == "th-1"
    assert headers["x-zelkor-langfuse-user-id"] == "Bank_Alpha"
    assert headers["x-zelkor-langfuse-pk"] == "pk-x"


def test_clip_io_truncates():
    assert clip_io("abcd", limit=3) == "abc…"
    assert clip_io("ab", limit=3) == "ab"


def test_record_span_io_sets_langfuse_and_gen_ai():
    span = _FakeSpan()
    record_span_io(span, prompt="in", completion="out")
    assert span.attrs["langfuse.observation.input"] == "in"
    assert span.attrs["langfuse.observation.output"] == "out"
    assert span.attrs["input.value"] == "in"
    assert span.attrs["output.value"] == "out"
    names = [n for n, _ in span.events]
    assert "gen_ai.content.prompt" in names
    assert "gen_ai.content.completion" in names


def test_run_span_name_prefers_bound_graph_id(monkeypatch):
    graph = MagicMock()
    graph.name = "compiled"
    monkeypatch.setenv("ZELKOR_GRAPH_ID", "env-graph")
    monkeypatch.setattr("trace_wrap.bound_graph_id", lambda: "advisor")
    assert run_span_name(graph) == "advisor"


def test_run_span_name_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("ZELKOR_GRAPH_ID", "worker-graph")
    monkeypatch.setattr("trace_wrap.bound_graph_id", lambda: None)
    graph = MagicMock()
    graph.name = "LangGraph"
    assert run_span_name(graph) == "worker-graph"


def test_openinference_span_for_run_uses_get_span():
    span = object()
    handler = MagicMock()
    handler.get_span.return_value = span
    rm = MagicMock()
    rm.run_id = "run-1"
    rm.handlers = [handler]
    rm.inheritable_handlers = []
    assert openinference_span_for_run(rm) is span
    handler.get_span.assert_called_once_with("run-1")


def test_openinference_span_for_run_uses_instrumentor_when_handlers_empty():
    span = object()
    inst = MagicMock()
    inst.get_span.return_value = span
    # Do not monkeypatch.setattr(dotted) — that import_module's openinference
    # and fails when the test venv has no OpenInference (Gate A requirements-dev).
    from types import ModuleType

    root = ModuleType("openinference")
    root.__path__ = []  # type: ignore[attr-defined]
    instr = ModuleType("openinference.instrumentation")
    instr.__path__ = []  # type: ignore[attr-defined]
    mod = ModuleType("openinference.instrumentation.langchain")
    mod.LangChainInstrumentor = lambda: inst  # type: ignore[attr-defined]
    sys.modules["openinference"] = root
    sys.modules["openinference.instrumentation"] = instr
    sys.modules["openinference.instrumentation.langchain"] = mod
    rm = MagicMock()
    rm.run_id = "run-3"
    rm.handlers = []
    rm.inheritable_handlers = []
    assert openinference_span_for_run(rm) is span


def test_openinference_span_for_run_falls_back_to_spans_by_run():
    span = object()
    handler = MagicMock(spec=[])
    handler._spans_by_run = {"run-2": span}
    rm = MagicMock()
    rm.run_id = "run-2"
    rm.handlers = []
    rm.inheritable_handlers = [handler]
    assert openinference_span_for_run(rm) is span


class _SpanCtx:
    def __init__(self, trace_id: int) -> None:
        self.trace_id = trace_id


class _NamedSpan:
    def __init__(
        self, name: str, attributes: dict | None = None, trace_id: int = 1
    ) -> None:
        self.name = name
        self.attributes = attributes or {}
        self.context = _SpanCtx(trace_id)

    def get_span_context(self) -> _SpanCtx:
        return self.context


def test_is_probe_span_fastapi_server_names():
    assert is_probe_span(_NamedSpan("GET /ready"))
    assert is_probe_span(_NamedSpan("GET /live"))
    assert is_probe_span(_NamedSpan("GET /health"))
    assert is_probe_span(_NamedSpan("GET /v1/health"))
    assert is_probe_span(_NamedSpan("HEAD /ready/"))
    assert not is_probe_span(_NamedSpan("GET /runs"))
    assert not is_probe_span(_NamedSpan("POST /runs/wait"))


def test_is_probe_span_http_attributes():
    assert is_probe_span(_NamedSpan("HTTP GET", {"http.route": "/ready"}))
    assert is_probe_span(
        _NamedSpan("HTTP GET", {"http.url": "http://aegra:8000/live"})
    )
    assert not is_probe_span(_NamedSpan("HTTP GET", {"http.route": "/threads"}))


def test_excluded_probe_paths_from_env(monkeypatch):
    monkeypatch.setenv(
        "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "/health,/live,/ready,/v1/health"
    )
    assert excluded_probe_paths() == ("/health", "/live", "/ready", "/v1/health")


def test_probe_filter_skips_export():
    inner = MagicMock()
    filt = ProbeFilterSpanProcessor(inner)
    probe = _NamedSpan("GET /ready", trace_id=1)
    crud = _NamedSpan("GET /runs", trace_id=2)
    filt.on_start(probe)
    filt.on_end(probe)
    filt.on_start(crud)
    filt.on_end(crud)
    assert inner.on_start.call_count == 2
    inner.on_end.assert_not_called()


def test_is_inbound_http_server_names_and_kind():
    assert is_inbound_http_server(_NamedSpan("GET"))
    assert is_inbound_http_server(_NamedSpan("POST /"))
    assert is_inbound_http_server(_NamedSpan("GET /wp-login.php"))
    assert is_inbound_http_server(_NamedSpan("GET /wp-json/"))
    assert is_inbound_http_server(_NamedSpan("GET /runs"))
    assert is_inbound_http_server(_NamedSpan("GET /openapi.json"))
    leaked = _NamedSpan(
        "GET /wp-login.php", {"langfuse.trace.name": "finserve-advisor"}
    )
    assert is_inbound_http_server(leaked)
    assert not is_inbound_http_server(_NamedSpan("POST /v1/chat/completions"))
    assert not is_inbound_http_server(
        _NamedSpan("POST /v1/chat/completions http send")
    )
    assert not is_inbound_http_server(
        _NamedSpan("finserve-advisor", {"langfuse.trace.name": "finserve-advisor"})
    )
    server = _NamedSpan("HTTP GET", {"http.route": "/wp-login.php"})
    server.kind = type("K", (), {"name": "SERVER"})()
    assert is_inbound_http_server(server)


def test_keep_drops_inbound_http_even_with_leaked_identity():
    inner = MagicMock()
    filt = ProbeFilterSpanProcessor(inner)
    for name in (
        "GET",
        "POST /",
        "GET /wp-login.php",
        "GET /wp-json/",
        "GET /runs",
        "GET /openapi.json",
    ):
        span = _NamedSpan(name, trace_id=30)
        filt.on_start(span)
        filt.on_end(span)
    leaked = _NamedSpan(
        "GET /wp-login.php",
        {"langfuse.trace.name": "finserve-advisor"},
        trace_id=31,
    )
    filt.on_start(leaked)
    filt.on_end(leaked)
    pregel = _NamedSpan(
        "finserve-advisor",
        {"langfuse.trace.name": "finserve-advisor"},
        trace_id=32,
    )
    filt.on_start(pregel)
    filt.on_end(pregel)
    envelope = _NamedSpan("POST /threads/t1/runs", trace_id=32)
    filt.on_start(envelope)
    filt.on_end(envelope)
    child = _NamedSpan("ChatOpenAI", trace_id=32)
    filt.on_start(child)
    filt.on_end(child)
    chat = _NamedSpan("POST /v1/chat/completions", trace_id=33)
    filt.on_start(chat)
    filt.on_end(chat)
    assert [c.args[0].name for c in inner.on_end.call_args_list] == [
        "finserve-advisor",
        "ChatOpenAI",
        "POST /v1/chat/completions",
    ]


def test_langfuse_export_filter_drops_http(monkeypatch):
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import SpanExportResult

    sent: list[list[str]] = []

    def capture(self, spans):
        sent.append([span.name for span in spans])
        return SpanExportResult.SUCCESS

    monkeypatch.setattr(OTLPSpanExporter, "export", capture)
    install_langfuse_export_filter._done = False  # type: ignore[attr-defined]
    install_langfuse_export_filter()
    try:
        exporter = OTLPSpanExporter.__new__(OTLPSpanExporter)
        http = _NamedSpan("GET /wp-login.php", trace_id=1)
        pregel = _NamedSpan(
            "finserve-advisor",
            {"langfuse.trace.name": "finserve-advisor"},
            trace_id=2,
        )
        OTLPSpanExporter.export(exporter, [http, pregel])
        assert sent == [["finserve-advisor"]]
    finally:
        install_langfuse_export_filter._done = False  # type: ignore[attr-defined]


def test_disable_inbound_http_instrumentors_is_safe():
    disable_inbound_http_instrumentors()


def test_keep_filter_exports_identity_and_chat_not_crud():
    inner = MagicMock()
    filt = ProbeFilterSpanProcessor(inner)
    for name in ("GET /openapi.json", "GET /metrics", "GET /runs"):
        span = _NamedSpan(name, trace_id=20)
        filt.on_start(span)
        filt.on_end(span)
    inner.on_end.assert_not_called()
    named = _NamedSpan(
        "LangGraph", {"langfuse.trace.name": "finserve-advisor"}, trace_id=21
    )
    filt.on_start(named)
    filt.on_end(named)
    child = _NamedSpan("fastapi.endpoint", trace_id=21)
    filt.on_start(child)
    filt.on_end(child)
    chat = _NamedSpan("POST /v1/chat/completions", trace_id=22)
    filt.on_start(chat)
    filt.on_end(chat)
    stamped_probe = _NamedSpan(
        "GET /ready", {"langfuse.trace.name": "g"}, trace_id=23
    )
    filt.on_start(stamped_probe)
    filt.on_end(stamped_probe)
    assert [c.args[0].name for c in inner.on_end.call_args_list] == [
        "LangGraph",
        "fastapi.endpoint",
        "POST /v1/chat/completions",
    ]


def test_probe_filter_drops_fastapi_child_spans():
    inner = MagicMock()
    filt = ProbeFilterSpanProcessor(inner)
    filt.on_start(_NamedSpan("GET /ready", trace_id=9))
    child = _NamedSpan("fastapi.endpoint", trace_id=9)
    filt.on_start(child)
    filt.on_end(child)
    inner.on_end.assert_not_called()
    other = _NamedSpan("fastapi.endpoint", {"langfuse.trace.name": "g"}, trace_id=10)
    filt.on_start(other)
    filt.on_end(other)
    inner.on_end.assert_called_once_with(other)


def test_probe_filter_on_ending_matches_otel_sdk():
    """OTEL Span.end() calls _on_ending on the active multi-processor."""
    inner = MagicMock()
    filt = ProbeFilterSpanProcessor(inner)
    filt._on_ending(_NamedSpan("GET /ready", trace_id=1))
    kept = _NamedSpan(
        "LangGraph", {"langfuse.trace.name": "advisor"}, trace_id=2
    )
    filt._on_ending(kept)
    inner._on_ending.assert_called_once()
    assert inner._on_ending.call_args[0][0].name == "LangGraph"
    inner.on_end.assert_not_called()


def test_install_probe_span_filter_wraps_once():
    inner = MagicMock()

    class _Provider:
        def __init__(self) -> None:
            self._active_span_processor = inner

    provider = _Provider()
    install_probe_span_filter(provider)
    first = provider._active_span_processor
    assert isinstance(first, ProbeFilterSpanProcessor)
    install_probe_span_filter(provider)
    assert provider._active_span_processor is first


def test_sitecustomize_and_dockerfile_ship_trace_wrap():
    root = Path(__file__).resolve().parents[1]
    site = (root / "images/aegra/sitecustomize.py").read_text()
    wrap = (root / "images/aegra/trace_wrap.py").read_text()
    dockerfile = (root / "images/aegra/Dockerfile").read_text()
    assert "from trace_wrap import" in site
    assert "attach_langfuse_project_baggage" in site
    assert "patch_otel_setup" in site
    assert "HTTPXClientInstrumentor(" not in site
    assert "HTTPXClientInstrumentor(" not in wrap
    assert "ChatOpenAI.request" in wrap
    assert "Pregel" in wrap
    assert "astream_events" in wrap
    assert "langfuse.observation.input" in wrap
    assert "install_probe_span_filter" in wrap
    assert "install_langfuse_export_filter" in wrap
    assert "disable_inbound_http_instrumentors" in wrap
    assert "langfuse_keep.py" in dockerfile
    assert "trace_wrap.py" in dockerfile
    assert "chmod 644" in dockerfile
    assert "sitecustomize.py" in dockerfile


def test_tool_names_are_strings_and_second_call_is_a_repeat():
    token = begin_run_tools()
    try:
        first = _FakeSpan("postgres__query")
        stamp_tool_span(first, known_tool=True)
        second = _FakeSpan("postgres__query")
        stamp_tool_span(second, known_tool=True)
        stamp_tool_span(second, known_tool=True)
        root = _FakeSpan("advisor")
        stamp_pregel_root(root)
    finally:
        reset_run_tools(token)
    names = json.loads(root.attrs["langfuse.observation.metadata.tool_names"])
    assert names == ["postgres__query", "postgres__query"]
    assert all(isinstance(name, str) for name in names)
    assert "langfuse.observation.metadata.tool_repeat" not in first.attrs
    assert second.attrs["langfuse.observation.metadata.tool_repeat"] == "true"
    assert first.attrs["langfuse.observation.metadata.tool_name"] == "postgres__query"


def test_pregel_root_stamps_user_and_tenant(monkeypatch):
    monkeypatch.setattr("trace_wrap.bound_contextvars", lambda: {"user_id": "user-1"})
    import wrap_identity

    monkeypatch.setattr(wrap_identity, "current_auth_identity", lambda: "tenant-a")
    token = begin_run_tools()
    try:
        root = _FakeSpan("advisor")
        stamp_pregel_root(root)
    finally:
        reset_run_tools(token)
    assert root.attrs["langfuse.observation.metadata.user_id"] == "user-1"
    assert root.attrs["langfuse.observation.metadata.tenant_id"] == "tenant-a"
    assert json.loads(root.attrs["langfuse.observation.metadata.tool_names"]) == []


def test_child_env_carries_the_run_trace_for_a_subprocess(monkeypatch):
    # An agent that runs another process (CLI agent, other runtime) hands it the run's W3C context
    # under the OpenTelemetry environment-carrier names; no Zelkor header names reach the child env.
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    from trace_wrap import child_env

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-x")
    assert child_env() == {}  # no span: nothing to continue
    with TracerProvider().get_tracer("t").start_as_current_span("run") as span:
        env = child_env()
        ctx = span.get_span_context()
    assert set(env) <= {"TRACEPARENT", "TRACESTATE", "BAGGAGE"}
    assert env["TRACEPARENT"].startswith(f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-")
    assert "zelkor.langfuse.pk=pk-x" in env["BAGGAGE"]
    assert trace.get_current_span() is not span
