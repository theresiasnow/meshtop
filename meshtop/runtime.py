"""UI-independent runtime shared by the console and the TUI.

The runtime owns everything that is not a view: the sinks, the radio sources, the message
bridge, the local-fix gate, the primary Meshtastic source (with a bounded, cancellable
connect), and the opt-in MQTT observer. Views (console, TUI) implement :class:`Listener`
and are fed identically; they never start or stop adapters themselves.

Nothing connects until it is configured: ``start()`` opens only enabled sinks / radio
sources / the opted-in observer, and the primary source connects only on ``connect()``.
"""

from __future__ import annotations

import queue
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from loguru import logger

from meshtop.bridge import MessageBridge
from meshtop.config import Config
from meshtop.gateway import GatewayFacts, mesh_facts
from meshtop.local_fix import LocalFixGate
from meshtop.position import Position
from meshtop.sinks.aprs import AprsSink
from meshtop.sinks.gpsd import GpsdSink
from meshtop.sinks.nmea_server import NmeaServer
from meshtop.sinks.rigtop import RigtopSink
from meshtop.sources.meshtastic import MeshtasticSource

_MAX_RECONNECT_CYCLES = 10  # consecutive auto-reconnect cycles before giving up
_RECONNECT_BACKOFF_CAP = 300.0  # seconds; ceiling for the pre-cycle backoff delay
_STABLE_LINK_SECS = 60.0  # a link up this long resets the reconnect-cycle counter
_BRIDGE_QUEUE = 200  # messages waiting for the bridge worker; beyond this they are dropped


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


ACK_TIMEOUT_S = 120.0  # no acknowledgement this long after sending: the message is "expired"
MAX_TEXT_BYTES = 200
_NODE_ID = re.compile(r"![0-9a-f]{8}")  # used with fullmatch: "$" would allow a trailing newline
_BROADCAST_ID = "!ffffffff"
_UNSET_ID = "!00000000"  # node number 0 is "no node", never a destination


class MeshSendError(Exception):
    """A mesh send was refused or failed. ``code`` is stable; ``record`` is the failed message
    when one was recorded."""

    def __init__(self, code: str, message: str, record: Any = None) -> None:
        super().__init__(message)
        self.code, self.record = code, record


def _node_num(node_id: Any) -> int | None:
    """``!aabbccdd`` -> its number, or None for anything else."""
    if isinstance(node_id, str) and _NODE_ID.fullmatch(node_id):
        return int(node_id[1:], 16)
    return None


class _Pending:
    """One send awaiting its record, shared with the library's response callback.

    A response can arrive before the record exists (the reader thread is separate): it is buffered
    here and applied once the record is attached."""

    def __init__(self, dest: str) -> None:
        self.dest = dest
        self.msg_id = ""
        self._lock = threading.Lock()
        self._early: list[dict] = []

    def buffer(self, p: dict) -> bool:
        """True when the record is not attached yet and ``p`` was kept for later."""
        with self._lock:
            if self.msg_id:
                return False
            self._early.append(p)
            return True

    def attach(self, msg_id: str) -> list[dict]:
        with self._lock:
            self.msg_id = msg_id
            early, self._early = self._early, []
            return early


def _app_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("meshtop")
    except PackageNotFoundError:
        return "unknown"


class ConnectionState(StrEnum):
    IDLE = "idle"  # no primary source configured / never connected
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"  # was connected (or user disconnected)
    FAILED = "failed"  # bounded connect attempts exhausted


class Listener:
    """A view of runtime events. Override what you need; callbacks arrive on worker threads."""

    def on_position(self, pos) -> None: ...
    def on_observed_position(self, pos) -> None: ...  # any position that is not the local fix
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
    def on_aprsd_status(self, status) -> None: ...
    def on_bridge_dropped(self, queue_dropped: int, rate_dropped: int) -> None: ...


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
    """Bridge sender for the Meshtastic mesh, over the live interface.

    Only an MQTT primary source (which has no interface of its own) with a configured
    ``device_host`` may fall back to a fresh TCP interface; otherwise a missing live
    interface means the link is down and the send must fail, not open a new connection.
    """

    def __init__(self, runtime: Runtime) -> None:
        self._rt = runtime

    def send_message(self, dest: str, text: str) -> None:
        from meshtop import mesh_sender

        cfg = self._rt.cfg
        iface = self._rt.iface()
        if iface is None and not (cfg.source.type == "lora" and cfg.source.lora.device_host):
            raise ConnectionError("mesh link down")
        mesh_sender.send_text(cfg.source.lora, cfg.source.port, dest, text, iface=iface)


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
        # Local import: meshtop.state subclasses Listener, defined above.
        from meshtop.state import MeshState

        # The runtime always holds the mesh facts, so headless and TUI runs see the same state.
        # Registered first: any view that reads it on an event finds it already updated.
        self.mesh = MeshState()
        self.add_listener(self.mesh)

        self._send_lock = threading.Lock()  # serialises sends and hands each its packet id
        self._ack_timers: dict[str, threading.Timer] = {}
        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = ConnectionState.IDLE
        self._source: Any = None
        self._observer: Any = None
        self._cancel = threading.Event()  # cancels the connect in progress
        self._epoch = 0  # bumped by every connect/disconnect/stop request (guarded by _state_lock)
        self._source_gen = (
            0  # identifies the current source; late callbacks of old ones are ignored
        )
        self._reconnect_cycles = 0  # consecutive auto-reconnect cycles without a stable link
        self._connected_at: float | None = None  # monotonic time the link last became CONNECTED
        self._stopping = threading.Event()
        self._stopped = False
        self._started = False
        self._threads: list[threading.Thread] = []
        self._bridge_q: queue.Queue = queue.Queue(maxsize=_BRIDGE_QUEUE)
        self.bridge_dropped = 0  # messages the full bridge queue refused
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

        # Opt-in local read-only API. Construction opens nothing: start() reads the token and binds.
        self.api_server = None
        if cfg.api.enabled:
            from meshtop.api.server import ApiServer

            self.api_server = ApiServer(
                cfg.api,
                self.mesh,
                app_version=_app_version(),
                source_type=lambda: self.cfg.source.type,
                observer=cfg.source.lora.observe,
                send=self.send_mesh_text,
            )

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
        self.aprsd_inbound = None
        if cfg.aprsd.inbound:  # construction never touches the network
            from meshtop.sources.aprsd_api import AprsdInbound

            self.aprsd_inbound = AprsdInbound(
                cfg.aprsd,
                on_message=self._on_aprsd_message,
                on_settle=lambda mid, state, detail: self.bridge.settle_remote(
                    "aprs", mid, state, detail
                ),
                on_status=self._on_aprsd_status,
            )
        self.radio_sources = [
            r for r in (self.tnc_src, self.js8call_src, self.rigctld_mon, self.aprsd_inbound) if r
        ]

        # Bridge
        senders: dict[str, Any] = {"mesh": _MeshSender(self)}
        if self.tnc_src:
            senders["aprs"] = self.tnc_src
        self.aprsd_sender = None
        if cfg.aprsd.enabled:  # construction never touches the network
            from meshtop.sources.aprsd_api import AprsdSender

            self.aprsd_sender = AprsdSender(cfg.aprsd)
            senders["aprs"] = self.aprsd_sender
        if self.js8call_src:
            senders["js8call"] = self.js8call_src
        self._local_ids: dict[str, set[str]] = {
            "mesh": set(),
            # With APRSd inbound the station callsign is APRSd's, learned from GET /v1; until
            # then nothing is "addressed to us" (fail closed).
            "aprs": set() if cfg.aprsd.inbound else {self._call(cfg.tnc.callsign, cfg.tnc.ssid)},
            "js8call": {self._call(cfg.js8call.callsign)},
        }
        self.bridge = MessageBridge(
            cfg.bridge,
            senders,
            local_ids=lambda: self._local_ids,
            on_delivery=self._on_delivery,
            on_rate_drop=self._on_bridge_dropped,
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
        """The live device interface of the primary source, or None unless CONNECTED."""
        src = self._source
        if src is None or self._state is not ConnectionState.CONNECTED:
            return None
        return getattr(src, "_iface", None)

    @staticmethod
    def _bound(sink, configured: int) -> int:
        # A started listener reports the port it really bound (config may say 0).
        return sink.port if sink is not None else configured

    def active_summary(self) -> list[str]:
        """Short, secret-free lines describing what this runtime will transmit/connect to."""
        cfg = self.cfg
        lines: list[str] = []
        if cfg.tnc.enabled:
            base = f"TNC KISS {cfg.tnc.host}:{cfg.tnc.port}"
            if cfg.tnc.beacon_interval > 0:
                lines.append(f"{base} — APRS beacon every {cfg.tnc.beacon_interval}s")
            else:
                lines.append(f"{base} — no beacon")
        if cfg.aprsd.enabled:
            lines.append(f"APRSd messaging {cfg.aprsd.url} route={cfg.aprsd.route} (outbound)")
        if cfg.aprsd.inbound:
            lines.append(f"APRSd inbound {cfg.aprsd.url} (read-only: messages, ACKs, route state)")
        if cfg.js8call.enabled:
            lines.append(f"JS8Call {cfg.js8call.host}:{cfg.js8call.port}")
        if cfg.radio.enabled:
            lines.append(f"rigctld {cfg.radio.host}:{cfg.radio.port}")
        if cfg.aprs.enabled:
            lines.append(f"APRS-IS beacon -> {cfg.aprs.server}:{cfg.aprs.port}")
        if cfg.nmea_server.enabled:
            port = self._bound(self.nmea_server, cfg.nmea_server.port)
            lines.append(f"NMEA server {cfg.nmea_server.host}:{port}")
        if cfg.gpsd.enabled:
            port = self._bound(self.gpsd_sink, cfg.gpsd.port)
            lines.append(f"gpsd server {cfg.gpsd.host}:{port}")
        if cfg.rigtop.enabled:
            port = self._bound(self.rigtop_sink, cfg.rigtop.port)
            lines.append(f"rigtop server {cfg.rigtop.host}:{port}")
        if cfg.api.enabled:
            port = self._bound(self.api_server, cfg.api.port)
            mode = "send enabled" if cfg.api.allow_send else "read-only"
            lines.append(f"local API {cfg.api.host}:{port} ({mode})")
        if cfg.bridge.routes:
            lines.append(f"bridge routes: {len(cfg.bridge.routes)}")
        gw = cfg.bridge.gateway
        if gw.aprs_to_mesh:
            lines.append(
                f"gateway APRS -> mesh ON (new messages up to {gw.max_age_s}s old, "
                f"{gw.aprs_to_mesh_per_min}/min per route)"
            )
        if gw.mesh_to_aprs:
            ch = ", ".join(gw.allowed_channels) or "none"
            direct = sum(1 for r in cfg.bridge.routes if r.publish_direct_messages)
            lines.append(
                f"gateway mesh -> APRS ON: broadcasts on channel(s) {ch}; "
                f"{direct} route(s) publish direct messages"
            )
        lora = cfg.source.lora
        if lora.observe:
            lines.append(f"MQTT observer: {lora.broker}:{lora.port}")
        if cfg.source.type == "lora":
            lines.append(f"MQTT source: {lora.broker}:{lora.port}")
        return lines

    def _preempt(self, *, signal_safe: bool = False) -> int:
        """Invalidate every connect in progress or queued: bump the epoch, set the cancel event.

        Returns the new epoch. ``signal_safe`` skips the lock (used from ``request_stop``).
        """
        if signal_safe:
            self._epoch += 1
            self._cancel.set()
            return self._epoch
        with self._state_lock:
            self._epoch += 1
            self._cancel.set()
            return self._epoch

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
            if self.api_server:
                self.api_server.start()
        except Exception:
            self.stop()
            raise
        for radio in self.radio_sources:
            try:
                radio.start()
            except Exception as exc:
                logger.warning(f"{type(radio).__name__} failed to start: {exc}")
        if self.cfg.bridge.routes:
            self._spawn("bridge", self._bridge_worker)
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
        """(Re)connect the primary source with bounded retries. Returns an error or None.

        Pre-empts any connect/auto-reconnect already running or queued on the lock.
        """
        with self._state_lock:
            self._reconnect_cycles = 0  # an interactive connect starts a fresh backoff history
        return self._connect(source_type, device, attempts, None)

    def _connect(
        self,
        source_type: str | None,
        device: str | None,
        attempts: int | None,
        expect_epoch: int | None,
    ) -> str | None:
        """Body of :meth:`connect`. ``expect_epoch`` is set by auto-reconnect: it does not
        pre-empt anyone, and is cancelled by any later connect/disconnect/stop instead."""
        my_epoch = self._preempt() if expect_epoch is None else expect_epoch
        with self._connect_lock:
            if self._stopping.is_set():
                self._teardown_source()
                return "shutting down"
            with self._state_lock:
                if self._epoch != my_epoch:
                    return "cancelled"
                cancel = threading.Event()
                self._cancel = cancel
            self._teardown_source()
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

            def cancelled() -> bool:
                return cancel.is_set() or self._stopping.is_set() or self._epoch != my_epoch

            for i in range(total):
                if cancelled():
                    self._set_state(ConnectionState.DISCONNECTED, "cancelled")
                    return "cancelled"
                self._set_state(ConnectionState.CONNECTING, f"attempt {i + 1}/{total}")
                # Fail closed: until _drain() reads the new device's id, nothing is "local".
                self._reset_identity()
                with self._state_lock:
                    self._source_gen += 1
                    gen = self._source_gen
                src = self._source_factory(
                    self.cfg,
                    self._on_position,
                    lambda m: self._emit("on_telemetry", m),
                    lambda n: self._emit("on_nodeinfo", n),
                    self._on_text,
                    lambda ok, g=gen: self._on_link_status(ok, g),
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
                if cancelled():
                    self._safe_stop(src)
                    self._set_state(ConnectionState.DISCONNECTED, "cancelled")
                    return "cancelled"
                self._source = src
                self._connected_at = time.monotonic()
                self._set_state(ConnectionState.CONNECTED)
                self._drain(src)
                return None
            self._set_state(ConnectionState.FAILED, last)
            return last

    def disconnect(self) -> None:
        """Cancel any connect in progress or queued, and close the primary source."""
        self._preempt()
        with self._connect_lock:
            self._teardown_source()
            self.cfg.source.type = "none"  # type: ignore[assignment]
            self._set_state(ConnectionState.DISCONNECTED, "disconnected")
            self._emit("on_link_status", False)

    def request_stop(self) -> None:
        """Signal-safe: ask the runtime to shut down (``stop()`` does the work)."""
        self._stopping.set()
        self._preempt(signal_safe=True)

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
        if self.api_server:
            self._safe_stop(self.api_server)
        for timer in list(self._ack_timers.values()):
            timer.cancel()
            timer.join(timeout=1)
        self._ack_timers.clear()
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(timeout=5)
        alive = [t.name for t in self._threads if t.is_alive()]
        if alive:
            logger.warning(f"worker threads still running after stop: {alive}")
        self._set_state(ConnectionState.DISCONNECTED, "stopped")

    # ------------------------------------------------------------------ sending

    def send_mesh_text(
        self,
        dest: str,
        text: str,
        channel_index: int = 0,
        *,
        allow_broadcast: bool = False,
        ack_timeout: float = ACK_TIMEOUT_S,
    ):
        """Send one text message over the live device link and track its delivery.

        Only the live interface is used: with the link down this refuses, it never opens another
        connection. ``dest`` must be one node (``!`` + 8 lowercase hex digits); the broadcast
        address is refused, and ``^all`` only when the caller (the operator at the keyboard) says
        ``allow_broadcast``. Returns the recorded ``MessageRecord`` (state ``queued_to_radio``:
        written to the device, not proof it went on air). Raises :class:`MeshSendError`.
        """
        from meshtop.textutil import strip_controls

        text = strip_controls(text)
        if dest.startswith("!"):
            dest = dest.lower()  # node ids are case-insensitive hex; the library wants lowercase
        broadcast = dest == "^all"
        if broadcast and not allow_broadcast:
            raise MeshSendError("invalid_destination", "broadcast is not allowed")
        if not broadcast:
            if not _NODE_ID.fullmatch(dest) or dest in (_BROADCAST_ID, _UNSET_ID):
                raise MeshSendError("invalid_destination", "dest must be one node: !xxxxxxxx")
            local = self.mesh.local_node_id.lower()
            if not local:
                # Without our own id the "not to ourselves" rule cannot be enforced: fail closed.
                raise MeshSendError("transport_unavailable", "the local node is not identified yet")
            if dest == local:
                raise MeshSendError("invalid_destination", "dest is this station's own node")
        if not 0 <= channel_index <= 7:
            raise MeshSendError("invalid_channel", "channel_index must be 0-7")
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError:  # e.g. a lone surrogate from JSON "\\ud800"
            raise MeshSendError("invalid_text", "text is not valid Unicode") from None
        if not 1 <= size <= MAX_TEXT_BYTES or "\x00" in text:
            raise MeshSendError("invalid_text", f"text must be 1-{MAX_TEXT_BYTES} bytes")

        with self._send_lock:
            iface = self.iface()
            if iface is None:
                raise MeshSendError("transport_unavailable", "the mesh link is down")
            pending = _Pending(dest)
            try:
                from meshtastic import portnums_pb2

                # sendData, not sendText: only sendData can ask for plain ACKs to reach the callback
                packet = iface.sendData(
                    text.encode("utf-8"),
                    destinationId=dest,
                    portNum=portnums_pb2.PortNum.TEXT_MESSAGE_APP,
                    wantAck=not broadcast,  # a broadcast has no destination to ACK it
                    onResponse=lambda p: self._on_mesh_response(pending, p),
                    onResponseAckPermitted=True,
                    channelIndex=channel_index,
                )
            except (Exception, SystemExit) as exc:  # the library calls sys.exit on some errors
                logger.warning(f"mesh send failed: {type(exc).__name__}: {exc}")
                failed = self.mesh.add_outbound(
                    dest=dest,
                    text=text,
                    channel_index=channel_index,
                    state="failed",
                    detail=type(exc).__name__,
                )
                # Fixed text: the exception may name a port, host or errno a client must not see.
                raise MeshSendError(
                    "transmit_failed", "the device refused the write", failed
                ) from exc
            rec = self.mesh.add_outbound(
                dest=dest,
                text=text,
                channel_index=channel_index,
                state="queued_to_radio",
                native_id=str(getattr(packet, "id", "") or ""),
            )
            self._arm_ack_timer(rec.id, ack_timeout)
        # Responses that raced the record above were buffered; apply them in order now.
        for early in pending.attach(rec.id):
            self._apply_response(pending, early)
        return rec

    def _on_mesh_response(self, pending: _Pending, p: dict) -> None:
        """A response from the device library. Runs on its reader thread, so it never waits on
        the send lock: a response that beats the record's creation is buffered instead."""
        decoded = p.get("decoded") or {}
        if decoded.get("portnum") != "ROUTING_APP" and "routing" not in decoded:
            return  # a data reply, not an acknowledgement
        if pending.buffer(p):
            return
        self._apply_response(pending, p)

    def _apply_response(self, pending: _Pending, p: dict) -> None:
        msg_id = pending.msg_id
        decoded = p.get("decoded") or {}
        reason = (decoded.get("routing") or {}).get("errorReason", "NONE")
        if reason != "NONE":
            self.mesh.set_message_state(msg_id, "failed", str(reason))
            self._cancel_ack_timer(msg_id)
            return
        sender = p.get("from")
        if not isinstance(sender, int):
            sender = _node_num(p.get("fromId"))
        # Only the destination's own ACK is delivery. An ACK from our own node is the implicit
        # one (a neighbour was heard rebroadcasting it): on its way, not confirmed. Anything we
        # cannot attribute is never claimed as delivered.
        if sender is not None and sender == _node_num(pending.dest):
            self.mesh.set_message_state(msg_id, "acked")
            self._cancel_ack_timer(msg_id)
            return
        self.mesh.set_message_state(msg_id, "relayed")
        # The library drops a response handler once it has fired, which would lose the
        # destination's own ACK after an implicit one: ask it to keep listening.
        request_id = decoded.get("requestId")
        add = getattr(self.iface(), "_addResponseHandler", None)
        if add is not None and request_id is not None and pending.dest != "^all":
            try:
                add(request_id, lambda q: self._on_mesh_response(pending, q), ackPermitted=True)
            except Exception as exc:
                logger.debug(f"could not keep listening for an ACK: {exc}")

    def _arm_ack_timer(self, msg_id: str, timeout: float) -> None:
        def fire() -> None:
            self._ack_timers.pop(msg_id, None)
            rec = self.mesh.message(msg_id)
            if rec and rec.peer == "^all" and rec.state == "relayed":
                return  # a broadcast can only ever be implicitly ACKed: that is as good as it gets
            self.mesh.set_message_state(msg_id, "expired")

        timer = threading.Timer(timeout, fire)
        timer.daemon = True
        self._ack_timers[msg_id] = timer
        timer.start()

    def _cancel_ack_timer(self, msg_id: str) -> None:
        timer = self._ack_timers.pop(msg_id, None)
        if timer is not None:
            timer.cancel()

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
        with self._state_lock:
            self._source_gen += 1  # late callbacks of the closing source are now stale
        self._reset_identity()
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

    def _reset_identity(self) -> None:
        """Forget the previous device's node id so the gate and bridge fail closed."""
        self.fix_gate.local_node_id = ""
        self._local_ids["mesh"] = set()
        self._emit("on_local_node_id", "")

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
            self._emit("on_observed_position", pos)
            return False
        for sink in self.sinks:
            sink.send(pos)
        if self.tnc_src:
            self.tnc_src.update_position(pos)
        self._emit("on_position", pos)
        return True

    def _on_text(self, m) -> None:
        self._emit("on_text", m)
        self._enqueue(m, mesh_facts(m) if m.source_type == "mesh" else None)

    def _enqueue(self, m, facts: GatewayFacts | None = None) -> None:
        """Hand a message to the bridge worker. Never blocks: a source's receive callback must
        not wait for a slow sender (APRSd down, a stalled mesh link). Only a message a route names
        is queued, so unrelated traffic can not crowd out one that matters; one the full queue
        refuses is recorded as a failed delivery for each matching route (visible in the log)."""
        if not self.bridge.has_route_for(m):
            return
        try:
            self._bridge_q.put_nowait((m, facts))
        except queue.Full:
            self.bridge_dropped += 1
            logger.warning(f"bridge queue full: dropped a message from {m.from_id}")
            self.bridge.record_drop(m, "bridge queue full")
            self._on_bridge_dropped()

    def _on_bridge_dropped(self) -> None:
        self._emit("on_bridge_dropped", self.bridge_dropped, self.bridge.policy.rate_dropped)

    def _bridge_worker(self) -> None:
        while not self._stopping.is_set():
            try:
                m, facts = self._bridge_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.bridge.route(m, facts)
            except Exception as exc:  # one bad message must not end forwarding
                logger.warning(f"bridge failed on a message from {m.from_id}: {exc}")

    def _on_aprsd_message(self, m, live: bool) -> None:
        """An inbound APRS message from APRSd: always shown. The adapter only reports facts about
        it; whether it may cross to the mesh is decided by the bridge's gateway policy."""
        self._emit("on_text", m)
        age = (datetime.now(UTC) - m.timestamp).total_seconds()
        self._enqueue(
            m,
            GatewayFacts(
                from_aprsd=True,
                live=live,
                age_known=m.timestamp_known,
                age_s=age if m.timestamp_known else 0.0,
            ),
        )

    def _on_aprsd_status(self, status) -> None:
        if status.callsign:
            self._local_ids["aprs"] = {status.callsign}
        self._emit("on_aprsd_status", status)

    def _on_delivery(self, d) -> None:
        logger.info(
            f"bridge #{d.id} {d.route.source}→{d.route.target} "
            f"[{d.label}] attempts={d.attempts} {d.error}".rstrip()
        )
        self._emit("on_delivery", d)

    def _on_link_status(self, connected: bool, gen: int | None = None) -> None:
        if gen is not None and gen != self._source_gen:
            return  # a closed/replaced source reporting late; says nothing about the current one
        self._emit("on_link_status", connected)
        if self._stopping.is_set():
            return
        if connected:
            # A transport that recovers by itself (e.g. paho reconnecting MQTT). The initial
            # on_status(True) fired inside start() sees _source still None: no state change.
            with self._state_lock:
                recovered = self._source is not None and self._state is ConnectionState.DISCONNECTED
                if recovered:
                    self._state = ConnectionState.CONNECTED
                    self._connected_at = time.monotonic()
            if recovered:
                logger.info("primary source link restored")
                self._emit("on_connection_state", ConnectionState.CONNECTED, "link restored")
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
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        """Start one auto-reconnect cycle, with backoff across cycles and a hard cap."""
        with self._state_lock:
            stable = (
                self._connected_at is not None
                and time.monotonic() - self._connected_at >= _STABLE_LINK_SECS
            )
            if stable:
                self._reconnect_cycles = 0
            cycles = self._reconnect_cycles
            give_up = cycles >= _MAX_RECONNECT_CYCLES
            if not give_up:
                self._reconnect_cycles += 1
            epoch = self._epoch
            cancel = self._cancel
        if give_up:
            logger.warning(f"auto-reconnect: giving up after {_MAX_RECONNECT_CYCLES} cycles")
            self._set_state(
                ConnectionState.FAILED, f"giving up after {_MAX_RECONNECT_CYCLES} reconnect cycles"
            )
            return
        delay = min(self.cfg.source.retry_delay * 2**cycles, _RECONNECT_BACKOFF_CAP)

        def run() -> None:
            # Wait out the backoff; any connect/disconnect/stop in the meantime cancels it.
            if delay > 0 and cancel.wait(delay):
                return
            if self._stopping.is_set() or self._epoch != epoch:
                return
            self._connect(None, None, None, epoch)

        self._spawn("src-reconnect", run)
