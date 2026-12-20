"""Shared fakes for the APRSd tests: a loopback APRSd that speaks the v1 inbound shapes.

``GET /v1``, ``/v1/messages``, ``/v1/routes`` and an SSE ``/v1/events`` are served from a real
loopback socket (port 0); every request is recorded, so a test can prove what was *not* sent as
well as what was. Nothing here touches a real network, radio or APRSd.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from meshtop.config import AprsdConfig
from meshtop.sources.aprsd_api import AprsdInbound
from meshtop.sources.meshtastic import TextMessage

TOKEN = "s3cr3t-token-value-0123456789"


def wait_for(cond, timeout: float = 5.0, what: str = "condition") -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


def msg(
    mid: str = "01A",
    *,
    direction: str = "in",
    peer: str = "SM0ABC-7",
    text: str = "hello",
    state: str | None = None,
    rev: int = 1,
    route: str = "rf",
    created: str = "2026-12-20T10:00:00Z",
) -> dict:
    return {
        "id": mid,
        "direction": direction,
        "route": route,
        "peer": peer,
        "text": text,
        "state": state or ("received" if direction == "in" else "sent"),
        "rev": rev,
        "created": created,
    }


def frame(event_id: int, event: str, data: object) -> bytes:
    return f"id: {event_id}\nevent: {event}\ndata: {json.dumps(data)}\n\n".encode()


class FakeAprsd:
    """Loopback APRSd: scripted lists, a controllable event stream, a request log."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.info: object = {
            "api_version": "1",
            "app_version": "0.1",
            "callsign": "SM0XYZ-9",
            "capabilities": ["messages", "routes", "events"],
        }
        self.messages: list[dict] = []  # newest first, as the API lists them
        self.routes: list[dict] = [
            {"route": "rf", "enabled": True, "connected": True, "tx_enabled": False, "detail": ""}
        ]
        self.token = TOKEN
        self.list_status = 200
        self.list_raw: bytes | None = None
        self.events_status = 200
        self.chunked = False
        self.head_delay = 0.0
        self.redirect_to: str | None = None
        self.redirect_path = "/v1"  # the GET that answers with the redirect
        self.streams: list[queue.Queue] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _log(self) -> str:
                path = self.path.split("?")[0]
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "last_event_id": self.headers.get("Last-Event-ID"),
                    }
                )
                return path

            def do_POST(self):  # APRSd inbound must never POST
                self._log()
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                path = self._log()
                if outer.redirect_to and path == outer.redirect_path:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != f"Bearer {outer.token}":
                    return self._json(401, {"error": {"code": "unauthorized", "message": "no"}})
                if path == "/v1/events":
                    return self._events()
                if outer.list_status != 200:
                    return self._json(outer.list_status, {"error": {"code": "x", "message": "x"}})
                if path == "/v1":
                    return self._json(200, outer.info)
                if path == "/v1/routes":
                    return self._json(200, {"routes": outer.routes})
                if path == "/v1/messages":
                    if outer.list_raw is not None:
                        return self._raw(200, outer.list_raw)
                    limit = int(parse_qs(urlsplit(self.path).query).get("limit", ["100"])[0])
                    return self._json(200, {"messages": outer.messages[:limit]})
                self._json(404, {"error": {"code": "not_found", "message": "x"}})

            def _raw(self, status: int, body: bytes):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json(self, status: int, body: object):
                self._raw(status, json.dumps(body).encode())

            def _events(self):
                if outer.events_status != 200:
                    return self._json(
                        outer.events_status, {"error": {"code": "busy", "message": "x"}}
                    )
                q: queue.Queue = queue.Queue()
                outer.streams.append(q)
                if outer.head_delay:
                    time.sleep(outer.head_delay)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                if outer.chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.close_connection = True
                try:
                    self._write(b"retry: 3000\n: connected\n\n")
                    while True:
                        item = q.get()
                        if item is None:  # hang up
                            return
                        data, gap = item if isinstance(item, tuple) else (item, 0.0)
                        if gap:  # a slow sender: one byte at a time
                            for i in range(len(data)):
                                self._write(data[i : i + 1])
                                time.sleep(gap)
                        else:
                            self._write(data)
                except OSError:
                    return

            def _write(self, data: bytes):
                if outer.chunked:
                    data = b"%x\r\n" % len(data) + data + b"\r\n"
                self.wfile.write(data)
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._t = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._t.start()

    # -- script helpers
    def push(self, data: bytes, gap: float = 0.0) -> None:
        self.streams[-1].put((data, gap) if gap else data)

    def hangup(self) -> None:
        self.streams[-1].put(None)

    def paths(self, method: str = "GET") -> list[str]:
        return [r["path"].split("?")[0] for r in self.requests if r["method"] == method]

    def close(self) -> None:
        for q in self.streams:
            q.put(None)
        self.server.shutdown()
        self.server.server_close()
        self._t.join(timeout=5)


class Sink:
    """Collects the callbacks of an AprsdInbound."""

    def __init__(self) -> None:
        self.messages: list[tuple[TextMessage, bool]] = []
        self.settled: list[tuple[str, object, str]] = []
        self.statuses: list = []

    def on_message(self, m, live):
        self.messages.append((m, live))

    def on_settle(self, mid, state, detail):
        self.settled.append((mid, state, detail))
        return True

    def on_status(self, s):
        self.statuses.append(s)

    @property
    def ids(self) -> list[str]:
        return [m.msg_id for m, _ in self.messages]

    @property
    def state(self) -> str:
        return self.statuses[-1].state if self.statuses else ""


def inbound_cfg(url: str, tmp_path, **kw) -> AprsdConfig:
    tok = tmp_path / "token"
    tok.write_bytes((TOKEN + "\n").encode("utf-8"))
    cfg = AprsdConfig(inbound=True, url=url, token_file=str(tok), **kw)
    cfg.poll_interval = 0.05  # field minimum is 1 s; tests need to be fast
    cfg.timeout = 2.0
    return cfg


def go_live(aprsd: FakeAprsd, c: AprsdInbound, sink: Sink) -> None:
    c.start()
    wait_for(lambda: sink.state == "live", what="a live stream")
    wait_for(lambda: len(aprsd.streams) >= 1, what="the stream to register")


# ── configuration ────────────────────────────────────────────────────────────
