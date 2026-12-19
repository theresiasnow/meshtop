"""Runtime lifecycle: one UI-independent core shared by console and TUI.

Fake sources and sinks only: nothing opens a device, a broker, or a non-loopback socket.
"""

import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from meshtop import cli
from meshtop.config import Config, NmeaServerConfig
from meshtop.position import Position
from meshtop.runtime import ConnectionState, Listener, Runtime
from meshtop.sources.meshtastic import NodeInfo, TextMessage

LOCAL = "!aaaaaaaa"
OTHER = "!bbbbbbbb"


def _cfg(**source) -> Config:
    return Config(
        source={"type": "serial", "retry_delay": 0, **source},
        nmea_server={"enabled": False},
        gpsd={"enabled": False},
    )


def _fix(node_id: str, lat: float = 59.0) -> Position:
    return Position(
        lat=lat, lon=18.0, fix=True, node_id=node_id, source="mesh", timestamp=datetime.now(UTC)
    )


class FakeSource:
    """Stands in for Serial/BLE/TCP: records its callbacks so tests can inject events."""

    def __init__(self, cfg, on_pos, on_tel, on_node, on_text, on_status, on_traceroute=None):
        self.cfg = cfg
        self.on_pos, self.on_tel, self.on_node = on_pos, on_tel, on_node
        self.on_text, self.on_status = on_text, on_status
        self.started = self.stopped = False
        now = int(datetime.now(UTC).timestamp())
        self._iface = SimpleNamespace(
            localNode=SimpleNamespace(nodeNum=0xAAAAAAAA),
            nodes={
                LOCAL: {
                    "user": {"id": LOCAL, "shortName": "ME", "longName": "Me"},
                    "position": {"latitudeI": 590000000, "longitudeI": 180000000, "time": now},
                },
                OTHER: {
                    "user": {"id": OTHER, "shortName": "ZZ", "longName": "Other"},
                    "position": {"latitudeI": 600000000, "longitudeI": 190000000, "time": now},
                },
            },
        )

    def start(self):
        self.started = True
        self.on_status(True)

    def stop(self):
        self.stopped = True


class Factory:
    def __init__(self, fail_times: int = 0):
        self.fail_times = fail_times
        self.created: list[FakeSource] = []
        self.calls = 0

    def __call__(self, cfg, *callbacks, **kw):
        self.calls += 1
        src = FakeSource(cfg, *callbacks, **kw)
        if self.calls <= self.fail_times:
            src.start = lambda: (_ for _ in ()).throw(OSError("Could not open port COM9"))
        self.created.append(src)
        return src

    @property
    def last(self) -> FakeSource:
        return self.created[-1]


class Recorder(Listener):
    def __init__(self):
        self.events: list[tuple] = []

    def on_position(self, pos):
        self.events.append(("pos", pos.node_id))

    def on_nodeinfo(self, n):
        self.events.append(("node", n.node_id))

    def on_text(self, m):
        self.events.append(("text", m.text))

    def on_local_node_id(self, node_id):
        self.events.append(("me", node_id))

    def on_connection_state(self, state, detail=""):
        self.events.append(("state", str(state)))


class FakeSink:
    def __init__(self):
        self.got: list[Position] = []
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def send(self, pos):
        self.got.append(pos)


def _runtime(cfg=None, factory=None):
    factory = factory or Factory()
    rt = Runtime(cfg or _cfg(), source_factory=factory)
    sink = FakeSink()
    rt.sinks = [sink]
    return rt, factory, sink


# ── no hidden connections ────────────────────────────────────────────────────


def test_start_makes_no_source_or_broker_connection():
    def boom(*a, **k):
        raise AssertionError("connected without being asked")

    rt = Runtime(Config(), source_factory=boom, observer_factory=boom)
    rt.sinks = []
    rt.start()
    try:
        assert rt.state is ConnectionState.IDLE
        assert rt._observer is None and rt._source is None
    finally:
        rt.stop()


# ── identical behaviour for every view ───────────────────────────────────────


def test_every_listener_sees_the_same_events_and_only_local_fix_reaches_sinks():
    rt, factory, sink = _runtime()
    console_view, tui_view = Recorder(), Recorder()
    rt.add_listener(console_view)
    rt.add_listener(tui_view)
    rt.start()
    try:
        assert rt.connect() is None
        src = factory.last
        src.on_pos(_fix(OTHER, 60.0))  # remote node: not a GPS fix for us
        src.on_pos(_fix(LOCAL))
        src.on_text(TextMessage("!1", "broadcast", "hi"))
        src.on_node(NodeInfo(node_id="!1"))
    finally:
        rt.stop()
    assert console_view.events == tui_view.events
    kinds = [e[0] for e in console_view.events]
    assert {"me", "node", "text", "pos", "state"} <= set(kinds)
    assert [p.node_id for p in sink.got] == [LOCAL, LOCAL]  # DB replay + live fix
    assert ("pos", OTHER) not in console_view.events


def test_node_db_replay_sets_local_identity_first():
    rt, _, _ = _runtime()
    rec = Recorder()
    rt.add_listener(rec)
    rt.connect()
    try:
        assert rec.events.index(("me", LOCAL)) < rec.events.index(("pos", LOCAL))
        assert rt.fix_gate.local_node_id == LOCAL
    finally:
        rt.stop()


# ── connection lifecycle ─────────────────────────────────────────────────────


def test_disconnect_then_reconnect():
    rt, factory, _ = _runtime()
    assert rt.connect() is None and rt.state is ConnectionState.CONNECTED
    first = factory.last
    rt.disconnect()
    assert first.stopped and rt.state is ConnectionState.DISCONNECTED
    assert rt.iface() is None
    assert rt.connect("serial", "COM4") is None
    assert rt.state is ConnectionState.CONNECTED and factory.last is not first
    assert rt.cfg.source.port == "COM4"
    rt.stop()


def test_connect_retries_are_bounded():
    rt, factory, _ = _runtime(_cfg(connect_attempts=3), Factory(fail_times=99))
    err = rt.connect()
    assert factory.calls == 3
    assert "Serial port not found" in err
    assert rt.state is ConnectionState.FAILED
    assert all(s.stopped for s in factory.created)  # failed sources are closed
    rt.stop()


def test_retry_succeeds_within_bound():
    rt, factory, _ = _runtime(_cfg(connect_attempts=3), Factory(fail_times=2))
    assert rt.connect() is None and factory.calls == 3
    assert rt.state is ConnectionState.CONNECTED
    rt.stop()


def test_interactive_connect_uses_single_attempt():
    rt, factory, _ = _runtime(_cfg(connect_attempts=5), Factory(fail_times=99))
    assert rt.connect("serial", "COM9", attempts=1)
    assert factory.calls == 1
    rt.stop()


def test_disconnect_cancels_a_connect_waiting_to_retry():
    rt, factory, _ = _runtime(_cfg(connect_attempts=5, retry_delay=60), Factory(fail_times=99))
    result: list = []
    t = threading.Thread(target=lambda: result.append(rt.connect()))
    t.start()
    deadline = time.monotonic() + 5
    while factory.calls < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    rt.disconnect()
    t.join(timeout=5)
    assert not t.is_alive(), "connect did not honour cancellation"
    assert result == ["cancelled"] and factory.calls == 1
    rt.stop()


def test_auto_reconnect_after_link_loss():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True))
    rt.connect()
    first = factory.last
    first.on_status(False)  # device vanished
    deadline = time.monotonic() + 5
    while rt.state is not ConnectionState.CONNECTED or factory.last is first:
        assert time.monotonic() < deadline, "did not reconnect"
        time.sleep(0.01)
    assert first.stopped
    rt.stop()


def test_link_loss_without_auto_reconnect_stays_down():
    rt, factory, _ = _runtime()
    rt.connect()
    factory.last.on_status(False)
    assert rt.state is ConnectionState.DISCONNECTED and factory.calls == 1
    rt.stop()


def test_explicit_disconnect_is_not_mistaken_for_link_loss():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True))
    rt.connect()
    src = factory.last
    src.stop = lambda: (setattr(src, "stopped", True), src.on_status(False))  # real sources do
    rt.disconnect()
    time.sleep(0.1)
    assert factory.calls == 1 and rt.state is ConnectionState.DISCONNECTED
    rt.stop()


# ── clean shutdown ───────────────────────────────────────────────────────────


def test_stop_closes_sockets_threads_and_is_idempotent():
    cfg = Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server=NmeaServerConfig(port=0),
        gpsd={"enabled": False},
    )
    factory = Factory()
    rt = Runtime(cfg, source_factory=factory)
    rt.start()
    assert rt.connect() is None
    server = rt.nmea_server
    accept_thread = server._accept_thread
    assert accept_thread.is_alive()

    rt.stop()
    rt.stop()  # second stop is harmless
    assert factory.last.stopped
    assert server._server_sock.fileno() == -1
    assert not accept_thread.is_alive()
    assert rt.state is ConnectionState.DISCONNECTED


def test_stop_during_connect_closes_the_source():
    rt, factory, _ = _runtime(_cfg(connect_attempts=3, retry_delay=60), Factory(fail_times=99))
    t = threading.Thread(target=rt.connect)
    t.start()
    deadline = time.monotonic() + 5
    while factory.calls < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    rt.stop()
    t.join(timeout=5)
    assert not t.is_alive()


def test_sink_start_failure_stops_what_started_and_raises():
    rt, _, _ = _runtime()
    good, bad = FakeSink(), FakeSink()
    bad.start = lambda: (_ for _ in ()).throw(OSError("address in use"))
    rt.sinks = [good, bad]
    with pytest.raises(OSError, match="address in use"):
        rt.start()
    assert good.stopped


# ── the two entry points ─────────────────────────────────────────────────────


def _toml(tmp_path, source="serial", extra=""):
    path = tmp_path / "meshtop.toml"
    path.write_text(
        f'[source]\ntype = "{source}"\nconnect_attempts = 2\nretry_delay = 0\n'
        f"[nmea_server]\nenabled = false\n[gpsd]\nenabled = false\n{extra}",
        encoding="utf-8",
    )
    return path


def _patch_runtime(monkeypatch, factory):
    made: list[Runtime] = []

    def build(cfg):
        rt = Runtime(cfg, source_factory=factory)
        made.append(rt)
        return rt

    monkeypatch.setattr(cli, "Runtime", build)
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    return made


def test_headless_failed_startup_exits_nonzero(tmp_path, monkeypatch):
    factory = Factory(fail_times=99)
    made = _patch_runtime(monkeypatch, factory)
    result = CliRunner().invoke(
        cli.app, ["--config", str(_toml(tmp_path)), "--no-tui", "--source", "serial"]
    )
    assert result.exit_code == 1
    assert factory.calls == 2  # bounded by connect_attempts
    assert "Connection failed" in result.output
    assert made[0]._stopped  # cleaned up on the error path


def test_headless_runs_until_stopped_then_exits_cleanly(tmp_path, monkeypatch):
    factory = Factory()
    made = _patch_runtime(monkeypatch, factory)

    def stop_when_up():
        deadline = time.monotonic() + 5
        while not (made and made[0].state is ConnectionState.CONNECTED):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        made[0].request_stop()

    threading.Thread(target=stop_when_up, daemon=True).start()
    result = CliRunner().invoke(
        cli.app, ["--config", str(_toml(tmp_path)), "--no-tui", "--source", "serial"]
    )
    assert result.exit_code == 0, result.output
    assert factory.last.stopped and made[0]._stopped
    assert "NODE" in result.output  # node DB replayed in headless mode too


def test_tui_listener_forwards_every_event():
    from meshtop.cli import TuiListener

    calls: list[str] = []

    class App:
        def __getattr__(self, name):
            return lambda *a: calls.append(name)

    lst = TuiListener(App())
    lst.on_position(1)
    lst.on_telemetry(1)
    lst.on_nodeinfo(1)
    lst.on_text(1)
    lst.on_traceroute(1)
    lst.on_link_status(True)
    lst.on_beacon_sent()
    lst.on_tnc_status(True)
    lst.on_js8call_status(True)
    lst.on_radio_status(1)
    lst.on_rigctld_connected(True)
    assert calls == [
        "on_position", "on_telemetry", "on_nodeinfo", "on_text", "on_traceroute",
        "on_mqtt_status", "on_beacon_sent", "on_tnc_status", "on_js8call_status",
        "on_radio_status", "on_rigctld_connected",
    ]  # fmt: skip
