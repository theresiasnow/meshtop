"""Local read-only API: config, auth, snapshots. Loopback sockets and fakes only."""

import http.client
import json
import math
import os
import socket
import stat
import time
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from meshtop.api.token import ApiTokenError, load_or_create_token
from meshtop.config import Config
from meshtop.position import Position
from meshtop.runtime import ConnectionState, Runtime
from meshtop.sources.meshtastic import DeviceMetrics, NodeInfo, TextMessage
from tests.mesh_fakes import LOCAL, OTHER, Factory

TOKEN = "t" * 32


def _cfg(tmp_path, **api) -> Config:
    tok = tmp_path / "token"
    tok.write_text(TOKEN + "\n", encoding="ascii")
    if os.name != "nt":
        tok.chmod(0o600)
    return Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server={"enabled": False},
        gpsd={"enabled": False},
        api={"enabled": True, "port": 0, "token_file": str(tok), **api},
    )


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.0)


@pytest.fixture
def rt(tmp_path):
    factory = Factory()
    runtime = Runtime(_cfg(tmp_path), source_factory=factory)
    runtime.sinks = []
    runtime.factory = factory
    runtime.start()
    yield runtime
    runtime.stop()


def call(rt, method="GET", path="/v1", *, token=TOKEN, host=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", rt.api_server.port, timeout=5)
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if host is not None:
        headers["Host"] = host
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    out = (resp.status, json.loads(raw) if raw else None, dict(resp.getheaders()))
    conn.close()
    return out


# ── config ───────────────────────────────────────────────────────────────────


def test_api_is_off_by_default_and_nothing_is_constructed():
    cfg = Config()
    assert cfg.api.enabled is False
    rt = Runtime(cfg, source_factory=Factory())
    assert rt.api_server is None
    assert not any("local API" in line for line in rt.active_summary())


def test_a_non_loopback_host_is_refused_unless_allowed():
    with pytest.raises(ValidationError, match="loopback"):
        Config(api={"enabled": True, "host": "0.0.0.0"})
    with pytest.raises(ValidationError, match="loopback"):
        Config(api={"enabled": True, "host": "localhost"})  # a name is the resolver's call
    assert Config(api={"enabled": True, "host": "::1"}).api.host == "::1"
    assert Config(api={"enabled": True, "host": "0.0.0.0", "allow_remote": True}).api.allow_remote


@pytest.mark.parametrize("port", [-1, 65536])
def test_api_port_is_bounded(port):
    with pytest.raises(ValidationError):
        Config(api={"port": port})


def test_default_port_collides_with_no_other_default_listener():
    cfg = Config(
        nmea_server={"enabled": True},
        gpsd={"enabled": True},
        rigtop={"enabled": True},
        api={"enabled": True},
    )
    assert cfg.api.port == 8747


@pytest.mark.parametrize("name", ["nmea_server", "gpsd", "rigtop"])
def test_api_port_may_not_collide_with_an_enabled_listener(name):
    with pytest.raises(ValidationError, match=name):
        Config(**{name: {"enabled": True, "port": 9000}, "api": {"enabled": True, "port": 9000}})


# ── token file ───────────────────────────────────────────────────────────────


def test_token_is_created_once_and_never_overwritten(tmp_path):
    path = tmp_path / "sub" / "api-token"
    first = load_or_create_token(path)
    assert len(first) >= 16
    assert load_or_create_token(path) == first
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_malformed_token_file_is_refused_not_replaced(tmp_path):
    path = tmp_path / "api-token"
    path.write_text("short\n", encoding="ascii")
    with pytest.raises(ApiTokenError):
        load_or_create_token(path)
    assert path.read_text(encoding="ascii") == "short\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_a_world_readable_token_file_is_refused(tmp_path):
    path = tmp_path / "api-token"
    path.write_text(TOKEN + "\n", encoding="ascii")
    path.chmod(0o644)
    with pytest.raises(ApiTokenError, match="readable by other users"):
        load_or_create_token(path)


def test_an_unusable_token_stops_the_runtime_from_starting(tmp_path):
    bad = tmp_path / "tok"
    bad.write_text("nope\n", encoding="ascii")
    rt = Runtime(_cfg(tmp_path, token_file=str(bad)), source_factory=Factory())
    rt.sinks = []
    with pytest.raises(ApiTokenError):
        rt.start()


# ── auth, host, routing ──────────────────────────────────────────────────────


def test_binds_loopback_and_reports_the_bound_port(rt):
    assert rt.api_server.port != 0
    assert any(f":{rt.api_server.port} (read-only)" in line for line in rt.active_summary())
    assert rt.api_server._httpd.server_address[0] == "127.0.0.1"


@pytest.mark.parametrize("token", [None, "wrong", "t" * 31])
def test_requests_without_the_token_are_401(rt, token):
    status, body, headers = call(rt, token=token)
    assert status == 401 and body["error"]["code"] == "unauthorized"
    assert headers["WWW-Authenticate"] == "Bearer"


def test_a_foreign_host_header_is_403_before_auth(rt):
    status, body, _ = call(rt, host="evil.example", token=None)
    assert status == 403 and body["error"]["code"] == "bad_host"
    status, _, _ = call(rt, host=f"localhost:{rt.api_server.port + 1}")
    assert status == 403


def test_no_cors_headers_are_ever_sent(rt):
    _, _, headers = call(rt)
    assert not [h for h in headers if h.lower().startswith("access-control")]
    assert headers["Cache-Control"] == "no-store"


def test_unknown_paths_404_and_writes_405(rt):
    assert call(rt, path="/v1/nope")[0] == 404
    assert call(rt, path="/v2")[0] == 404
    status, _, headers = call(rt, "PUT", "/v1/messages", body=b"{}")
    assert status == 405 and headers["Allow"] == "GET, POST"
    status, _, headers = call(rt, "POST", "/v1/nodes", body=b"{}")
    assert status == 405 and headers["Allow"] == "GET"
    status, body, _ = call(rt, "POST", "/v1/messages", body=b"{}")  # sending is off by default
    assert status == 403 and body["error"]["code"] == "send_disabled"
    assert call(rt, "PUT", "/v1/nodes")[0] == 405
    assert call(rt, "DELETE", "/v1")[0] == 405
    assert call(rt, "POST", "/v1/events", body=b"{}")[0] == 405


# ── snapshots ────────────────────────────────────────────────────────────────


def test_info_describes_the_instance(rt):
    status, body, _ = call(rt)
    assert status == 200
    assert body["api_version"] == "1" and body["instance_id"] == rt.mesh.events.instance_id
    assert body["local_node"] is None
    assert "nodes" in body["capabilities"] and "send" not in body["capabilities"]


def test_transports_report_a_device_that_is_not_connected(rt):
    (dev,) = call(rt, path="/v1/transports")[1]["transports"]
    assert dev["kind"] == "serial" and dev["connected"] is False and dev["state"] == "idle"
    assert dev["can_send"] is False


def test_connected_then_dropped_link_is_reported(rt):
    assert rt.connect() is None
    (dev,) = call(rt, path="/v1/transports")[1]["transports"]
    assert dev["connected"] is True and dev["state"] == "connected"
    assert call(rt)[1]["local_node"] == f"meshtastic:{LOCAL}"
    rt.factory.last.drop_link()
    (dev,) = call(rt, path="/v1/transports")[1]["transports"]
    assert dev["connected"] is False and dev["state"] == str(ConnectionState.DISCONNECTED)
    nodes = call(rt, path="/v1/nodes")[1]
    assert nodes["live"] is False and all(n["live"] is False for n in nodes["nodes"])


def test_nodes_snapshot_keeps_local_and_remote_positions_apart(rt):
    assert rt.connect() is None
    rt.factory.last.emit_telemetry(DeviceMetrics(node_id=OTHER, battery_level=42, voltage=3.9))
    body = call(rt, path="/v1/nodes")[1]
    by_id = {n["native_id"]: n for n in body["nodes"]}
    assert body["live"] is True
    assert by_id[LOCAL]["is_local"] is True and by_id[LOCAL]["position"]["kind"] == "local"
    assert by_id[OTHER]["is_local"] is False and by_id[OTHER]["position"]["kind"] == "remote"
    assert by_id[OTHER]["telemetry"]["battery_level"] == 42
    assert by_id[OTHER]["id"] == f"meshtastic:{OTHER}"
    status, one, _ = call(rt, path=f"/v1/nodes/meshtastic:{OTHER}")
    assert status == 200 and one["native_id"] == OTHER
    assert call(rt, path="/v1/nodes/meshtastic:!ffffffff")[0] == 404


def test_position_is_only_the_trusted_local_fix(rt):
    assert call(rt, path="/v1/position")[1] == {"fix": None}
    assert rt.connect() is None  # the device's node DB replays the local node's own fix
    fix = call(rt, path="/v1/position")[1]["fix"]
    assert fix["node_id"] == f"meshtastic:{LOCAL}" and fix["lat"] == pytest.approx(59.0)
    src = rt.factory.last
    now = datetime.now(UTC)
    src.emit_position(Position(10.0, 11.0, fix=True, node_id=OTHER, source="mesh", timestamp=now))
    assert call(rt, path="/v1/position")[1]["fix"]["lat"] == pytest.approx(59.0)  # remote ignored
    src.emit_position(Position(58.5, 17.5, fix=True, node_id=LOCAL, source="mesh", timestamp=now))
    assert call(rt, path="/v1/position")[1]["fix"]["lat"] == pytest.approx(58.5)
    src.drop_link()
    assert call(rt, path="/v1/position")[1] == {"fix": None}  # a dead link has no current fix


def test_messages_list_filter_and_fetch(rt):
    assert rt.connect() is None
    src = rt.factory.last
    src.emit_text(TextMessage(from_id=OTHER, to_id=LOCAL, text="hello", msg_id="1"))
    src.emit_text(TextMessage(from_id="!cccccccc", to_id="^all", text="all", msg_id="2"))
    body = call(rt, path="/v1/messages")[1]
    assert [m["text"] for m in body["messages"]] == ["all", "hello"]
    mine = call(rt, path=f"/v1/messages?peer=meshtastic:{OTHER}")[1]["messages"]
    assert [m["text"] for m in mine] == ["hello"] and mine[0]["to"] == f"meshtastic:{LOCAL}"
    msg_id = mine[0]["id"]
    status, one, _ = call(rt, path=f"/v1/messages/{msg_id}")
    assert status == 200 and one["text"] == "hello" and one["direction"] == "in"
    assert call(rt, path="/v1/messages/nope")[0] == 404


@pytest.mark.parametrize(
    "query",
    ["limit=0", "limit=1001", "limit=x", "since=-1", "direction=sideways", "since=" + "9" * 19],
)
def test_bad_query_values_are_422(rt, query):
    status, body, _ = call(rt, path=f"/v1/messages?{query}")
    assert status == 422 and body["error"]["code"] == "invalid_request"


def test_aprs_and_js8call_traffic_never_appears(rt):
    assert rt.connect() is None
    rt.factory.last.emit_node(NodeInfo(node_id="K1ABC", source_type="aprs"))
    rt.factory.last.emit_text(TextMessage(from_id="K1ABC", text="x", source_type="aprs"))
    assert "K1ABC" not in json.dumps(call(rt, path="/v1/nodes")[1])
    assert call(rt, path="/v1/messages")[1] == {"messages": []}


def test_stop_closes_the_port(rt):
    port = rt.api_server.port
    rt.stop()
    with pytest.raises(OSError):
        http.client.HTTPConnection("127.0.0.1", port, timeout=1).request("GET", "/v1")


# ── hardening ────────────────────────────────────────────────────────────────


def _raw(rt, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", rt.api_server.port), timeout=5) as sock:
        sock.sendall(request)
        chunks = []
        try:
            while chunk := sock.recv(4096):
                chunks.append(chunk)
        except ConnectionError:  # a refused connection may be reset instead of closed cleanly
            pass
    return b"".join(chunks)


def test_a_non_ascii_digit_is_422_not_a_crash(rt):
    assert call(rt, path="/v1/messages?limit=%C2%B2")[0] == 422
    assert call(rt, path="/v1/messages?since=%C2%B2")[0] == 422


def test_a_junk_content_length_still_gets_a_reply(rt):
    reply = _raw(
        rt,
        f"GET /v1 HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\n"
        "Content-Length: \u00b2\r\nConnection: close\r\n\r\n".encode(),
    )
    assert reply.startswith(b"HTTP/1.0 200") or reply.startswith(b"HTTP/1.1 200")


def test_non_finite_numbers_from_a_node_are_reported_absent(rt):
    assert rt.connect() is None
    rt.factory.last.emit_node(NodeInfo(node_id=OTHER, snr=math.nan))
    rt.factory.last.emit_telemetry(DeviceMetrics(node_id=OTHER, voltage=math.inf))
    status, body, _ = call(rt, path="/v1/nodes")
    assert status == 200
    other = next(n for n in body["nodes"] if n["native_id"] == OTHER)
    assert other["snr"] is None and other["telemetry"]["voltage"] is None


def test_percent_encoded_ids_resolve(rt):
    assert rt.connect() is None
    assert call(rt, path=f"/v1/nodes/meshtastic%3A%21{OTHER[1:]}")[0] == 200
    assert call(rt, path=f"/v1/nodes/%21{OTHER[1:]}")[0] == 200


def test_open_connections_are_capped_and_freed(tmp_path, monkeypatch):
    monkeypatch.setattr("meshtop.api.server.MAX_CONNECTIONS", 2)
    runtime = Runtime(_cfg(tmp_path), source_factory=Factory())
    runtime.sinks = []
    runtime.start()
    try:
        port = runtime.api_server.port
        idle = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(2)]
        # a third is accepted by the OS but refused by the server: no reply, closed
        assert _raw(runtime, b"GET /v1 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n") == b""
        for s in idle:
            s.close()
        status = 0
        for _ in range(100):  # slots free once the idle handlers see EOF
            try:
                status, _, _ = call(runtime)
            except OSError:  # http.client.RemoteDisconnected: still refused, try again
                status = 0
                time.sleep(0.05)
                continue
            if status == 200:
                break
        assert status == 200  # served again once the idle connections are gone
    finally:
        runtime.stop()


def test_handlers_have_a_read_timeout():
    from meshtop.api.server import REQUEST_TIMEOUT, _Handler

    assert _Handler.timeout == REQUEST_TIMEOUT and 0 < REQUEST_TIMEOUT <= 30


def test_allow_remote_on_a_loopback_bind_still_checks_the_host(tmp_path):
    runtime = Runtime(_cfg(tmp_path, allow_remote=True), source_factory=Factory())
    runtime.sinks = []
    runtime.start()
    try:
        assert call(runtime, host="evil.example")[0] == 403
    finally:
        runtime.stop()
