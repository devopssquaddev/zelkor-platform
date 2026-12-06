"""Carry the gateway-verified caller onto NeMo's provider calls.

With NeMo intercept the provider hop is authenticated as NeMo, so the gateway would log and count
every model call as ``nemo``. The agent route already sets ``x-zelkor-caller`` from the caller's
consumer key (client values are stripped). NeMo copies it onto its own provider calls (those carry
``x-zelkor-guardrails-bypass``) as ``x-zelkor-origin-caller``. Only NeMo holds the NeMo route's key,
so that header is as trustworthy as the agent route's.
"""
from __future__ import annotations

import contextvars
import logging
from typing import Any

_log = logging.getLogger("zelkor-nemo")

CALLER = "x-zelkor-caller"
ORIGIN = "x-zelkor-origin-caller"
BYPASS = "x-zelkor-guardrails-bypass"
_PATCHED = "_zelkor_origin_caller"

_caller: contextvars.ContextVar[str] = contextvars.ContextVar("zelkor_origin_caller", default="")


class CaptureCaller:
    """ASGI middleware: remember the request's ``x-zelkor-caller`` for this request's tasks."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        value = ""
        for key, raw in scope.get("headers", []):
            if key.lower() == CALLER.encode():
                value = raw.decode("latin-1").strip()
        token = _caller.set(value)
        try:
            await self.app(scope, receive, send)
        finally:
            _caller.reset(token)


def stamp(headers: Any) -> None:
    """Set (or clear) the origin caller on an outgoing provider call; other calls are untouched."""
    if headers.get(BYPASS) is None:
        return
    value = _caller.get()
    if value:
        headers[ORIGIN] = value
    elif ORIGIN in headers:
        del headers[ORIGIN]


def _wrap(send: Any) -> Any:
    def sync_send(self, request, *args, **kwargs):  # type: ignore[no-untyped-def]
        stamp(request.headers)
        return send(self, request, *args, **kwargs)

    async def async_send(self, request, *args, **kwargs):  # type: ignore[no-untyped-def]
        stamp(request.headers)
        return await send(self, request, *args, **kwargs)

    import inspect

    return async_send if inspect.iscoroutinefunction(send) else sync_send


def install(api_module: Any = None, httpx_module: Any = None) -> bool:
    """Add the middleware to NeMo's server app and stamp httpx sends once."""
    try:
        if api_module is None:
            import nemoguardrails.server.api as api_module
        if httpx_module is None:
            import httpx as httpx_module
    except Exception:
        _log.exception("origin caller patch skipped; NeMo server or httpx is not importable")
        return False
    if getattr(api_module, _PATCHED, False):
        return True
    app = getattr(api_module, "app", None)
    if app is None or not hasattr(app, "add_middleware"):
        return False
    app.add_middleware(CaptureCaller)
    for cls in (httpx_module.Client, httpx_module.AsyncClient):
        cls.send = _wrap(cls.send)
    setattr(api_module, _PATCHED, True)
    _log.info("NeMo origin caller patch applied", extra={"event": "origin_caller"})
    return True
