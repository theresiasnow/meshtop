"""POST /v1/messages: opt-in, explicit destination, idempotent, rate limited, no hidden routes."""

import http.client
import json
import os
import time

import pytest
from pydantic import ValidationError

from meshtop.config import Config
from meshtop.runtime import Runtime
from tests.mesh_fakes import LOCAL, OTHER, Factory

TOKEN = "t" * 32
LOCAL_NUM = 0xAAAAAAAA
OTHER_NUM = 0xBBBBBBBB


def _cfg(tmp_path, **api) -> Config:
    tok = tmp_path / "token"
    tok.write_text(TOKEN + "\n", encoding="ascii")
    if os.name != "nt":
        tok.chmod(0o600)
    return Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server={"enabled": False},
        gpsd={"enabled": False},
        api={"enabled": True, "port": 0, "token_file": str(tok), "allow_send": True, **api},
    )


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.0)


def make_runtime(tmp_path, *, connect=True, **api):
    factory = Factory()
    rt = Runtime(_cfg(tmp_path, **api), source_factory=factory)
    rt.sinks = []
    rt.factory = factory
    rt.start()
    if connect:
        assert rt.connect() is None
        rt.iface_ = factory.last._iface
    return rt


@pytest.fixture
def rt(tmp_path):
    runtime = make_runtime(tmp_path)
    yield runtime
    runtime.stop()


def post(rt, payload, *, token=TOKEN, ctype="application/json", raw=None, path="/v1/messages"):
    conn = http.client.HTTPConnection("127.0.0.1", rt.api_server.port, timeout=5)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if ctype:
        headers["Content-Type"] = ctype
    body = raw if raw is not None else json.dumps(payload).encode()
    conn.request("POST", path, body=body, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    out = (resp.status, json.loads(data) if data else None, dict(resp.getheaders()))
    conn.close()
    return out


def get(rt, path):
    conn = http.client.HTTPConnection("127.0.0.1", rt.api_server.port, timeout=5)
    conn.request("GET", path, headers={"Authorization": f"Bearer {TOKEN}"})
    resp = conn.getresponse()
    out = (resp.status, json.loads(resp.read()))
    conn.close()
    return out


GOOD = {"dest": OTHER, "text": "hello"}


# ── opt-in ───────────────────────────────────────────────────────────────────


def test_sending_is_off_by_default(tmp_path):
    cfg = Config(api={"enabled": True})
    assert cfg.api.allow_send is False
    rt = make_runtime(tmp_path, allow_send=False)
    try:
        status, body, _ = post(rt, GOOD)
        assert status == 403 and body["error"]["code"] == "send_disabled"
        assert rt.iface_.sent == []
        assert "send" not in get(rt, "/v1")[1]["capabilities"]
        (dev,) = get(rt, "/v1/transports")[1]["transports"]
        assert dev["can_send"] is False
    finally:
        rt.stop()


def test_enabled_send_is_advertised_and_summarised(rt):
    assert "send" in get(rt, "/v1")[1]["capabilities"]
    (dev,) = get(rt, "/v1/transports")[1]["transports"]
    assert dev["can_send"] is True
    assert any("send enabled" in line for line in rt.active_summary())


@pytest.mark.parametrize(
    "key,value", [("send_per_min", 0), ("send_per_min", 31), ("ack_timeout", 1.0)]
)
def test_send_limits_are_bounded(key, value):
    with pytest.raises(ValidationError):
        Config(api={key: value})


def test_auth_comes_before_everything(rt):
    assert post(rt, GOOD, token=None)[0] == 401
    assert post(rt, GOOD, token="wrong")[0] == 401
    assert rt.iface_.sent == []


# ── a successful send ────────────────────────────────────────────────────────


def test_a_send_goes_to_exactly_the_named_node_and_is_recorded(rt):
    status, msg, _ = post(rt, {**GOOD, "channel_index": 2})
    assert status == 201
    assert msg["state"] == "queued_to_radio" and msg["direction"] == "out"
    assert msg["peer"] == f"meshtastic:{OTHER}" and msg["channel_index"] == 2
    (sent,) = rt.iface_.sent
    assert sent.dest == OTHER and sent.data == b"hello" and sent.channelIndex == 2
    assert get(rt, f"/v1/messages/{msg['id']}")[1]["text"] == "hello"
    assert [m["id"] for m in get(rt, "/v1/messages?direction=out")[1]["messages"]] == [msg["id"]]


def test_the_prefixed_destination_form_is_accepted(rt):
    assert post(rt, {"dest": f"meshtastic:{OTHER}", "text": "x"})[0] == 201
    assert rt.iface_.sent[0].dest == OTHER


def test_channel_defaults_to_zero(rt):
    post(rt, GOOD)
    assert rt.iface_.sent[0].channelIndex == 0


def test_delivery_state_follows_the_acknowledgement(rt):
    _, msg, _ = post(rt, GOOD)
    rt.iface_.respond(rt.iface_.sent[0].id, frm=LOCAL_NUM)
    assert get(rt, f"/v1/messages/{msg['id']}")[1]["state"] == "relayed"
    rt.iface_.respond(rt.iface_.sent[0].id, frm=OTHER_NUM)
    assert get(rt, f"/v1/messages/{msg['id']}")[1]["state"] == "acked"


def test_the_configured_ack_timeout_is_used(tmp_path):
    rt = make_runtime(tmp_path, ack_timeout=10.0)
    try:
        _, msg, _ = post(rt, GOOD)
        timer = rt._ack_timers[msg["id"]]
        assert timer.interval == 10.0
    finally:
        rt.stop()


# ── no broadcast, no default route, no hidden forwarding ─────────────────────


@pytest.mark.parametrize(
    "dest",
    [
        "^all",
        "!ffffffff",
        LOCAL,
        "Bob",
        "",
        "!bbbbbbbb\n",
        "meshtastic:^all",
        "aprs:K1ABC",
        "K1ABC",
    ],
)
def test_only_one_explicit_other_node_is_accepted(rt, dest):
    status, body, _ = post(rt, {"dest": dest, "text": "x"})
    assert status == 422 and body["error"]["code"] == "invalid_request"
    assert rt.iface_.sent == []


def test_a_missing_destination_is_not_defaulted(rt):
    assert post(rt, {"text": "x"})[0] == 422
    assert rt.iface_.sent == []


@pytest.mark.parametrize(
    "payload",
    [
        {"dest": OTHER},
        {"dest": OTHER, "text": 5},
        {"dest": 5, "text": "x"},
        {**GOOD, "channel_index": 8},
        {**GOOD, "channel_index": -1},
        {**GOOD, "channel_index": True},
        {**GOOD, "channel_index": "1"},
        {**GOOD, "client_ref": ""},
        {**GOOD, "client_ref": "x" * 65},
        {**GOOD, "client_ref": "a b"},
        {**GOOD, "via": "meshtop"},
        {**GOOD, "via": [1]},
        {**GOOD, "route": "rf"},
        {**GOOD, "broadcast": True},
        {"dest": OTHER, "text": ""},
        {"dest": OTHER, "text": "x" * 201},
    ],
)
def test_bad_requests_are_422_and_send_nothing(rt, payload):
    status, body, _ = post(rt, payload)
    assert status == 422 and body["error"]["code"] in ("invalid_request", "loop_detected")
    assert rt.iface_.sent == []


def test_a_message_that_already_passed_through_meshtop_is_a_loop(rt):
    status, body, _ = post(rt, {**GOOD, "via": ["aprsd", "meshtop"]})
    assert status == 422 and body["error"]["code"] == "loop_detected"
    assert rt.iface_.sent == []


def test_event_replay_never_sends(rt):
    post(rt, GOOD)
    before = len(rt.iface_.sent)
    assert rt.mesh.events.replay(rt.mesh.events.latest_id - 1) is not None
    assert len(rt.iface_.sent) == before


# ── body handling ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw", [b"", b"not json", b"[1]", b'"x"', b"null", b'{"dest": NaN}', b'{"a":' * 5000]
)
def test_malformed_bodies_are_400_or_413(rt, raw):
    status, body, _ = post(rt, None, raw=raw)
    assert status in (400, 413) and rt.iface_.sent == []


def test_a_wrong_content_type_is_415(rt):
    assert post(rt, GOOD, ctype="text/plain")[0] == 415
    assert post(rt, GOOD, ctype=None)[0] == 415
    assert rt.iface_.sent == []


def test_an_oversized_body_is_413(rt):
    status, body, _ = post(rt, None, raw=b'{"text":"' + b"x" * 5000 + b'"}')
    assert status == 413 and body["error"]["code"] == "payload_too_large"


# ── the link ─────────────────────────────────────────────────────────────────


def test_a_down_link_is_409_and_opens_no_connection(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("meshtop.mesh_sender._fallback_iface", lambda *a: opened.append(a))
    rt = make_runtime(tmp_path, connect=False)
    try:
        status, body, _ = post(rt, GOOD)
        assert status == 409 and body["error"]["code"] == "transport_unavailable"
        assert opened == [] and get(rt, "/v1/messages")[1] == {"messages": []}
    finally:
        rt.stop()


def test_a_failed_transmit_is_502_with_the_failed_record(rt):
    rt.iface_.fail_with = OSError("device gone")
    status, body, _ = post(rt, GOOD)
    assert status == 502 and body["error"]["code"] == "transmit_failed"
    assert body["message"]["state"] == "failed"
    assert get(rt, f"/v1/messages/{body['message']['id']}")[1]["state"] == "failed"


# ── idempotency and rate limit ───────────────────────────────────────────────


def test_a_repeated_client_ref_sends_once(rt):
    first = post(rt, {**GOOD, "client_ref": "job-1"})
    again = post(rt, {**GOOD, "client_ref": "job-1"})
    assert first[0] == 201 and again[0] == 200
    assert again[1]["id"] == first[1]["id"] and len(rt.iface_.sent) == 1


def test_a_client_ref_reused_for_a_different_message_is_a_conflict(rt):
    post(rt, {**GOOD, "client_ref": "job-1"})
    status, body, _ = post(rt, {**GOOD, "text": "other", "client_ref": "job-1"})
    assert status == 409 and body["error"]["code"] == "client_ref_conflict"
    assert len(rt.iface_.sent) == 1


def test_a_refused_send_does_not_burn_its_client_ref(rt):
    bad = post(rt, {"dest": "^all", "text": "x", "client_ref": "job-2"})
    ok = post(rt, {**GOOD, "client_ref": "job-2"})
    assert bad[0] == 422 and ok[0] == 201


def test_the_send_rate_is_limited_and_idempotent_repeats_are_free(tmp_path):
    rt = make_runtime(tmp_path, send_per_min=2)
    try:
        assert post(rt, {**GOOD, "client_ref": "a"})[0] == 201
        assert post(rt, {**GOOD, "text": "2"})[0] == 201
        assert post(rt, {**GOOD, "client_ref": "a"})[0] == 200  # a repeat costs nothing
        status, body, headers = post(rt, {**GOOD, "text": "3"})
        assert status == 429 and body["error"]["code"] == "rate_limited"
        assert 1 <= int(headers["Retry-After"]) <= 60
        assert len(rt.iface_.sent) == 2
    finally:
        rt.stop()


def test_refused_requests_do_not_use_the_rate_budget(tmp_path):
    rt = make_runtime(tmp_path, send_per_min=1)
    try:
        for _ in range(3):
            assert post(rt, {"dest": "^all", "text": "x"})[0] == 422
        assert post(rt, GOOD)[0] == 201
    finally:
        rt.stop()


def test_concurrent_identical_requests_send_once(rt):
    import threading

    results = []

    def go():
        results.append(post(rt, {**GOOD, "client_ref": "race"})[0])

    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert sorted(results) == [200] * 5 + [201] and len(rt.iface_.sent) == 1


# ── hardening after review ───────────────────────────────────────────────────


def test_the_unset_node_number_is_not_a_destination(rt):
    status, body, _ = post(rt, {"dest": "!00000000", "text": "x"})
    assert status == 422 and rt.iface_.sent == []


def test_the_own_node_guard_ignores_case_and_fails_closed_when_unknown(rt):
    rt.mesh.on_local_node_id(LOCAL.upper().replace("!", "!"))  # an id stored in any case
    assert post(rt, {"dest": LOCAL, "text": "x"})[0] == 422
    rt.mesh.on_local_node_id("")  # identity not known: cannot tell "not ourselves"
    status, body, _ = post(rt, GOOD)
    assert status == 409 and body["error"]["code"] == "transport_unavailable"
    assert rt.iface_.sent == []


def test_a_transmit_failure_does_not_leak_the_cause(rt):
    rt.iface_.fail_with = OSError("could not open COM7 at 192.168.1.50:4403 errno 13")
    status, body, _ = post(rt, GOOD)
    assert status == 502
    blob = json.dumps(body)
    assert "COM7" not in blob and "192.168" not in blob and "errno" not in blob


def test_a_lone_surrogate_is_422_not_a_crash(rt):
    raw = b'{"dest": "' + OTHER.encode() + b'", "text": "\\ud800"}'
    status, body, _ = post(rt, None, raw=raw)
    assert status == 422 and body["error"]["code"] == "invalid_request"
    assert rt.iface_.sent == []


def test_the_loop_check_ignores_case(rt):
    assert post(rt, {**GOOD, "via": ["MeshTop"]})[1]["error"]["code"] == "loop_detected"


def test_a_stuck_send_does_not_stall_every_later_request(rt, monkeypatch):
    monkeypatch.setattr("meshtop.api.server.SEND_WAIT", 0.2)
    assert rt.api_server._send_gate.acquire(timeout=1)  # an earlier send that never returns
    try:
        status, body, _ = post(rt, GOOD)
        assert status == 503 and body["error"]["code"] == "busy"
        assert get(rt, "/v1")[0] == 200  # reads are unaffected
    finally:
        rt.api_server._send_gate.release()
    assert post(rt, GOOD)[0] == 201


def test_a_slow_body_is_cut_off_at_a_deadline(rt, monkeypatch):
    import socket

    monkeypatch.setattr("meshtop.api.server.REQUEST_TIMEOUT", 0.6)
    with socket.create_connection(("127.0.0.1", rt.api_server.port), timeout=5) as sock:
        head = (
            "POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Authorization: Bearer {TOKEN}\r\nContent-Type: application/json\r\n"
            "Content-Length: 100\r\n\r\n"
        )
        sock.sendall(head.encode() + b" ")  # one byte of a promised hundred, then silence
        started = time.monotonic()
        time.sleep(1.2)  # well past the 0.6 s deadline: the server must have answered by now
        sock.settimeout(2)
        reply = sock.recv(4096)
    assert time.monotonic() - started < 5
    assert reply.split(b" ", 2)[1] == b"400" and rt.iface_.sent == []


def test_an_oversized_body_still_gets_its_413(rt):
    for _ in range(5):  # the refusal must survive the connection being closed on unread data
        status, body, _ = post(rt, None, raw=b'{"text":"' + b"x" * 40000 + b'"}')
        assert status == 413 and body["error"]["code"] == "payload_too_large"
