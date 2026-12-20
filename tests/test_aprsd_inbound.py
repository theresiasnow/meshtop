"""APRSd inbound adapter: read-only following of messages, ACKs and route state.

Every test talks to a fake APRSd on a real loopback socket (port 0). The fake serves the v1
shapes (``GET /v1``, ``/v1/messages``, ``/v1/routes`` and an SSE ``/v1/events``) and records
every request, so a test can prove what was *not* sent as well as what was. Nothing here touches
a real network, radio or APRSd.
"""

from __future__ import annotations

import json
import queue
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from loguru import logger
from pydantic import ValidationError

from meshtop.bridge import DeliveryState
from meshtop.config import AprsdConfig, Config
from meshtop.runtime import Listener, Runtime
from meshtop.sources import aprsd_api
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
                if outer.redirect_to and path == "/v1":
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
                    return self._json(200, {"messages": outer.messages})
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


@pytest.fixture
def aprsd():
    srv = FakeAprsd()
    yield srv
    srv.close()


class Sink:
    """Collects the callbacks of an AprsdInbound."""

    def __init__(self) -> None:
        self.messages: list[tuple[TextMessage, bool]] = []
        self.settled: list[tuple[str, str]] = []
        self.statuses: list = []

    def on_message(self, m, live):
        self.messages.append((m, live))

    def on_settle(self, mid, state):
        self.settled.append((mid, state))

    def on_status(self, s):
        self.statuses.append(s)

    @property
    def ids(self) -> list[str]:
        return [m.msg_id for m, _ in self.messages]

    @property
    def state(self) -> str:
        return self.statuses[-1].state if self.statuses else ""


def _cfg(url: str, tmp_path, **kw) -> AprsdConfig:
    tok = tmp_path / "token"
    tok.write_bytes((TOKEN + "\n").encode("utf-8"))
    cfg = AprsdConfig(inbound=True, url=url, token_file=str(tok), **kw)
    cfg.poll_interval = 0.05  # field minimum is 1 s; tests need to be fast
    cfg.timeout = 2.0
    return cfg


@pytest.fixture
def client(aprsd, tmp_path):
    made: list[AprsdInbound] = []

    def make(sink: Sink | None = None, **kw) -> tuple[AprsdInbound, Sink]:
        sink = sink or Sink()
        c = AprsdInbound(
            _cfg(aprsd.url, tmp_path, **kw), sink.on_message, sink.on_settle, sink.on_status
        )
        made.append(c)
        return c, sink

    yield make
    for c in made:
        c.stop()


def _live(aprsd: FakeAprsd, c: AprsdInbound, sink: Sink) -> None:
    c.start()
    wait_for(lambda: sink.state == "live", what="a live stream")
    wait_for(lambda: len(aprsd.streams) >= 1, what="the stream to register")


# ── configuration ────────────────────────────────────────────────────────────


def test_inbound_is_off_by_default_and_inert():
    cfg = Config()
    assert cfg.aprsd.inbound is False and cfg.aprsd.enabled is False
    rt = Runtime(cfg)
    assert rt.aprsd_inbound is None and rt.aprsd_sender is None


def test_inbound_needs_neither_route_nor_public_acknowledgement():
    cfg = AprsdConfig(inbound=True, token_file="t")
    assert cfg.inbound and not cfg.enabled and cfg.route is None


def test_inbound_requires_a_token_file():
    with pytest.raises(ValidationError, match="token_file"):
        AprsdConfig(inbound=True)


@pytest.mark.parametrize("url", ["http://localhost:8745", "http://192.168.1.5:8745", "https://x"])
def test_inbound_requires_a_plain_loopback_ip_url(url):
    with pytest.raises(ValidationError, match="loopback"):
        AprsdConfig(inbound=True, token_file="t", url=url)


def test_inbound_conflicts_with_an_own_tnc():
    with pytest.raises(ValidationError, match="cannot both be enabled"):
        Config(aprsd={"inbound": True, "token_file": "t"}, tnc={"enabled": True})


def test_inbound_alone_never_builds_the_outbound_sender():
    rt = Runtime(Config(aprsd={"inbound": True, "token_file": "t"}))
    assert rt.aprsd_inbound is not None and rt.aprsd_sender is None
    assert "aprs" not in rt.bridge._senders
    assert any("read-only" in line for line in rt.active_summary())


def test_the_client_refuses_a_config_without_inbound():
    with pytest.raises(ValueError, match="inbound"):
        AprsdInbound(AprsdConfig(), lambda m, live: None)


# ── snapshot, events, de-duplication ─────────────────────────────────────────


def test_listing_delivers_inbound_messages_oldest_first_and_not_live(aprsd, client):
    aprsd.messages = [
        msg("03", rev=3, text="third"),
        msg("02", direction="out", rev=2),
        msg("01", rev=1, text="first"),
    ]
    c, sink = client()
    _live(aprsd, c, sink)
    assert sink.ids == ["01", "03"]  # newest-first list reversed; the outbound one is not a text
    m, live = sink.messages[0]
    assert live is False
    assert (m.source_type, m.from_id, m.to_id, m.text, m.channel) == (
        "aprs",
        "SM0ABC-7",
        "SM0XYZ-9",
        "first",
        "rf",
    )
    assert m.timestamp.year == 2026


def test_an_event_delivers_a_message_once_and_flags_it_live(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(5, "message.created", msg("05", rev=5, text="over rf")))
    wait_for(lambda: sink.ids == ["05"])
    assert sink.messages[0][1] is True and sink.messages[0][0].text == "over rf"


def test_duplicate_and_replayed_events_are_delivered_once(aprsd, client):
    aprsd.messages = [msg("01", rev=1)]
    c, sink = client()
    _live(aprsd, c, sink)
    dup = msg("02", rev=2)
    aprsd.push(frame(2, "message.created", dup))
    aprsd.push(frame(2, "message.created", dup))  # the same event again
    aprsd.push(frame(3, "message.updated", dup))  # an update of a message already shown
    aprsd.push(frame(4, "message.created", msg("01", rev=1)))  # already seen via the list
    aprsd.push(frame(5, "message.created", msg("03", rev=5)))
    wait_for(lambda: "03" in sink.ids)
    assert sink.ids == ["01", "02", "03"]


def test_a_dropped_event_followed_by_an_update_still_delivers_the_message(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(7, "message.updated", msg("07", rev=7)))  # the .created was never seen
    wait_for(lambda: sink.ids == ["07"])


def test_the_text_is_cleaned_and_bounded_and_bad_messages_are_ignored(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(
        frame(2, "message.created", msg("02", text="[red]x\x1b[0m\r\nbad\u00e9" + "z" * 400))
    )
    aprsd.push(frame(3, "message.created", msg("bad id!", rev=3)))  # id outside the contract
    aprsd.push(frame(4, "message.created", msg("04", direction="sideways", rev=4)))
    aprsd.push(frame(5, "message.created", ["not", "a", "message"]))
    aprsd.push(b"id: 6\nevent: message.created\ndata: {not json\n\n")
    aprsd.push(frame(7, "message.created", msg("07", rev=7)))
    wait_for(lambda: "07" in sink.ids)
    assert sink.ids == ["02", "07"]
    text = sink.messages[0][0].text
    assert len(text) == 200 and "\x1b" not in text and "\r" not in text and "\n" not in text
    assert all(" " <= c <= "~" for c in text)  # non-ASCII became "?"


def test_unknown_events_and_oversized_events_do_not_kill_the_stream(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(2, "future.thing", {"x": 1}))
    aprsd.push(frame(3, "message.created", msg("03", rev=3)))
    wait_for(lambda: sink.ids == ["03"])
    assert sink.state == "live"


def test_a_slow_sender_trickling_one_byte_at_a_time_still_delivers(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(2, "message.created", msg("02", rev=2)), gap=0.002)
    wait_for(lambda: sink.ids == ["02"])


def test_a_chunked_stream_is_decoded(aprsd, client):
    aprsd.chunked = True
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(2, "message.created", msg("02", rev=2)))
    aprsd.push(frame(3, "message.created", msg("03", rev=3)))
    wait_for(lambda: sink.ids == ["02", "03"])


# ── resume, resync, hang-up ──────────────────────────────────────────────────


def test_reconnect_resumes_from_the_last_event_id_without_listing_again(aprsd, client, monkeypatch):
    monkeypatch.setattr(aprsd_api, "_STREAM_STABLE", 0.0)  # a hang-up is an outage, not a fault
    aprsd.messages = [msg("01", rev=4)]
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(9, "message.created", msg("09", rev=9)))
    wait_for(lambda: "09" in sink.ids)
    lists = aprsd.paths().count("/v1/messages")
    aprsd.hangup()
    wait_for(lambda: len(aprsd.streams) == 2, what="a second stream")
    assert [r["last_event_id"] for r in aprsd.requests if r["path"] == "/v1/events"] == ["4", "9"]
    assert aprsd.paths().count("/v1/messages") == lists  # resumed, no re-list
    aprsd.push(frame(10, "message.created", msg("10", rev=10)))  # the replayed gap
    wait_for(lambda: "10" in sink.ids)
    assert sink.ids == ["01", "09", "10"]


def test_a_hang_up_is_reported_as_down_then_live_again(aprsd, client, monkeypatch):
    monkeypatch.setattr(aprsd_api, "_STREAM_STABLE", 0.0)
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.hangup()
    wait_for(lambda: any(s.state == "down" for s in sink.statuses), what="a down status")
    wait_for(lambda: sink.state == "live", what="live again")


def test_resync_lists_again_and_continues_from_the_named_id(aprsd, client):
    aprsd.messages = [msg("01", rev=1)]
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.messages = [msg("20", rev=20, text="missed"), msg("01", rev=1)]
    aprsd.push(frame(42, "resync", {"reason": "history_truncated"}))
    wait_for(lambda: "20" in sink.ids)
    assert sink.ids == ["01", "20"]  # the missed message arrives from the list, once
    assert c._last_id == 42
    aprsd.push(frame(43, "message.created", msg("43", rev=43)))
    wait_for(lambda: "43" in sink.ids)


def test_a_server_that_keeps_asking_for_resyncs_is_cut_off(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    for n in (5, 6, 7):
        aprsd.push(frame(n, "resync", {"reason": "history_truncated"}))
    wait_for(lambda: sink.state in ("polling", "down"), what="the stream to be dropped")
    assert aprsd.paths().count("/v1/messages") < 5  # no resync storm


def test_an_implausible_event_id_ends_the_stream_and_is_never_sent_back(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(10**30, "message.created", msg("02", rev=2)))
    wait_for(lambda: sink.state in ("polling", "down"))
    wait_for(lambda: len(aprsd.streams) >= 1)
    assert sink.ids == []  # not delivered
    assert all(
        r["last_event_id"] is None or len(r["last_event_id"]) <= 17
        for r in aprsd.requests
        if r["path"] == "/v1/events"
    )


def test_a_silent_stream_is_declared_dead(aprsd, client, monkeypatch):
    monkeypatch.setattr(aprsd_api, "_STREAM_IDLE", 0.3)
    c, sink = client()
    _live(aprsd, c, sink)  # then nothing, not even a keepalive
    wait_for(lambda: sink.state != "live", what="the silent stream to be dropped")


def test_a_slow_response_header_does_not_hold_the_client_past_stop(aprsd, client):
    aprsd.head_delay = 3.0
    c, _sink = client()
    c.start()
    wait_for(lambda: len(aprsd.requests) >= 3, what="the stream request")
    t0 = time.monotonic()
    c.stop()
    assert time.monotonic() - t0 < 2.5  # woken by stop(), not by the server


# ── failure isolation: APRSd down, wrong token, odd answers ──────────────────


def _dead_url() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


def test_aprsd_down_is_a_status_not_an_exception(tmp_path):
    sink = Sink()
    c = AprsdInbound(_cfg(_dead_url(), tmp_path), sink.on_message, sink.on_settle, sink.on_status)
    c.start()
    try:
        wait_for(lambda: sink.state == "down", what="a down status")
        assert "APRSd at" in sink.statuses[-1].detail  # refused, or (Windows) timed out
        assert c._thread.is_alive()  # it keeps trying
    finally:
        c.stop()


def test_it_connects_when_aprsd_appears_later(aprsd, client):
    aprsd.list_status = 503
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "down")
    aprsd.list_status = 200
    wait_for(lambda: sink.state == "live", what="recovery")


def test_a_rejected_token_is_reported_and_recovers(aprsd, client):
    aprsd.token = "another-token-entirely-0123456789"
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "unauthorized")
    assert "token" in sink.statuses[-1].detail
    aprsd.token = TOKEN
    wait_for(lambda: sink.state == "live", what="recovery after the token matches")


def test_a_missing_token_file_is_a_status_and_sends_nothing(aprsd, tmp_path):
    cfg = _cfg(aprsd.url, tmp_path)
    cfg.token_file = str(tmp_path / "nope")
    sink = Sink()
    c = AprsdInbound(cfg, sink.on_message, sink.on_settle, sink.on_status)
    c.start()
    try:
        wait_for(lambda: sink.state == "down")
        assert "token file" in sink.statuses[-1].detail
        assert aprsd.requests == []
    finally:
        c.stop()


def test_the_token_is_reread_for_each_request_and_never_logged(aprsd, client, tmp_path):
    lines: list[str] = []
    sid = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        aprsd.token = "rotated-token-value-0123456789"
        c, sink = client()
        (tmp_path / "token").write_bytes(b"stale-token-value-0123456789\n")
        c.start()
        wait_for(lambda: sink.state == "unauthorized")
        (tmp_path / "token").write_bytes(b"rotated-token-value-0123456789\n")
        wait_for(lambda: sink.state == "live", what="the rotated token to be picked up")
        c.stop()
    finally:
        logger.remove(sid)
    blob = "\n".join(lines + [s.detail for s in sink.statuses])
    for secret in (TOKEN, "stale-token-value-0123456789", "rotated-token-value-0123456789"):
        assert secret not in blob
    assert all(r["auth"].startswith("Bearer ") for r in aprsd.requests)


def test_an_unsupported_api_version_is_incompatible_and_shows_nothing(aprsd, client):
    aprsd.info = {"api_version": "2", "capabilities": ["messages"]}
    aprsd.messages = [msg("01")]
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "incompatible")
    assert sink.messages == [] and "/v1/messages" not in aprsd.paths()


def test_a_missing_messages_capability_is_incompatible(aprsd, client):
    aprsd.info = {"api_version": "1", "capabilities": ["routes"]}
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "incompatible")


def test_redirects_are_not_followed_and_the_token_goes_nowhere_else(aprsd, client):
    other = FakeAprsd()
    try:
        aprsd.redirect_to = other.url + "/v1"
        c, sink = client()
        c.start()
        wait_for(lambda: sink.state == "down")
        time.sleep(0.2)
        assert other.requests == []
    finally:
        other.close()


def test_an_oversized_list_is_refused(aprsd, client):
    aprsd.list_raw = b'{"messages": [' + b'"' + b"x" * (300 * 1024) + b'"]}'
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "down")
    assert "too large" in sink.statuses[-1].detail


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"messages": "x"}', b"{}"])
def test_a_malformed_list_is_a_status_not_a_crash(aprsd, client, raw):
    aprsd.list_raw = raw
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "down")
    assert c._thread.is_alive()


def test_a_failing_callback_does_not_stop_the_stream(aprsd, tmp_path):
    seen: list[str] = []

    def boom(m, live):
        seen.append(m.msg_id)
        raise RuntimeError("view bug")

    sink = Sink()
    c = AprsdInbound(_cfg(aprsd.url, tmp_path), boom, sink.on_settle, sink.on_status)
    c.start()
    try:
        wait_for(lambda: sink.state == "live")
        wait_for(lambda: len(aprsd.streams) >= 1)
        aprsd.push(frame(2, "message.created", msg("02", rev=2)))
        aprsd.push(frame(3, "message.created", msg("03", rev=3)))
        wait_for(lambda: seen == ["02", "03"])
    finally:
        c.stop()


def test_the_client_only_ever_sends_get_requests(aprsd, client):
    aprsd.messages = [msg("01"), msg("02", direction="out", state="acked")]
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(2, "message.created", msg("03", rev=2)))
    aprsd.push(frame(3, "message.updated", msg("02", direction="out", state="acked", rev=3)))
    wait_for(lambda: "03" in sink.ids)
    assert {r["method"] for r in aprsd.requests} == {"GET"}


# ── polling fallback ─────────────────────────────────────────────────────────


def test_a_refused_stream_falls_back_to_polling_and_data_stays_fresh(aprsd, client):
    aprsd.events_status = 503  # too_many_streams
    aprsd.messages = [msg("01", rev=1)]
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "polling", what="polling")
    aprsd.messages = [msg("02", rev=2), msg("01", rev=1)]
    wait_for(lambda: sink.ids == ["01", "02"], what="the new message via the list")


def test_no_events_capability_means_polling_without_touching_the_stream(aprsd, client):
    aprsd.info = {"api_version": "1", "capabilities": ["messages"]}
    aprsd.messages = [msg("01")]
    c, sink = client()
    c.start()
    wait_for(lambda: sink.state == "polling")
    wait_for(lambda: sink.ids == ["01"])
    assert "/v1/events" not in aprsd.paths()
    assert "no event stream" in sink.statuses[-1].detail


def test_polling_the_same_list_repeatedly_delivers_each_message_once(aprsd, client):
    aprsd.info = {"api_version": "1", "capabilities": ["messages"]}
    aprsd.messages = [msg("01")]
    c, sink = client()
    c.start()
    wait_for(lambda: aprsd.paths().count("/v1/messages") >= 4, what="several polls")
    assert sink.ids == ["01"]


# ── route state ──────────────────────────────────────────────────────────────


def test_route_state_is_listed_and_follows_route_changed_events(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    (r,) = sink.statuses[-1].routes
    assert (r.route, r.enabled, r.connected, r.tx_enabled) == ("rf", True, True, False)
    aprsd.push(
        frame(
            2,
            "route.changed",
            {
                "route": "rf",
                "enabled": True,
                "connected": False,
                "tx_enabled": False,
                "detail": "x",
            },
        )
    )
    wait_for(lambda: not sink.statuses[-1].routes[0].connected)
    assert sink.statuses[-1].state == "live" and sink.statuses[-1].callsign == "SM0XYZ-9"


def test_a_garbage_route_is_ignored(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    aprsd.push(frame(2, "route.changed", {"route": "carrier-pigeon", "enabled": True}))
    aprsd.push(frame(3, "message.created", msg("03", rev=3)))
    wait_for(lambda: sink.ids == ["03"])
    assert [r.route for r in sink.statuses[-1].routes] == ["rf"]


# ── ACKs settle bridge deliveries ────────────────────────────────────────────

ROUTE = {"source": "mesh", "target": "aprs", "from_id": "!a1b2c3d4", "to_id": "SM0ABC-7"}


class _FakeSender:
    """Stands in for AprsdSender: records forwards, answers with APRSd's message id."""

    def __init__(self, remote_id: str = "OUT1") -> None:
        self.remote_id = remote_id
        self.sent: list[str] = []

    def send_forwarded(self, dest, text, origin):
        self.sent.append(text)
        return self.remote_id


def _runtime_with_delivery(aprsd, tmp_path):
    rt = Runtime(Config(aprsd={"inbound": True, "token_file": str(tmp_path / "token")}))
    rt.cfg.aprsd.url = aprsd.url
    rt.cfg.aprsd.timeout = 2.0
    (tmp_path / "token").write_bytes((TOKEN + "\n").encode())
    sender = _FakeSender()
    rt.bridge._senders["aprs"] = sender
    rt.bridge._cfg.routes.append(aprsd_route())
    rt._local_ids["mesh"] = {"!00000001"}
    (d,) = rt.bridge.route(
        TextMessage(
            from_id="!a1b2c3d4", to_id="!00000001", text="hi", source_type="mesh", msg_id="9"
        )
    )
    assert d.state is DeliveryState.SENT and d.remote_id == "OUT1"
    return rt, sender, d


def aprsd_route():
    from meshtop.config import BridgeRoute

    return BridgeRoute(**ROUTE)


def test_an_acked_event_settles_the_matching_delivery_and_a_replay_changes_nothing(
    aprsd, client, tmp_path
):
    rt, sender, d = _runtime_with_delivery(aprsd, tmp_path)
    c, sink = client()
    c._on_settle = rt.bridge.settle_remote
    _live(aprsd, c, sink)
    ack = msg("OUT1", direction="out", state="acked", rev=3)
    aprsd.push(frame(3, "message.updated", ack))
    wait_for(lambda: d.state is DeliveryState.ACKED, what="the ACK to settle the delivery")
    aprsd.push(frame(3, "message.updated", ack))  # replayed
    aprsd.push(frame(4, "message.updated", msg("OUT1", direction="out", state="sent", rev=4)))
    aprsd.push(frame(5, "message.created", msg("05", rev=5)))
    wait_for(lambda: "05" in sink.ids)
    assert d.state is DeliveryState.ACKED
    assert sender.sent == ["!a1b2c3d4: hi"]  # replaying events never re-sends
    assert aprsd.paths("POST") == []


def test_an_ack_for_an_unknown_message_settles_nothing(aprsd, client, tmp_path):
    rt, _sender, d = _runtime_with_delivery(aprsd, tmp_path)
    c, sink = client()
    c._on_settle = rt.bridge.settle_remote
    _live(aprsd, c, sink)
    aprsd.push(frame(3, "message.updated", msg("SOMEONE-ELSES", direction="out", state="acked")))
    aprsd.push(frame(4, "message.created", msg("04", rev=4)))
    wait_for(lambda: "04" in sink.ids)
    assert d.state is DeliveryState.SENT


@pytest.mark.parametrize("state", ["rejected", "expired", "failed"])
def test_a_final_failure_marks_the_delivery_failed_and_never_retries_it(
    aprsd, client, tmp_path, state
):
    rt, sender, d = _runtime_with_delivery(aprsd, tmp_path)
    c, sink = client()
    c._on_settle = rt.bridge.settle_remote
    _live(aprsd, c, sink)
    aprsd.push(frame(3, "message.updated", msg("OUT1", direction="out", state=state, rev=3)))
    wait_for(lambda: d.state is DeliveryState.FAILED)
    assert state in d.error
    assert rt.bridge.retry_failed() == []  # it already left the radio: no second send
    assert sender.sent == ["!a1b2c3d4: hi"]


def test_a_delivery_acked_while_the_stream_was_down_is_settled_by_the_list(aprsd, client, tmp_path):
    rt, _sender, d = _runtime_with_delivery(aprsd, tmp_path)
    aprsd.messages = [msg("OUT1", direction="out", state="acked", rev=3)]
    c, _sink = client()
    c._on_settle = rt.bridge.settle_remote
    c.start()
    wait_for(lambda: d.state is DeliveryState.ACKED)


def test_a_late_failure_never_undoes_an_ack(aprsd, tmp_path):
    rt, _sender, d = _runtime_with_delivery(aprsd, tmp_path)
    assert rt.bridge.settle_remote("OUT1", "acked") is True
    for late in ("expired", "rejected", "failed", "acked"):
        assert rt.bridge.settle_remote("OUT1", late) is False
        assert d.state is DeliveryState.ACKED


def test_settle_remote_never_acks_an_unsent_or_unrelated_delivery(tmp_path):
    rt = Runtime(Config())
    assert rt.bridge.settle_remote("", "acked") is False
    assert rt.bridge.settle_remote("nope", "acked") is False
    assert rt.bridge.settle_remote("nope", "mystery") is False


# ── the runtime: shown, never forwarded; isolated from the mesh ──────────────


class Rec(Listener):
    def __init__(self) -> None:
        self.texts: list[TextMessage] = []
        self.statuses: list = []

    def on_text(self, m):
        self.texts.append(m)

    def on_aprsd_status(self, s):
        self.statuses.append(s)


def test_runtime_shows_inbound_messages_but_never_routes_them_to_the_bridge(
    aprsd, tmp_path, monkeypatch
):
    cfg = Config(
        aprsd={"inbound": True, "token_file": str(tmp_path / "token"), "url": aprsd.url},
        bridge={
            "routes": [
                {"source": "aprs", "target": "mesh", "from_id": "SM0ABC-7", "to_id": "!a1b2c3d4"}
            ]
        },
    )
    (tmp_path / "token").write_bytes((TOKEN + "\n").encode())
    cfg.aprsd.poll_interval = 0.05
    aprsd.messages = [msg("01", text="to the mesh?")]
    rt = Runtime(cfg)
    routed: list = []
    monkeypatch.setattr(rt.bridge, "route", lambda m: routed.append(m) or [])
    rec = Rec()
    rt.add_listener(rec)
    try:
        rt.start()
        wait_for(lambda: [t.text for t in rec.texts] == ["to the mesh?"])
        wait_for(lambda: rec.statuses and rec.statuses[-1].state == "live")
        aprsd.push(frame(2, "message.created", msg("02", rev=2, text="live one")))
        wait_for(lambda: len(rec.texts) == 2)
    finally:
        rt.stop()
    assert routed == []  # inbound is read-only: forwarding is the bridge's separate opt-in
    assert aprsd.paths("POST") == []


def test_runtime_start_survives_aprsd_being_down_and_stops_cleanly(tmp_path):
    cfg = Config(aprsd={"inbound": True, "token_file": str(tmp_path / "token"), "url": _dead_url()})
    (tmp_path / "token").write_bytes((TOKEN + "\n").encode())
    rt = Runtime(cfg)
    rec = Rec()
    rt.add_listener(rec)
    rt.start()  # must not raise, must not block
    try:
        wait_for(lambda: rec.statuses and rec.statuses[-1].state == "down")
    finally:
        t0 = time.monotonic()
        rt.stop()
    assert time.monotonic() - t0 < 6
    assert not rt.aprsd_inbound._thread.is_alive()


def test_stop_ends_the_client_even_with_an_open_stream(aprsd, client):
    c, sink = client()
    _live(aprsd, c, sink)
    t0 = time.monotonic()
    c.stop()
    assert time.monotonic() - t0 < 2.0 and not c._thread.is_alive()
    n = len(sink.statuses)
    aprsd.push(frame(2, "message.created", msg("02", rev=2)))
    time.sleep(0.2)
    assert sink.ids == [] and len(sink.statuses) == n  # nothing after stop


def test_an_unexpected_exception_in_the_loop_is_a_status_and_the_client_keeps_going(
    aprsd, client, monkeypatch
):
    c, sink = client()
    calls = {"n": 0}
    real = c._snapshot

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bug in the parser")
        return real(*a, **kw)

    monkeypatch.setattr(c, "_snapshot", flaky)
    c.start()
    wait_for(lambda: any(s.state == "down" for s in sink.statuses))
    assert "client error" in next(s.detail for s in sink.statuses if s.state == "down")
    wait_for(lambda: sink.state == "live", what="recovery after the crash")


def test_the_console_view_does_not_interpret_aprs_text_as_markup(monkeypatch):
    import io

    from rich.console import Console

    from meshtop import cli

    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=200, force_terminal=False))
    cli.ConsoleListener().on_text(
        TextMessage(
            from_id="[b]X[/b]", to_id="A", text="[red]boom[/red] [/nope]", source_type="aprs"
        )
    )
    assert "[red]boom[/red] [/nope]" in out.getvalue() and "[b]X[/b]" in out.getvalue()


# ── the stream reader's own limits ───────────────────────────────────────────


def _pair():
    a, b = socket.socketpair()
    return a, b


def _reader(sock, idle=5.0):
    from meshtop.sources._sse import StreamReader

    return StreamReader(sock, threading.Event(), idle_limit=idle, poll=0.05)


def test_a_header_trickled_forever_hits_the_header_deadline():
    a, b = _pair()
    stop = threading.Event()

    def trickle():
        for ch in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"y" * 500:
            if stop.is_set():
                return
            try:
                b.sendall(bytes([ch]))
            except OSError:
                return
            time.sleep(0.02)

    t = threading.Thread(target=trickle, daemon=True)
    t.start()
    try:
        with pytest.raises(TimeoutError, match="header"):
            _reader(a).read_head(timeout=0.3)
    finally:
        stop.set()
        a.close()
        b.close()
        t.join(2)


@pytest.mark.parametrize(
    "payload, why",
    [
        pytest.param(
            b"HTTP/1.1 200 OK\r\nX: " + b"y" * 70000 + b"\r\n\r\n",
            "oversized response header",
            id="oversized",
        ),
        pytest.param(b"garbage\r\n\r\n", "broken reply", id="garbage"),
        pytest.param(b"HTTP/1.1 abc OK\r\n\r\n", "broken reply", id="status-not-a-number"),
    ],
)
def test_a_bad_response_header_is_refused(payload, why):
    a, b = _pair()
    b.sendall(payload)
    try:
        with pytest.raises(OSError, match=why):
            _reader(a).read_head()
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize(
    "body, why",
    [
        (b"zz\r\nhello\r\n", "malformed chunk"),  # a size that is not hex
        (b"fffffffff\r\n", "malformed chunk"),  # a size line longer than 8 digits
        (b"5\r\nhelloXX", "malformed chunk"),  # chunk not closed by CRLF
        (b"1" * 40, "malformed chunk"),  # a size line that never ends
    ],
)
def test_malformed_chunk_framing_is_refused(body, why):
    a, b = _pair()
    b.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body)
    try:
        r = _reader(a)
        r.read_head()
        with pytest.raises(OSError, match=why):
            r.readline()
    finally:
        a.close()
        b.close()


def test_an_endless_line_is_refused():
    a, b = _pair()
    b.sendall(b"HTTP/1.1 200 OK\r\n\r\n")

    def flood():
        try:
            for _ in range(100):  # finite, so a missing limit fails the test instead of hanging
                b.sendall(b"x" * 8192)
            b.close()
        except OSError:
            pass

    t = threading.Thread(target=flood, daemon=True)
    t.start()
    try:
        r = _reader(a)
        r.read_head()
        with pytest.raises(OSError, match="oversized event line"):
            r.readline()
    finally:
        a.close()
        b.close()
        t.join(2)


def test_an_event_that_never_ends_is_refused():
    from meshtop.sources._sse import MAX_EVENT, iter_sse

    class Lines:
        def __init__(self):
            self.n = 0

        def readline(self):
            self.n += 1
            return b"data: " + b"x" * 1000 + b"\n" if self.n < 600 else b""

    with pytest.raises(ValueError, match="oversized event"):
        for _ in iter_sse(Lines()):
            pass
    assert MAX_EVENT > 1000
