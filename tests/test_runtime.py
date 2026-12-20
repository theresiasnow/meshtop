"""Runtime lifecycle: one UI-independent core shared by console and TUI.

Fake sources and sinks only: nothing opens a device, a broker, or a non-loopback socket.
"""

import re
import signal
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from loguru import logger
from typer.testing import CliRunner

from meshtop import cli
from meshtop.config import Config, NmeaServerConfig
from meshtop.position import Position
from meshtop.runtime import (
    _MAX_RECONNECT_CYCLES,
    _STABLE_LINK_SECS,
    ConnectionState,
    Listener,
    Runtime,
)
from meshtop.sources.meshtastic import NodeInfo, TextMessage

LOCAL = "!aaaaaaaa"
OTHER = "!bbbbbbbb"


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    # These tests drive many connect/retry cycles; lift the production floor so they stay fast.
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.0)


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
        self.entered: threading.Event | None = None  # set when start() is reached (blocking)
        self.gate: threading.Event | None = None  # start() blocks until this is set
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
        if self.gate is not None:
            self.entered.set()
            self.gate.wait(10)  # bounded: a test that forgets to release cannot hang
        self.started = True
        self.on_status(True)

    def stop(self):
        self.stopped = True


class Factory:
    """Builds FakeSources. ``block`` makes every start() wait on ``gate`` (after ``entered``);
    ``hooks`` maps a 1-based call number to a function that customises that source."""

    def __init__(self, fail_times: int = 0, block: bool = False):
        self.fail_times = fail_times
        self.block = block
        self.created: list[FakeSource] = []
        self.calls = 0
        self.called = threading.Event()
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.hooks: dict[int, Callable[[FakeSource], None]] = {}

    def __call__(self, cfg, *callbacks, **kw):
        self.calls += 1
        src = FakeSource(cfg, *callbacks, **kw)
        if self.block:
            src.entered, src.gate = self.entered, self.gate
        if self.calls <= self.fail_times:
            src.start = lambda: (_ for _ in ()).throw(OSError("Could not open port COM9"))
        if hook := self.hooks.get(self.calls):
            hook(src)
        self.created.append(src)
        self.called.set()
        return src

    @property
    def last(self) -> FakeSource:
        return self.created[-1]


class Recorder(Listener):
    def __init__(self):
        self.events: list[tuple] = []
        self.details: list[tuple[str, str]] = []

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
        self.details.append((str(state), detail))


class FakeSink:
    def __init__(self):
        self.got: list[Position] = []
        self.started = self.stopped = False
        self.stop_calls = 0

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True
        self.stop_calls += 1

    def send(self, pos):
        self.got.append(pos)


def _runtime(cfg=None, factory=None):
    factory = factory or Factory()
    rt = Runtime(cfg or _cfg(), source_factory=factory)
    sink = FakeSink()
    rt.sinks = [sink]
    return rt, factory, sink


def _join_workers(rt: Runtime, timeout: float = 5) -> None:
    """Wait for every worker thread the runtime spawned; fail (not hang) if one is stuck."""
    for t in list(rt._threads):
        t.join(timeout=timeout)
    stuck = [t.name for t in rt._threads if t.is_alive()]
    assert not stuck, f"worker threads still running: {stuck}"


def _worker_names(rt: Runtime) -> list[str]:
    return [t.name for t in rt._threads]


def _wait_for(predicate: Callable[[], bool], what: str, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.005)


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
    t = threading.Thread(target=lambda: result.append(rt.connect()), daemon=True)
    t.start()
    assert factory.called.wait(5)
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
    _join_workers(rt)
    assert "src-reconnect" not in _worker_names(rt)
    assert rt.state is ConnectionState.DISCONNECTED and factory.calls == 1
    rt.stop()


def test_explicit_disconnect_is_not_mistaken_for_link_loss():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True))
    rt.connect()
    src = factory.last
    src.stop = lambda: (setattr(src, "stopped", True), src.on_status(False))  # real sources do
    rt.disconnect()
    _join_workers(rt)
    assert "src-reconnect" not in _worker_names(rt)
    assert factory.calls == 1 and rt.state is ConnectionState.DISCONNECTED
    rt.stop()


def test_switching_device_with_auto_reconnect_does_not_loop():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True))
    rt.connect()
    first = factory.last
    first.stop = lambda: (
        setattr(first, "stopped", True),
        first.on_status(False),
    )  # real sources do
    assert rt.connect("serial", "COM4") is None
    _join_workers(rt)
    assert "src-reconnect" not in _worker_names(rt)
    assert factory.calls == 2
    assert factory.last is not first and not factory.last.stopped
    assert rt.state is ConnectionState.CONNECTED
    rt.stop()


def test_stale_source_callback_is_ignored_after_a_switch():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True))
    rt.connect()
    first_on_status = factory.last.on_status
    assert rt.connect("serial", "COM4") is None
    first_on_status(False)  # the replaced source reports late
    _join_workers(rt)
    assert "src-reconnect" not in _worker_names(rt)
    assert rt.state is ConnectionState.CONNECTED and factory.calls == 2
    assert not factory.last.stopped
    rt.stop()


def test_link_restored_returns_to_connected_and_a_later_drop_is_seen_again():
    rt, factory, _ = _runtime()
    rec = Recorder()
    rt.add_listener(rec)
    rt.connect()
    src = factory.last
    src.on_status(False)
    assert rt.state is ConnectionState.DISCONNECTED
    src.on_status(True)  # transport recovered by itself
    assert rt.state is ConnectionState.CONNECTED
    assert ("connected", "link restored") in rec.details
    src.on_status(False)  # ...and a later drop is a link loss again
    assert rt.state is ConnectionState.DISCONNECTED
    assert rec.details.count(("disconnected", "link lost")) == 2
    _join_workers(rt)
    assert factory.calls == 1
    rt.stop()


# ── bounded, cancellable auto-reconnect ──────────────────────────────────────


def _drop_and_wait(rt: Runtime, factory: Factory) -> None:
    """Drop the current source's link; wait until a reconnect completes or the runtime gives up."""
    before = factory.calls
    factory.last.on_status(False)

    def settled() -> bool:
        if rt.state is ConnectionState.FAILED:
            return True
        idle = not any(t.is_alive() for t in rt._threads)
        return factory.calls > before and rt.state is ConnectionState.CONNECTED and idle

    _wait_for(settled, "reconnect to settle")


def test_auto_reconnect_gives_up_after_the_cycle_cap():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True, retry_delay=0))
    rec = Recorder()
    rt.add_listener(rec)
    rt.connect()
    for _ in range(_MAX_RECONNECT_CYCLES + 1):
        _drop_and_wait(rt, factory)
        if rt.state is ConnectionState.FAILED:
            break
    assert rt.state is ConnectionState.FAILED
    assert any(s == "failed" and "giving up" in d for s, d in rec.details)
    assert factory.calls == 1 + _MAX_RECONNECT_CYCLES
    rt.stop()


def test_drop_at_the_cycle_cap_fails_without_reconnecting():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True, retry_delay=0))
    rec = Recorder()
    rt.add_listener(rec)
    rt.connect()
    rt._reconnect_cycles = _MAX_RECONNECT_CYCLES
    factory.last.on_status(False)
    _join_workers(rt)
    assert "src-reconnect" not in _worker_names(rt)
    assert rt.state is ConnectionState.FAILED and factory.calls == 1
    assert any(s == "failed" and "giving up" in d for s, d in rec.details)
    rt.stop()


def test_a_stable_link_resets_the_cycle_counter():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True, retry_delay=0))
    rt.connect()
    rt._reconnect_cycles = _MAX_RECONNECT_CYCLES
    rt._connected_at = time.monotonic() - _STABLE_LINK_SECS - 1  # link had been up a long time
    _drop_and_wait(rt, factory)
    assert rt.state is ConnectionState.CONNECTED and factory.calls == 2
    assert rt._reconnect_cycles == 1
    rt.stop()


def test_disconnect_cancels_a_backing_off_reconnect():
    rt, factory, _ = _runtime(_cfg(auto_reconnect=True, retry_delay=60))
    rt.connect()
    factory.last.on_status(False)  # reconnect thread now backs off for 60 s
    assert any(t.name == "src-reconnect" and t.is_alive() for t in rt._threads)
    rt.disconnect()
    _join_workers(rt)
    assert factory.calls == 1
    assert rt.state is ConnectionState.DISCONNECTED
    assert not any(t.is_alive() for t in rt._threads)
    rt.stop()


# ── identity fails closed ────────────────────────────────────────────────────


def test_switching_to_a_device_without_identity_fails_closed():
    rt, factory, sink = _runtime()
    factory.hooks[2] = lambda src: setattr(src._iface.localNode, "nodeNum", 0)
    rt.connect()
    assert rt.fix_gate.local_node_id == LOCAL
    delivered = len(sink.got)
    assert delivered >= 1
    assert rt.connect("serial", "COM4") is None  # device B: id lookup fails
    assert rt.fix_gate.local_node_id == "" and rt._local_ids["mesh"] == set()
    assert len(sink.got) == delivered  # B's replay of A's node did not reach the sinks
    factory.last.on_pos(_fix(LOCAL))  # a live fix claiming A's id is not trusted either
    assert len(sink.got) == delivered
    rt.stop()


def test_disconnect_forgets_the_local_identity():
    rt, _, _ = _runtime()
    rt.connect()
    assert rt.fix_gate.local_node_id == LOCAL and rt._local_ids["mesh"] == {LOCAL}
    rt.disconnect()
    assert rt.fix_gate.local_node_id == "" and rt._local_ids["mesh"] == set()
    rt.stop()


# ── live interface and the mesh bridge sender ────────────────────────────────


def _spy_send_text(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr("meshtop.mesh_sender.send_text", lambda *a, **k: calls.append((a, k)))
    return calls


def test_mesh_sender_uses_the_live_interface(monkeypatch):
    calls = _spy_send_text(monkeypatch)
    rt, factory, _ = _runtime()
    rt.connect()
    rt.bridge._senders["mesh"].send_message("!bbbbbbbb", "hi")
    assert len(calls) == 1 and calls[0][1]["iface"] is factory.last._iface
    rt.stop()


def test_link_loss_hides_the_interface_and_mesh_send_fails(monkeypatch):
    calls = _spy_send_text(monkeypatch)
    rt, factory, _ = _runtime()
    rt.connect()
    factory.last.on_status(False)
    assert rt.iface() is None
    with pytest.raises(ConnectionError, match="mesh link down"):
        rt.bridge._senders["mesh"].send_message("!bbbbbbbb", "x")
    assert calls == []
    rt.stop()


def test_lora_with_device_host_may_send_without_a_live_interface(monkeypatch):
    calls = _spy_send_text(monkeypatch)
    rt, _, _ = _runtime(_cfg(type="lora", lora={"device_host": "10.0.0.5"}))
    assert rt.iface() is None
    rt.bridge._senders["mesh"].send_message("!bbbbbbbb", "x")
    assert len(calls) == 1 and calls[0][1]["iface"] is None


def test_lora_without_device_host_cannot_send(monkeypatch):
    calls = _spy_send_text(monkeypatch)
    rt, _, _ = _runtime(_cfg(type="lora"))
    with pytest.raises(ConnectionError, match="mesh link down"):
        rt.bridge._senders["mesh"].send_message("!bbbbbbbb", "x")
    assert calls == []


# ── clean shutdown ───────────────────────────────────────────────────────────


def test_stop_closes_sockets_threads_and_is_idempotent():
    cfg = Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server=NmeaServerConfig(enabled=True, port=0),
        gpsd={"enabled": False},
    )
    factory = Factory()
    rt = Runtime(cfg, source_factory=factory)
    spy = FakeSink()
    rt.sinks.append(spy)
    rt.start()
    assert rt.connect() is None
    server = rt.nmea_server
    accept_thread = server._accept_thread
    assert accept_thread.is_alive()

    rt.stop()
    rt.stop()  # second stop is harmless
    assert spy.stop_calls == 1  # teardown ran exactly once
    assert factory.last.stopped
    assert server._server_sock.fileno() == -1
    assert not accept_thread.is_alive()
    assert rt.state is ConnectionState.DISCONNECTED


def test_stop_cancels_a_connect_waiting_to_retry():
    rt, factory, _ = _runtime(_cfg(connect_attempts=3, retry_delay=60), Factory(fail_times=99))
    result: list = []
    t = threading.Thread(target=lambda: result.append(rt.connect()), daemon=True)
    t.start()
    assert factory.called.wait(5)
    rt.stop()
    t.join(timeout=5)
    assert not t.is_alive()
    assert result == ["cancelled"] and factory.calls == 1


def test_stop_during_a_blocked_connect_closes_the_source():
    rt, factory, _ = _runtime(factory=Factory(block=True))
    result: list = []
    connecting = threading.Thread(target=lambda: result.append(rt.connect()), daemon=True)
    stopping = threading.Thread(target=rt.stop, daemon=True)
    try:
        connecting.start()
        assert factory.entered.wait(5), "connect never reached the source's start()"
        stopping.start()  # blocks on the connect lock until start() returns
        assert rt._stopping.wait(5)
    finally:
        factory.gate.set()
        rt.request_stop()
    connecting.join(timeout=5)
    stopping.join(timeout=15)
    assert not connecting.is_alive() and not stopping.is_alive()
    assert result == ["cancelled"]
    assert factory.last.stopped is True


def test_sink_start_failure_stops_what_started_and_raises():
    rt, _, _ = _runtime()
    good, bad = FakeSink(), FakeSink()
    bad.start = lambda: (_ for _ in ()).throw(OSError("address in use"))
    rt.sinks = [good, bad]
    with pytest.raises(OSError, match="address in use"):
        rt.start()
    assert good.stopped


# ── active_summary ───────────────────────────────────────────────────────────


def test_active_summary_is_empty_when_nothing_is_enabled():
    rt, _, _ = _runtime()  # nmea_server and gpsd are off in _cfg()
    assert rt.active_summary() == []


def test_active_summary_lists_the_nmea_server():
    cfg = Config(
        source={"type": "none"},
        nmea_server={"enabled": True, "host": "127.0.0.1", "port": 0},
        gpsd={"enabled": False},
    )
    lines = Runtime(cfg).active_summary()
    assert len(lines) == 1 and "NMEA server 127.0.0.1:0" in lines[0]


def test_active_summary_shows_the_bound_port_once_a_listener_runs():
    cfg = Config(
        source={"type": "none"},
        nmea_server={"enabled": True, "host": "127.0.0.1", "port": 0},
        gpsd={"enabled": True, "host": "127.0.0.1", "port": 0},
        rigtop={"enabled": True, "host": "127.0.0.1", "port": 0},
    )
    rt = Runtime(cfg)
    sinks = (rt.nmea_server, rt.gpsd_sink, rt.rigtop_sink)
    for sink in sinks:
        sink.start()
    try:
        lines = rt.active_summary()
        assert len(lines) == 3
        for line, sink in zip(lines, sinks, strict=True):
            assert sink.port != 0
            assert line.endswith(f"127.0.0.1:{sink.port}")
    finally:
        for sink in sinks:
            sink.stop()


def test_active_summary_states_the_tnc_beacon_interval():
    def lines(interval: int) -> list[str]:  # constructed only: start() would connect
        cfg = _cfg()
        cfg.tnc = cfg.tnc.model_copy(update={"enabled": True, "beacon_interval": interval})
        return Runtime(cfg).active_summary()

    with_beacon, without = lines(600), lines(0)
    assert len(with_beacon) == 1 and "beacon every 600s" in with_beacon[0]
    assert len(without) == 1 and "no beacon" in without[0]


def test_active_summary_mentions_observer_and_routes():
    cfg = _cfg(lora={"observe": True})
    cfg.bridge = cfg.bridge.model_validate(
        {
            "routes": [
                {
                    "source": "mesh",
                    "target": "aprs",
                    "from_id": LOCAL,
                    "to_id": "N0CALL",
                    "publish_direct_messages": True,
                },
                {"source": "aprs", "target": "mesh", "from_id": "N0CALL", "to_id": OTHER},
            ],
            "gateway": {"mesh_to_aprs": True},
        }
    )
    lines = Runtime(cfg).active_summary()
    assert any("MQTT observer" in line for line in lines)
    assert "bridge routes: 2" in lines


# ── the two entry points ─────────────────────────────────────────────────────


def _toml(tmp_path, source="serial", extra="", nmea=False):
    path = tmp_path / "meshtop.toml"
    nmea_block = (
        '[nmea_server]\nenabled = true\nhost = "127.0.0.1"\nport = 0\n'
        if nmea
        else "[nmea_server]\nenabled = false\n"
    )
    path.write_text(
        f'[source]\ntype = "{source}"\nconnect_attempts = 2\nretry_delay = 0\n'
        f"{nmea_block}[gpsd]\nenabled = false\n{extra}",
        encoding="utf-8",
    )
    return path


class Patched:
    """What ``_patch_runtime`` captured: the runtimes the CLI built and its signal handlers."""

    def __init__(self):
        self.made: list[Runtime] = []
        self.signals: list[tuple[int, Callable]] = []

    def handler(self, signum: int) -> Callable:
        return dict(self.signals)[signum]

    def fire(self, signum: int) -> None:
        self.handler(signum)(signum, None)

    def has_handler(self, signum: int) -> bool:
        return any(n == signum for n, _ in self.signals)


def _patch_runtime(monkeypatch, factory, sinks=None) -> Patched:
    patched = Patched()

    def build(cfg):
        rt = Runtime(cfg, source_factory=factory)
        if sinks is not None:
            rt.sinks = list(sinks)
        patched.made.append(rt)
        return rt

    monkeypatch.setattr(cli, "Runtime", build)
    monkeypatch.setattr(cli.signal, "signal", lambda n, h: patched.signals.append((n, h)))
    return patched


def _when(patched, condition, action, failures, cleanup=lambda: None) -> threading.Thread:
    """Run ``action`` from a daemon thread once ``condition()`` holds.

    A stuck condition or a raising action is recorded in ``failures`` and the runtimes are told
    to stop, so ``CliRunner.invoke`` can never be left blocked; the test asserts ``failures``.
    """

    def run() -> None:
        try:
            deadline = time.monotonic() + 5
            while not condition():
                if time.monotonic() > deadline:
                    failures.append("timed out waiting for condition")
                    break
                time.sleep(0.01)
            else:
                action()
                return
        except Exception as exc:
            failures.append(repr(exc))
        finally:
            cleanup()
        for rt in list(patched.made):
            rt.request_stop()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def _connected(patched) -> bool:
    return bool(patched.made) and patched.made[0].state is ConnectionState.CONNECTED


def test_headless_failed_startup_exits_nonzero(tmp_path, monkeypatch):
    factory = Factory(fail_times=99)
    patched = _patch_runtime(monkeypatch, factory)
    result = CliRunner().invoke(
        cli.app, ["--config", str(_toml(tmp_path)), "--no-tui", "--source", "serial"]
    )
    assert result.exit_code == 1
    assert factory.calls == 2  # bounded by connect_attempts
    assert "Connection failed" in result.output
    assert patched.made[0]._stopped  # cleaned up on the error path


def test_headless_runs_until_sigint_then_exits_cleanly(tmp_path, monkeypatch):
    factory = Factory()
    patched = _patch_runtime(monkeypatch, factory)
    failures: list[str] = []
    _when(patched, lambda: _connected(patched), lambda: patched.fire(signal.SIGINT), failures)
    result = CliRunner().invoke(
        cli.app, ["--config", str(_toml(tmp_path)), "--no-tui", "--source", "serial"]
    )
    assert failures == []
    assert result.exit_code == 0, result.output
    assert {signal.SIGINT, signal.SIGTERM} <= {n for n, _ in patched.signals}
    assert factory.last.stopped and patched.made[0]._stopped
    assert "NODE" in result.output  # node DB replayed in headless mode too


def test_headless_without_a_source_idles_until_sigterm(tmp_path, monkeypatch):
    factory = Factory()
    patched = _patch_runtime(monkeypatch, factory)
    failures: list[str] = []
    _when(
        patched,
        lambda: patched.has_handler(signal.SIGTERM),
        lambda: patched.fire(signal.SIGTERM),
        failures,
    )
    result = CliRunner().invoke(cli.app, ["--config", str(_toml(tmp_path, "none")), "--no-tui"])
    assert failures == []
    assert result.exit_code == 0, result.output
    assert factory.calls == 0
    assert patched.made[0].state is ConnectionState.DISCONNECTED and patched.made[0]._stopped


def test_headless_sink_start_failure_reports_startup_failed(tmp_path, monkeypatch):
    bad = FakeSink()
    bad.start = lambda: (_ for _ in ()).throw(OSError("address in use"))
    factory = Factory()
    patched = _patch_runtime(monkeypatch, factory, sinks=[bad])
    result = CliRunner().invoke(cli.app, ["--config", str(_toml(tmp_path, "none")), "--no-tui"])
    assert result.exit_code == 1
    assert "Startup failed" in result.output and "address in use" in result.output
    assert factory.calls == 0 and patched.made[0]._stopped


def test_headless_ctrl_c_during_a_blocked_connect_exits_cleanly(tmp_path, monkeypatch):
    factory = Factory(block=True)
    patched = _patch_runtime(monkeypatch, factory)
    failures: list[str] = []

    def interrupt() -> None:
        try:
            patched.fire(signal.SIGINT)
        finally:
            factory.gate.set()  # let the blocked start() return so shutdown can finish

    _when(patched, factory.entered.is_set, interrupt, failures, cleanup=factory.gate.set)
    try:
        result = CliRunner().invoke(
            cli.app, ["--config", str(_toml(tmp_path)), "--no-tui", "--source", "serial"]
        )
    finally:
        factory.gate.set()
    assert failures == []
    assert result.exit_code == 0, result.output
    assert "Connection failed" not in result.output
    assert factory.calls == 1 and factory.last.stopped is True
    assert patched.made[0]._stopped


def test_headless_prints_the_active_outputs(tmp_path, monkeypatch):
    patched = _patch_runtime(monkeypatch, Factory())
    failures: list[str] = []
    _when(
        patched,
        lambda: patched.has_handler(signal.SIGINT),
        lambda: patched.fire(signal.SIGINT),
        failures,
    )
    config = _toml(tmp_path, "none", nmea=True)
    result = CliRunner().invoke(cli.app, ["--config", str(config), "--no-tui"])
    assert failures == []
    assert result.exit_code == 0, result.output
    assert "Active outputs:" in result.output
    # the config says port 0; the summary must name the port the listener really bound
    assert re.search(r"NMEA server 127\.0\.0\.1:[1-9]\d*", result.output)


# ── the TUI wiring ───────────────────────────────────────────────────────────


@pytest.fixture
def tui_cwd(tmp_path, monkeypatch):
    """TUI mode logs to ./meshtop.log: run in a temp dir and release the file afterwards."""
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    logger.remove()


def _install_fake_tui(monkeypatch, script: Callable) -> list:
    apps: list = []

    class FakeApp:
        def __init__(self, cfg, **kwargs):
            self.cfg, self.kwargs = cfg, kwargs
            self.notified: list[tuple] = []
            self._local_node_id = ""
            apps.append(self)

        def __getattr__(self, name):
            if name.startswith("on_"):
                return lambda *a, **k: None
            raise AttributeError(name)

        def notify(self, message, **kw):
            self.notified.append((message, kw))

        def call_from_thread(self, fn):
            return fn()

        def run(self):
            script(self)

    monkeypatch.setattr("meshtop.tui.MeshtopApp", FakeApp)
    return apps


def test_tui_hooks_drive_the_shared_runtime(tui_cwd, monkeypatch):
    factory = Factory(fail_times=1)
    patched = _patch_runtime(monkeypatch, factory)
    saved: list[tuple] = []
    monkeypatch.setattr(
        cli, "save_config", lambda cfg, path: saved.append((cfg.model_copy(deep=True), path))
    )
    reloads: list[int] = []
    seen: dict = {}

    def script(app) -> None:
        rt = patched.made[0]
        monkeypatch.setattr(rt, "reload_channels", lambda: reloads.append(1))
        seen["first"] = app._on_connect("serial", "COM9")  # connect_attempts is 2 in the config
        seen["calls_after_first"] = factory.calls
        seen["state_after_first"] = rt.state
        seen["second"] = app._on_connect("serial", "COM9")
        seen["iface"] = app._get_iface()
        seen["local_id"] = app._local_node_id
        app._save_channels()
        app._on_disconnect()
        seen["state_after_disconnect"] = rt.state
        seen["iface_after"] = app._get_iface()

    apps = _install_fake_tui(monkeypatch, script)
    config = _toml(tui_cwd, "none")
    result = CliRunner().invoke(cli.app, ["--config", str(config)])  # no --no-tui
    assert result.exception is None, result.output
    assert result.exit_code == 0, result.output

    assert seen["calls_after_first"] == 1 and seen["first"]  # single interactive attempt
    assert seen["state_after_first"] is ConnectionState.FAILED
    assert seen["second"] is None and factory.calls == 2
    assert seen["iface"] is factory.last._iface
    assert seen["local_id"] == LOCAL
    assert len(saved) == 1 and saved[0][1] == config
    # the live connect (serial/COM9) is not written back: the file said "none"
    assert saved[0][0].source.type == "none" and saved[0][0].source.port == "COM3"
    assert reloads == [1]
    assert seen["state_after_disconnect"] is ConnectionState.DISCONNECTED
    assert seen["iface_after"] is None
    assert factory.last.stopped
    assert patched.made[0]._stopped  # stopped after run() returned
    titles = [kw["title"] for _, kw in apps[0].notified]
    assert "Connection failed" in titles  # the failed interactive connect was surfaced


def test_tui_startup_connect_failure_only_logs(tui_cwd, monkeypatch):
    factory = Factory(fail_times=99)
    patched = _patch_runtime(monkeypatch, factory)

    def script(app) -> None:
        _wait_for(lambda: patched.made[0].state is ConnectionState.FAILED, "startup connect")
        _join_workers(patched.made[0])

    _install_fake_tui(monkeypatch, script)
    result = CliRunner().invoke(cli.app, ["--config", str(_toml(tui_cwd)), "--source", "serial"])
    assert result.exception is None and result.exit_code == 0, result.output
    assert factory.calls == 2 and patched.made[0]._stopped


class _NotifyApp:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.notified: list[tuple] = []
        self._local_node_id = ""

    def call_from_thread(self, fn):
        if self.fail:
            raise RuntimeError("app is not running")
        return fn()

    def notify(self, message, **kw):
        self.notified.append((message, kw))


def test_tui_listener_records_the_local_node_id():
    app = SimpleNamespace(_local_node_id="")
    cli.TuiListener(app).on_local_node_id("!x")
    assert app._local_node_id == "!x"


def test_tui_listener_notifies_on_failure_and_link_loss_only():
    app = _NotifyApp()
    lst = cli.TuiListener(app)
    lst.on_connection_state(ConnectionState.FAILED, "port busy")
    lst.on_connection_state(ConnectionState.DISCONNECTED, "link lost")
    assert [(m, kw["title"], kw["severity"]) for m, kw in app.notified] == [
        ("port busy", "Connection failed", "error"),
        ("link lost", "Link lost", "warning"),
    ]


@pytest.mark.parametrize(
    ("state", "detail"),
    [
        (ConnectionState.IDLE, ""),
        (ConnectionState.CONNECTING, "attempt 1/2"),
        (ConnectionState.CONNECTED, ""),
        (ConnectionState.CONNECTED, "link restored"),
        (ConnectionState.DISCONNECTED, "disconnected"),
        (ConnectionState.DISCONNECTED, "stopped"),
        (ConnectionState.DISCONNECTED, "cancelled"),
        (ConnectionState.DISCONNECTED, ""),
    ],
)
def test_tui_listener_stays_quiet_for_other_states(state, detail):
    app = _NotifyApp()
    cli.TuiListener(app).on_connection_state(state, detail)
    assert app.notified == []


def test_tui_listener_falls_back_to_the_log_when_the_app_is_gone():
    records: list[str] = []
    sink_id = logger.add(lambda m: records.append(str(m)), level="WARNING")
    try:
        cli.TuiListener(_NotifyApp(fail=True)).on_connection_state(
            ConnectionState.FAILED, "port busy"
        )
    finally:
        logger.remove(sink_id)
    assert any("Connection failed: port busy" in r for r in records)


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


# ── #33: saving the config must not persist the live connection target ────────

_FILE_TARGET = '[source.lora]\ndevice_host = "192.168.1.100"\n'  # appended to the test TOML


def test_default_runtime_binds_no_socket_and_starts_no_sink(monkeypatch):
    import socket

    def no_bind(self, *a, **k):
        raise AssertionError("default config opened a listener")

    monkeypatch.setattr(socket.socket, "bind", no_bind)
    rt = Runtime(Config())
    assert rt.sinks == []
    assert rt.radio_sources == []
    assert rt.active_summary() == []
    rt.start()
    try:
        assert rt._threads == []  # no worker, sink or beacon thread was started
    finally:
        rt.stop()


def test_connection_target_covers_every_field_the_runtime_or_tui_assigns():
    from meshtop.config import Config, ConnectionTarget

    cfg = Config()
    cfg.source.type = "tcp"
    cfg.source.port = "COM7"
    cfg.source.ble.device = "AA:BB"
    cfg.source.tcp.host = "10.0.0.5"
    cfg.source.lora.device_host = "10.0.0.9"
    assert ConnectionTarget.from_config(cfg).model_dump() == {
        "type": "tcp",
        "port": "COM7",
        "ble_device": "AA:BB",
        "tcp_host": "10.0.0.5",
        "device_host": "10.0.0.9",
    }


def test_persistable_keeps_edits_but_restores_the_files_connection_target():
    from meshtop.config import ChannelConfig, Config, ConnectionTarget

    cfg = Config()
    file_target = ConnectionTarget.from_config(cfg)  # none / COM3 / "" / "" / ""
    cfg.source.type = "ble"  # a flag, `ble on` or `tcp <host>` set these at run time
    cfg.source.port = "COM9"
    cfg.source.ble.device = "AA:BB"
    cfg.source.tcp.host = "10.0.0.5"
    cfg.source.lora.device_host = "10.0.0.9"
    cfg.source.lora.channels["Friends"] = ChannelConfig(enabled=True)  # a real edit

    out = cli._persistable(cfg, file_target)

    src = out.source  # literal expectations, not the helper compared with itself
    assert (src.type, src.port, src.ble.device, src.tcp.host) == ("none", "COM3", "", "")
    assert src.lora.device_host == ""
    assert "Friends" in src.lora.channels  # edits are kept
    assert out is not cfg and cfg.source.type == "ble"  # the live config is untouched


def _saving_script(patched, config, seen):
    """Drive the TUI hooks the way a session would, saving after each change."""
    from meshtop.config import ChannelConfig, load_config

    def script(app) -> None:
        rt = patched.made[0]
        _wait_for(lambda: rt.state is ConnectionState.CONNECTED, "startup connect")

        def save(label: str) -> None:
            app._save_channels()
            seen[label] = load_config(config).source

        assert app._on_connect("ble", "AA:BB") is None  # `ble on`
        rt.cfg.source.lora.channels["Friends"] = ChannelConfig(enabled=True)
        save("ble_on")
        assert app._on_connect("tcp", "10.0.0.5") is None  # `tcp <host>` as the primary source
        assert rt.cfg.source.tcp.host == "10.0.0.5"
        save("tcp_on")
        assert app._on_connect("serial", "COM9") is None  # `serial on`
        assert rt.cfg.source.port == "COM9"
        rt.cfg.source.lora.device_host = "10.0.0.9"  # `tcp <host>` send host
        save("send_host")
        rt.cfg.source.lora.device_host = ""  # `tcp off`
        app._on_disconnect()  # `ble off` / `serial off`: the live type becomes "none"
        save("off")
        seen["live_type"] = rt.cfg.source.type

    return script


def test_tui_save_channels_never_writes_the_live_connection_target(tui_cwd, monkeypatch):
    factory = Factory()
    patched = _patch_runtime(monkeypatch, factory)
    config = _toml(tui_cwd, "serial", extra=_FILE_TARGET)  # the file says: serial, COM3, host
    seen: dict = {}
    _install_fake_tui(monkeypatch, _saving_script(patched, config, seen))

    # --source tcp / --port COM7 are run-time overrides too: neither may be written
    result = CliRunner().invoke(
        cli.app, ["--config", str(config), "--source", "tcp", "--port", "COM7"]
    )
    assert result.exception is None and result.exit_code == 0, result.output

    assert seen["live_type"] == "none"  # the runtime really did change it
    for key in ("ble_on", "tcp_on", "send_host", "off"):
        src = seen[key]
        assert src.type == "serial", key  # the file's value, not tcp / ble / none
        assert src.port == "COM3", key  # not COM7 (flag) or COM9 (`serial on`)
        assert src.ble.device == "" and src.tcp.host == "", key
        assert src.lora.device_host == "192.168.1.100", key  # neither 10.0.0.9 nor erased
        assert "Friends" in src.lora.channels, key  # the channel edit was saved


def test_first_save_without_a_config_file_writes_the_defaults_target(tui_cwd, monkeypatch):
    from meshtop.config import ChannelConfig, load_config

    patched = _patch_runtime(monkeypatch, Factory())
    config = tui_cwd / "absent.toml"
    assert not config.exists()
    seen: dict = {}

    def script(app) -> None:
        rt = patched.made[0]
        _wait_for(lambda: rt.state is ConnectionState.CONNECTED, "startup connect")
        rt.cfg.source.lora.channels["Friends"] = ChannelConfig(enabled=True)
        app._save_channels()
        seen["src"] = load_config(config).source

    _install_fake_tui(monkeypatch, script)
    result = CliRunner().invoke(
        cli.app, ["--config", str(config), "--source", "serial", "--port", "COM5"]
    )
    assert result.exception is None and result.exit_code == 0, result.output

    src = seen["src"]
    assert (src.type, src.port) == ("none", "COM3")  # the defaults, not serial / COM5
    assert "Friends" in src.lora.channels


def test_invalid_config_prints_short_errors_not_a_traceback(tmp_path, monkeypatch):
    # The autouse fixture lifts the retry_delay floor for this file: restore it for this test.
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.5)
    path = tmp_path / "meshtop.toml"
    path.write_text(
        "[nmea_server]\nport = 70000\n[source]\nconnect_attempts = 0\nretry_delay = 0.1\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(cli.app, ["--config", str(path), "--no-tui"])
    assert result.exit_code == 2
    assert isinstance(result.exception, SystemExit)  # a clean exit, not an uncaught error
    assert result.stdout == ""  # errors go to stderr only
    lines = result.stderr.splitlines()
    assert len(lines) == 3 and all(line.startswith("config error:") for line in lines)
    for key in ("nmea_server.port", "source.connect_attempts", "source.retry_delay"):
        assert any(key in line for line in lines), key
