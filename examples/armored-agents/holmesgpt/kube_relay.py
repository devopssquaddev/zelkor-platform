"""Loopback forwarder: kubectl in this pod -> the platform's read-only `kube-<name>` HTTP API relays.

kubectl talks plain HTTP to 127.0.0.1 with no credential. The forwarder adds this agent's gateway
key (the relay's caller auth); the gateway checks method/path rules and swaps in the cluster's
read-only token, which never enters the pod. Streams (logs -f, watch) are passed through unbuffered.
"""
from __future__ import annotations

import http.client
import http.server
import json
import logging
import os
import threading
from collections.abc import Mapping
from urllib.parse import urlsplit

logger = logging.getLogger("zelkor-holmesgpt")

_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
        "transfer-encoding", "upgrade", "host", "authorization", "content-length"}


def relay_url(name: str, env: Mapping[str, str] = os.environ) -> str:
    """The relay URL the agent chart sets per platform.httpApis name (ZELKOR_API_<NAME>_URL)."""
    var = f"ZELKOR_API_{name.upper().replace('-', '_')}_URL"
    url = env.get(var, "")
    if not url:
        raise ValueError(f"{var} is not set: list {name!r} in the agent's platform.httpApis "
                         "(zelkor deploy does it for every platform relay)")
    return url


def kubeconfig(ports: dict[str, int]) -> dict:
    names = list(ports)
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": names[0],
        "clusters": [{"name": n, "cluster": {"server": f"http://127.0.0.1:{p}"}} for n, p in ports.items()],
        "users": [{"name": n, "user": {}} for n in names],
        "contexts": [{"name": n, "context": {"cluster": n, "user": n}} for n in names],
    }


def _handler(upstream: str, key: str) -> type[http.server.BaseHTTPRequestHandler]:
    target = urlsplit(upstream)

    class Forward(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _forward(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP}
            headers["Authorization"] = f"Bearer {key}"
            conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=3600)
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                resp = conn.getresponse()
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() not in _HOP:
                        self.send_header(k, v)
                size = resp.getheader("Content-Length")
                if size is not None:
                    self.send_header("Content-Length", size)
                else:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                while chunk := resp.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (OSError, http.client.HTTPException) as exc:
                logger.warning("kube relay call failed: %s", type(exc).__name__)
                if not self.wfile.closed:
                    self.send_error(502, "kube relay unreachable")
            finally:
                conn.close()

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _forward

        def log_message(self, fmt: str, *args: object) -> None:
            logger.debug("kube relay " + fmt, *args)

    return Forward


def serve(upstream: str, key: str, port: int) -> int:
    """Start one forwarder thread on 127.0.0.1:<port> (0 = any); returns the bound port."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _handler(upstream, key))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name=f"kube-relay-{port}", daemon=True).start()
    return srv.server_address[1]


_started: dict[str, str] = {}


def start(names: list[str], key: str, path: str = "/tmp/holmes/kubeconfig",
          base_port: int = 18080) -> str:
    """One forwarder per relay name; writes the kubeconfig HolmesGPT's kubectl uses. Idempotent."""
    if path in _started:
        return path
    ports = {n: serve(relay_url(n), key, base_port + i) for i, n in enumerate(names)}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(kubeconfig(ports), fh)  # JSON is valid kubeconfig YAML
    _started[path] = path
    logger.info("kube relays ready", extra={"event": "startup", "relays": ",".join(names)})
    return path
