import signal
import sys
import threading
import time
from pathlib import Path

import typer
from loguru import logger
from rich.console import Console

from meshtop.bridge import MessageBridge
from meshtop.config import load_config
from meshtop.local_fix import LocalFixGate
from meshtop.position import Position
from meshtop.sinks.aprs import AprsSink
from meshtop.sinks.gpsd import GpsdSink
from meshtop.sinks.nmea_server import NmeaServer
from meshtop.sinks.rigtop import RigtopSink
from meshtop.sources._mesh_decode import get_local_node_id
from meshtop.sources.meshtastic import DeviceMetrics, MeshtasticSource, NodeInfo, TextMessage

app = typer.Typer(help="GPS bridge -- Meshtastic device to pi-star / APRS / gpsd / rigtop")
console = Console()


def _friendly_error(exc: Exception) -> str:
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


def _build_source(
    cfg, on_position, on_telemetry, on_nodeinfo, on_text, on_status, on_traceroute=None
):
    """Instantiate and return the configured source (lora/serial/ble)."""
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
    if src_type == "serial":
        from meshtop.sources.serial import SerialSource

        return SerialSource(
            cfg.source,
            on_position=on_position,
            on_telemetry=on_telemetry,
            on_nodeinfo=on_nodeinfo,
            on_text=on_text,
            on_status=on_status,
            on_traceroute=on_traceroute,
        )
    if src_type == "ble":
        from meshtop.sources.ble import BleSource

        return BleSource(
            cfg.source,
            on_position=on_position,
            on_telemetry=on_telemetry,
            on_nodeinfo=on_nodeinfo,
            on_text=on_text,
            on_status=on_status,
            on_traceroute=on_traceroute,
        )
    if src_type == "tcp":
        from meshtop.sources.tcp import TcpSource

        return TcpSource(
            cfg.source,
            on_position=on_position,
            on_telemetry=on_telemetry,
            on_nodeinfo=on_nodeinfo,
            on_text=on_text,
            on_status=on_status,
            on_traceroute=on_traceroute,
        )
    raise ValueError(f"Unknown source type: {src_type}")


_OPT_CONFIG = typer.Option(
    Path("meshtop.toml"), "--config", "-c", metavar="FILE", help="Config file"
)
_OPT_SOURCE = typer.Option(None, "--source", "-s", help="Source type (serial|ble|lora)")
_OPT_PORT = typer.Option(None, "--port", "-p", help="Serial port (e.g. COM3)")
_OPT_BLE = typer.Option(None, "--ble-device", help="BLE device name or address")
_OPT_NOTUI = typer.Option(False, "--no-tui", help="Plain console output (no TUI)")
_OPT_DEBUG = typer.Option(False, "--debug", help="Enable debug logging")


@app.command()
def main(
    config: Path = _OPT_CONFIG,
    source: str | None = _OPT_SOURCE,
    port: str | None = _OPT_PORT,
    ble_device: str | None = _OPT_BLE,
    no_tui: bool = _OPT_NOTUI,
    debug: bool = _OPT_DEBUG,
) -> None:
    tui = not no_tui

    cfg = load_config(config)

    if tui:
        logger.remove()
        log_level = "DEBUG" if debug else "INFO"
        logger.add("meshtop.log", level=log_level, rotation="1 MB", retention=3)
    elif debug:
        logger.remove()
        logger.add(sys.stderr, level="DEBUG")

    if source:
        cfg.source.type = source  # type: ignore[assignment]
    if port:
        cfg.source.port = port
    if ble_device:
        cfg.source.ble.device = ble_device

    # Start sinks
    sinks = []
    aprs_sink: AprsSink | None = None
    nmea_server: NmeaServer | None = None
    gpsd_sink: GpsdSink | None = None
    rigtop_sink: RigtopSink | None = None

    if cfg.aprs.enabled:
        aprs_sink = AprsSink(cfg.aprs)
        aprs_sink.start()
        sinks.append(aprs_sink)

    if cfg.nmea_server.enabled:
        nmea_server = NmeaServer(cfg.nmea_server)
        nmea_server.start()
        sinks.append(nmea_server)

    if cfg.gpsd.enabled:
        gpsd_sink = GpsdSink(cfg.gpsd)
        gpsd_sink.start()
        sinks.append(gpsd_sink)

    if cfg.rigtop.enabled:
        rigtop_sink = RigtopSink(cfg.rigtop)
        rigtop_sink.start()
        sinks.append(rigtop_sink)

    # Start radio sources
    tnc_src = None
    js8call_src = None
    rigctld_mon = None

    if cfg.tnc.enabled:
        from meshtop.sources.aprs_tnc import AprsTncSource

        tnc_src = AprsTncSource(cfg.tnc)

    if cfg.js8call.enabled:
        from meshtop.sources.js8call import Js8CallSource

        js8call_src = Js8CallSource(cfg.js8call)

    if cfg.radio.enabled:
        from meshtop.monitors.rigctld import RigctldMonitor

        rigctld_mon = RigctldMonitor(cfg.radio)

    fix_gate = LocalFixGate()

    def _dispatch_position(pos: Position) -> bool:
        """Feed GPS outputs/beacons; only a trusted fresh local fix qualifies."""
        if not fix_gate.accept(pos):
            logger.debug(
                f"position from {pos.node_id or '?'} ({pos.source or '?'}) not a usable "
                f"local fix — not forwarded to GPS outputs"
            )
            return False
        if aprs_sink:
            aprs_sink.send(pos)
        if nmea_server:
            nmea_server.send(pos)
        if gpsd_sink:
            gpsd_sink.send(pos)
        if rigtop_sink:
            rigtop_sink.send(pos)
        if tnc_src:
            tnc_src.update_position(pos)
        return True

    if tui:
        from meshtop.tui import MeshtopApp

        tui_app = MeshtopApp(
            cfg,
            aprs=aprs_sink,
            nmea=nmea_server,
            gpsd=gpsd_sink,
            rigtop=rigtop_sink,
            tnc=tnc_src,
            js8call=js8call_src,
            rigctld=rigctld_mon,
            serial_port=cfg.source.port,
        )
        if aprs_sink:
            aprs_sink.on_beacon = tui_app.on_beacon_sent

        def on_position(pos: Position) -> None:
            # Remote observations must not become the "local position" shown/sent by the TUI
            if _dispatch_position(pos):
                tui_app.on_position(pos)

        def on_telemetry(m: DeviceMetrics) -> None:
            tui_app.on_telemetry(m)

        def on_nodeinfo(n: NodeInfo) -> None:
            tui_app.on_nodeinfo(n)

        # Bridge: routes messages between radio and mesh sources
        class _MeshSender:
            def send_message(self, dest: str, text: str) -> None:
                from meshtop import mesh_sender

                iface = tui_app._get_iface() if tui_app._get_iface else None
                mesh_sender.send_text(cfg.source.lora, cfg.source.port, dest, text, iface=iface)

        _bridge_senders: dict = {"mesh": _MeshSender()}
        if tnc_src:
            _bridge_senders["aprs"] = tnc_src
        if js8call_src:
            _bridge_senders["js8call"] = js8call_src

        def _station_calls(callsign: str, ssid: int = 0) -> set[str]:
            return {f"{callsign}-{ssid}" if ssid else callsign}

        local_ids: dict[str, set[str]] = {
            "mesh": set(),
            "aprs": _station_calls(cfg.tnc.callsign, cfg.tnc.ssid),
            "js8call": _station_calls(cfg.js8call.callsign),
        }

        def _log_delivery(d) -> None:
            logger.info(
                f"bridge #{d.id} {d.route.source}→{d.route.target} "
                f"[{d.state}] attempts={d.attempts} {d.error}".rstrip()
            )

        bridge = MessageBridge(
            cfg.bridge, _bridge_senders, local_ids=lambda: local_ids, on_delivery=_log_delivery
        )

        def on_text(m: TextMessage) -> None:
            tui_app.on_text(m)
            bridge.route(m)

        def on_traceroute(t) -> None:
            tui_app.on_traceroute(t)

        def on_status(connected: bool) -> None:
            tui_app.on_mqtt_status(connected)

        src_ref: list = [None]

        def _set_local_node_id(nid: str) -> None:
            fix_gate.local_node_id = nid
            tui_app._local_node_id = nid
            local_ids["mesh"] = {nid}

        def _drain(src) -> None:
            """Fire nodeinfo/position/telemetry from the interface node DB.
            Must run from a background thread while the TUI event loop is live.
            """
            from meshtop.sources._mesh_decode import fire_initial_nodes

            if hasattr(src, "_iface") and src._iface:
                fire_initial_nodes(
                    src._iface,
                    on_position=on_position,
                    on_nodeinfo=on_nodeinfo,
                    on_telemetry=on_telemetry,
                    source_tag=cfg.source.type,
                    on_my_node_id=_set_local_node_id,
                )

        def on_connect(source_type: str, device: str) -> str | None:
            if src_ref[0] is not None:
                src_ref[0].stop()
                src_ref[0] = None
            cfg.source.type = source_type  # type: ignore[assignment]
            if source_type == "ble":
                cfg.source.ble.device = device
            elif source_type == "serial":
                cfg.source.port = device
            elif source_type == "tcp":
                cfg.source.tcp.host = device
            new_src = _build_source(
                cfg,
                on_position,
                on_telemetry,
                on_nodeinfo,
                on_text,
                on_status,
                on_traceroute=on_traceroute,
            )
            try:
                new_src.start()
            except Exception as exc:
                try:
                    new_src.stop()
                except Exception:
                    pass
                return _friendly_error(exc)
            src_ref[0] = new_src
            _drain(new_src)
            return None

        def on_disconnect() -> None:
            if src_ref[0] is not None:
                src_ref[0].stop()
                src_ref[0] = None
            cfg.source.type = "none"  # type: ignore[assignment]
            on_status(False)

        def _save_channels() -> None:
            from meshtop.config import save_config

            save_config(cfg, config)
            for src in [src_ref[0], mqtt_obs[0]]:
                if src is not None and hasattr(src, "reload_channels"):
                    src.reload_channels()

        tui_app._on_connect = on_connect  # type: ignore[attr-defined]
        tui_app._on_disconnect = on_disconnect  # type: ignore[attr-defined]
        tui_app._get_iface = lambda: getattr(src_ref[0], "_iface", None) if src_ref[0] else None  # type: ignore[attr-defined]
        tui_app._save_channels = _save_channels  # type: ignore[attr-defined]

        # Start radio sources in background threads (after TUI event loop is live)
        def _start_radio_sources() -> None:
            if tnc_src:
                tnc_src._on_position = on_position
                tnc_src._on_nodeinfo = on_nodeinfo
                tnc_src._on_text = on_text
                tnc_src._on_status = lambda ok: tui_app.call_from_thread(
                    lambda: tui_app.on_tnc_status(ok)
                )
                tnc_src.start()
            if js8call_src:
                js8call_src._on_position = on_position
                js8call_src._on_nodeinfo = on_nodeinfo
                js8call_src._on_text = on_text
                js8call_src._on_status = lambda ok: tui_app.call_from_thread(
                    lambda: tui_app.on_js8call_status(ok)
                )
                js8call_src.start()
            if rigctld_mon:
                rigctld_mon._on_radio_status = lambda s: tui_app.call_from_thread(
                    lambda: tui_app.on_radio_status(s)
                )
                rigctld_mon._on_connected = lambda ok: tui_app.call_from_thread(
                    lambda: tui_app.on_rigctld_connected(ok)
                )
                rigctld_mon.start()

        threading.Thread(target=_start_radio_sources, daemon=True, name="radio-start").start()

        # MQTT node observer — runs always in the background to collect node info
        # from the broader mesh, regardless of whether primary source is BLE/serial/lora.
        # Uses lora config but clears node_id filter so it sees all nodes, not just ours.
        mqtt_obs: list = [None]

        if cfg.source.lora.observe:

            def _run_mqtt_observer() -> None:
                mqtt_obs[0] = start_mqtt_observer(cfg, on_nodeinfo, on_text)

            threading.Thread(target=_run_mqtt_observer, daemon=True, name="mqtt-obs").start()

        if cfg.source.type != "none":
            src_ref[0] = _build_source(
                cfg,
                on_position,
                on_telemetry,
                on_nodeinfo,
                on_text,
                on_status,
                on_traceroute=on_traceroute,
            )

            def _connect_source() -> None:
                """Start source in background so the TUI event loop is running first."""
                try:
                    src_ref[0].start()
                except Exception as exc:
                    err = _friendly_error(exc)
                    logger.warning(f"Source start failed: {exc}")
                    try:
                        tui_app.call_from_thread(
                            lambda: tui_app.notify(
                                err, title="Connection failed", severity="error", timeout=12
                            )
                        )
                    except Exception:
                        pass
                    return
                _drain(src_ref[0])

            threading.Thread(target=_connect_source, daemon=True, name="src-connect").start()

        # Suppress noisy shutdown traces from background threads (BLE asyncio loops,
        # meshtastic publish thread) that try to use the event loop after it closes.
        _orig_hook = threading.excepthook

        def _quiet_thread_hook(args: threading.ExceptHookArgs) -> None:
            msg = str(args.exc_value).lower()
            if args.exc_type is KeyboardInterrupt:
                return
            if args.exc_type is RuntimeError and (
                "event loop is closed" in msg or "already running" in msg
            ):
                return
            _orig_hook(args)

        threading.excepthook = _quiet_thread_hook

        try:
            tui_app.run()
        finally:
            threading.excepthook = _orig_hook
            if mqtt_obs[0]:
                try:
                    mqtt_obs[0].stop()
                except Exception:
                    pass
            if src_ref[0]:
                try:
                    src_ref[0].stop()
                except Exception:
                    pass
            for sink in sinks:
                try:
                    sink.stop()
                except Exception:
                    pass
            for radio_src in [tnc_src, js8call_src, rigctld_mon]:
                if radio_src:
                    try:
                        radio_src.stop()
                    except Exception:
                        pass
            import os

            os._exit(0)

    else:
        console.print(f"[bold green]meshtop[/] starting — source=[cyan]{cfg.source.type}[/]")

        def on_position(pos: Position) -> None:  # type: ignore[misc]
            if _dispatch_position(pos):
                console.print(
                    f"[green]POS[/]  lat={pos.lat:.5f} lon={pos.lon:.5f} "
                    f"alt={pos.alt}m sats={pos.sats}"
                )

        def on_telemetry(m: DeviceMetrics) -> None:  # type: ignore[misc]
            console.print(
                f"[yellow]TEL[/]  battery={m.battery_level}%"
                f"  voltage={m.voltage:.2f}V  uptime={m.uptime_seconds}s"
            )

        def on_nodeinfo(n: NodeInfo) -> None:  # type: ignore[misc]
            console.print(f"[blue]NODE[/] {n.long_name} ({n.short_name})  id={n.node_id}")

        def on_text(m: TextMessage) -> None:  # type: ignore[misc]
            console.print(f"[magenta]TXT[/]  [{m.from_id} -> {m.to_id}]: {m.text}")

        def on_status(connected: bool) -> None:  # type: ignore[misc]
            pass

        src = _build_source(cfg, on_position, on_telemetry, on_nodeinfo, on_text, on_status)
        try:
            src.start()
        except Exception as exc:
            console.print(f"[bold red]Connection failed:[/] {_friendly_error(exc)}")
            raise typer.Exit(1) from exc
        fix_gate.local_node_id = get_local_node_id(getattr(src, "_iface", None))

        def shutdown(sig, frame):
            console.print("\n[bold]Shutting down...[/]")
            src.stop()
            for sink in sinks:
                sink.stop()
            raise typer.Exit(0)

        signal.signal(signal.SIGINT, shutdown)
        signal.signal(signal.SIGTERM, shutdown)

        while True:
            time.sleep(1)
