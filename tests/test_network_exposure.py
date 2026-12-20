"""Opt-in MQTT observation, loopback-by-default listeners, quiet logs."""

import socket
from types import SimpleNamespace

import pytest
from loguru import logger

from meshtop.config import (
    Config,
    GpsdConfig,
    Js8CallSourceConfig,
    LoraSourceConfig,
    NmeaServerConfig,
    RigtopConfig,
)
from meshtop.runtime import start_mqtt_observer
from meshtop.sinks._net import is_loopback
from meshtop.sinks.gpsd import GpsdSink
from meshtop.sinks.nmea_server import NmeaServer
from meshtop.sinks.rigtop import RigtopSink
from meshtop.sources.meshtastic import MeshtasticSource


class _FakeObserver:
    instances: list = []  # noqa: RUF012

    def __init__(self, cfg, **kw):
        self.cfg, self.kw, self.started = cfg, kw, False
        _FakeObserver.instances.append(self)

    def start(self):
        self.started = True


@pytest.fixture(autouse=True)
def _reset_fake():
    _FakeObserver.instances = []


def _on(*_):
    return None


# ── MQTT observer ────────────────────────────────────────────────────────────


def test_default_config_makes_no_broker_connection():
    cfg = Config()
    assert cfg.source.lora.observe is False
    assert start_mqtt_observer(cfg, _on, _on, factory=_FakeObserver) is None
    assert _FakeObserver.instances == []  # not even constructed


def test_observer_runs_only_when_explicitly_enabled():
    cfg = Config(source={"type": "ble", "lora": {"observe": True, "node_id": "!abcd1234"}})
    obs = start_mqtt_observer(cfg, _on, _on, factory=_FakeObserver)
    assert obs is not None and obs.started
    assert obs.cfg.node_id == ""  # observes the whole mesh, not just our node
    assert obs.kw["on_text"] is _on  # primary is not MQTT, so the observer delivers text


def test_observer_failure_is_contained():
    class _Failing(_FakeObserver):
        def start(self):
            raise OSError("no route to broker")

    cfg = Config(source={"lora": {"observe": True}})
    assert start_mqtt_observer(cfg, _on, _on, factory=_Failing) is None


def test_constructing_mqtt_source_does_not_connect(monkeypatch):
    # paho only opens a socket in connect(); constructing must stay offline
    def boom(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "create_connection", boom)
    MeshtasticSource(LoraSourceConfig())


def test_broker_events_are_tagged_mqtt():
    got = []
    src = MeshtasticSource(LoraSourceConfig(), on_text=got.append)
    packet = SimpleNamespace(**{"from": 0xAB, "to": 0xCD, "id": 5})
    src._handle_text(b"hello", packet, "LongFast")
    assert got[0].source_type == "mqtt"


# ── listen addresses ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("cfg_cls", [NmeaServerConfig, GpsdConfig, RigtopConfig])
def test_default_listen_address_is_loopback(cfg_cls):
    assert is_loopback(cfg_cls().host)


@pytest.mark.parametrize(
    ("make", "attr"),
    [
        (lambda: NmeaServer(NmeaServerConfig(port=0)), "_server_sock"),
        (lambda: GpsdSink(GpsdConfig(port=0)), "_server_sock"),
        (lambda: RigtopSink(RigtopConfig(enabled=True, port=0)), None),
    ],
)
def test_servers_bind_loopback_by_default(make, attr):
    srv = make()
    srv.start()
    try:
        inner = srv if attr else srv._server
        assert inner._server_sock.getsockname()[0] == "127.0.0.1"
    finally:
        srv.stop()


@pytest.mark.parametrize(
    "make",
    [
        lambda: NmeaServer(NmeaServerConfig(port=0)),
        lambda: GpsdSink(GpsdConfig(port=0)),
        lambda: RigtopSink(RigtopConfig(enabled=True, port=0)),
    ],
)
def test_port_reports_the_bound_port_when_config_asks_for_an_ephemeral_one(make):
    srv = make()
    assert srv.port == 0  # not listening yet: the configured value
    srv.start()
    try:
        assert srv.port != 0
        with socket.create_connection(("127.0.0.1", srv.port), timeout=2):
            pass
    finally:
        srv.stop()


def test_listen_log_names_the_bound_port_not_the_requested_zero():
    msgs: list[str] = []
    sink_id = logger.add(lambda m: msgs.append(str(m)), level="INFO")
    srv = NmeaServer(NmeaServerConfig(port=0))
    srv.start()
    try:
        port = srv.port
        assert port != 0
        assert any(f"listening on 127.0.0.1:{port}" in m for m in msgs)
    finally:
        srv.stop()
        logger.remove(sink_id)


@pytest.mark.parametrize(
    "make",
    [
        lambda: NmeaServer(NmeaServerConfig(port=0)),
        lambda: GpsdSink(GpsdConfig(port=0)),
        lambda: RigtopSink(RigtopConfig(enabled=True, port=0)),
    ],
)
def test_port_falls_back_to_config_after_stop(make):
    srv = make()
    srv.start()
    assert srv.port != 0
    srv.stop()
    assert srv.port == 0  # the bound port no longer belongs to this sink


def test_explicit_wildcard_host_is_honoured_and_warned():
    msgs: list[str] = []
    sink_id = logger.add(lambda m: msgs.append(str(m)), level="WARNING")
    srv = NmeaServer(NmeaServerConfig(host="0.0.0.0", port=0))
    srv.start()
    try:
        assert srv._server_sock.getsockname()[0] == "0.0.0.0"
    finally:
        srv.stop()
        logger.remove(sink_id)
    assert any("reachable from other machines" in m for m in msgs)


def test_is_loopback():
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("0.0.0.0") and not is_loopback("192.168.1.5")  # noqa: S104


# ── logging ──────────────────────────────────────────────────────────────────


def test_message_text_not_logged_at_info():
    from meshtop.sources.aprs_tnc import AprsTncSource
    from meshtop.config import TncSourceConfig
    from meshtop.sources.js8call import Js8CallSource

    logs: list[str] = []
    sink_id = logger.add(lambda m: logs.append(str(m)), level="INFO")
    try:
        mesh = MeshtasticSource(LoraSourceConfig(), on_text=lambda m: None)
        mesh._handle_text(b"TOPSECRET-mesh", SimpleNamespace(**{"from": 1, "to": 2, "id": 3}), "c")
        aprs = AprsTncSource(TncSourceConfig(), on_text=lambda m: None)
        aprs._dispatch(
            {"from": "SM0ABC", "format": "message", "message_text": "TOPSECRET-aprs",
             "addresse": "N0CALL"}
        )  # fmt: skip
        js8 = Js8CallSource(Js8CallSourceConfig(), on_text=lambda m: None)
        js8._dispatch_message("SM0ABC", "N0CALL", "TOPSECRET-js8", None)
    finally:
        logger.remove(sink_id)
    assert logs, "expected some INFO logging"
    assert not any("TOPSECRET" in m for m in logs)
