"""HTTP layer for the local API. Standard library only, thin over ``MeshState``.

Every request is checked in this order: Host header (DNS rebinding), bearer token, then the
route. Requests are one-shot (``Connection: close``), so an early error never leaves an unread
body on a kept-alive connection. There is no CORS: a browser page cannot read these responses.
"""

from __future__ import annotations

import hmac
import json
import socket
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from loguru import logger

from meshtop.api import schema
from meshtop.api.token import default_token_path, load_or_create_token
from meshtop.config import ApiConfig
from meshtop.state import MeshState

MAX_DRAIN = 1 << 20
MAX_LIMIT = 1000
DEFAULT_LIMIT = 100
_LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}


def _split_host(value: str) -> tuple[str, str]:
    """Split a Host header into (name, port); handles ``[::1]:80``."""
    if value.startswith("["):
        name, _, rest = value[1:].partition("]")
        return name, rest.lstrip(":")
    name, _, port = value.partition(":")
    return name, port


def _digits(raw: str, what: str) -> int:
    if not raw.isdigit() or len(raw) > 18:
        raise ApiError(422, "invalid_request", f"{what} must be a non-negative integer")
    return int(raw)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    api: ApiServer

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


class _Handler(BaseHTTPRequestHandler):
    server_version = "meshtop"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("api: " + format % args)

    # every method goes through one dispatcher so none can bypass the checks
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    @property
    def api(self) -> ApiServer:
        return self.server.api  # type: ignore[attr-defined]

    def _reply(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, err: ApiError) -> None:
        body = {"error": {"code": err.code, "message": err.message}}
        self._reply(err.status, body, err.headers)

    def _host_ok(self) -> bool:
        if self.api.allow_remote:
            return True
        name, port = _split_host(self.headers.get("Host", ""))
        if port and port != str(self.api.port):
            return False
        return name in _LOCAL_NAMES or name == self.api.host

    def _authorized(self) -> bool:
        scheme, _, given = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not given:
            return False
        return hmac.compare_digest(given.encode("utf-8"), self.api.token.encode("utf-8"))

    def _consume_body(self) -> None:
        """Read (and discard) any body before replying, so an early error is not turned into a
        connection reset: closing with unread data makes the OS send RST and the client loses
        the response. Bounded: nothing is parsed and a huge body is only partly drained."""
        length = self.headers.get("Content-Length", "")
        left = min(int(length), MAX_DRAIN) if length.isdigit() else 0
        while left > 0:
            chunk = self.rfile.read(min(left, 65536))
            if not chunk:
                break
            left -= len(chunk)

    def _dispatch(self, method: str) -> None:
        self._consume_body()
        try:
            if not self._host_ok():
                raise ApiError(403, "bad_host", "unexpected Host header")
            if not self._authorized():
                raise ApiError(
                    401,
                    "unauthorized",
                    "missing or wrong bearer token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            parts = urlsplit(self.path)
            path = parts.path.rstrip("/") or "/"
            query = parse_qs(parts.query, keep_blank_values=True)
            self._reply(200, self._route(method, path, query))
        except ApiError as err:
            self._error(err)
        except Exception:
            logger.exception(f"api: unhandled error in {method} {self.path}")
            self._error(ApiError(500, "internal_error", "internal error"))

    def _route(self, method: str, path: str, query: dict[str, list[str]]) -> Any:
        api = self.api
        known = {"/v1", "/v1/transports", "/v1/nodes", "/v1/position", "/v1/messages"}
        node = path.startswith("/v1/nodes/") and path.count("/") == 3
        msg = path.startswith("/v1/messages/") and path.count("/") == 3
        if path not in known and not node and not msg:
            raise ApiError(404, "not_found", "no such endpoint")
        if method != "GET":
            raise ApiError(
                405, "method_not_allowed", f"{method} not allowed", headers={"Allow": "GET"}
            )
        if path == "/v1":
            return api.info()
        if path == "/v1/transports":
            return {"transports": api.transports()}
        if path == "/v1/nodes":
            return api.nodes()
        if node:
            found = api.node(path.rsplit("/", 1)[1])
            if found is None:
                raise ApiError(404, "not_found", "no such node")
            return found
        if path == "/v1/position":
            return schema.fix_json(api.state.local_fix(), datetime.now(UTC))
        if msg:
            rec = api.state.message(path.rsplit("/", 1)[1])
            if rec is None:
                raise ApiError(404, "not_found", "no such message")
            return schema.message_json(rec)
        return api.messages(query)


class ApiServer:
    """Construction opens nothing; :meth:`start` reads the token and binds, :meth:`stop` closes."""

    def __init__(
        self,
        cfg: ApiConfig,
        state: MeshState,
        *,
        app_version: str,
        source_type: Callable[[], str],
        observer: bool = False,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.app_version = app_version
        self._source_type = source_type
        self._observer = observer
        self.host = cfg.host
        self.allow_remote = cfg.allow_remote
        self.token = ""
        self._httpd: _Server | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def port(self) -> int:
        """The port actually bound once started (the config may say 0), else the configured one."""
        return self._httpd.server_address[1] if self._httpd else self.cfg.port

    def start(self) -> None:
        with self._lock:
            if self._httpd is not None:
                return
            path = Path(self.cfg.token_file) if self.cfg.token_file else default_token_path()
            self.token = load_or_create_token(path)  # raises ApiTokenError; never logged
            cls = type(
                "_BoundServer",
                (_Server,),
                {"address_family": socket.AF_INET6 if ":" in self.host else socket.AF_INET},
            )
            httpd = cls((self.host, self.cfg.port), _Handler)
            httpd.api = self
            self._httpd = httpd
            self._thread = threading.Thread(
                target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True, name="api"
            )
            self._thread.start()
        scope = "loopback only" if not self.allow_remote else "REACHABLE FROM OTHER MACHINES"
        logger.info(f"local API listening on {self.host}:{self.port} ({scope}); token in {path}")

    def stop(self) -> None:
        with self._lock:
            httpd, thread = self._httpd, self._thread
            self._httpd = self._thread = None
        if httpd is None:
            return
        httpd.shutdown()
        if thread is not None:
            thread.join(timeout=5)
        httpd.server_close()

    # ---- views over the state, one place each ----------------------------------------------

    def info(self) -> dict[str, Any]:
        local = self.state.local_node_id
        caps = ["nodes", "messages", "telemetry", "position"]
        if self._observer:
            caps.append("mqtt_observer")
        return {
            "api_version": schema.API_VERSION,
            "app_version": self.app_version,
            "instance_id": self.state.events.instance_id,
            "local_node": schema.api_id(local) if local else None,
            "capabilities": caps,
        }

    def transports(self) -> list[dict[str, Any]]:
        return schema.transports_json(
            self.state.link(), self._source_type(), observer=self._observer
        )

    def nodes(self) -> dict[str, Any]:
        live, local, now = self.state.link().live, self.state.local_node_id, datetime.now(UTC)
        recs = sorted(self.state.nodes(), key=lambda r: r.info.node_id)
        return {
            "live": live,
            "nodes": [schema.node_json(r, local_id=local, live=live, now=now) for r in recs],
        }

    def node(self, raw_id: str) -> dict[str, Any] | None:
        rec = self.state.node(schema.native_id(raw_id))
        if rec is None:
            return None
        live = self.state.link().live
        return schema.node_json(
            rec, local_id=self.state.local_node_id, live=live, now=datetime.now(UTC)
        )

    def messages(self, query: dict[str, list[str]]) -> dict[str, Any]:
        args: dict[str, Any] = {"limit": DEFAULT_LIMIT}
        if "direction" in query:
            if query["direction"][0] not in ("in", "out"):
                raise ApiError(422, "invalid_request", "direction must be in or out")
            args["direction"] = query["direction"][0]
        if "state" in query:
            args["state"] = query["state"][0]
        if "peer" in query:
            args["peer"] = schema.native_id(query["peer"][0])
        if "since" in query:
            args["since"] = _digits(query["since"][0], "since")
        if "limit" in query:
            limit = _digits(query["limit"][0], "limit")
            if not 1 <= limit <= MAX_LIMIT:
                raise ApiError(422, "invalid_request", f"limit must be 1-{MAX_LIMIT}")
            args["limit"] = limit
        return {"messages": [schema.message_json(m) for m in self.state.messages(**args)]}
