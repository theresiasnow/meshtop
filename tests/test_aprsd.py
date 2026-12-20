"""APRSd messaging adapter: contract, truthful delivery state and safety defaults.

Every test talks to a fake APRSd on 127.0.0.1 (port 0); nothing here touches the network,
a radio or a real APRSd.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from meshtop.aprsd import AprsdError, AprsdSender, client_ref
from meshtop.bridge import MessageBridge, Origin
from meshtop.config import AprsdConfig, BridgeConfig, Config, is_loopback_http_url
from meshtop.runtime import Runtime
from meshtop.sources.meshtastic import TextMessage

TOKEN = "s3cr3t-token-value-0123456789"


class FakeAprsd:
    """A loopback HTTP server that records requests and replays a scripted answer."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.status = 201
        self.body: object = None  # None -> a default sent message
        self.headers: dict[str, str] = {}
        self.raw: bytes | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep pytest output quiet
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n) or b"{}")
                outer.requests.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "host": self.headers.get("Host"),
                        "json": payload,
                    }
                )
                body = outer.raw
                if body is None:
                    obj = outer.body
                    if obj is None:
                        obj = {"message": {"id": "01X", "state": "sent"}}
                    body = json.dumps(obj).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in outer.headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._t = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._t.start()

    def close(self) -> None:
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
        tok.write_text(token + "\n", encoding="utf-8")
    return AprsdConfig(enabled=True, url=url, token_file=str(tok), route=route, **kw)


def _sender(aprsd: FakeAprsd, tmp_path, **kw) -> AprsdSender:
    return AprsdSender(_cfg(aprsd.url, tmp_path, **kw))


ORIGIN = Origin(network="mesh", id="!a1b2c3d4", message_id="9981")


# ── the request ──────────────────────────────────────────────────────────────


def test_send_posts_the_contract_request(aprsd, tmp_path):
    _sender(aprsd, tmp_path).send_forwarded("SM0ABC-7", "hello", ORIGIN)
    (req,) = aprsd.requests
    assert req["path"] == "/v1/messages"
    assert req["auth"] == f"Bearer {TOKEN}"
    sent = req["json"]
    assert sent["dest"] == "SM0ABC-7" and sent["text"] == "hello"
    assert sent["route"] == "rf"  # from the config, not a default
    assert sent["via"] == ["meshtop"]
    assert sent["origin"] == {"network": "meshtastic", "id": "!a1b2c3d4", "message_id": "9981"}
    assert 1 <= len(sent["client_ref"]) <= 64


@pytest.mark.parametrize("route", ["rf", "aprs-is"])
def test_the_configured_route_is_the_one_used(aprsd, tmp_path, route):
    _sender(aprsd, tmp_path, route=route).send_forwarded("SM0ABC", "x", ORIGIN)
    assert aprsd.requests[0]["json"]["route"] == route


def test_a_plain_send_message_has_no_origin_block(aprsd, tmp_path):
    _sender(aprsd, tmp_path).send_message("SM0ABC", "hi")
    assert "origin" not in aprsd.requests[0]["json"]


def test_client_ref_is_stable_across_retries_and_distinct_otherwise():
    a = client_ref("SM0ABC", "t", ORIGIN)
    assert a == client_ref("SM0ABC", "t", ORIGIN)  # a retry reuses it: idempotent
    assert a != client_ref("SM0XYZ", "t", ORIGIN)  # another destination
    assert a != client_ref("SM0ABC", "t", Origin("mesh", "!a1b2c3d4", "9982"))
    # without a source message id the text is part of the key
    no_id = Origin("mesh", "!a1b2c3d4", "")
    assert client_ref("SM0ABC", "one", no_id) != client_ref("SM0ABC", "two", no_id)
    assert len(a) <= 64


# ── truthful outcomes ────────────────────────────────────────────────────────


def test_201_with_a_sent_message_is_success(aprsd, tmp_path):
    _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)  # no exception


def test_200_idempotent_repeat_is_success(aprsd, tmp_path):
    aprsd.status = 200
    _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


@pytest.mark.parametrize(
    ("status", "code"),
    [(409, "route_disabled"), (409, "loop_detected"), (502, "transmit_failed")],
)
def test_refusals_raise_and_carry_apsd_code(aprsd, tmp_path, status, code):
    aprsd.status = status
    aprsd.body = {
        "error": {"code": code, "message": "nope"},
        "message": {"id": "01X", "state": "failed"},
    }
    with pytest.raises(AprsdError) as ei:
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert ei.value.code == code and ei.value.status == status
    assert isinstance(ei.value, ConnectionError)  # the bridge records FAILED, never SENT


def test_rate_limit_reports_retry_after(aprsd, tmp_path):
    aprsd.status = 429
    aprsd.headers = {"Retry-After": "12"}
    aprsd.body = {"error": {"code": "rate_limited", "message": "slow down"}}
    with pytest.raises(AprsdError, match="retry after 12s"):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


def test_422_validation_error_raises(aprsd, tmp_path):
    aprsd.status = 422
    aprsd.body = {"error": {"code": "invalid_request", "message": "text must be ASCII"}}
    with pytest.raises(AprsdError, match="invalid_request"):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "å", ORIGIN)


@pytest.mark.parametrize("state", ["failed", "rejected", "expired", "", None])
def test_a_2xx_whose_message_is_not_sent_is_not_success(aprsd, tmp_path, state):
    aprsd.body = {"message": {"id": "01X", "state": state}}
    with pytest.raises(AprsdError, match="state"):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b'{"message": 5}'])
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
    with pytest.raises(AprsdError, match="cannot reach APRSd"):
        AprsdSender(_cfg(url, tmp_path)).send_forwarded("SM0ABC", "x", ORIGIN)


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


def test_token_never_reaches_the_logs_or_the_error(aprsd, tmp_path):
    from loguru import logger

    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level="DEBUG")
    try:
        sender = _sender(aprsd, tmp_path)
        sender.send_forwarded("SM0ABC", "hello world", ORIGIN)
        aprsd.status = 409
        aprsd.body = {"error": {"code": "route_disabled", "message": "off"}}
        with pytest.raises(AprsdError) as ei:
            sender.send_forwarded("SM0ABC", "again", ORIGIN)
    finally:
        logger.remove(sink)
    assert TOKEN not in "".join(seen) and TOKEN not in str(ei.value)
    assert "hello world" not in "".join(seen)  # message text is not logged at INFO


def test_token_is_reread_for_each_request(aprsd, tmp_path):
    cfg = _cfg(aprsd.url, tmp_path)
    sender = AprsdSender(cfg)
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
    aprsd.status = 307
    aprsd.headers = {"Location": "http://example.invalid/v1/messages"}
    aprsd.body = {}
    with pytest.raises(AprsdError, match="307"):
        _sender(aprsd, tmp_path).send_forwarded("SM0ABC", "x", ORIGIN)
    assert len(aprsd.requests) == 1


# ── configuration ────────────────────────────────────────────────────────────


def test_default_config_has_aprsd_disabled_and_inert():
    cfg = Config()
    assert cfg.aprsd.enabled is False and cfg.aprsd.route is None


def test_enabled_requires_an_explicit_route():
    with pytest.raises(ValidationError, match="route is required"):
        AprsdConfig(enabled=True, token_file="t")


def test_route_has_no_fallback_value():
    with pytest.raises(ValidationError):
        AprsdConfig(enabled=True, token_file="t", route="auto")


def test_enabled_requires_a_token_file():
    with pytest.raises(ValidationError, match="token_file"):
        AprsdConfig(enabled=True, route="rf")


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:8745",
        "http://192.168.1.5:8745",
        "http://example.com:8745",
        "https://127.0.0.1:8745",
        "http://user:pw@127.0.0.1:8745",
        "http://127.0.0.1.evil.example:8745",
        "http://127.0.0.1:notaport",
        "ftp://127.0.0.1",
        "",
    ],
)
def test_non_loopback_or_non_http_urls_are_rejected(url):
    assert not is_loopback_http_url(url)
    with pytest.raises(ValidationError, match="loopback"):
        AprsdConfig(enabled=True, url=url, token_file="t", route="rf")


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:8745", "http://localhost:8745", "http://[::1]:8745"],
)
def test_loopback_urls_are_accepted(url):
    assert is_loopback_http_url(url)
    assert AprsdConfig(enabled=True, url=url, token_file="t", route="rf").enabled


def test_a_disabled_aprsd_is_not_validated():
    assert AprsdConfig(enabled=False, url="http://example.com", route=None).enabled is False


def test_aprsd_and_tnc_are_mutually_exclusive():
    with pytest.raises(ValidationError, match="either"):
        Config(
            aprsd={"enabled": True, "token_file": "t", "route": "rf"},
            tnc={"enabled": True},
        )


def test_sender_refuses_a_disabled_config():
    with pytest.raises(ValueError, match="enabled"):
        AprsdSender(AprsdConfig())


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
        routes=[{"source": "mesh", "target": "aprs", "from_id": "!a1b2c3d4", "to_id": "SM0ABC-7"}],
        max_attempts=max_attempts,
    )
    return MessageBridge(
        cfg, {"aprs": _sender(aprsd, tmp_path)}, local_ids=lambda: {"mesh": {"!00000001"}}
    )


def test_bridge_forwards_through_aprsd_and_records_sent(aprsd, tmp_path):
    (d,) = _bridge(aprsd, tmp_path).route(_mesh_msg("hello"))
    assert d.state.value == "sent"
    (req,) = aprsd.requests
    assert req["json"]["dest"] == "SM0ABC-7"
    assert req["json"]["text"] == "!a1b2c3d4: hello"
    assert req["json"]["origin"]["message_id"] == "77"


def test_bridge_records_failed_when_aprsd_refuses(aprsd, tmp_path):
    aprsd.status = 409
    aprsd.body = {"error": {"code": "route_disabled", "message": "off"}}
    (d,) = _bridge(aprsd, tmp_path).route(_mesh_msg())
    assert d.state.value == "failed" and "route_disabled" in d.error


def test_a_bridge_retry_reuses_the_client_ref(aprsd, tmp_path):
    aprsd.status = 502
    aprsd.body = {"error": {"code": "transmit_failed", "message": "x"}}
    bridge = _bridge(aprsd, tmp_path)
    (d,) = bridge.route(_mesh_msg())
    assert d.state.value == "failed"
    aprsd.status = 201
    aprsd.body = None
    bridge.retry_failed()
    assert d.state.value == "sent" and d.attempts == 2
    first, second = aprsd.requests
    assert first["json"]["client_ref"] == second["json"]["client_ref"]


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
    assert isinstance(rt.aprsd_sender, AprsdSender) and rt.tnc_src is None
    assert any("APRSd messaging" in line for line in rt.active_summary())
    rt.start()
    rt.stop()
    assert aprsd.requests == []  # opt-in means no transmission at startup


def test_runtime_without_aprsd_has_no_sender():
    assert Runtime(Config()).aprsd_sender is None


def test_saved_default_config_round_trips_with_the_unset_route(tmp_path):
    """route defaults to None (no fallback); the TOML writer cannot store None."""
    from meshtop.config import load_config, save_config

    path = tmp_path / "meshtop.toml"
    save_config(Config(), path)
    again = load_config(path)
    assert again.aprsd.enabled is False and again.aprsd.route is None
