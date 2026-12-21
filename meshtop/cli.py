import signal
import sys
import threading
from pathlib import Path

import typer
from loguru import logger
from rich.console import Console
from rich.markup import escape

from meshtop.config import Config, ConfigError, ConnectionTarget, load_config, save_config
from meshtop.runtime import ConnectionState, Listener, Runtime
from meshtop.textutil import strip_controls

app = typer.Typer(help="GPS bridge -- Meshtastic device to pi-star / APRS / gpsd / rigtop")
console = Console()


class ConsoleListener(Listener):
    """Plain console view of the runtime (``--no-tui``)."""

    def on_position(self, pos) -> None:
        console.print(
            f"[green]POS[/]  lat={pos.lat:.5f} lon={pos.lon:.5f} alt={pos.alt}m sats={pos.sats}"
        )

    def on_telemetry(self, m) -> None:
        console.print(
            f"[yellow]TEL[/]  battery={m.battery_level}%"
            f"  voltage={m.voltage:.2f}V  uptime={m.uptime_seconds}s"
        )

    def on_nodeinfo(self, n) -> None:
        console.print(f"[blue]NODE[/] {n.long_name} ({n.short_name})  id={n.node_id}")

    def on_text(self, m) -> None:
        # Escaped: the text can come from the public APRS network and must not be markup.
        # Control characters are removed too: a terminal acts on them (cursor moves, a CSI).
        frm, to, text = (escape(strip_controls(v)) for v in (m.from_id, m.to_id, m.text))
        console.print(f"[magenta]TXT[/]  \\[{frm} -> {to}]: {text}")

    def on_aprsd_status(self, status) -> None:
        detail = f": {escape(status.detail)}" if status.detail else ""
        console.print(f"[cyan]APRSD[/] {escape(status.state)}{detail}")

    def on_bridge_dropped(self, queue_dropped: int, rate_dropped: int) -> None:
        console.print(
            f"[yellow]BRIDGE[/] dropped messages: queue full {queue_dropped}, "
            f"rate limit {rate_dropped}"
        )

    def on_delivery(self, d) -> None:
        console.print(
            f"[cyan]BRIDGE[/] #{d.id} {d.route.source}->{d.route.target} {escape(d.label)}"
            f"{(' ' + escape(strip_controls(d.error))) if d.error else ''}"
        )

    def on_connection_state(self, state: ConnectionState, detail: str = "") -> None:
        if state in (ConnectionState.FAILED, ConnectionState.DISCONNECTED) and detail:
            console.print(f"[yellow]LINK[/] {state}: {detail}")
        elif state is ConnectionState.CONNECTED:
            console.print("[green]LINK[/] connected")


class TuiListener(Listener):
    """Adapts runtime events to the Textual app (whose on_* methods post thread-safe messages)."""

    def __init__(self, tui_app) -> None:
        self._app = tui_app

    def on_position(self, pos) -> None:
        self._app.on_position(pos)

    def on_telemetry(self, m) -> None:
        self._app.on_telemetry(m)

    def on_nodeinfo(self, n) -> None:
        self._app.on_nodeinfo(n)

    def on_text(self, m) -> None:
        self._app.on_text(m)

    def on_traceroute(self, t) -> None:
        self._app.on_traceroute(t)

    def on_link_status(self, connected: bool) -> None:
        self._app.on_mqtt_status(connected)

    def on_local_node_id(self, node_id: str) -> None:
        self._app._local_node_id = node_id

    def on_beacon_sent(self) -> None:
        self._app.on_beacon_sent()

    def on_tnc_status(self, connected: bool) -> None:
        self._app.on_tnc_status(connected)

    def on_aprsd_status(self, status) -> None:
        self._app.on_aprsd_status(status)

    def on_delivery(self, d) -> None:
        self._app.on_delivery(d)

    def on_bridge_dropped(self, queue_dropped: int, rate_dropped: int) -> None:
        self._app.on_bridge_dropped(queue_dropped, rate_dropped)

    def on_js8call_status(self, connected: bool) -> None:
        self._app.on_js8call_status(connected)

    def on_radio_status(self, status) -> None:
        self._app.on_radio_status(status)

    def on_rigctld_connected(self, connected: bool) -> None:
        self._app.on_rigctld_connected(connected)

    def on_connection_state(self, state: ConnectionState, detail: str = "") -> None:
        if state is ConnectionState.FAILED:
            title, severity = "Connection failed", "error"
        elif state is ConnectionState.DISCONNECTED and detail == "link lost":
            title, severity = "Link lost", "warning"
        else:
            return
        message = detail or title
        try:
            self._app.call_from_thread(
                lambda: self._app.notify(message, title=title, severity=severity, timeout=12)
            )
        except Exception:
            logger.warning(f"{title}: {message}")


_OPT_CONFIG = typer.Option(
    Path("meshtop.toml"), "--config", "-c", metavar="FILE", help="Config file"
)
_OPT_SOURCE = typer.Option(None, "--source", "-s", help="Source type (serial|ble|lora)")
_OPT_PORT = typer.Option(None, "--port", "-p", help="Serial port (e.g. COM3)")
_OPT_BLE = typer.Option(None, "--ble-device", help="BLE device name or address")
_OPT_NOTUI = typer.Option(False, "--no-tui", help="Plain console output (no TUI)")
_OPT_DEBUG = typer.Option(False, "--debug", help="Enable debug logging")


def _persistable(cfg: Config, file_target: ConnectionTarget) -> Config:
    """A copy of ``cfg`` safe to write back: edits (channels, ...) kept, connection target as
    it was in the file (not what a ``--source`` flag or a TUI ``ble on`` / ``tcp <host>`` set)."""
    out = cfg.model_copy(deep=True)
    file_target.apply_to(out)
    return out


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

    try:
        cfg = load_config(config)
    except ConfigError as exc:
        for problem in exc.problems:
            # One line per problem: a quoted TOML key can carry a newline into the text.
            line = strip_controls(f"config error: {config}: {problem}")
            typer.echo(" ".join(line.replace("\t", " ").splitlines()), err=True)
        raise typer.Exit(2) from None
    file_target = ConnectionTarget.from_config(cfg)  # before CLI overrides: what the file says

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

    runtime = Runtime(cfg)
    try:
        return _run_tui(runtime, cfg, config, file_target) if tui else _run_console(runtime, cfg)
    finally:
        runtime.stop()


def _run_console(runtime: Runtime, cfg) -> None:
    console.print(f"[bold green]meshtop[/] starting — source=[cyan]{cfg.source.type}[/]")
    runtime.add_listener(ConsoleListener())

    signal.signal(signal.SIGINT, lambda *_: runtime.request_stop())
    signal.signal(signal.SIGTERM, lambda *_: runtime.request_stop())

    try:
        runtime.start()
    except Exception as exc:
        console.print(f"[bold red]Startup failed:[/] {exc}")
        raise typer.Exit(1) from exc

    summary = runtime.active_summary()
    if summary:
        console.print("[bold]Active outputs:[/]")
        for line in summary:
            console.print(f"  - {line}", style="dim", markup=False)

    failures: list[str] = []

    def _on_connect_done(err: str | None) -> None:
        if err and not runtime.stopping:
            failures.append(err)
            runtime.request_stop()

    if cfg.source.type != "none":
        runtime.connect_async(_on_connect_done)

    runtime.wait_stopped()
    if failures:
        console.print(f"[bold red]Connection failed:[/] {failures[0]}")
        raise typer.Exit(1)
    console.print("\n[bold]Shutting down...[/]")


def _run_tui(runtime: Runtime, cfg: Config, config: Path, file_target: ConnectionTarget) -> None:
    from meshtop.tui import MeshtopApp

    tui_app = MeshtopApp(
        cfg,
        aprs=runtime.aprs_sink,
        nmea=runtime.nmea_server,
        gpsd=runtime.gpsd_sink,
        rigtop=runtime.rigtop_sink,
        tnc=runtime.tnc_src,
        js8call=runtime.js8call_src,
        rigctld=runtime.rigctld_mon,
        serial_port=cfg.source.port,
    )
    runtime.add_listener(TuiListener(tui_app))

    # The TUI is a view: connect/disconnect and the live interface come from the runtime
    # (the TUI still sends through mesh_sender itself).
    tui_app._on_connect = lambda src_type, device: runtime.connect(src_type, device, attempts=1)  # type: ignore[attr-defined]
    tui_app._on_disconnect = runtime.disconnect  # type: ignore[attr-defined]
    tui_app._get_iface = runtime.iface  # type: ignore[attr-defined]
    tui_app._send_mesh = runtime.send_mesh_text  # type: ignore[attr-defined]

    def _save_channels() -> None:
        save_config(_persistable(cfg, file_target), config)
        runtime.reload_channels()

    tui_app._save_channels = _save_channels  # type: ignore[attr-defined]

    try:
        runtime.start()
    except Exception as exc:
        console.print(f"[bold red]Startup failed:[/] {exc}")
        raise typer.Exit(1) from exc

    if cfg.source.type != "none":

        def _report(err: str | None) -> None:
            # The user-facing toast comes from TuiListener.on_connection_state(FAILED).
            if err:
                logger.warning(f"Connection failed: {err}")

        runtime.connect_async(_report)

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
        runtime.stop()
        threading.excepthook = _orig_hook
        stragglers = [
            t.name
            for t in threading.enumerate()
            if t is not threading.main_thread() and not t.daemon and t.is_alive()
        ]
        if stragglers:
            logger.warning(f"non-daemon threads still alive at exit: {stragglers}")
