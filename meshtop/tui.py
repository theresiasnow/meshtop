"""Full-screen TUI dashboard using Textual."""

from __future__ import annotations

import asyncio
import threading
import time as _time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.suggester import Suggester
from textual.widgets import (
    Checkbox,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    RichLog,
    Static,
)

from meshtop.config import ChannelConfig
from meshtop.monitors.rigctld import RadioStatus
from meshtop.position import Position
from meshtop.sources.meshtastic import DeviceMetrics, NodeInfo, TextMessage, TraceRoute
from meshtop.textutil import strip_controls

if TYPE_CHECKING:
    from meshtop.config import Config
    from meshtop.monitors.rigctld import RigctldMonitor
    from meshtop.sinks.aprs import AprsSink
    from meshtop.sinks.gpsd import GpsdSink
    from meshtop.sinks.nmea_server import NmeaServer
    from meshtop.sinks.rigtop import RigtopSink
    from meshtop.sources.aprs_tnc import AprsTncSource
    from meshtop.sources.js8call import Js8CallSource


# ── Panel widgets ─────────────────────────────────────────────────────────────


class PositionPanel(Static):
    DEFAULT_CSS = (
        "PositionPanel { border: round $primary; padding: 0 1; height: 100%; overflow-y: auto; }"
    )

    def on_mount(self) -> None:
        self.border_title = "Position"
        self.render_data(None)

    def render_data(self, pos: Position | None) -> None:
        COL, M = 9, " "
        txt = Text()

        def lbl(text: str) -> None:
            txt.append(f"{M}{text:<{COL - 1}} ", style="dim")

        if pos is None:
            txt.append(f"{M}No fix\n", style="dim")
        else:
            lbl("Fix")
            style = "bold green" if pos.fix else "yellow"
            txt.append("● YES\n" if pos.fix else "○ NO\n", style=style)
            lbl("Lat")
            txt.append(f"{pos.lat:.6f}\n", style="bold white")
            lbl("Lon")
            txt.append(f"{pos.lon:.6f}\n", style="bold white")
            lbl("Alt")
            txt.append(f"{pos.alt:.0f} m\n")
            lbl("Speed")
            txt.append(f"{pos.speed * 1.852:.1f} km/h\n")
            lbl("Course")
            txt.append(f"{pos.course:.0f}°\n")
            lbl("Sats")
            txt.append(f"{pos.sats}\n", style="bold green" if pos.sats >= 4 else "yellow")
            lbl("Updated")
            txt.append(pos.timestamp.strftime("%H:%M:%S"), style="dim")

        self.update(txt)


class TelemetryPanel(Static):
    DEFAULT_CSS = (
        "TelemetryPanel { border: round $accent; padding: 0 1; height: 100%; overflow-y: auto; }"
    )

    def on_mount(self) -> None:
        self.border_title = "Telemetry"
        self.render_data(None)

    def render_data(self, m: DeviceMetrics | None) -> None:
        COL, M = 9, " "
        txt = Text()

        def lbl(text: str) -> None:
            txt.append(f"{M}{text:<{COL - 1}} ", style="dim")

        if m is None:
            txt.append(f"{M}—\n", style="dim")
        else:
            lbl("Battery")
            bar_w = 12
            filled = int(m.battery_level / 100 * bar_w)
            bar = "█" * filled + "░" * (bar_w - filled)
            if m.battery_level >= 50:
                bstyle = "bold green"
            elif m.battery_level >= 20:
                bstyle = "yellow"
            else:
                bstyle = "bold red"
            txt.append(f"{m.battery_level}%  ", style=bstyle)
            txt.append(bar + "\n", style=bstyle)
            lbl("Voltage")
            txt.append(f"{m.voltage:.2f} V\n", style="bold")
            lbl("Uptime")
            h, rem = divmod(m.uptime_seconds, 3600)
            mm, s = divmod(rem, 60)
            txt.append(f"{h:02d}:{mm:02d}:{s:02d}\n", style="dim")
            lbl("Ch util")
            txt.append(f"{m.channel_utilization:.1f}%\n", style="dim")
            lbl("Air TX")
            txt.append(f"{m.air_util_tx:.1f}%\n", style="dim")

        self.update(txt)


class RadioPanel(Static):
    DEFAULT_CSS = (
        "RadioPanel { border: round $primary; padding: 0 1; height: 4; overflow-y: auto; }"
    )

    def on_mount(self) -> None:
        self.border_title = "Radio"
        self.render_data(None, False)

    def render_data(self, status: RadioStatus | None, connected: bool) -> None:
        txt = Text()
        icon = "●" if connected else "○"
        icon_style = "bold green" if connected else "dim red"
        txt.append(f" {icon} rigctld  ", style=icon_style)
        if status and connected and status.freq_hz > 0:
            freq_mhz = status.freq_hz / 1_000_000
            txt.append(f"{freq_mhz:.3f} MHz  ", style="bold white")
            txt.append(f"{status.mode}  ", style="cyan")
            # S-meter: rigctld STRENGTH is in dBm relative to S9 (-73 dBm)
            # S9 = -73 dBm, each S-unit = 6 dB; approximate display
            s_val = max(0.0, (status.signal_strength + 127) / 6)
            bar_w = 10
            filled = min(bar_w, int(s_val))
            bar = "█" * filled + "░" * (bar_w - filled)
            s_style = "green" if s_val >= 7 else "yellow" if s_val >= 4 else "dim"
            txt.append(f"S{min(9, int(s_val))} ", style=s_style)
            txt.append(bar, style=s_style)
        elif connected:
            txt.append("connected", style="dim")
        else:
            txt.append("not connected", style="dim")
        self.update(txt)


_ROLE_SHORT: dict[str, str] = {
    "ROUTER": "ROUTER",
    "ROUTER_CLIENT": "RTR+C",
    "REPEATER": "RPTR",
    "TRACKER": "TRK",
    "SENSOR": "SENSOR",
    "TAK": "TAK",
    "TAK_TRACKER": "TAK-T",
    "CLIENT_MUTE": "MUTE",
    "CLIENT_HIDDEN": "HIDN",
    "LOST_AND_FOUND": "L+F",
}


class NodesPanel(Static):
    DEFAULT_CSS = (
        "NodesPanel { border: round $surface; padding: 0 1; height: 6; overflow-y: auto; }"
    )

    def on_mount(self) -> None:
        self.border_title = "Nodes heard"
        self.render_data({})

    def render_data(self, nodes: dict[str, NodeInfo]) -> None:
        txt = Text()
        if not nodes:
            txt.append(" (none yet)", style="dim")
        else:
            now = datetime.now(UTC)
            for nid, n in list(nodes.items())[-6:]:
                # short name + node id
                txt.append(f" {n.short_name:<6}", style="bold cyan")
                txt.append(f"  {nid}  ", style="dim")
                # source tag for non-mesh nodes
                src = n.source_type if n.source_type != "mesh" else ""
                if src == "aprs":
                    txt.append("(RF)  ", style="yellow")
                elif src == "js8call":
                    txt.append("(JS8) ", style="green")
                elif src == "mqtt":
                    txt.append("(MQTT)", style="blue")
                else:
                    txt.append(" " * 6)
                # role
                role_label = _ROLE_SHORT.get(n.role, n.role)
                if role_label:
                    txt.append(f"{role_label:<7}", style="magenta")
                else:
                    txt.append(" " * 7)
                # hops
                if n.hops_away is not None:
                    hop_str = "direct" if n.hops_away == 0 else f"{n.hops_away}hop"
                    txt.append(f"{hop_str:<7}", style="green" if n.hops_away == 0 else "yellow")
                else:
                    txt.append(" " * 7)
                # SNR
                if n.snr is not None:
                    txt.append(f"  SNR:{n.snr:+.0f}", style="dim")
                # battery
                if n.battery_level is not None:
                    bat = n.battery_level
                    bat_style = "red" if bat < 20 else "yellow" if bat < 40 else "green"
                    txt.append(f"  🔋{bat}%", style=bat_style)
                # last heard
                if n.last_heard:
                    delta = int((now - n.last_heard).total_seconds())
                    if delta < 60:
                        age = f"{delta}s"
                    elif delta < 3600:
                        age = f"{delta // 60}m"
                    else:
                        age = f"{delta // 3600}h"
                    txt.append(f"  {age} ago", style="dim")
                txt.append("\n")
        self.update(txt)


def _beacon_paths(aprs: object | None, tnc: object | None) -> list[str]:
    """Names of the position-beacon paths that can transmit under this configuration."""
    paths = []
    if aprs is not None:
        paths.append("APRS-IS")
    if tnc is not None and getattr(tnc, "beacons", False):
        paths.append("TNC")
    return paths


class SinksPanel(Static):
    DEFAULT_CSS = "SinksPanel { border: round $surface; padding: 0 1; height: 7; }"

    def on_mount(self) -> None:
        self.border_title = "Connections"

    def render_data(
        self,
        src_connected: bool,
        src_type: str,
        src_detail: str,
        aprs: AprsSink | None,
        nmea: NmeaServer | None,
        gpsd: GpsdSink | None,
        rigtop: RigtopSink | None,
        beacon_count: int,
        beacon_enabled: bool,
        tnc_enabled: bool = False,
        tnc_connected: bool = False,
        tnc_beacons: bool = False,
        js8call_enabled: bool = False,
        js8call_connected: bool = False,
        aprsd_state: str | None = None,
        bridge_dropped: tuple[int, int] = (0, 0),
    ) -> None:
        txt = Text()

        def row(active: bool, name: str, kind: str, status: str, extra: str = "") -> None:
            icon = "●" if active else "○"
            colour = "green" if active else "dim red"
            txt.append(f" {icon} ", style=colour)
            txt.append(f"{name:<12}", style="bold" if active else "dim")
            txt.append(f"  [{kind:<6}]  ", style="dim")
            txt.append(f"{status:<12}", style=colour)
            if extra:
                txt.append(extra, style="dim")
            txt.append("\n")

        _SRC_LABELS = {"lora": "MQTT", "serial": "USB serial", "ble": "Bluetooth"}
        _SRC_KINDS = {"lora": "mqtt", "serial": "usb", "ble": "ble"}
        src_label = _SRC_LABELS.get(src_type, src_type.upper())
        src_kind = _SRC_KINDS.get(src_type, src_type)
        src_status = "receiving" if src_connected else "connecting"
        row(src_connected, src_label, src_kind, src_status, f"  {src_detail}")

        if aprs is not None:
            extra = ""
            if aprs.connected and aprs.last_beacon > 0:
                ago = int(_time.monotonic() - aprs.last_beacon)
                extra = f"  beacon {ago}s ago  ({beacon_count} sent)"
            if not beacon_enabled:
                extra += "  [beacon OFF]"
            status = "connected" if aprs.connected else "offline"
            row(aprs.connected, "APRS-IS", "tcp", status, extra)

        if nmea is not None:
            nc = nmea.client_count
            row(
                True,
                "NMEA srv",
                "tcp",
                "listening",
                f"  {nc} client{'s' if nc != 1 else ''}  :{nmea.port}",
            )

        if gpsd is not None:
            nc = gpsd.client_count
            row(
                True,
                "gpsd",
                "tcp",
                "listening",
                f"  {nc} client{'s' if nc != 1 else ''}  :{gpsd.port}",
            )

        if rigtop is not None:
            nc = rigtop.client_count
            row(
                True,
                "rigtop",
                "tcp",
                "listening",
                f"  {nc} client{'s' if nc != 1 else ''}  :{rigtop.port}",
            )

        if tnc_enabled:
            status = "connected" if tnc_connected else "connecting"
            tnc_extra = "  [beacon OFF]" if tnc_beacons and not beacon_enabled else ""
            row(tnc_connected, "APRS TNC", "kiss", status, tnc_extra)
        if js8call_enabled:
            status = "connected" if js8call_connected else "connecting"
            row(js8call_connected, "JS8Call", "api", status)
        if aprsd_state is not None:
            # Only "live" is live data: polling is fresh but slower, anything else is stale.
            row(aprsd_state in ("live", "polling"), "APRSd", "http", aprsd_state)
        queue_dropped, rate_dropped = bridge_dropped
        if queue_dropped or rate_dropped:  # messages the bridge refused to carry: never silent
            row(
                False,
                "Bridge",
                "drops",
                f"{queue_dropped + rate_dropped} dropped",
                f"queue full {queue_dropped}, rate limit {rate_dropped}",
            )

        self.update(txt)


# ── BLE device picker ─────────────────────────────────────────────────────────


class BlePickerScreen(ModalScreen):
    """Modal that scans for nearby BLE devices and returns the chosen address."""

    CSS = """
    BlePickerScreen { align: center middle; }
    #ble-dialog {
        width: 66;
        height: auto;
        max-height: 24;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    #ble-title  { text-align: center; text-style: bold; color: $accent; margin-bottom: 1; }
    #ble-status { text-align: center; color: $text-muted; margin-bottom: 1; }
    #ble-list   { height: auto; max-height: 14; border: round $primary; }
    #ble-hint   { text-align: center; color: $text-disabled; margin-top: 1; }
    """

    BINDINGS: ClassVar[list] = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self) -> None:
        super().__init__()
        self._devices: list = []

    def compose(self) -> ComposeResult:
        with Vertical(id="ble-dialog"):
            yield Label("Bluetooth Device Scan", id="ble-title")
            yield Label("Starting scan…", id="ble-status")
            yield ListView(id="ble-list")
            yield Label("↑↓ navigate   Enter select   Esc cancel", id="ble-hint")

    async def on_mount(self) -> None:
        asyncio.get_event_loop().create_task(self._scan())

    async def _scan(self) -> None:
        status = self.query_one("#ble-status", Label)
        status.update("Scanning for Meshtastic devices… (5 s)")
        try:
            from meshtastic.ble_interface import BLEInterface

            loop = asyncio.get_event_loop()
            devices = await loop.run_in_executor(None, BLEInterface.scan)
        except Exception as e:
            status.update(f"[red]Scan error:[/] {e}")
            return

        self._devices = sorted(devices, key=lambda d: d.name or "\xff")
        lv = self.query_one("#ble-list", ListView)
        if not self._devices:
            status.update("[yellow]No devices found nearby[/]")
            return

        for i, dev in enumerate(self._devices):
            name = dev.name or "(unnamed)"
            lv.append(ListItem(Label(f"  {name:<26}  {dev.address}"), id=f"ble-{i}"))

        count = len(self._devices)
        status.update(f"Found {count} device{'s' if count != 1 else ''}")
        lv.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.item.id is None:
            return
        idx = int(event.item.id.split("-")[1])
        self.dismiss(self._devices[idx].address)


# ── Serial port picker ────────────────────────────────────────────────────────


class SerialPickerScreen(ModalScreen):
    """Modal that lists available serial ports and returns the chosen device path."""

    CSS = """
    SerialPickerScreen { align: center middle; }
    #serial-dialog {
        width: 66;
        height: auto;
        max-height: 24;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    #serial-title  { text-align: center; text-style: bold; color: $accent; margin-bottom: 1; }
    #serial-status { text-align: center; color: $text-muted; margin-bottom: 1; }
    #serial-list   { height: auto; max-height: 14; border: round $primary; }
    #serial-hint   { text-align: center; color: $text-disabled; margin-top: 1; }
    """

    BINDINGS: ClassVar[list] = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self) -> None:
        super().__init__()
        self._ports: list = []

    def compose(self) -> ComposeResult:
        with Vertical(id="serial-dialog"):
            yield Label("Select Serial Port", id="serial-title")
            yield Label("", id="serial-status")
            yield ListView(id="serial-list")
            yield Label("↑↓ navigate   Enter select   Esc cancel", id="serial-hint")

    def on_mount(self) -> None:
        self._populate()

    def _populate(self) -> None:
        try:
            from serial.tools.list_ports import comports

            ports = sorted(comports(), key=lambda p: p.device)
        except Exception as e:
            self.query_one("#serial-status", Label).update(f"[red]Error:[/] {e}")
            return

        lv = self.query_one("#serial-list", ListView)
        status = self.query_one("#serial-status", Label)

        if not ports:
            status.update("[yellow]No serial ports found[/]")
            return

        self._ports = ports
        for i, port in enumerate(ports):
            desc = port.description if port.description != port.device else ""
            label = f"  {port.device:<12}  {desc}" if desc else f"  {port.device}"
            lv.append(ListItem(Label(label), id=f"port-{i}"))

        count = len(ports)
        status.update(f"Found {count} port{'s' if count != 1 else ''}")
        lv.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.item.id is None:
            return
        idx = int(event.item.id.split("-")[1])
        self.dismiss(self._ports[idx].device)


# ── Log viewer ────────────────────────────────────────────────────────────────


class LogScreen(ModalScreen):
    """Modal that shows the tail of meshtop.log."""

    CSS = """
    LogScreen { align: center middle; }
    #log-dialog {
        width: 90%;
        height: 90%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
    }
    #log-title { text-align: center; text-style: bold; color: $accent; margin-bottom: 1; }
    #log-view  { height: 1fr; border: round $primary; }
    #log-hint  { text-align: center; color: $text-disabled; margin-top: 1; }
    """

    BINDINGS: ClassVar[list] = [
        Binding("escape", "dismiss(None)", "Close"),
        Binding("r", "refresh_log", "Refresh"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="log-dialog"):
            yield Label("meshtop.log", id="log-title")
            yield RichLog(id="log-view", highlight=False, markup=False)
            yield Label("Esc close   r refresh", id="log-hint")

    def on_mount(self) -> None:
        self._load()

    def _load(self) -> None:
        from pathlib import Path

        view = self.query_one("#log-view", RichLog)
        view.clear()
        log_path = Path("meshtop.log")
        if not log_path.exists():
            view.write("(meshtop.log not found)")
            return
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]
        for line in lines:
            view.write(line)
        view.scroll_end(animate=False)

    def action_refresh_log(self) -> None:
        self._load()


# ── Channel config screen ─────────────────────────────────────────────────────


class ChannelConfigScreen(ModalScreen):
    """Modal for viewing and editing per-channel MQTT encryption settings."""

    CSS = """
    ChannelConfigScreen { align: center middle; }
    #ch-dialog {
        width: 74; height: auto; max-height: 85%;
        border: round $accent; background: $surface; padding: 1 2;
    }
    #ch-title  { text-align: center; padding-bottom: 1; }
    .ch-head   { height: 1; }
    .ch-head Label { color: $text-muted; }
    .ch-col-name  { width: 16; }
    .ch-col-en    { width: 10; }
    .ch-col-enc   { width: 12; }
    .ch-col-key   { width: 1fr; }
    .ch-row       { height: 3; }
    .ch-name      { width: 16; content-align: left middle; padding: 0 1; }
    #ch-empty  { color: $text-muted; padding: 1 0; }
    #ch-hint   { text-align: center; padding-top: 1; color: $text-muted; }
    """

    BINDINGS: ClassVar[list] = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "save", "Save"),
    ]

    def __init__(self, channels: dict[str, ChannelConfig]) -> None:
        super().__init__()
        self._channels: dict[str, ChannelConfig] = {
            n: ch.model_copy() for n, ch in channels.items()
        }

    def compose(self) -> ComposeResult:
        with Vertical(id="ch-dialog"):
            yield Label("Channel Encryption Settings", id="ch-title")
            with Horizontal(classes="ch-head"):
                yield Label("Channel", classes="ch-col-name")
                yield Label("Enabled", classes="ch-col-en")
                yield Label("Encrypted", classes="ch-col-enc")
                yield Label("PSK Key (base64)", classes="ch-col-key")
            if not self._channels:
                yield Label(
                    "No channels configured — add [source.lora.channels.NAME] to meshtop.toml",
                    id="ch-empty",
                )
            else:
                for name, ch in self._channels.items():
                    with Horizontal(classes="ch-row"):
                        yield Label(name, classes="ch-name")
                        yield Checkbox("", value=ch.enabled, id=f"en-{name}", classes="ch-col-en")
                        yield Checkbox(
                            "", value=ch.encrypted, id=f"enc-{name}", classes="ch-col-enc"
                        )
                        yield Input(
                            value=ch.key,
                            id=f"key-{name}",
                            classes="ch-col-key",
                            placeholder="base64 PSK  (AQ== default · 16B AES-128 · 32B AES-256)",
                        )
            yield Label("Ctrl+S save  •  Esc cancel", id="ch-hint")

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        cid = event.checkbox.id or ""
        if cid.startswith("en-"):
            name = cid[3:]
            if name in self._channels:
                self._channels[name].enabled = event.value
        elif cid.startswith("enc-"):
            name = cid[4:]
            if name in self._channels:
                self._channels[name].encrypted = event.value

    def on_input_changed(self, event: Input.Changed) -> None:
        cid = event.input.id or ""
        if cid.startswith("key-"):
            name = cid[4:]
            if name in self._channels:
                self._channels[name].key = event.value.strip()

    def action_save(self) -> None:
        self.dismiss(self._channels)

    def action_cancel(self) -> None:
        self.dismiss(None)


# ── History-aware input ───────────────────────────────────────────────────────


class HistoryInput(Input):
    """Input widget with zsh-style up/down arrow command history."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._history: list[str] = []
        self._history_pos: int = -1  # -1 = not browsing
        self._history_draft: str = ""  # saved current draft while browsing

    def push_history(self, entry: str) -> None:
        """Add a command to history (deduplicates consecutive identical entries)."""
        if entry and (not self._history or self._history[-1] != entry):
            self._history.append(entry)
        self._history_pos = -1
        self._history_draft = ""

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "up":
            if not self._history:
                return
            event.prevent_default()
            if self._history_pos == -1:
                self._history_draft = self.value
                self._history_pos = len(self._history) - 1
            elif self._history_pos > 0:
                self._history_pos -= 1
            self.value = self._history[self._history_pos]
            self.cursor_position = len(self.value)
        elif event.key == "down":
            if self._history_pos == -1:
                return
            event.prevent_default()
            if self._history_pos < len(self._history) - 1:
                self._history_pos += 1
                self.value = self._history[self._history_pos]
            else:
                self._history_pos = -1
                self.value = self._history_draft
            self.cursor_position = len(self.value)


# ── Command completion ────────────────────────────────────────────────────────


class CommandSuggester(Suggester):
    _COMMANDS: ClassVar[dict[str, list[str]]] = {
        "msg": ["[#<ch>] <NODE_ID|^all> <text>"],
        "send": ["[#<ch>] <NODE_ID|^all> <text>"],
        "beacon": ["on", "off"],
        "ble": ["on", "off"],
        "serial": ["on", "off"],
        "tcp": ["<HOST>", "off"],
        "pos": ["send <NODE_ID>"],
        "info": ["<NODE_ID>"],
        "trace": ["<NODE_ID>"],
        "channel": [],
        "node": ["<NODE_ID>"],
        "log": [],
        "help": [],
        "q": [],
        "quit": [],
        "!": ["<text>  (send to last msg node)"],
    }

    def __init__(self) -> None:
        super().__init__(use_cache=False, case_sensitive=False)

    async def get_suggestion(self, value: str) -> str | None:
        if not value:
            return None
        parts = value.split()
        if len(parts) == 1 and not value.endswith(" "):
            prefix = parts[0].lower()
            for cmd in sorted(self._COMMANDS):
                if cmd.startswith(prefix) and cmd != prefix:
                    return cmd
            return None
        cmd = parts[0].lower()
        candidates = self._COMMANDS.get(cmd, [])
        if not candidates:
            return None
        arg_prefix = parts[1] if len(parts) > 1 and not value.endswith(" ") else ""
        for arg in candidates:
            if arg.lower().startswith(arg_prefix.lower()):
                full = f"{parts[0]} {arg}"
                return full if full.lower() != value.lower().rstrip() else None
        return None


# ── Main app ──────────────────────────────────────────────────────────────────


class MeshtopApp(App[None]):
    CSS = """
    Screen { layout: vertical; overflow: hidden hidden; }
    #top-row { height: 12; }
    PositionPanel { width: 1fr; }
    TelemetryPanel { width: 1fr; }
    RadioPanel { height: 4; }
    #event-log { height: 1fr; border: round $surface; }
    #msg-log   { height: 12;  border: round yellow; }
    #cmd-bar {
        height: 3;
        border: tall $accent;
        background: $panel;
    }
    #cmd-prompt {
        width: auto;
        padding: 0 1;
        color: $accent;
        content-align: left middle;
    }
    #cmd-input {
        width: 1fr;
        border: none;
        background: $panel;
    }
    """

    BINDINGS: ClassVar[list] = [
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("escape", "clear_input", "Clear", show=False),
        Binding("f1", "show_help", "Help"),
    ]

    # ── Thread-safe messages ───────────────────────────────────────────────────

    class PositionReceived(Message):
        def __init__(self, pos: Position) -> None:
            super().__init__()
            self.pos = pos

    class TelemetryReceived(Message):
        def __init__(self, m: DeviceMetrics) -> None:
            super().__init__()
            self.m = m

    class NodeInfoReceived(Message):
        def __init__(self, n: NodeInfo) -> None:
            super().__init__()
            self.n = n

    class TextReceived(Message):
        def __init__(self, m: TextMessage) -> None:
            super().__init__()
            self.m = m

    class SourceStatus(Message):
        def __init__(self, connected: bool) -> None:
            super().__init__()
            self.connected = connected

    class BeaconSent(Message):
        pass

    class TraceRouteReceived(Message):
        def __init__(self, t: TraceRoute) -> None:
            super().__init__()
            self.t = t

    class RadioStatusReceived(Message):
        def __init__(self, status: RadioStatus) -> None:
            super().__init__()
            self.status = status

    class RadioConnected(Message):
        def __init__(self, connected: bool) -> None:
            super().__init__()
            self.connected = connected

    class TncStatus(Message):
        def __init__(self, connected: bool) -> None:
            super().__init__()
            self.connected = connected

    class AprsdStatusReceived(Message):
        def __init__(self, status) -> None:
            super().__init__()
            self.status = status

    class BridgeDropped(Message):
        def __init__(self, queue_dropped: int, rate_dropped: int) -> None:
            super().__init__()
            self.counts = (queue_dropped, rate_dropped)

    class DeliveryChanged(Message):
        def __init__(self, d) -> None:
            super().__init__()
            self.d = d

    class Js8CallStatus(Message):
        def __init__(self, connected: bool) -> None:
            super().__init__()
            self.connected = connected

    def __init__(
        self,
        cfg: Config,
        aprs: AprsSink | None = None,
        nmea: NmeaServer | None = None,
        gpsd: GpsdSink | None = None,
        rigtop: RigtopSink | None = None,
        tnc: AprsTncSource | None = None,
        js8call: Js8CallSource | None = None,
        rigctld: RigctldMonitor | None = None,
        serial_port: str = "",
    ) -> None:
        super().__init__()
        self._cfg = cfg
        self._aprs = aprs
        self._nmea = nmea
        self._gpsd = gpsd
        self._rigtop = rigtop
        self._tnc = tnc
        self._js8call = js8call
        self._rigctld = rigctld
        self._serial_port = serial_port
        self._src_connected = False
        self._beacon_count = 0
        self._beacon_enabled = True
        self._last_pos: Position | None = None
        self._last_node: NodeInfo | None = None
        self._local_node_id: str = ""  # set by TuiListener from the runtime after connect
        self._local_node_long: str = ""
        self._local_node_short: str = ""
        self._tnc_connected = False
        self._js8call_connected = False
        self._aprsd_state: str | None = "connecting" if cfg.aprsd.inbound else None
        self._bridge_dropped = (0, 0)
        self._radio_status: RadioStatus | None = None
        self._rigctld_connected = False
        # node_id -> NodeInfo, insertion order = heard order
        self._mesh_nodes: dict[str, NodeInfo] = {}
        # Set from cli.py after construction: (source_type, device) -> error_str | None
        self._on_connect: Callable[[str, str], str | None] | None = None
        self._on_disconnect: Callable[[], None] | None = None
        self._get_iface: Callable | None = None  # returns live BLE/serial iface or None
        # Runtime.send_mesh_text: sends over the live link and tracks delivery (set by cli)
        self._send_mesh: Callable | None = None
        self._save_channels: Callable | None = None  # saves channel cfg and reloads sources
        self._last_msg_dest: str = ""  # last resolved msg destination for ! shortcut
        self._bat_warned: dict[str, float] = {}  # node_id -> monotonic time of last low-bat notify

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="top-row"):
            yield PositionPanel(id="pos-panel")
            yield TelemetryPanel(id="tel-panel")
        if self._cfg.radio.enabled:
            yield RadioPanel(id="radio-panel")
        yield SinksPanel(id="sinks-panel")
        yield NodesPanel(id="nodes-panel")
        yield RichLog(id="event-log", highlight=True, markup=True)
        yield RichLog(id="msg-log", highlight=True, markup=True)
        with Horizontal(id="cmd-bar"):
            yield Label("❯ ", id="cmd-prompt")
            yield HistoryInput(
                placeholder="ble  •  serial  •  tcp <HOST>  •  channel  •  msg <NODE> <text>",
                id="cmd-input",
                suggester=CommandSuggester(),
            )

    def on_mount(self) -> None:
        self.title = "meshtop"
        _mode_map = {"lora": "MQTT", "serial": "USB", "ble": "BLE"}
        _mode = _mode_map.get(self._cfg.source.type, self._cfg.source.type.upper())
        self.sub_title = f"{self._cfg.aprs.callsign}  [{_mode}]"
        msg_log = self.query_one("#msg-log", RichLog)
        msg_log.border_title = "Messages"
        msg_log.tooltip = "Incoming and outgoing Meshtastic messages"
        event_log = self.query_one("#event-log", RichLog)
        event_log.border_title = "Events"
        event_log.tooltip = "Node events, telemetry, traceroute results"
        self.query_one("#pos-panel").tooltip = "GPS position from connected device"
        self.query_one("#tel-panel").tooltip = "Device telemetry (battery, voltage, uptime)"
        self.query_one("#sinks-panel").tooltip = "Active output sinks (APRS, NMEA, gpsd, rigtop)"
        self.query_one("#nodes-panel").tooltip = "Mesh nodes heard via BLE/serial/MQTT"
        cmd = self.query_one("#cmd-input", HistoryInput)
        cmd.tooltip = (
            "Commands: ble on/off · serial on/off · beacon on/off · "
            "msg <NODE> <text> · pos send <NODE> · info <NODE> · "
            "trace <NODE> · node · log · help"
        )
        self.set_interval(1.0, self._tick)
        self._refresh_sinks()
        self.call_after_refresh(cmd.focus)

    def action_clear_input(self) -> None:
        inp = self.query_one("#cmd-input", HistoryInput)
        inp.value = ""

    def action_show_help(self) -> None:
        self._cmd_help()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "cmd-input":
            return
        raw = event.value.strip()
        event.input.value = ""
        if raw:
            self.query_one("#cmd-input", HistoryInput).push_history(raw)
            self.execute_command(raw)

    # ── Periodic refresh ──────────────────────────────────────────────────────

    def _tick(self) -> None:
        self._refresh_sinks()

    def _refresh_sinks(self) -> None:
        src_type = self._cfg.source.type
        if src_type == "lora":
            src_detail = self._cfg.source.lora.topic
            encrypted = any(ch.encrypted for ch in self._cfg.source.lora.channels.values())
            if encrypted:
                src_detail += "  [enc]"
        elif src_type == "ble":
            src_detail = self._cfg.source.ble.device or "auto"
        else:
            src_detail = self._cfg.source.port

        self.query_one("#sinks-panel", SinksPanel).render_data(
            src_connected=self._src_connected,
            src_type=src_type,
            src_detail=src_detail,
            aprs=self._aprs,
            nmea=self._nmea,
            gpsd=self._gpsd,
            rigtop=self._rigtop,
            beacon_count=self._beacon_count,
            beacon_enabled=self._beacon_enabled,
            tnc_enabled=self._cfg.tnc.enabled,
            tnc_connected=self._tnc_connected,
            tnc_beacons=bool(self._tnc and self._tnc.beacons),
            js8call_enabled=self._cfg.js8call.enabled,
            js8call_connected=self._js8call_connected,
            aprsd_state=self._aprsd_state,
            bridge_dropped=self._bridge_dropped,
        )

    # ── Thread-safe callbacks (post non-blocking messages to the event loop) ──

    def on_position(self, pos: Position) -> None:
        self.post_message(MeshtopApp.PositionReceived(pos))

    def on_telemetry(self, m: DeviceMetrics) -> None:
        self.post_message(MeshtopApp.TelemetryReceived(m))

    def on_nodeinfo(self, n: NodeInfo) -> None:
        self.post_message(MeshtopApp.NodeInfoReceived(n))

    def on_text(self, m: TextMessage) -> None:
        self.post_message(MeshtopApp.TextReceived(m))

    def on_mqtt_status(self, connected: bool) -> None:
        self.post_message(MeshtopApp.SourceStatus(connected))

    def on_beacon_sent(self) -> None:
        self.post_message(MeshtopApp.BeaconSent())

    def on_traceroute(self, t: TraceRoute) -> None:
        self.post_message(MeshtopApp.TraceRouteReceived(t))

    def on_radio_status(self, status: RadioStatus) -> None:
        self.post_message(MeshtopApp.RadioStatusReceived(status))

    def on_rigctld_connected(self, connected: bool) -> None:
        self.post_message(MeshtopApp.RadioConnected(connected))

    def on_tnc_status(self, connected: bool) -> None:
        self.post_message(MeshtopApp.TncStatus(connected))

    def on_js8call_status(self, connected: bool) -> None:
        self.post_message(MeshtopApp.Js8CallStatus(connected))

    def on_aprsd_status(self, status) -> None:
        self.post_message(MeshtopApp.AprsdStatusReceived(status))

    def on_delivery(self, d) -> None:
        self.post_message(MeshtopApp.DeliveryChanged(d))

    def on_bridge_dropped(self, queue_dropped: int, rate_dropped: int) -> None:
        self.post_message(MeshtopApp.BridgeDropped(queue_dropped, rate_dropped))

    # ── Message handlers (run on the event loop) ──────────────────────────────

    def on_meshtop_app_position_received(self, msg: PositionReceived) -> None:
        self._handle_position(msg.pos)

    def on_meshtop_app_telemetry_received(self, msg: TelemetryReceived) -> None:
        self._handle_telemetry(msg.m)

    def on_meshtop_app_node_info_received(self, msg: NodeInfoReceived) -> None:
        self._handle_nodeinfo(msg.n)

    def on_meshtop_app_text_received(self, msg: TextReceived) -> None:
        self._handle_text(msg.m)

    def on_meshtop_app_source_status(self, msg: SourceStatus) -> None:
        self._set_src_connected(msg.connected)

    def on_meshtop_app_beacon_sent(self, msg: BeaconSent) -> None:
        self._inc_beacon()

    def on_meshtop_app_trace_route_received(self, msg: TraceRouteReceived) -> None:
        t = msg.t
        hops = " → ".join(t.route) if t.route else "(direct)"
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        self.query_one("#event-log", RichLog).write(
            f"[dim]{ts}[/]  [magenta]TRACE[/]  from {t.from_id}: {hops}"
        )

    def on_meshtop_app_radio_status_received(self, msg: RadioStatusReceived) -> None:
        self._radio_status = msg.status
        panel = self.query("#radio-panel")
        if panel:
            panel.first(RadioPanel).render_data(msg.status, self._rigctld_connected)

    def on_meshtop_app_radio_connected(self, msg: RadioConnected) -> None:
        self._rigctld_connected = msg.connected
        panel = self.query("#radio-panel")
        if panel:
            panel.first(RadioPanel).render_data(self._radio_status, msg.connected)

    def on_meshtop_app_tnc_status(self, msg: TncStatus) -> None:
        self._tnc_connected = msg.connected
        self._refresh_sinks()

    def on_meshtop_app_aprsd_status_received(self, msg: AprsdStatusReceived) -> None:
        self._aprsd_state = msg.status.state
        self._refresh_sinks()

    def on_meshtop_app_bridge_dropped(self, msg: BridgeDropped) -> None:
        self._bridge_dropped = msg.counts
        self._refresh_sinks()

    def on_meshtop_app_delivery_changed(self, msg: DeliveryChanged) -> None:
        d = msg.d
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        err = f" [dim]{escape(d.error)}[/]" if d.error else ""
        self.query_one("#msg-log", RichLog).write(
            f"[dim]{ts}[/]  [bold cyan]\\[BRIDGE][/] #{d.id} {d.route.source} [dim]→[/] "
            f"{d.route.target}: {escape(d.label)}{err}"
        )

    def on_meshtop_app_js8_call_status(self, msg: Js8CallStatus) -> None:
        self._js8call_connected = msg.connected
        self._refresh_sinks()

    # ── Main-thread handlers ──────────────────────────────────────────────────

    def _handle_position(self, pos: Position) -> None:
        self._last_pos = pos
        self.query_one("#pos-panel", PositionPanel).render_data(pos)
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        fix = "●" if pos.fix else "○"
        self.query_one("#event-log", RichLog).write(
            f"[dim]{ts}[/]  [green]{fix} POS[/]  "
            f"lat={pos.lat:.5f}  lon={pos.lon:.5f}  alt={pos.alt:.0f}m  sats={pos.sats}"
        )

    def _handle_telemetry(self, m: DeviceMetrics) -> None:
        # The panel is this device's own telemetry: a remote node's metrics must not replace it.
        if not self._local_node_id or m.node_id != self._local_node_id:
            return
        self.query_one("#tel-panel", TelemetryPanel).render_data(m)
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        self.query_one("#event-log", RichLog).write(
            f"[dim]{ts}[/]  [yellow]TEL[/]  "
            f"bat={m.battery_level}%  {m.voltage:.2f}V  up={m.uptime_seconds}s"
        )

    def _handle_nodeinfo(self, n: NodeInfo) -> None:
        self._last_node = n
        # Merge: keep existing non-None fields if new packet doesn't carry them
        existing = self._mesh_nodes.get(n.node_id)
        if existing:
            if n.snr is None:
                n.snr = existing.snr
            if n.rssi is None:
                n.rssi = existing.rssi
            if n.hops_away is None:
                n.hops_away = existing.hops_away
            if n.last_heard is None:
                n.last_heard = existing.last_heard
            if n.battery_level is None:
                n.battery_level = existing.battery_level
            if n.voltage is None:
                n.voltage = existing.voltage
            if not n.role:
                n.role = existing.role
        self._mesh_nodes[n.node_id] = n
        if not self._local_node_id or n.node_id == self._local_node_id:
            self._local_node_long = n.long_name
            self._local_node_short = n.short_name
            self._update_subtitle()
        self.query_one("#nodes-panel", NodesPanel).render_data(self._mesh_nodes)
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        self.query_one("#event-log", RichLog).write(
            f"[dim]{ts}[/]  [blue]NODE[/]  {n.long_name} ({n.short_name})  {n.node_id}"
        )
        # Battery warning — notify once per 30 min per node when below 20%
        if n.battery_level is not None and n.battery_level < 20:
            last = self._bat_warned.get(n.node_id, 0.0)
            if _time.monotonic() - last >= 1800:
                self._bat_warned[n.node_id] = _time.monotonic()
                self.notify(
                    f"{n.short_name} ({n.node_id}) battery at {n.battery_level}%",
                    title="Low battery",
                    severity="warning",
                    timeout=10,
                )

    def _handle_text(self, m: TextMessage) -> None:
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        ch = f" [dim]{escape(strip_controls(m.channel))}[/]" if m.channel else ""
        _src_tags = {
            "mesh": "[bold cyan]\\[MESH][/]",
            "aprs": "[bold yellow]\\[APRS][/]",
            "js8call": "[bold green]\\[JS8][/]",
            "mqtt": "[bold blue]\\[MQTT][/]",
        }
        src_tag = _src_tags.get(m.source_type, f"[dim]\\[{m.source_type}][/]")
        self.query_one("#msg-log", RichLog).write(
            f"[dim]{ts}[/]  {src_tag}{ch}  [cyan]{escape(strip_controls(m.from_id))}[/] "
            f"[dim]→[/] {escape(strip_controls(m.to_id))}\n  {escape(strip_controls(m.text))}"
        )

    def _update_subtitle(self) -> None:
        _mode_map = {"lora": "MQTT", "serial": "USB", "ble": "BLE", "none": "—"}
        _mode = _mode_map.get(self._cfg.source.type, self._cfg.source.type.upper())
        base = f"{self._cfg.aprs.callsign}  [{_mode}]"
        if self._local_node_long:
            tail = self._local_node_id[-4:] if self._local_node_id else ""
            short = self._local_node_short or tail
            node_part = f"{self._local_node_long}  ({short})" if short else self._local_node_long
            self.sub_title = f"{base}  •  {node_part}"
        else:
            self.sub_title = base

    def _set_src_connected(self, connected: bool) -> None:
        self._src_connected = connected
        self._update_subtitle()
        self._refresh_sinks()

    def _inc_beacon(self) -> None:
        self._beacon_count += 1
        self._refresh_sinks()

    # ── Command execution ─────────────────────────────────────────────────────

    def execute_command(self, raw: str) -> None:
        # "! <text>" → send <text> to last msg recipient
        # (but "!nodeid ..." is NOT this shortcut — it goes through normal dispatch)
        if raw.startswith("! "):
            text = raw[2:].strip()
            if not self._last_msg_dest:
                self.notify(
                    "No previous msg recipient — use msg <NODE> <text> first", severity="warning"
                )
                return
            if not text:
                self.notify("Usage: ! <text>", severity="warning")
                return
            self._cmd_msg([self._last_msg_dest, *text.split()])
            return
        parts = raw.strip().split()
        if not parts:
            return
        cmd, args = parts[0].lower(), parts[1:]
        dispatch = {
            "msg": self._cmd_msg,
            "send": self._cmd_msg,
            "beacon": self._cmd_beacon,
            "ble": self._cmd_ble,
            "serial": self._cmd_serial,
            "tcp": self._cmd_tcp,
            "pos": self._cmd_pos,
            "info": self._cmd_info,
            "trace": self._cmd_trace,
            "channel": self._cmd_channel,
            "node": lambda args: self._cmd_node(args),
            "log": lambda _: self._cmd_log(),
            "help": lambda _: self._cmd_help(),
            "q": lambda _: self.exit(),
            "quit": lambda _: self.exit(),
        }
        fn = dispatch.get(cmd)
        if fn:
            fn(args)
        else:
            self.notify(f"Unknown command: {cmd}  (type help)", severity="warning")

    def _resolve_node(self, dest: str) -> str:
        """Normalise a node identifier to a full !XXXXXXXX ID.

        Accepts:
          ^all          — broadcast, returned as-is
          !7a78e5e3     — full ID
          7a78e5e3      — bare hex, prefixed with !
          e5e3 / 1244   — hex suffix matched against the end of known node IDs
          TSSV          — Meshtastic short name (4-char, case-insensitive)
        """
        if dest == "^all":
            return dest
        token = dest.lstrip("!")
        full = f"!{token}"
        if full in self._mesh_nodes:
            return full
        # Short name match (e.g. "TSSV")
        by_name = [
            nid for nid, n in self._mesh_nodes.items() if n.short_name.lower() == token.lower()
        ]
        if len(by_name) == 1:
            nid = by_name[0]
            self.notify(f"{token} → {nid}", title="Node", timeout=3)
            return nid
        # Hex suffix match (e.g. "1244" → "!7a781244")
        by_suffix = [nid for nid in self._mesh_nodes if nid.endswith(token)]
        if len(by_suffix) == 1:
            n = self._mesh_nodes[by_suffix[0]]
            self.notify(f"{token} → {by_suffix[0]} ({n.short_name})", title="Node", timeout=3)
            return by_suffix[0]
        if len(by_name) > 1 or len(by_suffix) > 1:
            hits = by_name or by_suffix
            self.notify(f"Ambiguous: {', '.join(hits)}  — use full ID", severity="warning")
        return full

    def _cmd_msg(self, args: list[str]) -> None:
        channel_index = 0
        if args and args[0].startswith("#"):
            try:
                channel_index = int(args[0][1:])
                args = args[1:]
            except ValueError:
                self.notify("Channel must be a number: #0  #1  …", severity="warning")
                return
        if len(args) < 2:
            self.notify("Usage: msg [#<ch>] <NODE_ID|^all> <text>", severity="warning")
            return
        dest, text = args[0], " ".join(args[1:])
        dest = self._resolve_node(dest)
        self._last_msg_dest = dest
        iface = self._get_iface() if self._get_iface else None
        ch_label = f"ch#{channel_index}"

        # Show TX immediately so the user sees it regardless of send latency/failure.
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        self.query_one("#msg-log", RichLog).write(
            f"[dim]{ts}[/]  [green]TX[/] [dim]{ch_label}[/]"
            f"  me [dim]→[/] [magenta]{dest}[/]\n  {text}"
        )

        def _send() -> None:
            try:
                if iface is not None and self._send_mesh is not None:
                    # Live link: go through the runtime so the message is tracked (and visible to
                    # the local API). The operator may broadcast; the API never can.
                    self._send_mesh(dest, text, channel_index, allow_broadcast=True)
                    return
                from meshtop.mesh_sender import send_text

                send_text(
                    self._cfg.source.lora,
                    self._serial_port,
                    dest,
                    text,
                    iface=iface,
                    channel_index=channel_index,
                )
            except Exception as e:
                self.call_from_thread(self.notify, str(e), "Send failed", "error")

        threading.Thread(target=_send, daemon=True).start()

    def _cmd_beacon(self, args: list[str]) -> None:
        if not self._aprs and not self._tnc:
            self.notify("APRS not configured", severity="warning")
            return
        paths = _beacon_paths(self._aprs, self._tnc)
        if not paths:
            self.notify(
                "No beacon path: enable [aprs] or set [tnc] beacon_interval > 0",
                severity="warning",
            )
            return
        if not args:
            state = "ON" if self._beacon_enabled else "OFF"
            self.notify(f"Beacon: {state} ({' + '.join(paths)})")
            return
        action = args[0].lower()
        if action not in ("on", "off"):
            self.notify("Usage: beacon [on|off]", severity="warning")
            return
        enabled = action == "on"
        self._beacon_enabled = enabled
        # One switch for every path that can transmit our position: APRS-IS and the RF TNC.
        if self._aprs:
            self._aprs.beacon_enabled = enabled
        if self._tnc:
            self._tnc.beacon_enabled = enabled
        self._refresh_sinks()
        where = " + ".join(paths)
        if enabled:
            self.notify(f"Beacon ON \u2014 position will be transmitted ({where})", title="APRS")
        else:
            self.notify(f"Beacon OFF \u2014 position NOT transmitted ({where})", title="APRS")

    def _cmd_pos(self, args: list[str]) -> None:
        if args and args[0].lower() == "send":
            if len(args) < 2:
                self.notify("Usage: pos send <NODE_ID>", severity="warning")
                return
            dest = self._resolve_node(args[1])
            pos = self._last_pos
            if pos is None:
                self.notify("No position data yet", severity="warning")
                return
            iface = self._get_iface() if self._get_iface else None
            if iface is None:
                self.notify("No live connection — cannot send position", severity="warning")
                return

            def _send() -> None:
                try:
                    from meshtop.mesh_sender import send_position

                    send_position(iface, pos.lat, pos.lon, pos.alt, dest=dest)
                    self.call_from_thread(self.notify, f"Position sent to {dest}", "Position")
                except Exception as e:
                    self.call_from_thread(self.notify, str(e), "Send failed", "error")

            threading.Thread(target=_send, daemon=True).start()
            self.notify(f"Sending position to {dest}…")
            return
        pos = self._last_pos
        if pos is None:
            self.notify("No position data yet", severity="warning")
            return
        fix = "fix" if pos.fix else "no fix"
        self.notify(
            f"lat={pos.lat:.6f}  lon={pos.lon:.6f}  alt={pos.alt:.0f}m  sats={pos.sats}  {fix}",
            title="Position",
            timeout=6,
        )

    def _cmd_node(self, args: list[str] | None = None) -> None:
        if not self._mesh_nodes:
            self.notify("No nodes heard yet", severity="warning")
            return
        # node <id> — detail view
        if args:
            nid = self._resolve_node(args[0])
            if nid not in self._mesh_nodes:
                self.notify(f"Node not found: {args[0]}", severity="warning")
                return
            n = self._mesh_nodes[nid]
            now = datetime.now(UTC)
            lines = [f"{n.long_name} ({n.short_name})  {nid}"]
            if n.hops_away is not None:
                lines.append(f"Hops:     {'direct' if n.hops_away == 0 else n.hops_away}")
            if n.snr is not None:
                lines.append(f"SNR:      {n.snr:+.1f} dB")
            if n.rssi is not None:
                lines.append(f"RSSI:     {n.rssi} dBm")
            if n.battery_level is not None:
                volt = f"  {n.voltage:.2f}V" if n.voltage else ""
                lines.append(f"Battery:  {n.battery_level}%{volt}")
            if n.last_heard:
                delta = int((now - n.last_heard).total_seconds())
                lines.append(f"Heard:    {delta}s ago")
            self.notify("\n".join(lines), title="Node detail", timeout=10)
            return
        # node — list all
        now = datetime.now(UTC)
        lines = []
        for nid, n in self._mesh_nodes.items():
            hop_str = ""
            if n.hops_away is not None:
                hop_str = " direct" if n.hops_away == 0 else f" {n.hops_away}hop"
            snr_str = f" SNR:{n.snr:+.0f}" if n.snr is not None else ""
            bat_str = f" 🔋{n.battery_level}%" if n.battery_level is not None else ""
            age_str = ""
            if n.last_heard:
                delta = int((now - n.last_heard).total_seconds())
                age_str = f" {delta // 60}m ago" if delta >= 60 else f" {delta}s ago"
            lines.append(f"{n.short_name:<6}  {nid}{hop_str}{snr_str}{bat_str}{age_str}")
        self.notify("\n".join(lines), title=f"Nodes ({len(self._mesh_nodes)})", timeout=10)

    def _cmd_trace(self, args: list[str]) -> None:
        if not args:
            self.notify("Usage: trace <NODE_ID>  (e.g. trace !7a78e5e3)", severity="warning")
            return
        dest = self._resolve_node(args[0])
        iface = self._get_iface() if self._get_iface else None
        if iface is None:
            self.notify("No live connection — cannot send traceroute", severity="warning")
            return

        def _send() -> None:
            try:
                from meshtop.mesh_sender import send_traceroute

                send_traceroute(iface, dest)
                self.call_from_thread(self.notify, f"Traceroute sent to {dest}", "Trace")
            except Exception as e:
                self.call_from_thread(self.notify, str(e), "Trace failed", "error")

        threading.Thread(target=_send, daemon=True).start()
        self.notify(f"Sending traceroute to {dest}…")

    def _cmd_info(self, args: list[str]) -> None:
        if not args:
            self.notify("Usage: info <NODE_ID>", severity="warning")
            return
        dest = self._resolve_node(args[0])
        iface = self._get_iface() if self._get_iface else None
        if iface is None:
            self.notify("No live connection — cannot send user info", severity="warning")
            return

        def _send() -> None:
            try:
                from meshtop.mesh_sender import send_user_info

                send_user_info(iface, dest)
                self.call_from_thread(self.notify, f"User info sent to {dest}", "Info")
            except Exception as e:
                self.call_from_thread(self.notify, str(e), "Info send failed", "error")

        threading.Thread(target=_send, daemon=True).start()
        self.notify(f"Sending user info to {dest}…")

    def _cmd_ble(self, args: list[str]) -> None:
        action = args[0].lower() if args else "on"
        if action == "off":
            if self._on_disconnect is None:
                self.notify("Not connected", severity="warning")
                return

            def _do_off() -> None:
                self._on_disconnect()
                self.call_from_thread(lambda: self.notify("Bluetooth disconnected", title="BLE"))

            threading.Thread(target=_do_off, daemon=True).start()
            return

        # on / no arg → picker
        def _on_pick(addr: str | None) -> None:
            if addr is None:
                return
            if self._on_connect is None:
                self.notify(f"Device address: {addr}", title="BLE")
                return
            self.notify(f"Connecting to {addr}…", title="BLE", timeout=60)

            def _do() -> None:
                err = self._on_connect("ble", addr)
                if err:
                    self.call_from_thread(
                        lambda: self.notify(err, title="BLE connect failed", severity="error")
                    )
                else:
                    self.call_from_thread(lambda: self.notify(f"Connected to {addr}", title="BLE"))

            threading.Thread(target=_do, daemon=True).start()

        self.push_screen(BlePickerScreen(), _on_pick)

    def _cmd_serial(self, args: list[str]) -> None:
        action = args[0].lower() if args else "on"
        if action == "off":
            if self._on_disconnect is None:
                self.notify("Not connected", severity="warning")
                return

            def _do_off() -> None:
                self._on_disconnect()
                self.call_from_thread(lambda: self.notify("Serial disconnected", title="Serial"))

            threading.Thread(target=_do_off, daemon=True).start()
            return

        # on / no arg → picker
        def _on_pick(port: str | None) -> None:
            if port is None:
                return
            if self._on_connect is None:
                self.notify(f"Port: {port}", title="Serial")
                return
            self.notify(f"Connecting to {port}…", title="Serial")

            def _do() -> None:
                err = self._on_connect("serial", port)
                if err:
                    self.call_from_thread(
                        lambda: self.notify(err, title="Serial connect failed", severity="error")
                    )
                else:
                    self.call_from_thread(
                        lambda: self.notify(f"Connected to {port}", title="Serial")
                    )

            threading.Thread(target=_do, daemon=True).start()

        self.push_screen(SerialPickerScreen(), _on_pick)

    def _cmd_tcp(self, args: list[str]) -> None:
        action = args[0] if args else ""
        if action.lower() == "off":
            self._cfg.source.lora.device_host = ""
            if self._cfg.source.type == "tcp" and self._on_disconnect:

                def _do_off() -> None:
                    self._on_disconnect()
                    self.call_from_thread(lambda: self.notify("TCP disconnected", title="TCP"))

                threading.Thread(target=_do_off, daemon=True).start()
            else:
                self.notify("TCP host cleared", title="TCP")
            return
        host = action if action else ""
        if not host:
            self.notify("Usage: tcp <HOST|IP>  (e.g. tcp 192.168.1.100)", severity="warning")
            return

        # Always update device_host so send_text can reach the node.
        self._cfg.source.lora.device_host = host

        # On MQTT source: keep receiving via MQTT, just enable sending via TCP.
        if self._cfg.source.type == "lora":
            self.notify(f"Send via {host} (MQTT receive unchanged)", title="TCP")
            return

        # On other sources: connect as TCP source too.
        if self._on_connect is None:
            self.notify(f"Send via {host}", title="TCP")
            return
        self.notify(f"Connecting to {host}…", title="TCP", timeout=30)

        def _do() -> None:
            err = self._on_connect("tcp", host)
            if err:
                self.call_from_thread(
                    lambda: self.notify(err, title="TCP connect failed", severity="error")
                )
            else:
                self.call_from_thread(lambda: self.notify(f"Connected to {host}", title="TCP"))

        threading.Thread(target=_do, daemon=True).start()

    def _cmd_channel(self, args: list[str]) -> None:
        def _on_result(channels: dict[str, ChannelConfig] | None) -> None:
            if channels is None:
                return
            self._cfg.source.lora.channels.clear()
            self._cfg.source.lora.channels.update(channels)
            if self._save_channels:
                self._save_channels()
            self.notify("Channel settings saved", title="Channels")
            self._refresh_sinks()

        self.push_screen(ChannelConfigScreen(dict(self._cfg.source.lora.channels)), _on_result)

    def _cmd_log(self) -> None:
        self.push_screen(LogScreen())

    def _cmd_help(self) -> None:
        cmds = (
            "ble on  —  scan and connect via Bluetooth",
            "ble off  —  disconnect Bluetooth",
            "serial on  —  pick and connect via USB serial",
            "serial off  —  disconnect serial",
            "tcp <HOST>  —  connect via TCP (e.g. tcp 192.168.1.100)",
            "tcp off  —  disconnect TCP",
            "msg [#<ch>] <NODE_ID|^all> <text>  —  send message (#0 primary, #1 secondary, …)",
            "send  (alias for msg)",
            "beacon on|off  —  stop/resume position beacons (APRS-IS and TNC)",
            "channel  —  edit MQTT channel encryption settings",
            "pos  —  show current position",
            "pos send <NODE_ID>  —  exchange positions with a node",
            "info <NODE_ID>  —  exchange user info with a node",
            "trace <NODE_ID>  —  send traceroute request",
            "node  —  list heard nodes with SNR/hops/battery",
            "node <NODE_ID>  —  detail view for a specific node",
            "log  —  view log file",
            "help  —  this message",
            "q / quit  —  exit",
        )
        self.notify("\n".join(cmds), title="Commands", timeout=10)
