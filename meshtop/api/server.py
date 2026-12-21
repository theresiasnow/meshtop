"""HTTP layer for the local API. Standard library only, thin over ``MeshState``.

Every request is checked in this order: Host header (DNS rebinding), bearer token, then the
route. Requests are one-shot (``Connection: close``), so an early error never leaves an unread
body on a kept-alive connection. There is no CORS: a browser page cannot read these responses.
"""

from __future__ import annotations

import hmac
import json
import math
import os
import re
import select
import socket
import socketserver
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from loguru import logger

from meshtop.api import schema
from meshtop.api.token import default_token_path, load_or_create_token
from meshtop.config import ApiConfig
from meshtop.netutil import is_loopback
from meshtop.runtime import MeshSendError
from meshtop.state import Event, MeshState

MAX_BODY = 4096  # the only body is a short send request: keep this much, never more
MAX_DRAIN = 65536  # read (and drop) up to this much so a refusal is not lost to a reset
SEND_WAIT = 5.0  # seconds a send waits for the one before it (a stuck device write)
SEND_KEYS = frozenset({"dest", "text", "channel_index", "client_ref", "via"})
_CLIENT_REF = re.compile(r"[A-Za-z0-9._:-]{1,64}")
IDEMPOTENCY_TTL = 24 * 3600.0
MAX_CLIENT_REFS = 1000
MAX_CONNECTIONS = 32
REQUEST_TIMEOUT = 10.0  # seconds per socket read: a stalled client cannot hold a thread
STREAM_KEEPALIVE = 15.0  # seconds of silence before an SSE comment line
STREAM_POLL = 1.0  # how often an idle stream checks that the server is still running
MAX_STREAMS = 8
MAX_LIMIT = 1000
DEFAULT_LIMIT = 100
_LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.headers = headers or {}
        self.extra = extra or {}


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _split_host(value: str) -> tuple[str, str]:
    """Split a Host header into (name, port); handles ``[::1]:80``."""
    if value.startswith("["):
        name, _, rest = value[1:].partition("]")
        return name, rest.lstrip(":")
    name, _, port = value.partition(":")
    return name, port


def _uint(raw: str) -> int | None:
    """A non-negative decimal integer of at most 18 ASCII digits, else None.

    ``str.isdigit`` alone accepts characters such as "²" that ``int`` then rejects."""
    if raw.isascii() and raw.isdigit() and len(raw) <= 18:
        return int(raw)
    return None


def _peer_closed(sock: socket.socket) -> bool:
    """True when the client has closed or reset the connection (an event stream sends nothing)."""
    try:
        if not select.select([sock], [], [], 0)[0]:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def _digits(raw: str, what: str) -> int:
    value = _uint(raw)
    if value is None:
        raise ApiError(422, "invalid_request", f"{what} must be a non-negative integer")
    return value


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets another local process bind the same port and read the tokens.
    allow_reuse_address = os.name != "nt"
    api: ApiServer

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        # Not HTTPServer.server_bind: its getfqdn() lookup can stall for seconds.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), port

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)  # too many open connections: refuse, never queue
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _Handler(BaseHTTPRequestHandler):
    server_version = "meshtop"
    sys_version = ""
    timeout = REQUEST_TIMEOUT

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
        body = {"error": {"code": err.code, "message": err.message}, **err.extra}
        self._reply(err.status, body, err.headers)

    def _host_ok(self) -> bool:
        if self.api.allow_remote and not is_loopback(self.api.host):
            return True  # bound for other machines, so any Host is expected; the token is the gate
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
        """Read the request body (at most MAX_BODY bytes) before replying, so an early error is
        not turned into a connection reset: closing with unread data makes the OS send RST and
        the client loses the response. It is only parsed after the Host and token checks."""
        declared = _uint(self.headers.get("Content-Length", "")) or 0
        self._body_too_large = declared > MAX_BODY
        left = min(declared, MAX_DRAIN)
        kept = 0
        deadline = time.monotonic() + REQUEST_TIMEOUT  # one slow-drip client cannot hold a thread
        chunks = []
        try:
            while left > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(left, 65536))
                if not chunk:
                    break
                if kept < MAX_BODY:
                    chunks.append(chunk[: MAX_BODY - kept])
                    kept += len(chunks[-1])
                left -= len(chunk)
        except OSError:  # includes the deadline: treat what arrived as the whole body
            self.close_connection = True
        self._body = b"".join(chunks)

    def _read_json(self) -> dict[str, Any]:
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json")
        if self.headers.get("Content-Length") is None:
            raise ApiError(411, "length_required", "Content-Length required")
        if self._body_too_large:
            raise ApiError(413, "payload_too_large", f"body over {MAX_BODY} bytes")
        try:
            body = json.loads(self._body, parse_constant=_no_constant)
        except ValueError, RecursionError:
            raise ApiError(400, "invalid_json", "body is not valid JSON") from None
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_json", "body must be a JSON object")
        return body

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
            if path == "/v1/events":
                if method != "GET":
                    raise ApiError(
                        405, "method_not_allowed", f"{method} not allowed", headers={"Allow": "GET"}
                    )
                self._stream(query)
                return
            status, body = self._route(method, path, query)
            self._reply(status, body)
        except ApiError as err:
            self._error(err)
        except Exception:
            logger.exception(f"api: unhandled error in {method} {self.path}")
            self._error(ApiError(500, "internal_error", "internal error"))

    def _stream(self, query: dict[str, list[str]]) -> None:
        """Server-Sent Events: replay from ``Last-Event-ID`` (or ``?since=``), then live events.

        With neither, only events from now on. An id the log cannot replay (a gap, the future,
        a previous boot) gets one ``resync`` event: re-read the snapshots, then carry on."""
        api = self.api
        raw = self.headers.get("Last-Event-ID") or (query.get("since") or [None])[0]
        given = None
        if raw is not None:
            given = _uint(raw)
            if given is None:
                raise ApiError(422, "invalid_request", "Last-Event-ID / since must be an event id")
        if not api.acquire_stream():
            raise ApiError(503, "too_many_streams", f"at most {MAX_STREAMS} event streams")
        log = api.state.events
        stop = api.stop_event  # this start's event: a later restart cannot revive this stream
        try:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            after = log.latest_id if given is None else given
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"retry: 3000\n: connected\n\n")
            self.wfile.flush()
            last_write = time.monotonic()
            while not stop.is_set():
                events, resync = log.wait(after, STREAM_POLL)
                if _peer_closed(self.connection):
                    return  # free the slot now, not at the next failed keepalive write
                frames: list[str] = []
                if resync:
                    after = log.latest_id
                    frames.append(
                        _frame(after, "resync", {"instance_id": log.instance_id, "reason": "gap"})
                    )
                for ev in events:
                    after = ev.id
                    if (payload := api.event_payload(ev)) is not None:
                        frames.append(_frame(ev.id, ev.type, payload))
                if frames:
                    self.wfile.write("".join(frames).encode("utf-8"))
                    self.wfile.flush()
                    last_write = time.monotonic()
                elif time.monotonic() - last_write >= STREAM_KEEPALIVE:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
        except OSError:  # the client went away
            return
        except Exception:
            # Headers are already sent: a second HTTP response would corrupt the stream. End it.
            logger.exception("api: event stream failed")
            return
        finally:
            api.release_stream()

    def _route(self, method: str, path: str, query: dict[str, list[str]]) -> tuple[int, Any]:
        api = self.api
        known = {"/v1", "/v1/transports", "/v1/nodes", "/v1/position", "/v1/messages"}
        node = path.startswith("/v1/nodes/") and path.count("/") == 3
        msg = path.startswith("/v1/messages/") and path.count("/") == 3
        if path not in known and not node and not msg:
            raise ApiError(404, "not_found", "no such endpoint")
        allowed = ("GET", "POST") if path == "/v1/messages" else ("GET",)
        if method not in allowed:
            raise ApiError(
                405,
                "method_not_allowed",
                f"{method} not allowed",
                headers={"Allow": ", ".join(allowed)},
            )
        if method == "POST":
            if not api.cfg.allow_send:  # before the body is looked at: nothing to learn here
                raise ApiError(403, "send_disabled", "sending is off: set [api] allow_send = true")
            return api.post_message(self._read_json())
        if path == "/v1":
            return 200, api.info()
        if path == "/v1/transports":
            return 200, {"transports": api.transports()}
        if path == "/v1/nodes":
            return 200, api.nodes()
        if node:
            found = api.node(unquote(path.rsplit("/", 1)[1]))
            if found is None:
                raise ApiError(404, "not_found", "no such node")
            return 200, found
        if path == "/v1/position":
            return 200, schema.fix_json(api.state.local_fix(), datetime.now(UTC))
        if msg:
            rec = api.state.message(unquote(path.rsplit("/", 1)[1]))
            if rec is None:
                raise ApiError(404, "not_found", "no such message")
            return 200, schema.message_json(rec)
        return 200, api.messages(query)


def _frame(event_id: int, kind: str, data: dict[str, Any]) -> str:
    return f"id: {event_id}\nevent: {kind}\ndata: {json.dumps(data, allow_nan=False)}\n\n"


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
        send: Callable[..., Any] | None = None,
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
        self._streams = 0
        self._streams_lock = threading.Lock()
        self._stopping = threading.Event()
        self._send = send
        self._send_gate = threading.Lock()  # idempotency, rate limit and the send are one step
        self._sent_at: deque[float] = deque()  # monotonic times of recent accepted sends
        self._refs: OrderedDict[str, tuple[float, tuple, str, dict[str, Any]]] = OrderedDict()

    @property
    def stop_event(self) -> threading.Event:
        """Set when this start of the server is stopped; every start gets a fresh one."""
        return self._stopping

    def acquire_stream(self) -> bool:
        with self._streams_lock:
            if self._streams >= MAX_STREAMS:
                return False
            self._streams += 1
            return True

    def release_stream(self) -> None:
        with self._streams_lock:
            self._streams -= 1

    @property
    def port(self) -> int:
        """The port actually bound once started (the config may say 0), else the configured one."""
        httpd = self._httpd  # a request in flight while stop() runs must not see None halfway
        return httpd.server_address[1] if httpd else self.cfg.port

    def start(self) -> None:
        with self._lock:
            if self._httpd is not None:
                return
            self._stopping = threading.Event()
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
        shown = f"[{self.host}]" if ":" in self.host else self.host
        logger.info(f"local API listening on {shown}:{self.port} ({scope}); token in {path}")

    def stop(self) -> None:
        self._stopping.set()  # open event streams notice within STREAM_POLL and end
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
        caps = ["nodes", "messages", "telemetry", "position", "events"]
        if self.cfg.allow_send:
            caps.append("send")
        if self._observer:
            caps.append("mqtt_observer")
        return {
            "api_version": schema.API_VERSION,
            "app_version": self.app_version,
            "instance_id": self.state.events.instance_id,
            "local_node": schema.api_id(local) if local else None,
            "capabilities": caps,
        }

    def event_payload(self, ev: Event) -> dict[str, Any] | None:
        """The JSON for an event, resolved against the current state (None: nothing to send)."""
        if ev.type in ("node.updated", "telemetry.updated", "position.updated"):
            native = ev.data["node_id"]
            node = self.node(native)
            if node is None:  # evicted since
                return {"node_id": schema.api_id(native), "removed": True}
            if ev.type == "node.updated":
                return {"node": node}
            key = "telemetry" if ev.type == "telemetry.updated" else "position"
            return {"node_id": node["id"], key: node[key]}
        if ev.type in ("message.created", "message.updated"):
            rec = self.state.message(ev.data["message_id"])
            return None if rec is None else {"message": schema.message_json(rec)}
        if ev.type == "transport.changed":
            connected = ev.data["state"] == "connected"
            return {**ev.data, "connected": connected}
        return dict(ev.data)

    def transports(self) -> list[dict[str, Any]]:
        return schema.transports_json(
            self.state.link(),
            self._source_type(),
            observer=self._observer,
            can_send=self.cfg.allow_send and self._send is not None,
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

    def post_message(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Send one text to one explicitly named node. Never forwards, broadcasts or defaults."""
        if self._send is None:
            raise ApiError(409, "transport_unavailable", "this runtime cannot send")
        extra = sorted(set(body) - SEND_KEYS)
        if extra:
            raise ApiError(422, "invalid_request", f"unknown field(s): {', '.join(extra)}")
        dest, text = body.get("dest"), body.get("text")
        if not isinstance(dest, str) or not isinstance(text, str):
            raise ApiError(422, "invalid_request", "dest and text are required strings")
        channel = body.get("channel_index", 0)
        if isinstance(channel, bool) or not isinstance(channel, int) or not 0 <= channel <= 7:
            raise ApiError(422, "invalid_request", "channel_index must be an integer 0-7")
        ref = body.get("client_ref")
        if ref is not None and not (isinstance(ref, str) and _CLIENT_REF.fullmatch(ref)):
            raise ApiError(422, "invalid_request", "client_ref must be 1-64 of A-Za-z0-9._:-")
        via = body.get("via", [])
        if not isinstance(via, list) or not all(isinstance(v, str) for v in via) or len(via) > 16:
            raise ApiError(422, "invalid_request", "via must be a list of up to 16 strings")
        if any(v.lower() == "meshtop" for v in via):
            raise ApiError(422, "loop_detected", "this message already passed through meshtop")
        native = schema.native_id(dest)
        fingerprint = (native.lower() if native.startswith("!") else native, text, channel)

        if not self._send_gate.acquire(timeout=SEND_WAIT):
            raise ApiError(503, "busy", "another send is stuck; try again shortly")
        try:
            return self._post_locked(native, text, channel, ref, fingerprint)
        finally:
            self._send_gate.release()

    def _post_locked(
        self,
        native: str,
        text: str,
        channel: int,
        ref: str | None,
        fingerprint: tuple,
    ) -> tuple[int, dict[str, Any]]:
        now = time.monotonic()
        if ref is not None:
            prior = self._refs.get(ref)
            if prior is not None and prior[0] > now:
                if prior[1] != fingerprint:
                    raise ApiError(409, "client_ref_conflict", "client_ref reused for another")
                rec = self.state.message(prior[2])
                return 200, schema.message_json(rec) if rec else prior[3]
        window = self.cfg.send_per_min
        while self._sent_at and now - self._sent_at[0] >= 60.0:
            self._sent_at.popleft()
        if len(self._sent_at) >= window:
            wait = max(1, math.ceil(60.0 - (now - self._sent_at[0])))
            raise ApiError(
                429,
                "rate_limited",
                f"at most {window} sends per minute",
                headers={"Retry-After": str(wait)},
            )
        try:
            rec = self._send(native, text, channel, ack_timeout=self.cfg.ack_timeout)
        except MeshSendError as exc:
            if exc.code == "transport_unavailable":
                raise ApiError(409, exc.code, str(exc)) from None
            if exc.code == "transmit_failed":
                self._sent_at.append(now)  # it may have reached the radio: it counts
                raise ApiError(
                    502,
                    exc.code,
                    str(exc),
                    extra={"message": schema.message_json(exc.record)} if exc.record else None,
                ) from None
            raise ApiError(422, "invalid_request", str(exc)) from None
        self._sent_at.append(now)
        doc = schema.message_json(rec)
        if ref is not None:
            self._remember(ref, now, fingerprint, rec.id, doc)
        return 201, doc

    def _remember(
        self, ref: str, now: float, fingerprint: tuple, msg_id: str, doc: dict[str, Any]
    ) -> None:
        self._refs[ref] = (now + IDEMPOTENCY_TTL, fingerprint, msg_id, doc)
        self._refs.move_to_end(ref)
        while len(self._refs) > MAX_CLIENT_REFS or next(iter(self._refs.values()))[0] <= now:
            self._refs.popitem(last=False)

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
