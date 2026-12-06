"""With NeMo intercept the provider hop is NeMo's; the guardrails image copies the gateway-set
x-zelkor-caller onto it as x-zelkor-origin-caller so the gateway can attribute the call."""
import asyncio
import sys
import types
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "images" / "guardrails"))

import origin_caller as oc  # noqa: E402

PROVIDER_HOP = {"x-zelkor-guardrails-bypass": "1"}


def _through_middleware(caller: str | None, outgoing: dict) -> dict:
    """Run one request through CaptureCaller; inside, NeMo makes an outgoing call with `outgoing` headers."""
    seen = {}

    async def nemo(scope, receive, send):
        # NeMo calls the LLM from a task it spawns; the task must still see the caller.
        async def llm_call():
            headers = httpx.Headers(outgoing)
            oc.stamp(headers)
            seen.update(dict(headers))
        await asyncio.create_task(llm_call())

    headers = [(b"x-zelkor-caller", caller.encode())] if caller is not None else []
    asyncio.run(oc.CaptureCaller(nemo)({"type": "http", "headers": headers}, None, None))
    return seen


def test_provider_hop_carries_the_gateway_caller():
    assert _through_middleware("app-holmes", PROVIDER_HOP)[oc.ORIGIN] == "app-holmes"


def test_non_provider_calls_are_untouched():
    out = _through_middleware("app-holmes", {"x-other": "1"})
    assert oc.ORIGIN not in out


def test_missing_caller_clears_a_stale_origin():
    out = _through_middleware(None, {**PROVIDER_HOP, oc.ORIGIN: "spoofed"})
    assert oc.ORIGIN not in out


def test_callers_do_not_leak_between_requests():
    assert _through_middleware("app-a", PROVIDER_HOP)[oc.ORIGIN] == "app-a"
    assert oc.ORIGIN not in _through_middleware(None, PROVIDER_HOP)
    assert oc._caller.get() == ""


def test_install_adds_middleware_and_wraps_httpx_once():
    added = []
    app = types.SimpleNamespace(add_middleware=added.append)
    api = types.SimpleNamespace(app=app)

    class Client:
        def send(self, request):
            return dict(request.headers)

    class AsyncClient:
        async def send(self, request):
            return dict(request.headers)

    fake_httpx = types.SimpleNamespace(Client=Client, AsyncClient=AsyncClient)
    assert oc.install(api, fake_httpx) and oc.install(api, fake_httpx)
    assert added == [oc.CaptureCaller]

    token = oc._caller.set("app-x")
    try:
        req = httpx.Request("POST", "http://gw/v1/chat/completions", headers=PROVIDER_HOP)
        assert Client().send(req)[oc.ORIGIN] == "app-x"
        req = httpx.Request("POST", "http://gw/v1/chat/completions", headers=PROVIDER_HOP)
        assert asyncio.run(AsyncClient().send(req))[oc.ORIGIN] == "app-x"
    finally:
        oc._caller.reset(token)
