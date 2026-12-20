"""APRSd messaging adapter: contract, truthful delivery state and safety defaults.

Every test talks to a fake APRSd on loopback (port 0); nothing here touches the network, a radio
or a real APRSd. The fake mirrors APRSd's real shapes: a success body is the bare message object,
an error body is ``{"error": {...}, "message": {...}}``, and a repeated ``client_ref`` answers
``200`` with the stored message.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from meshtop.bridge import DeliveryState, MessageBridge, Origin
from meshtop.config import AprsdConfig, BridgeConfig, Config, is_loopback_http_url
from meshtop.runtime import Runtime
from meshtop.sources.aprsd_api import AprsdError, AprsdSender, client_ref
from meshtop.sources.meshtastic import TextMessage

TOKEN = "s3cr3t-token-value-0123456789"
REF_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")  # APRSd's client_ref pattern


class _V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class FakeAprsd:
    """A loopback HTTP server that records requests and replays a scripted or stateful answer."""

    def __init__(self, ipv6: bool = False) -> None:
        self.requests: list[dict] = []
        self.status: int | None = None  # None: behave like APRSd (201, then 200 on a repeat)
        self.state = "sent"
        self.body: object = None  # overrides the body when set
        self.headers: dict[str, str] = {}
        self.raw: bytes | None = None
        self.delay = 0.0
        self.release = threading.Event()
        self._stored: dict[str, dict] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep pytest output quiet
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(n)
                payload = json.loads(raw_body or b"{}")
                outer.requests.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "host": self.headers.get("Host"),
                        "ctype": self.headers.get("Content-Type"),
                        "length_ok": n == len(raw_body),
                        "json": payload,
                    }
                )
                if outer.delay:
                    outer.release.wait(outer.delay)
                status, body = outer._answer(payload)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in outer.headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

        cls = _V6Server if ipv6 else ThreadingHTTPServer
        self.server = cls(("::1" if ipv6 else "127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.url = f"http://[::1]:{port}" if ipv6 else f"http://127.0.0.1:{port}"
        self.port = port
        self._t = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._t.start()

    def _answer(self, payload: dict) -> tuple[int, bytes]:
        if self.raw is not None:
            return self.status or 201, self.raw
        if self.body is not None:
            return self.status or 201, json.dumps(self.body).encode()
        ref = payload.get("client_ref", "")
        if ref in self._stored:  # APRSd: an idempotent repeat returns the stored message
            return 200, json.dumps(self._stored[ref]).encode()
        msg = {"id": f"01X{len(self.requests)}", "state": self.state, "client_ref": ref}
        self._stored[ref] = msg
        return self.status or 201, json.dumps(msg).encode()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self._t.join(timeout=5)


@pytest.fixture
def aprsd():
    srv = FakeAprsd()
    yield srv
    srv.close()


def _cfg(url: str, tmp_path, route: str = "rf", token: str | None = TOKEN, **kw) -> AprsdConfig:
    tok = tmp_path / "token"
    if token is not None:
        tok.write_bytes((token + "\n").encode("utf-8"))
    return AprsdConfig(
        enabled=True,
        url=url,
        token_file=str(tok),
        route=route,
        acknowledge_public=True,
        **kw,
    )


def _sender(aprsd: FakeAprsd, tmp_path, **kw) -> AprsdSender:
    return AprsdSender(_cfg(aprsd.url, tmp_path, **kw))


DM_ROUTE = {
    "source": "mesh",
    "target": "aprs",
    "from_id": "!a1b2c3d4",
    "to_id": "SM0ABC-7",
    "publish_direct_messages": True,
}
ORIGIN = Origin(network="mesh", id="!a1b2c3d4", message_id="9981", delivery_id=1)


def _error(code: str, msg: str = "nope") -> dict:
    return {"error": {"code": code, "message": msg}, "message": {"id": "01X", "state": "failed"}}


# ── the request ──────────────────────────────────────────────────────────────


def test_send_posts_the_contract_request(aprsd, tmp_path):
    _sender(aprsd, tmp_path).send_forwarded("SM0ABC-7", "hello", ORIGIN)
    (req,) = aprsd.requests
    assert req["path"] == "/v1/messages"
    assert req["auth"] == f"Bearer {TOKEN}"
    assert req["host"] == f"127.0.0.1:{aprsd.port}"  # APRSd rejects any other Host
    assert req["ctype"].startswith("application/json") and req["length_ok"]
    sent = req["json"]
    assert sent["dest"] == "SM0ABC-7" and sent["text"] == "hello"
    assert sent["route"] == "rf"  # from the config, not a default
    assert sent["via"] == ["meshtop"]
    assert sent["origin"] == {"network": "meshtastic", "id": "!a1b2c3d4", "message_id": "9981"}
    assert REF_RE.match(sent["client_ref"])


@pytest.mark.parametrize("route", ["rf", "aprs-is"])
def test_the_configured_route_is_the_one_used(aprsd, tmp_path, route):
    _sender(aprsd, tmp_path, route=route).send_forwarded("SM0ABC", "x", ORIGIN)
    assert aprsd.requests[0]["json"]["route"] == route


def test_a_plain_send_message_has_no_origin_and_a_unique_key(aprsd, tmp_path):
    s = _sender(aprsd, tmp_path)
    s.send_message("SM0ABC", "ok")
    s.send_message("SM0ABC", "ok")  # the same text again is a new message, not a repeat
    first, second = (r["json"] for r in aprsd.requests)
    assert "origin" not in first and "origin" not in second
    assert first["client_ref"] != second["client_ref"] and REF_RE.match(first["client_ref"])


def test_non_ascii_text_reaches_the_server_intact(aprsd, tmp_path):
    _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "hej å ä ö", ORIGIN)
    assert aprsd.requests[0]["json"]["text"] == "hej å ä ö"  # APRSd, not meshtop, decides


def test_client_ref_is_stable_across_retries_and_distinct_otherwise():
    a = client_ref("SM0ABC", "t", ORIGIN)
    assert a == client_ref("SM0ABC", "t", ORIGIN)  # a retry reuses it: idempotent
    assert a != client_ref("SM0XYZ", "t", ORIGIN)  # another destination
    assert a != client_ref("SM0ABC", "t", Origin("mesh", "!a1b2c3d4", "9982", 1))
    assert a != client_ref("SM0ABC", "t2", ORIGIN)  # the same id with other text: another message
    assert REF_RE.match(a)


def test_a_source_without_a_message_id_never_shares_a_key_between_messages():
    base = Origin("mesh", "!a1b2c3d4", "", 1)
    retry = client_ref("SM0ABC", "ok", base, "nonce")
    assert retry == client_ref("SM0ABC", "ok", base, "nonce")  # retries of one delivery match
    other_delivery = Origin("mesh", "!a1b2c3d4", "", 2)
    assert retry != client_ref("SM0ABC", "ok", other_delivery, "nonce")  # same text, new message
    assert retry != client_ref("SM0ABC", "ok", base, "another-process")
    assert REF_RE.match(retry)


# ── truthful outcomes ────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["sent", "acked", "queued_to_tnc"])
def test_201_with_a_sent_or_acked_message_is_success(aprsd, tmp_path, state):
    aprsd.state = state
    remote_id = _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert remote_id.startswith("01X")  # APRSd's id is returned for later ACK matching


def test_a_retry_gets_the_stored_message_back_as_200(aprsd, tmp_path):
    s = _sender(aprsd, tmp_path)
    first = s.send_forwarded("SM0ABC", "x", ORIGIN)
    second = s.send_forwarded("SM0ABC", "x", ORIGIN)  # same client_ref: 200, nothing re-sent
    assert first == second and len(aprsd.requests) == 2


@pytest.mark.parametrize("state", ["rejected", "expired"])
def test_a_200_for_an_already_settled_message_is_a_permanent_error(aprsd, tmp_path, state):
    aprsd.status = 200
    aprsd.body = {"id": "01X", "state": state}
    with pytest.raises(AprsdError, match="already transmitted") as ei:
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert ei.value.permanent and state in str(ei.value)


@pytest.mark.parametrize(
    ("status", "code", "permanent"),
    [
        (409, "route_disabled", False),
        (409, "loop_detected", True),
        (502, "transmit_failed", False),
        (422, "invalid_request", True),
    ],
)
def test_refusals_raise_with_aprsd_code(aprsd, tmp_path, status, code, permanent):
    aprsd.status = status
    aprsd.body = _error(code)
    with pytest.raises(AprsdError) as ei:
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert (ei.value.code, ei.value.status, ei.value.permanent) == (code, status, permanent)
    assert isinstance(ei.value, ConnectionError)  # the bridge records FAILED, never SENT


def test_rate_limit_reports_retry_after(aprsd, tmp_path):
    aprsd.status = 429
    aprsd.headers = {"Retry-After": "12"}
    aprsd.body = _error("rate_limited", "slow down")
    with pytest.raises(AprsdError, match="retry after 12s"):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


def test_aprsd_supplied_text_cannot_forge_log_lines(aprsd, tmp_path):
    aprsd.status = 409
    aprsd.headers = {"Retry-After": "1\r\nX-Evil: 1"}
    aprsd.body = {
        "error": {"code": "bad code\n", "message": "line1\nFAKE LOG LINE\x1b[31m" + "x" * 500}
    }
    with pytest.raises(AprsdError) as ei:
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    text = str(ei.value)
    assert "\n" not in text and "\x1b" not in text and "\r" not in text
    assert len(text) < 320 and ei.value.code == ""  # a malformed code is dropped, not echoed


@pytest.mark.parametrize("state", ["failed", "rejected", "expired"])
def test_a_2xx_whose_message_is_finally_failed_is_not_success(aprsd, tmp_path, state):
    aprsd.body = {"id": "01X", "state": state}
    with pytest.raises(AprsdError, match="state"):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


@pytest.mark.parametrize("state", ["weird", "", None, ["x"]])
def test_a_2xx_with_a_state_this_client_does_not_know_is_accepted_not_failed(
    aprsd, tmp_path, state
):
    aprsd.body = {"id": "01X", "state": state}
    ref = _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert ref == "01X" and ref.state in ("weird", "unknown")  # never promoted to sent or acked


@pytest.mark.parametrize("state", ["sent", "acked", "queued_to_tnc"])
def test_the_sender_reports_the_state_aprsd_gave_with_the_id(aprsd, tmp_path, state):
    aprsd.state = state
    ref = _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert ref.state == state


@pytest.mark.parametrize("body", [{"state": "sent"}, {"id": "bad id!", "state": "sent"}])
def test_a_2xx_without_a_usable_message_id_is_not_success(aprsd, tmp_path, body):
    aprsd.body = body
    with pytest.raises(AprsdError):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


def test_the_old_wrapped_success_shape_is_not_accepted(aprsd, tmp_path):
    """APRSd answers a success with the bare message; a {'message': ...} wrapper is an error."""
    aprsd.body = {"message": {"id": "01X", "state": "sent"}}
    with pytest.raises(AprsdError):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b'{"state": 5}'])
def test_a_2xx_without_a_message_is_not_success(aprsd, tmp_path, raw):
    aprsd.raw = raw
    with pytest.raises(AprsdError):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


def test_oversized_response_is_refused(aprsd, tmp_path):
    aprsd.raw = b" " * (70 * 1024)
    with pytest.raises(AprsdError, match="too large"):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


def test_unreachable_aprsd_raises_connection_error(tmp_path):
    srv = FakeAprsd()
    url = srv.url
    srv.close()  # nothing listens on this port any more
    with pytest.raises(AprsdError, match="APRSd at 127.0.0.1|cannot reach APRSd"):
        AprsdSender(_cfg(url, tmp_path, timeout=0.5)).send_forwarded("SM0ABC", "x", ORIGIN)


def test_a_hung_aprsd_is_cut_off_at_the_deadline(aprsd, tmp_path):
    aprsd.delay = 10  # the handler waits until close() releases it
    sender = _sender(aprsd, tmp_path, timeout=0.3)
    start = time.monotonic()
    with pytest.raises(AprsdError, match="did not answer within"):
        sender.send_forwarded("SM0ABC", "x", ORIGIN)
    assert time.monotonic() - start < 3


def test_a_trickling_response_cannot_outlive_the_deadline(tmp_path):
    """Each byte arrives inside the per-operation timeout; only a total deadline stops it."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def trickle():
        conn, _ = srv.accept()
        conn.recv(65536)
        try:
            for ch in b"HTTP/1.1 201 Created\r\nContent-Length: 999\r\n\r\n" + b"x" * 999:
                if stop.is_set():
                    break
                conn.sendall(bytes([ch]))
                time.sleep(0.1)
        except OSError:
            pass
        finally:
            conn.close()

    t = threading.Thread(target=trickle, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{srv.getsockname()[1]}"
    sender = AprsdSender(_cfg(url, tmp_path, timeout=0.5))
    start = time.monotonic()
    try:
        with pytest.raises(AprsdError):
            sender.send_forwarded("SM0ABC", "x", ORIGIN)
        assert time.monotonic() - start < 3  # unbounded without a total deadline (~100 s)
    finally:
        stop.set()
        srv.close()
        t.join(timeout=5)


@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 on this host")
def test_an_ipv6_loopback_url_works_end_to_end(tmp_path):
    try:
        srv = FakeAprsd(ipv6=True)
    except OSError:
        pytest.skip("cannot bind ::1")
    try:
        AprsdSender(_cfg(srv.url, tmp_path)).send_forwarded("SM0ABC", "x", ORIGIN)
        assert srv.requests[0]["host"] == f"[::1]:{srv.port}"
    finally:
        srv.close()


# ── the token ────────────────────────────────────────────────────────────────


def test_missing_token_file_fails_without_sending(aprsd, tmp_path):
    sender = AprsdSender(_cfg(aprsd.url, tmp_path, token=None))
    with pytest.raises(AprsdError, match="token file"):
        sender.send_forwarded("SM0ABC", "x", ORIGIN)
    assert aprsd.requests == []


@pytest.mark.parametrize("token", ["", "short", "has space in it 12345", "bad\r\nX-Evil: 1 12345"])
def test_malformed_token_is_refused_without_sending(aprsd, tmp_path, token):
    sender = AprsdSender(_cfg(aprsd.url, tmp_path, token=token))
    with pytest.raises(AprsdError, match="valid token"):
        sender.send_forwarded("SM0ABC", "x", ORIGIN)
    assert aprsd.requests == []


def test_a_token_file_with_crlf_endings_is_read_as_the_bare_token(aprsd, tmp_path):
    (tmp_path / "token").write_bytes(TOKEN.encode() + b"\r\n")
    AprsdSender(
        AprsdConfig(
            enabled=True,
            url=aprsd.url,
            token_file=str(tmp_path / "token"),
            route="rf",
            acknowledge_public=True,
        )
    ).send_forwarded("SM0ABC", "x", ORIGIN)
    assert aprsd.requests[0]["auth"] == f"Bearer {TOKEN}"


def test_token_never_reaches_the_logs_or_the_error(aprsd, tmp_path):
    from loguru import logger

    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level="DEBUG")
    try:
        sender = _sender(aprsd, tmp_path)
        sender.send_forwarded("SM0ABC", "hello world", ORIGIN)
        aprsd.status = 409
        aprsd.body = _error("route_disabled", "off")
        with pytest.raises(AprsdError) as ei:
            sender.send_forwarded("SM0ABC", "again", ORIGIN)
    finally:
        logger.remove(sink)
    assert TOKEN not in "".join(seen) and TOKEN not in str(ei.value)
    assert "hello world" not in "".join(seen)  # message text is not logged at INFO


def test_token_is_reread_for_each_request(aprsd, tmp_path):
    sender = AprsdSender(_cfg(aprsd.url, tmp_path))
    sender.send_forwarded("SM0ABC", "a", ORIGIN)
    new = "rotated-token-value-9876543210"
    (tmp_path / "token").write_text(new, encoding="utf-8")
    sender.send_forwarded("SM0ABC", "b", ORIGIN)
    assert [r["auth"] for r in aprsd.requests] == [f"Bearer {TOKEN}", f"Bearer {new}"]


# ── transport safety ─────────────────────────────────────────────────────────


def test_environment_proxy_is_never_used(aprsd, tmp_path, monkeypatch):
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:1")  # a dead proxy would break a proxied send
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert len(aprsd.requests) == 1


def test_redirects_are_not_followed(aprsd, tmp_path):
    target = FakeAprsd()  # a second loopback server stands in for "somewhere else"
    try:
        aprsd.status = 307
        aprsd.headers = {"Location": f"{target.url}/v1/messages"}
        aprsd.body = {}
        with pytest.raises(AprsdError, match="307"):
            _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
        assert len(aprsd.requests) == 1 and target.requests == []  # the token went nowhere else
    finally:
        target.close()


# ── configuration ────────────────────────────────────────────────────────────


def test_default_config_has_aprsd_disabled_and_inert():
    cfg = Config()
    assert cfg.aprsd.enabled is False and cfg.aprsd.route is None
    assert cfg.aprsd.acknowledge_public is False


def test_enabled_requires_an_explicit_route():
    with pytest.raises(ValidationError, match="route is required"):
        AprsdConfig(enabled=True, token_file="t", acknowledge_public=True)


def test_route_has_no_fallback_value():
    with pytest.raises(ValidationError):
        AprsdConfig(enabled=True, token_file="t", route="auto", acknowledge_public=True)


def test_enabled_requires_a_token_file():
    with pytest.raises(ValidationError, match="token_file"):
        AprsdConfig(enabled=True, route="rf", acknowledge_public=True)


def test_enabled_requires_the_public_acknowledgement():
    with pytest.raises(ValidationError, match="acknowledge_public"):
        AprsdConfig(enabled=True, token_file="t", route="rf")


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:8745",
        "http://192.168.1.5:8745",
        "http://example.com:8745",
        "http://localhost:8745",  # a name: the OS resolver, not meshtop, would pick the host
        "https://127.0.0.1:8745",
        "http://user:pw@127.0.0.1:8745",
        "http://127.0.0.1.evil.example:8745",
        "http://127.0.0.1:notaport",
        "http://127.0.0.1:8745/some/path",
        "http://127.0.0.1:8745?x=1",
        "ftp://127.0.0.1",
        "",
    ],
)
def test_non_loopback_ip_or_non_http_urls_are_rejected(url):
    assert not is_loopback_http_url(url)
    with pytest.raises(ValidationError, match="loopback"):
        AprsdConfig(enabled=True, url=url, token_file="t", route="rf", acknowledge_public=True)


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8745", "http://127.0.0.1:8745/", "http://[::1]:8745"]
)
def test_loopback_ip_urls_are_accepted(url):
    assert is_loopback_http_url(url)
    cfg = AprsdConfig(enabled=True, url=url, token_file="t", route="rf", acknowledge_public=True)
    assert cfg.port == 8745 and cfg.host in ("127.0.0.1", "::1")


def test_a_disabled_aprsd_is_not_validated():
    assert AprsdConfig(enabled=False, url="http://example.com", route=None).enabled is False


def test_aprsd_and_tnc_are_mutually_exclusive():
    with pytest.raises(ValidationError, match="cannot both be enabled"):
        Config(
            aprsd={
                "enabled": True,
                "token_file": "t",
                "route": "rf",
                "acknowledge_public": True,
            },
            tnc={"enabled": True},
        )


def test_sender_refuses_a_disabled_config():
    with pytest.raises(ValueError, match="enabled"):
        AprsdSender(AprsdConfig())


def test_saved_default_config_round_trips_with_the_unset_route(tmp_path):
    """route defaults to None (no fallback); the TOML writer cannot store None."""
    from meshtop.config import load_config, save_config

    path = tmp_path / "meshtop.toml"
    save_config(Config(), path)
    again = load_config(path)
    assert again.aprsd.enabled is False and again.aprsd.route is None


# ── through the bridge and the runtime ───────────────────────────────────────


def _mesh_msg(text="hi", msg_id="77") -> TextMessage:
    return TextMessage(
        from_id="!a1b2c3d4",
        to_id="!00000001",
        text=text,
        source_type="mesh",
        msg_id=msg_id,
        timestamp=0.0,
    )


def _bridge(aprsd: FakeAprsd, tmp_path, max_attempts=3):
    cfg = BridgeConfig(
        routes=[DM_ROUTE],
        gateway={"mesh_to_aprs": True},
        max_attempts=max_attempts,
    )
    return MessageBridge(
        cfg, {"aprs": _sender(aprsd, tmp_path)}, local_ids=lambda: {"mesh": {"!00000001"}}
    )


def test_bridge_forwards_through_aprsd_and_records_sent(aprsd, tmp_path):
    (d,) = _bridge(aprsd, tmp_path).route(_mesh_msg("hello"))
    assert d.state.value == "sent" and d.remote_id.startswith("01X")
    (req,) = aprsd.requests
    assert req["json"]["dest"] == "SM0ABC-7"
    assert req["json"]["text"] == "[gw] !a1b2c3d4: hello"
    assert req["json"]["origin"]["message_id"] == "77"


def test_bridge_records_failed_when_aprsd_refuses(aprsd, tmp_path):
    aprsd.status = 409
    aprsd.body = _error("route_disabled", "off")
    (d,) = _bridge(aprsd, tmp_path).route(_mesh_msg())
    assert d.state.value == "failed" and "route_disabled" in d.error and d.remote_id == ""


def test_a_bridge_retry_reuses_the_client_ref(aprsd, tmp_path):
    aprsd.status = 502
    aprsd.body = _error("transmit_failed", "x")
    bridge = _bridge(aprsd, tmp_path)
    (d,) = bridge.route(_mesh_msg())
    assert d.state.value == "failed"
    aprsd.status = None
    aprsd.body = None
    bridge.retry_failed()
    assert d.state.value == "sent" and d.attempts == 2
    first, second = aprsd.requests
    assert first["json"]["client_ref"] == second["json"]["client_ref"]


def test_a_permanent_refusal_is_not_retried(aprsd, tmp_path):
    aprsd.status = 422
    aprsd.body = _error("invalid_request", "bad request")
    bridge = _bridge(aprsd, tmp_path)
    (d,) = bridge.route(_mesh_msg("hello"))
    assert d.state.value == "failed" and d.attempts == 3  # exhausted at once
    assert bridge.retry_failed() == [] and len(aprsd.requests) == 1


@pytest.mark.parametrize(
    "text",
    ["hej å", "a{b", "a|b", "a~b", "line\nbreak", "tab\there", "x" * 60],
    ids=["non-ascii", "brace", "pipe", "tilde", "newline", "tab", "too-long"],
)
def test_text_aprs_cannot_carry_fails_permanently_without_a_request(aprsd, tmp_path, text):
    bridge = _bridge(aprsd, tmp_path)
    (d,) = bridge.route(_mesh_msg(text))
    assert d.state.value == "failed" and d.attempts == 3  # not retryable: the text cannot change
    assert bridge.retry_failed() == [] and aprsd.requests == []  # APRSd was never asked


def test_two_id_less_messages_with_the_same_text_are_both_sent(aprsd, tmp_path):
    bridge = _bridge(aprsd, tmp_path)
    for n in range(2):  # a different sender-side message each time, no protocol id
        msg = _mesh_msg("ok", msg_id="")
        msg.timestamp = float(n)
        bridge._seen.clear()
        bridge._echo.clear()  # the bridge's own 60 s dedup is not under test here
        bridge.route(msg)
    refs = {r["json"]["client_ref"] for r in aprsd.requests}
    assert len(aprsd.requests) == 2 and len(refs) == 2  # APRSd would otherwise drop the second


def test_no_aprsd_route_means_no_request(aprsd, tmp_path):
    bridge = MessageBridge(
        BridgeConfig(),
        {"aprs": _sender(aprsd, tmp_path)},
        local_ids=lambda: {"mesh": {"!00000001"}},
    )
    assert bridge.route(_mesh_msg()) == []
    assert aprsd.requests == []


def test_runtime_with_aprsd_sends_nothing_at_construction_or_start(aprsd, tmp_path):
    cfg = Config(aprsd=_cfg(aprsd.url, tmp_path).model_dump())
    rt = Runtime(cfg)
    try:
        assert isinstance(rt.aprsd_sender, AprsdSender) and rt.tnc_src is None
        assert any("APRSd messaging" in line for line in rt.active_summary())
        rt.start()
    finally:
        rt.stop()
    assert aprsd.requests == []  # opt-in means no transmission at startup


def test_runtime_without_aprsd_has_no_sender():
    assert Runtime(Config()).aprsd_sender is None


def test_a_queued_to_tnc_message_is_accepted_but_only_sent_never_acked(aprsd, tmp_path):
    """An RF send APRSd wrote to the KISS TNC is accepted-pending: not failed, not retried, and
    not reported delivered. Only APRSd's later ``acked`` makes the delivery ACKED."""
    aprsd.state = "queued_to_tnc"
    bridge = _bridge(aprsd, tmp_path)
    (d,) = bridge.route(_mesh_msg("hello"))
    assert d.state.value == "accepted" and d.remote_state == "queued_to_tnc"
    assert d.attempts == 1 and d.remote_id.startswith("01X")
    assert d.label == "accepted (queued_to_tnc)"  # never "sent", never "acked"
    assert bridge.retry_failed() == [] and len(aprsd.requests) == 1  # nothing is sent twice
    for not_final in (DeliveryState.QUEUED, DeliveryState.SENT, DeliveryState.ACCEPTED):
        assert bridge.settle_remote("aprs", d.remote_id, not_final) is False
        assert d.state.value == "accepted"
    assert bridge.settle_remote("aprs", d.remote_id, DeliveryState.ACKED) is True
    assert d.state.value == "acked"


def test_a_bridge_delivery_whose_record_aprsd_already_acked_is_acked_at_once(aprsd, tmp_path):
    aprsd.state = "acked"
    shown: list[str] = []
    bridge = _bridge(aprsd, tmp_path)
    bridge._on_delivery = lambda d: shown.append(d.label)
    (d,) = bridge.route(_mesh_msg("hello"))
    assert d.state.value == "acked" and shown == ["queued", "acked"]


def test_a_timed_out_send_then_an_idempotent_retry_finds_the_acked_record(aprsd, tmp_path):
    """APRSd stored and ACKed the message but the answer was lost: the retry (same client_ref)
    gets ``200`` with the stored, already acked record and the delivery ends ACKED."""
    aprsd.state = "acked"
    aprsd.delay = 30  # the first handler holds its answer until released
    bridge = MessageBridge(
        BridgeConfig(routes=[DM_ROUTE], gateway={"mesh_to_aprs": True}),
        {"aprs": _sender(aprsd, tmp_path, timeout=0.3)},
        local_ids=lambda: {"mesh": {"!00000001"}},
    )
    (d,) = bridge.route(_mesh_msg("hello"))
    assert d.state.value == "failed" and "did not answer" in d.error
    aprsd.delay = 0
    aprsd.release.set()  # the first request now completes server-side: the message is stored
    deadline = time.monotonic() + 5
    while not aprsd._stored and time.monotonic() < deadline:
        time.sleep(0.01)
    assert bridge.retry_failed() == [d]
    assert d.state.value == "acked" and d.attempts == 2
    first, second = aprsd.requests
    assert first["json"]["client_ref"] == second["json"]["client_ref"]


def test_a_repeat_of_a_queued_to_tnc_message_is_accepted_as_200(aprsd, tmp_path):
    aprsd.state = "queued_to_tnc"
    s = _sender(aprsd, tmp_path)
    first = s.send_forwarded("SM0ABC", "x", ORIGIN)
    assert s.send_forwarded("SM0ABC", "x", ORIGIN) == first
