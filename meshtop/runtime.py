"""UI-independent runtime shared by the console and the TUI.

The runtime owns everything that is not a view: the sinks, the radio sources, the message
bridge, the local-fix gate, the primary Meshtastic source (with a bounded, cancellable
connect), and the opt-in MQTT observer. Views (console, TUI) implement :class:`Listener`
and are fed identically; they never start or stop adapters themselves.

Nothing connects until it is configured: ``start()`` opens only enabled sinks / radio
sources / the opted-in observer, and the primary source connects only on ``connect()``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from loguru import logger

from meshtop.bridge import MessageBridge
from meshtop.config import Config
from meshtop.local_fix import LocalFixGate
from meshtop.position import Position
from meshtop.sinks.aprs import AprsSink
from meshtop.sinks.gpsd import GpsdSink
from meshtop.sinks.nmea_server import NmeaServer
from meshtop.sinks.rigtop import RigtopSink
from meshtop.sources.meshtastic import MeshtasticSource


def friendly_error(exc: Exception) -> str:
    msg = str(exc)
    lmsg = msg.lower()
    if "not found" in lmsg or "no device" in lmsg or "unable to find" in lmsg:
        return "No Meshtastic device found. Is Bluetooth on and the device nearby?"
    if "bluetooth" in lmsg and ("not available" in lmsg or "not enabled" in lmsg):
        return "Bluetooth adapter not available or not enabled."
    if "could not open port" in lmsg or "no such file" in lmsg:
        return f"Serial port not found: {msg}"
    if "access is denied" in lmsg or "permission denied" in lmsg:
        return f"Permission denied — check device access: {msg}"
    if "timed out waiting for connection" in lmsg:
        return (
            "Serial handshake timed out. Check: device is awake, "
            "Serial Console is enabled (Meshtastic app → Module Config → Serial), "
            "and no other app holds the port."
        )
    if "timeout" in lmsg:
        return "Connection timed out. Is the device powered on and in range?"
    return f"{type(exc).__name__}: {msg}"


class ConnectionState(StrEnum):
    IDLE = "idle"  # no primary source configured / never connected
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"  # was connected (or user disconnected)
    FAILED = "failed"  # bounded connect attempts exhausted


class Listener:
    """A view of runtime events. Override what you need; callbacks arrive on worker threads."""

    def on_position(self, pos) -> None: ...
    def on_telemetry(self, m) -> None: ...
    def on_nodeinfo(self, n) -> None: ...
    def on_text(self, m) -> None: ...
    def on_traceroute(self, t) -> None: ...
    def on_link_status(self, connected: bool) -> None: ...
    def on_connection_state(self, state: ConnectionState, detail: str = "") -> None: ...
    def on_local_node_id(self, node_id: str) -> None: ...
    def on_beacon_sent(self) -> None: ...
    def on_tnc_status(self, connected: bool) -> None: ...
    def on_js8call_status(self, connected: bool) -> None: ...
    def on_radio_status(self, status) -> None: ...
    def on_rigctld_connected(self, connected: bool) -> None: ...
    def on_delivery(self, delivery) -> None: ...


def build_source(
    cfg: Config, on_position, on_telemetry, on_nodeinfo, on_text, on_status, on_traceroute=None
):
    """Instantiate the configured primary source (lora/serial/ble/tcp). Does not connect."""
    src_type = cfg.source.type

    if src_type == "lora":
        return MeshtasticSource(
            cfg.source.lora,
            on_position=on_position,
            on_telemetry=on_telemetry,
            on_nodeinfo=on_nodeinfo,
            on_text=on_text,
            on_mqtt_status=on_status,
        )
    kwargs = {
        "on_position": on_position,
        "on_telemetry": on_telemetry,
        "on_nodeinfo": on_nodeinfo,
        "on_text": on_text,
        "on_status": on_status,
        "on_traceroute": on_traceroute,
    }
    if src_type == "serial":
        from meshtop.sources.serial import SerialSource

        return SerialSource(cfg.source, **kwargs)
    if src_type == "ble":
        from meshtop.sources.ble import BleSource

        return BleSource(cfg.source, **kwargs)
    if src_type == "tcp":
        from meshtop.sources.tcp import TcpSource

        return TcpSource(cfg.source, **kwargs)
    raise ValueError(f"Unknown source type: {src_type}")


def start_mqtt_observer(cfg, on_nodeinfo, on_text, factory=MeshtasticSource):
    """Start the passive MQTT node observer if (and only if) ``source.lora.observe`` is set.

    Returns the started source, or None when disabled / failed. Never connects otherwise.
    """
    if not cfg.source.lora.observe:
        return None
    obs_cfg = cfg.source.lora.model_copy(update={"node_id": ""})
    # Forward text only when primary source is not lora (avoids duplicates when
    # both the primary MQTT source and the observer would deliver the same packet).
    obs_text = on_text if cfg.source.type != "lora" else None
    obs = factory(obs_cfg, on_nodeinfo=on_nodeinfo, on_text=obs_text)
    try:
        obs.start()
    except Exception as exc:
        logger.warning(f"MQTT node observer failed: {exc}")
        return None
    return obs


class _MeshSender:
    """Bridge sender for the Meshtastic mesh, over the live interface (or TCP fallback)."""

    def __init__(self, runtime: Runtime) -> None:
        self._rt = runtime

    def send_message(self, dest: str, text: str) -> None:
        from meshtop import mesh_sender

        cfg = self._rt.cfg
        mesh_sender.send_text(cfg.source.lora, cfg.source.port, dest, text, iface=self._rt.iface())


class Runtime:
    def __init__(
        self,
        cfg: Config,
        *,
        source_factory: Callable[..., Any] = build_source,
        observer_factory: Callable[..., Any] = MeshtasticSource,
    ) -> None:
        self.cfg = cfg
        self._source_factory = source_factory
        self._observer_factory = observer_factory
        self._listeners: list[Listener] = []

        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = ConnectionState.IDLE
        self._source: Any = None
        self._observer: Any = None
        self._cancel = threading.Event()  # cancels the connect in progress
        self._stopping = threading.Event()
        self._stopped = False
        self._started = False
        self._threads: list[threading.Thread] = []
        self.fix_gate = LocalFixGate()

        # Sinks (constructed here, opened in start())
        self.aprs_sink = AprsSink(cfg.aprs) if cfg.aprs.enabled else None
        self.nmea_server = NmeaServer(cfg.nmea_server) if cfg.nmea_server.enabled else None
        self.gpsd_sink = GpsdSink(cfg.gpsd) if cfg.gpsd.enabled else None
        self.rigtop_sink = RigtopSink(cfg.rigtop) if cfg.rigtop.enabled else None
        self.sinks = [
            s for s in (self.aprs_sink, self.nmea_server, self.gpsd_sink, self.rigtop_sink) if s
        ]
        if self.aprs_sink:
            self.aprs_sink.on_beacon = lambda: self._emit("on_beacon_sent")

        # Radio sources
        self.tnc_src = None
        self.js8call_src = None
        self.rigctld_mon = None
        if cfg.tnc.enabled:
            from meshtop.sources.aprs_tnc import AprsTncSource

            self.tnc_src = AprsTncSource(
                cfg.tnc,
                on_position=self._on_position,
                on_nodeinfo=lambda n: self._emit("on_nodeinfo", n),
                on_text=self._on_text,
                on_status=lambda ok: self._emit("on_tnc_status", ok),
            )
        if cfg.js8call.enabled:
            from meshtop.sources.js8call import Js8CallSource

            self.js8call_src = Js8CallSource(
                cfg.js8call,
                on_position=self._on_position,
                on_nodeinfo=lambda n: self._emit("on_nodeinfo", n),
                on_text=self._on_text,
                on_status=lambda ok: self._emit("on_js8call_status", ok),
            )
        if cfg.radio.enabled:
            from meshtop.monitors.rigctld import RigctldMonitor

            self.rigctld_mon = RigctldMonitor(
                cfg.radio,
                on_radio_status=lambda s: self._emit("on_radio_status", s),
                on_connected=lambda ok: self._emit("on_rigctld_connected", ok),
            )
        self.radio_sources = [r for r in (self.tnc_src, self.js8call_src, self.rigctld_mon) if r]

        # Bridge
        senders: dict[str, Any] = {"mesh": _MeshSender(self)}
        if self.tnc_src:
            senders["aprs"] = self.tnc_src
        if self.js8call_src:
            senders["js8call"] = self.js8call_src
        self._local_ids: dict[str, set[str]] = {
            "mesh": set(),
            "aprs": {self._call(cfg.tnc.callsign, cfg.tnc.ssid)},
            "js8call": {self._call(cfg.js8call.callsign)},
        }
        self.bridge = MessageBridge(
            cfg.bridge,
            senders,
            local_ids=lambda: self._local_ids,
            on_delivery=self._on_delivery,
        )

    # ------------------------------------------------------------------ views

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def _emit(self, name: str, *args: Any) -> None:
        for lst in list(self._listeners):
            try:
                getattr(lst, name)(*args)
            except Exception as exc:
                logger.warning(f"listener {type(lst).__name__}.{name} failed: {exc}")

    # ------------------------------------------------------------------ state

    @property
    def state(self) -> ConnectionState:
        return self._state

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    def iface(self) -> Any:
        """The live device interface of the primary source, or None."""
        return getattr(self._source, "_iface", None) if self._source else None

    def _set_state(self, state: ConnectionState, detail: str = "") -> None:
        with self._state_lock:
            if self._state is state and not detail:
                return
            self._state = state
        logger.info(f"connection state: {state}{(' — ' + detail) if detail else ''}")
        self._emit("on_connection_state", state, detail)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Open the enabled sinks, radio sources and (opt-in) observer. No primary connect."""
        if self._started:
            return
        self._started = True
        try:
            for sink in self.sinks:
                sink.start()
        except Exception:
            self.stop()
            raise
        for radio in self.radio_sources:
            try:
                radio.start()
            except Exception as exc:
                logger.warning(f"{type(radio).__name__} failed to start: {exc}")
        if self.cfg.source.lora.observe:
            self._spawn("mqtt-obs", self._run_observer)

    def _run_observer(self) -> None:
        obs = start_mqtt_observer(
            self.cfg,
            lambda n: self._emit("on_nodeinfo", n),
            self._on_text,
            factory=self._observer_factory,
        )
        if obs is None:
            return
        with self._state_lock:
            keep = not self._stopping.is_set()
            if keep:
                self._observer = obs
        if not keep:
            self._safe_stop(obs)

    def connect_async(self, on_done: Callable[[str | None], None] | None = None) -> None:
        """Run :meth:`connect` on a worker thread; ``on_done(error)`` is called afterwards."""

        def run() -> None:
            err = self.connect()
            if on_done:
                on_done(err)

        self._spawn("src-connect", run)

    def connect(
        self,
        source_type: str | None = None,
        device: str | None = None,
        attempts: int | None = None,
    ) -> str | None:
        """(Re)connect the primary source with bounded retries. Returns an error or None."""
        with self._connect_lock:
            cancel = threading.Event()
            self._cancel = cancel
            self._teardown_source()
            if self._stopping.is_set():
                return "shutting down"
            if source_type:
                self.cfg.source.type = source_type  # type: ignore[assignment]
                if source_type == "ble":
                    self.cfg.source.ble.device = device or ""
                elif source_type == "serial":
                    self.cfg.source.port = device or ""
                elif source_type == "tcp":
                    self.cfg.source.tcp.host = device or ""
            if self.cfg.source.type == "none":
                self._set_state(ConnectionState.IDLE)
                return None

            total = attempts or self.cfg.source.connect_attempts
            last = ""
            for i in range(total):
                if cancel.is_set() or self._stopping.is_set():
                    self._set_state(ConnectionState.DISCONNECTED, "cancelled")
                    return "cancelled"
                self._set_state(ConnectionState.CONNECTING, f"attempt {i + 1}/{total}")
                src = self._source_factory(
                    self.cfg,
                    self._on_position,
                    lambda m: self._emit("on_telemetry", m),
                    lambda n: self._emit("on_nodeinfo", n),
                    self._on_text,
                    self._on_link_status,
                    on_traceroute=lambda t: self._emit("on_traceroute", t),
                )
                try:
                    src.start()
                except Exception as exc:
                    self._safe_stop(src)
                    last = friendly_error(exc)
                    logger.warning(f"source start failed (attempt {i + 1}/{total}): {exc}")
                    if i + 1 < total and cancel.wait(self.cfg.source.retry_delay):
                        self._set_state(ConnectionState.DISCONNECTED, "cancelled")
                        return "cancelled"
                    continue
                if cancel.is_set() or self._stopping.is_set():
                    self._safe_stop(src)
                    self._set_state(ConnectionState.DISCONNECTED, "cancelled")
                    return "cancelled"
                self._source = src
                self._set_state(ConnectionState.CONNECTED)
                self._drain(src)
                return None
            self._set_state(ConnectionState.FAILED, last)
            return last

    def disconnect(self) -> None:
        """Cancel any connect in progress and close the primary source."""
        self._cancel.set()
        with self._connect_lock:
            self._teardown_source()
            self.cfg.source.type = "none"  # type: ignore[assignment]
            self._set_state(ConnectionState.DISCONNECTED, "disconnected")
            self._emit("on_link_status", False)

    def request_stop(self) -> None:
        """Signal-safe: ask the runtime to shut down (``stop()`` does the work)."""
        self._stopping.set()
        self._cancel.set()

    def wait_stopped(self, poll: float = 0.5) -> None:
        """Block until :meth:`request_stop` / :meth:`stop` (interruptible on Windows)."""
        while not self._stopping.wait(poll):
            pass

    def stop(self) -> None:
        """Idempotent, ordered shutdown; joins worker threads with a timeout."""
        with self._state_lock:
            if self._stopped:
                return
            self._stopped = True
        self.request_stop()
        # A connect blocked inside a source's start() holds this lock; it sees the stop flag
        # when start() returns and closes its own source, so do not wait for it forever.
        if self._connect_lock.acquire(timeout=10):
            try:
                self._teardown_source()
            finally:
                self._connect_lock.release()
        else:
            logger.warning("connect still in progress at shutdown; it will close itself")
        with self._state_lock:
            obs, self._observer = self._observer, None
        if obs is not None:
            self._safe_stop(obs)
        for radio in self.radio_sources:
            self._safe_stop(radio)
        for sink in self.sinks:
            self._safe_stop(sink)
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(timeout=5)
        alive = [t.name for t in self._threads if t.is_alive()]
        if alive:
            logger.warning(f"worker threads still running after stop: {alive}")
        self._set_state(ConnectionState.DISCONNECTED, "stopped")

    def reload_channels(self) -> None:
        for src in (self._source, self._observer):
            if src is not None and hasattr(src, "reload_channels"):
                src.reload_channels()

    # ------------------------------------------------------------------ internals

    def _spawn(self, name: str, target: Callable[[], None]) -> None:
        t = threading.Thread(target=target, daemon=True, name=name)
        self._threads = [x for x in self._threads if x.is_alive()]
        self._threads.append(t)
        t.start()

    @staticmethod
    def _safe_stop(obj: Any) -> None:
        try:
            obj.stop()
        except Exception as exc:
            logger.warning(f"{type(obj).__name__}.stop() failed: {exc}")

    def _teardown_source(self) -> None:
        """Close the primary source. Marks the link down first so its own
        disconnect callback is not mistaken for a lost link (no reconnect loop)."""
        src, self._source = self._source, None
        if src is None:
            return
        with self._state_lock:
            if self._state is ConnectionState.CONNECTED:
                self._state = ConnectionState.DISCONNECTED
        self._safe_stop(src)

    def _drain(self, src: Any) -> None:
        """Replay the device's node database through the normal callbacks."""
        iface = getattr(src, "_iface", None)
        if not iface:
            return
        from meshtop.sources._mesh_decode import fire_initial_nodes

        fire_initial_nodes(
            iface,
            on_position=self._on_position,
            on_nodeinfo=lambda n: self._emit("on_nodeinfo", n),
            on_telemetry=lambda m: self._emit("on_telemetry", m),
            source_tag=self.cfg.source.type,
            on_my_node_id=self._set_local_node_id,
        )

    def _set_local_node_id(self, nid: str) -> None:
        self.fix_gate.local_node_id = nid
        self._local_ids["mesh"] = {nid}
        self._emit("on_local_node_id", nid)

    @staticmethod
    def _call(callsign: str, ssid: int = 0) -> str:
        return f"{callsign}-{ssid}" if ssid else callsign

    def _on_position(self, pos: Position) -> bool:
        """Feed GPS outputs/beacons; only a trusted fresh local fix qualifies."""
        if not self.fix_gate.accept(pos):
            logger.debug(
                f"position from {pos.node_id or '?'} ({pos.source or '?'}) not a usable "
                f"local fix — not forwarded to GPS outputs"
            )
            return False
        for sink in self.sinks:
            sink.send(pos)
        if self.tnc_src:
            self.tnc_src.update_position(pos)
        self._emit("on_position", pos)
        return True

    def _on_text(self, m) -> None:
        self._emit("on_text", m)
        self.bridge.route(m)

    def _on_delivery(self, d) -> None:
        logger.info(
            f"bridge #{d.id} {d.route.source}→{d.route.target} "
            f"[{d.state}] attempts={d.attempts} {d.error}".rstrip()
        )
        self._emit("on_delivery", d)

    def _on_link_status(self, connected: bool) -> None:
        self._emit("on_link_status", connected)
        if connected or self._stopping.is_set():
            return
        with self._state_lock:
            was_up = self._state is ConnectionState.CONNECTED
            if was_up:
                self._state = ConnectionState.DISCONNECTED
        if not was_up:
            return
        logger.warning("primary source link lost")
        self._emit("on_connection_state", ConnectionState.DISCONNECTED, "link lost")
        if self.cfg.source.auto_reconnect:
            self._spawn("src-reconnect", lambda: self.connect())
