"""SSE event stream: live delivery, reconnect replay, resync, keepalive, caps, shutdown."""

import json
import os
import socket
import time

import pytest

from meshtop.config import Config
from meshtop.runtime import Runtime
from meshtop.sources.meshtastic import NodeInfo, TextMessage
from tests.mesh_fakes import LOCAL, OTHER, Factory

TOKEN = "t" * 32


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.0)


@pytest.fixture
def rt(tmp_path):
    tok = tmp_path / "token"
    tok.write_text(TOKEN + "\n", encoding="ascii")
    if os.name != "nt":
        tok.chmod(0o600)
    cfg = Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server={"enabled": False},
        gpsd={"enabled": False},
        api={"enabled": True, "port": 0, "token_file": str(tok)},
    )
    factory = Factory()
    runtime = Runtime(cfg, source_factory=factory)
    runtime.sinks = []
    runtime.factory = factory
    runtime.start()
    assert runtime.connect() is None
    yield runtime
    runtime.stop()


class Stream:
    """A minimal SSE client over a raw socket."""

    def __init__(self, rt, *, last_id=None, query="", token=TOKEN, timeout=5):
        self.sock = socket.create_connection(("127.0.0.1", rt.api_server.port), timeout=timeout)
        head = f"GET /v1/events{query} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        if token:
            head += f"Authorization: Bearer {token}\r\n"
        if last_id is not None:
            head += f"Last-Event-ID: {last_id}\r\n"
        self.sock.sendall((head + "\r\n").encode())
        self.buf = b""
        self.status = int(self._until(b"\r\n\r\n").split(b" ")[1])
        self.body = b""

    def _until(self, marker: bytes) -> bytes:
        while marker not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            self.buf += chunk
        out, _, self.buf = self.buf.partition(marker)
        return out

    def frame(self) -> dict | None:
        """The next SSE frame as {id, event, data} (comments as {"comment": text}); None at EOF."""
        raw = self._until(b"\n\n").decode()
        if not raw:
            return None
        out: dict = {}
        for line in raw.splitlines():
            if line.startswith(":"):
                out["comment"] = line[1:].strip()
            elif line.startswith("retry:"):
                out["retry"] = line.split(":", 1)[1].strip()
            else:
                k, _, v = line.partition(": ")
                out[k] = json.loads(v) if k == "data" else v
        return out

    def event(self) -> dict:
        while (f := self.frame()) is not None:
            if "event" in f:
                return f
        raise AssertionError("stream ended")

    def close(self):
        self.sock.close()


def _opened(rt, **kw) -> Stream:
    st = Stream(rt, **kw)
    assert st.status == 200
    first = st.frame()  # "retry: 3000" and ": connected" arrive as one block
    assert first["retry"] == "3000" and first["comment"] == "connected"
    return st


def test_a_live_event_arrives(rt):
    st = _opened(rt)
    rt.factory.last.emit_node(NodeInfo(node_id=OTHER, long_name="Other"))
    ev = st.event()
    assert ev["event"] == "node.updated"
    assert ev["data"]["node"]["native_id"] == OTHER and ev["data"]["node"]["long_name"] == "Other"
    assert int(ev["id"]) == rt.mesh.events.latest_id
    st.close()


def test_every_event_kind_carries_current_data(rt):
    st = _opened(rt)
    src = rt.factory.last
    src.emit_text(TextMessage(from_id=OTHER, to_id=LOCAL, text="hi", msg_id="9"))
    ev = st.event()
    assert ev["event"] == "message.created" and ev["data"]["message"]["text"] == "hi"
    src.drop_link()
    ev = st.event()
    assert ev["event"] == "transport.changed"
    assert ev["data"]["connected"] is False and ev["data"]["state"] == "disconnected"
    st.close()


def test_reconnect_with_last_event_id_replays_only_what_was_missed(rt):
    src = rt.factory.last
    st = _opened(rt)
    src.emit_node(NodeInfo(node_id=OTHER, long_name="A"))
    seen = st.event()
    st.close()
    src.emit_node(NodeInfo(node_id="!00000003", long_name="B"))
    src.emit_text(TextMessage(from_id=OTHER, text="C", msg_id="1"))
    again = Stream(rt, last_id=seen["id"])
    assert again.status == 200
    again.frame()  # retry + connected
    one, two = again.event(), again.event()
    assert [one["event"], two["event"]] == ["node.updated", "message.created"]
    assert one["data"]["node"]["long_name"] == "B"
    assert int(one["id"]) > int(seen["id"])
    again.close()


def test_since_query_works_like_last_event_id(rt):
    src = rt.factory.last
    base = rt.mesh.events.latest_id
    src.emit_node(NodeInfo(node_id=OTHER, long_name="X"))
    st = Stream(rt, query=f"?since={base}")
    st.frame()
    assert st.event()["data"]["node"]["long_name"] == "X"
    st.close()


def test_a_gap_a_future_id_and_a_previous_boot_each_get_resync(rt):
    src = rt.factory.last
    first = rt.mesh.events.latest_id
    for i in range(1100):  # more than the 1000-event ring holds
        src.emit_node(NodeInfo(node_id=f"!{i:08x}"))
    for stale in (first, rt.mesh.events.latest_id + 10**6, 1):
        st = Stream(rt, last_id=stale)
        st.frame()
        ev = st.event()
        assert ev["event"] == "resync", stale
        assert ev["data"]["instance_id"] == rt.mesh.events.instance_id
        assert int(ev["id"]) == rt.mesh.events.latest_id
        # after a resync the stream carries on live
        src.emit_node(NodeInfo(node_id=OTHER, long_name=f"after-{stale}"))
        assert st.event()["data"]["node"]["long_name"] == f"after-{stale}"
        st.close()


def test_idle_streams_get_a_keepalive(rt, monkeypatch):
    monkeypatch.setattr("meshtop.api.server.STREAM_KEEPALIVE", 0.2)
    monkeypatch.setattr("meshtop.api.server.STREAM_POLL", 0.1)
    st = _opened(rt)
    assert st.frame()["comment"] == "keepalive"
    st.close()


def test_stream_limit_is_enforced_and_freed(rt, monkeypatch):
    monkeypatch.setattr("meshtop.api.server.MAX_STREAMS", 2)
    held = [_opened(rt) for _ in range(2)]
    over = Stream(rt)
    assert over.status == 503
    over.close()
    held[0].close()
    for _ in range(50):  # the slot frees when the server notices the closed socket
        rt.factory.last.emit_node(NodeInfo(node_id=OTHER))
        again = Stream(rt)
        if again.status == 200:
            break
        again.close()
        time.sleep(0.1)
    assert again.status == 200
    again.close()
    held[1].close()


@pytest.mark.parametrize("bad", ["abc", "-1", "\u00b2", "9" * 19])
def test_a_bad_event_id_is_422(rt, bad):
    st = Stream(rt, query=f"?since={bad}")
    assert st.status == 422
    st.close()


def test_events_need_the_token(rt):
    st = Stream(rt, token=None)
    assert st.status == 401
    st.close()


def test_stopping_the_runtime_ends_open_streams(rt):
    st = _opened(rt)
    rt.stop()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            if st.frame() is None:
                break
        except TimeoutError, OSError:
            continue
    else:
        pytest.fail("stream still open after stop()")
    st.close()


def test_a_client_that_disconnects_while_idle_frees_its_slot_promptly(rt, monkeypatch):
    monkeypatch.setattr("meshtop.api.server.MAX_STREAMS", 1)
    monkeypatch.setattr("meshtop.api.server.STREAM_POLL", 0.05)
    _opened(rt).close()  # no event is published and no keepalive is due
    for _ in range(60):
        again = Stream(rt)
        if again.status == 200:
            break
        again.close()
        time.sleep(0.05)
    assert again.status == 200
    again.close()


def test_a_failure_after_the_headers_ends_the_stream_without_a_second_response(rt, monkeypatch):
    def boom(self, ev):
        raise ValueError("cannot serialise")

    monkeypatch.setattr("meshtop.api.server.ApiServer.event_payload", boom)
    st = _opened(rt)
    rt.factory.last.emit_node(NodeInfo(node_id=OTHER))
    rest = b""
    try:
        while chunk := st.sock.recv(4096):
            rest += chunk
    except TimeoutError:
        pytest.fail("stream was left open")
    assert b"HTTP/" not in st.buf + rest and b"event:" not in st.buf + rest
    st.close()


def test_a_restart_does_not_revive_streams_of_the_previous_start(rt):
    st = _opened(rt)
    rt.api_server.stop()
    rt.api_server.start()  # immediately, inside the old stream's poll interval
    deadline = time.monotonic() + 5
    ended = False
    while time.monotonic() < deadline:
        try:
            if st.frame() is None:
                ended = True
                break
        except (TimeoutError, OSError):
            continue
    assert ended, "the old stream outlived its server start"
    st.close()
