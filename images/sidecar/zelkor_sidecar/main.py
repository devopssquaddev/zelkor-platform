"""zelkor-sidecar entrypoint: :8000 (pod network) + 127.0.0.1:8001 (loopback only).

App mode (H2, ``ZELKOR_SIDECAR_MODE=app``): only the loopback egress plus a health server on
``ZELKOR_SIDECAR_PORT``; no store, runtime bridge, Agent Protocol or tenant JWT.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

logger = logging.getLogger("zelkor-sidecar")


def build_bridge(runtime: str):
    runtime = (runtime or "").strip().lower()
    url = os.getenv("ZELKOR_RUNTIME_URL", "http://127.0.0.1:8080").rstrip("/")
    if runtime == "a2a":
        from .bridges.a2a import A2ABridge

        return A2ABridge(url)
    if runtime == "opencode":
        from .bridges.opencode import OpenCodeBridge

        return OpenCodeBridge(url)
    raise SystemExit(f"ZELKOR_RUNTIME must be a2a or opencode (got {runtime!r})")


def build_store(store_mode: str | None = None):
    """Select the thread/run store. 'memory' = stateless perimeter mode (no DB); default 'pg'."""
    from .store import MemoryStore, PgStore

    mode = (store_mode if store_mode is not None else os.getenv("ZELKOR_SIDECAR_STORE", "pg")).strip().lower()
    if mode == "memory":
        logger.info("stateless store (no DB)", extra={"event": "startup", "store": "memory"})
        return MemoryStore()
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        raise SystemExit("DATABASE_URL is required")
    return PgStore(dsn, max_size=int(os.getenv("ZELKOR_SIDECAR_DB_POOL", "5")))


def sidecar_mode() -> str:
    return "app" if os.getenv("ZELKOR_SIDECAR_MODE", "").strip().lower() == "app" else "agent"


def app_health(ready):
    """Probes for app mode: /health and /live always 200, /ready follows the gateway upstreams."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def ok(_request):
        return JSONResponse({"ok": True})

    async def readiness(_request):
        up = await ready()
        return JSONResponse({"ok": up}, status_code=200 if up else 503)

    return Starlette(routes=[Route("/health", ok), Route("/live", ok), Route("/ready", readiness)])


async def serve_app_mode() -> None:
    import uvicorn

    from .egress import Egress, EgressConfig, UpstreamProbe
    from .runs import RunSlot
    from .tracing import Tracing

    cfg = EgressConfig.from_env()
    upstreams = UpstreamProbe(cfg)
    egress = Egress(RunSlot(), Tracing.from_env(), cfg)
    servers = [
        uvicorn.Server(uvicorn.Config(app_health(upstreams.check), host="0.0.0.0",
                                      port=int(os.getenv("ZELKOR_SIDECAR_PORT", "8002")),
                                      log_config=None, access_log=False)),
        uvicorn.Server(uvicorn.Config(egress.app(), host="127.0.0.1",
                                      port=int(os.getenv("ZELKOR_EGRESS_PORT", "8001")),
                                      log_config=None, access_log=False)),
    ]
    logger.info("listening", extra={"event": "startup", "kind": "app"})
    await asyncio.gather(*(s.serve() for s in servers))


async def serve() -> None:
    if sidecar_mode() == "app":
        await serve_app_mode()
        return
    import uvicorn

    from .egress import Egress, EgressConfig, UpstreamProbe
    from .inbound import Inbound, graph_id_from_env
    from .runs import RunExecutor, RunSlot
    from .tracing import Tracing

    from jwt_verifier import validate_startup_config  # flat copy from mcp/common

    validate_startup_config()
    runtime = os.getenv("ZELKOR_RUNTIME", "")
    store = build_store()
    await store.open()
    bridge = build_bridge(runtime)
    tracing = Tracing.from_env()
    slot = RunSlot()
    executor = RunExecutor(store, bridge, slot, tracing, runtime=runtime)
    egress_cfg = EgressConfig.from_env()
    upstreams = UpstreamProbe(egress_cfg)

    async def ready() -> bool:
        # CE-21: not ready while a gateway upstream is unreachable (stale host entries).
        return await bridge.ready() and await upstreams.check()

    inbound = Inbound(store, executor, graph_id=graph_id_from_env(), ready=ready)
    apps = [inbound.app()]
    if os.getenv("ZELKOR_A2A_ENABLED", "false").strip().lower() in ("1", "true", "yes"):
        from .a2a_server import mount_a2a

        mount_a2a(apps[0], inbound)
    egress = Egress(slot, tracing, egress_cfg)
    log_config = None  # zelkor_logging owns the root logger
    servers = [
        uvicorn.Server(uvicorn.Config(apps[0], host="0.0.0.0", port=int(os.getenv("ZELKOR_SIDECAR_PORT", "8000")),
                                      log_config=log_config, access_log=False)),
        uvicorn.Server(uvicorn.Config(egress.app(), host="127.0.0.1",
                                      port=int(os.getenv("ZELKOR_EGRESS_PORT", "8001")),
                                      log_config=log_config, access_log=False)),
    ]
    logger.info("listening", extra={"event": "startup", "kind": runtime})
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        await bridge.close()
        await store.close()


def main() -> int:
    try:
        from zelkor_logging import configure_logging, install_probe_access_filter

        configure_logging("zelkor-sidecar")
        install_probe_access_filter()
    except ImportError:
        logging.basicConfig(level=os.getenv("ZELKOR_LOG_LEVEL", "INFO"))
    asyncio.run(serve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
