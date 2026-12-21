import base64
import re
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from meshtop.netutil import is_loopback_ip

# Meshtastic uses a 1-byte shorthand PSK "AQ==" (0x01) for the primary channel.
# The firmware expands this to the well-known 128-bit default key below.
# Users can paste PSKs directly from the Meshtastic app (AQ==, or a full base64 key).
_DEFAULT_PSK = "AQ=="
_EXPANDED_DEFAULT_KEY = bytes.fromhex("d4f1bb3a202907 59f0bcffabcf4e4df6".replace(" ", ""))


def expand_psk(psk_b64: str) -> bytes:
    """Expand a Meshtastic base64 PSK to raw AES key bytes.

    Valid input lengths (decoded):
      0  — no encryption (returns empty bytes)
      1  — shorthand: 0x01 expands to the 128-bit Meshtastic default key
      16 — AES-128 key, used as-is
      32 — AES-256 key, used as-is
    """
    if not psk_b64:
        return b""
    raw = base64.b64decode(psk_b64)
    if len(raw) == 0:
        return b""
    if len(raw) == 1:
        if raw[0] == 0x01:
            return _EXPANDED_DEFAULT_KEY
        raise ValueError(f"single-byte PSK must be 0x01 (got {raw[0]:#04x})")
    if len(raw) in (16, 32):
        return raw
    raise ValueError(
        f"PSK must decode to 0, 1, 16 (AES-128), or 32 (AES-256) bytes; got {len(raw)}"
    )


def _validate_psk(v: str) -> str:
    """Validate a base64 PSK field (raises ValueError on bad input)."""
    if not v:
        return v
    try:
        expand_psk(v)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("key must be valid base64") from exc
    return v


class ChannelConfig(BaseModel):
    enabled: bool = True
    encrypted: bool = False  # True = decrypt with key below
    key: str = ""  # base64 PSK — 1 byte shorthand, 16 (AES-128), or 32 (AES-256) bytes

    @field_validator("key")
    @classmethod
    def _check_key(cls, v: str) -> str:
        return _validate_psk(v)


class LoraSourceConfig(BaseModel):
    broker: str = "mqtt.meshtastic.org"
    port: int = 1883
    username: str = "meshdev"
    password: str = "large4cats"
    topic: str = "msh/EU_868/SE/#"
    node_id: str = ""  # e.g. "!7a78e5e3" — filter to own node only
    # Primary channel (index 0) has no user-assigned name; uses this predetermined PSK.
    # "AQ==" is the Meshtastic shorthand for the default 128-bit key (as shown in the app).
    primary_key: str = _DEFAULT_PSK  # base64 PSK — 1, 16, or 32 bytes
    channels: dict[str, ChannelConfig] = {}  # named secondary channels (index 1+) → config
    # Meshtastic TCP server for sending (e.g. "192.168.1.100")
    device_host: str = ""
    # Passive background MQTT node observer. Connects to the broker even when the primary
    # source is BLE/serial/TCP, so it is OFF unless explicitly enabled.
    observe: bool = False

    @field_validator("primary_key")
    @classmethod
    def _check_primary_key(cls, v: str) -> str:
        return _validate_psk(v)


class BleSourceConfig(BaseModel):
    device: str = ""  # device name or BLE address; empty = auto-discover first found


class TcpSourceConfig(BaseModel):
    host: str = ""  # IP or hostname of the Meshtastic device
    port: int = 4403  # default Meshtastic TCP port


SourceType = Literal["serial", "lora", "ble", "tcp", "none"]

MIN_RETRY_DELAY = 0.5  # seconds; shortest pause between connection attempts accepted


class SourceConfig(BaseModel):
    type: SourceType = "none"
    port: str = "COM3"
    baud: int = 9600
    lora: LoraSourceConfig = LoraSourceConfig()
    ble: BleSourceConfig = BleSourceConfig()
    tcp: TcpSourceConfig = TcpSourceConfig()
    # Connection lifecycle (applies to the configured/startup connect and auto-reconnect)
    connect_attempts: int = Field(default=3, ge=1, le=20)  # bounded: total tries per connect
    retry_delay: float = Field(default=2.0, le=300.0)  # seconds between tries (>= MIN_RETRY_DELAY)
    auto_reconnect: bool = False  # re-run the bounded connect after the link drops

    @field_validator("retry_delay")
    @classmethod
    def _retry_delay_is_not_a_hammer(cls, v: float) -> float:
        # 0 would fire connect_attempts back-to-back tries at a broker, node or BLE stack, and
        # zero out the auto-reconnect backoff (retry_delay * 2**cycles).
        if v < MIN_RETRY_DELAY:
            raise ValueError(f"retry_delay must be at least {MIN_RETRY_DELAY} s, got {v}")
        return v


class NmeaServerConfig(BaseModel):
    enabled: bool = False  # opt-in: a listener is only opened when asked for
    host: str = "127.0.0.1"  # listen address; use "0.0.0.0" explicitly to serve other machines
    port: int = Field(default=10110, ge=0, le=65535)  # 0 = let the OS pick; logs/TUI show it


class AprsConfig(BaseModel):
    enabled: bool = False
    callsign: str = ""
    passcode: int = 0
    server: str = "rotate.aprs2.net"
    port: int = 14580
    interval: int = 60
    comment: str = "meshtop"


class GpsdConfig(BaseModel):
    enabled: bool = False  # opt-in: a listener is only opened when asked for
    host: str = "127.0.0.1"  # listen address; use "0.0.0.0" explicitly to serve other machines
    port: int = Field(default=2947, ge=0, le=65535)  # 0 = let the OS pick; logs/TUI show it


class RigtopConfig(BaseModel):
    enabled: bool = False
    host: str = "127.0.0.1"  # listen address; use "0.0.0.0" explicitly to serve other machines
    port: int = Field(default=10111, ge=0, le=65535)  # 0 = let the OS pick; logs/TUI show it


MIN_BEACON_INTERVAL = 60  # seconds; shortest RF beacon period accepted


class TncSourceConfig(BaseModel):
    enabled: bool = False
    host: str = "localhost"
    port: int = 8001  # Direwolf default KISS TCP port
    callsign: str = "N0CALL"
    ssid: int = 0
    beacon_interval: int = 0  # seconds; 0 = off. Beaconing keys RF, so it is opt-in

    @field_validator("beacon_interval")
    @classmethod
    def _beacon_interval_is_sane(cls, v: int) -> int:
        # A typo such as `6` would key the transmitter every 6 s. 0 means off.
        if v != 0 and v < MIN_BEACON_INTERVAL:
            raise ValueError(
                f"beacon_interval must be 0 (off) or at least {MIN_BEACON_INTERVAL} s, got {v}"
            )
        return v


def is_loopback_http_url(url: str) -> bool:
    """True for a plain ``http://`` URL whose host is a loopback IP literal.

    A name such as ``localhost`` is refused: the OS resolver, not meshtop, would decide where the
    token goes, and APRSd rejects a ``Host`` that is not its bound address.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        return False
    if parts.scheme != "http" or not host or parts.username or parts.password:
        return False
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return False
    return is_loopback_ip(host)


class AprsdConfig(BaseModel):
    """Adapter for the standalone APRSd service (local HTTP API, v1).

    Two independent opt-ins, both off by default, both needing a bearer token read from
    ``token_file`` and a plain ``http://`` loopback IP literal URL:

    * ``inbound``: read-only. Follows APRSd's message list and event stream to show inbound
      messages and settle outbound delivery state. Sends nothing, ever.
    * ``enabled``: outbound. A bridge route targeting ``aprs`` may hand messages to APRSd. There
      is no default and no fallback ``route``, and the operator acknowledges that forwarded
      text becomes public.
    """

    enabled: bool = False
    inbound: bool = False
    url: str = "http://127.0.0.1:8745"
    token_file: str = ""  # path to APRSd's token file; the token itself is never in this config
    route: Literal["aprs-is", "rf"] | None = None  # required when enabled
    # Everything the bridge forwards is a mesh DM; on "rf" it goes out in the clear and on
    # "aprs-is" it is published and archived online. Must be set to say you accept that.
    acknowledge_public: bool = False
    timeout: float = Field(default=5.0, gt=0, le=30)  # seconds, total per request
    poll_interval: float = Field(default=5.0, ge=1.0, le=300.0)  # snapshot period when no stream

    @model_validator(mode="after")
    def _check_enabled(self) -> AprsdConfig:
        if not (self.enabled or self.inbound):
            return self
        if not is_loopback_http_url(self.url):
            # The value is not repeated: it may carry a password.
            raise ValueError(
                "[aprsd] url must be a plain http:// loopback IP URL "
                "(http://127.0.0.1:PORT or http://[::1]:PORT)"
            )
        if self.enabled and self.route is None:
            raise ValueError("[aprsd] route is required ('aprs-is' or 'rf'): there is no default")
        if not self.token_file.strip():
            raise ValueError("[aprsd] token_file is required: every APRSd request is authenticated")
        if self.enabled and not self.acknowledge_public:
            raise ValueError(
                "[aprsd] acknowledge_public = true is required: a forwarded mesh message is sent "
                "in the clear on the air (rf) or published and archived online (aprs-is)"
            )
        return self

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""

    @property
    def port(self) -> int:
        return urlsplit(self.url).port or 80


class Js8CallSourceConfig(BaseModel):
    enabled: bool = False
    host: str = "localhost"
    port: int = 2237  # JS8Call API default port
    callsign: str = "N0CALL"
    poll_interval: int = 10  # inbox poll in seconds


class RigctldConfig(BaseModel):
    enabled: bool = False
    host: str = "localhost"
    port: int = 4532  # rigctld default port
    poll_interval: int = 5  # seconds


Transport = Literal["mesh", "aprs", "js8call"]

_MESH_ID_RE = re.compile(r"^![0-9a-f]{8}$")
_CALLSIGN_RE = re.compile(r"^[A-Z0-9]{3,6}(-([0-9]|1[0-5]))?$")


def normalize_address(transport: str, value: str) -> str:
    """Return the canonical form of an address on a transport, or raise ValueError.

    mesh: ``!xxxxxxxx`` node id.  aprs / js8call: callsign with optional SSID.
    Broadcast and group addresses (``broadcast``, ``@ALLCALL``, ...) are rejected.
    """
    v = value.strip()
    if transport == "mesh":
        v = v.lower()
        if not _MESH_ID_RE.match(v):
            raise ValueError(f"invalid mesh node id {value!r} (expected !xxxxxxxx)")
        return v
    if transport in ("aprs", "js8call"):
        v = v.upper()
        if not _CALLSIGN_RE.match(v):
            raise ValueError(f"invalid callsign {value!r}")
        return v
    raise ValueError(f"unknown transport {transport!r}")


class BridgeRoute(BaseModel):
    """One explicit, one-way forwarding rule, to the single destination ``to_id`` on ``target``.

    A plain route relays only direct messages from ``from_id`` (on ``source``) addressed to this
    station. Two kinds of route are different, because they publish mesh text on APRS, and each
    needs its own explicit opt-in (and ``[bridge.gateway] mesh_to_aprs = true``):

    * ``channel`` (mesh -> aprs): that public mesh channel's *broadcasts* from ``from_id``, never
      direct messages; the channel must be in ``[bridge.gateway] allowed_channels``.
    * ``publish_direct_messages = true`` (mesh -> aprs, no ``channel``): direct messages to this
      station from ``from_id`` are published on APRS. Without it such a route is refused at load.

    Neither proves who sent the text: a mesh sender (and, from APRS, a callsign) is a claim.
    """

    source: Transport
    target: Transport
    from_id: str
    to_id: str
    channel: str = ""  # mesh -> aprs only: the channel NAME (as the device reports it)
    publish_direct_messages: bool = False  # mesh -> aprs only, without channel: see above

    @field_validator("channel")
    @classmethod
    def _strip_channel(cls, v: str) -> str:
        return v.strip()

    @field_validator("to_id")
    @classmethod
    def _check_to(cls, v: str, info) -> str:
        return normalize_address(info.data.get("target", ""), v)

    @field_validator("from_id")
    @classmethod
    def _check_from(cls, v: str, info) -> str:
        return normalize_address(info.data.get("source", ""), v)

    @field_validator("target")
    @classmethod
    def _check_distinct(cls, v: str, info) -> str:
        if v == info.data.get("source"):
            raise ValueError("bridge route source and target must differ")
        return v


class GatewayConfig(BaseModel):
    """The APRS <-> Meshtastic gateway (through APRSd). Everything is off by default.

    Each direction is enabled on its own. ``mesh_to_aprs`` puts mesh text on a public network. It
    carries a direct message only on a route that says ``publish_direct_messages = true``, and a
    channel's broadcasts only on a route naming a channel listed in ``allowed_channels`` (empty by
    default: none). ``allowed_channels`` are channel NAMES as the device itself reports them for
    the packet (a packet on an unnamed channel, an encrypted one with a non-default key, one that
    came via MQTT or one with no channel field is never forwarded). Listing a channel says it is
    fit for public APRS; the mesh sender on it is unauthenticated.

    ``aprs_to_mesh`` forwards only a new message from a mapped callsign whose timestamp is known
    and at most ``max_age_s`` old, at most ``aprs_to_mesh_per_min`` per route per minute.
    """

    aprs_to_mesh: bool = False
    mesh_to_aprs: bool = False
    allowed_channels: list[str] = []
    max_age_s: int = Field(default=600, ge=30, le=86400)  # an inbound APRS message older is stale
    aprs_to_mesh_per_min: int = Field(default=3, ge=1, le=60)  # per route token bucket

    @field_validator("allowed_channels")
    @classmethod
    def _channels(cls, v: list[str]) -> list[str]:
        out = [c.strip() for c in v]
        if any(not c for c in out):
            raise ValueError("[bridge.gateway] allowed_channels must not contain an empty name")
        return out


class BridgeConfig(BaseModel):
    # Forwarding is opt-in: nothing is relayed unless a route is listed here.
    routes: list[BridgeRoute] = []
    max_attempts: int = 3  # total send attempts per forwarded message
    gateway: GatewayConfig = GatewayConfig()

    @model_validator(mode="after")
    def _public_routes_are_opted_in(self) -> BridgeConfig:
        for r in self.routes:
            mesh_to_aprs = (r.source, r.target) == ("mesh", "aprs")
            if (r.channel or r.publish_direct_messages) and not mesh_to_aprs:
                raise ValueError(
                    "a bridge route's channel and publish_direct_messages only apply to "
                    "mesh -> aprs routes"
                )
            if not mesh_to_aprs:
                continue
            if r.channel and r.publish_direct_messages:
                raise ValueError("a bridge route has either a channel or publish_direct_messages")
            if not r.channel and not r.publish_direct_messages:
                raise ValueError(
                    f"bridge route mesh -> aprs for {r.from_id} publishes the direct messages it "
                    "relays on APRS: set publish_direct_messages = true on the route to say so "
                    "(or channel = ... for a public channel's broadcasts)"
                )
            if not self.gateway.mesh_to_aprs:
                raise ValueError(
                    f"bridge route mesh -> aprs for {r.from_id} needs [bridge.gateway] "
                    "mesh_to_aprs = true"
                )
            if r.channel and r.channel not in self.gateway.allowed_channels:
                raise ValueError(
                    f"bridge route channel {r.channel!r} is not in [bridge.gateway] "
                    "allowed_channels: mesh text is never put on APRS from an unlisted channel"
                )
        return self


class ApiConfig(BaseModel):
    """Local read-only HTTP/JSON + SSE API for other clients on this machine (off by default).

    Loopback IP literal only unless ``allow_remote`` says otherwise. Every request needs a bearer
    token, read from ``token_file`` (created owner-only on first start when missing; the default
    is ``api-token`` in the per-user meshtop config directory). The token is never in this config.
    """

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=8747, ge=0, le=65535)  # 0 = let the OS pick; logs/TUI show it
    allow_remote: bool = False
    token_file: str = ""  # empty = the default path
    # A second, separate opt-in: without it the API cannot transmit anything.
    allow_send: bool = False
    send_per_min: int = Field(default=6, ge=1, le=30)  # accepted sends per minute, all clients
    ack_timeout: float = Field(default=120.0, ge=10.0, le=3600.0)  # s until an unACKed send expires

    @model_validator(mode="after")
    def _loopback_unless_allowed(self) -> ApiConfig:
        if self.enabled and not self.allow_remote and not is_loopback_ip(self.host):
            raise ValueError(
                f"[api] host {self.host!r} is not a loopback IP literal (127.0.0.1 or ::1); "
                "set allow_remote = true to serve other machines"
            )
        return self


class Config(BaseModel):
    source: SourceConfig = SourceConfig()
    nmea_server: NmeaServerConfig = NmeaServerConfig()
    aprs: AprsConfig = AprsConfig()
    gpsd: GpsdConfig = GpsdConfig()
    rigtop: RigtopConfig = RigtopConfig()
    tnc: TncSourceConfig = TncSourceConfig()
    js8call: Js8CallSourceConfig = Js8CallSourceConfig()
    radio: RigctldConfig = RigctldConfig()
    aprsd: AprsdConfig = AprsdConfig()
    api: ApiConfig = ApiConfig()
    bridge: BridgeConfig = BridgeConfig()

    @model_validator(mode="after")
    def _gateway_needs_aprsd(self) -> Config:
        gw = self.bridge.gateway
        if gw.aprs_to_mesh and not self.aprsd.inbound:
            raise ValueError("[bridge.gateway] aprs_to_mesh needs [aprsd] inbound = true")
        if gw.mesh_to_aprs and not self.aprsd.enabled:
            raise ValueError("[bridge.gateway] mesh_to_aprs needs [aprsd] enabled = true")
        if self.aprsd.inbound and not gw.aprs_to_mesh:
            dead = [r.from_id for r in self.bridge.routes if r.source == "aprs"]
            if dead:
                raise ValueError(
                    f"bridge route(s) from APRS callsign(s) {', '.join(dead)} would never fire: "
                    "with [aprsd] inbound = true they need [bridge.gateway] aprs_to_mesh = true"
                )
        return self

    @model_validator(mode="after")
    def _api_port_is_free(self) -> Config:
        if not (self.api.enabled and self.api.port):
            return self
        for name in ("nmea_server", "gpsd", "rigtop"):
            other = getattr(self, name)
            if other.enabled and other.port == self.api.port:
                raise ValueError(f"[api] port {self.api.port} is already used by [{name}]")
        return self

    @model_validator(mode="after")
    def _one_aprs_transport(self) -> Config:
        # Both would answer for the "aprs" bridge transport; only one component may own it.
        if (self.aprsd.enabled or self.aprsd.inbound) and self.tnc.enabled:
            raise ValueError(
                "[aprsd] (enabled or inbound) and [tnc] cannot both be enabled: APRSd owns the "
                "station's APRS/KISS session, so use APRSd for RF and APRS-IS (see meshtop#22)"
            )
        return self


class ConnectionTarget(BaseModel):
    """The config fields that say *what to connect to*.

    The CLI flags and the TUI (``ble on``, ``serial on``, ``tcp <host>``, ``... off``) change
    these at run time, so they must not be written back to the config file: save the file's own
    values with :meth:`apply_to`. Every field the runtime or the TUI assigns belongs here.
    """

    model_config = ConfigDict(frozen=True)

    type: SourceType
    port: str
    ble_device: str
    tcp_host: str
    device_host: str  # source.lora.device_host: the TCP node used for sending

    @classmethod
    def from_config(cls, cfg: Config) -> ConnectionTarget:
        return cls(
            type=cfg.source.type,
            port=cfg.source.port,
            ble_device=cfg.source.ble.device,
            tcp_host=cfg.source.tcp.host,
            device_host=cfg.source.lora.device_host,
        )

    def apply_to(self, cfg: Config) -> None:
        cfg.source.type = self.type
        cfg.source.port = self.port
        cfg.source.ble.device = self.ble_device
        cfg.source.tcp.host = self.tcp_host
        cfg.source.lora.device_host = self.device_host


class ConfigError(Exception):
    """A config file that cannot be loaded. ``problems`` holds one short line per fault."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def load_config(path: Path) -> Config:
    # No exists() check first: it also says False when the file cannot be stat'ed, which would
    # silently replace the operator's settings with the defaults.
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return Config()
    except RecursionError as exc:
        raise ConfigError(["TOML nesting too deep"]) from exc
    except OSError as exc:
        raise ConfigError([exc.strerror or str(exc)]) from exc
    except ValueError as exc:  # TOMLDecodeError, or UnicodeDecodeError for a non-UTF-8 file
        raise ConfigError([str(exc)]) from exc
    bridge = data.get("bridge")
    legacy = {"mesh_to_aprs", "mesh_to_js8call", "aprs_to_mesh", "js8call_to_mesh"}
    if isinstance(bridge, dict) and legacy & set(bridge):
        from loguru import logger

        logger.warning(
            "[bridge] mesh_to_*/..._to_mesh flags are no longer supported and are ignored; "
            "define explicit [[bridge.routes]] entries to enable forwarding"
        )
    _warn_changed_defaults(data)
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(part) for part in err['loc']) or '<root>'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise ConfigError(problems) from exc


def _warn_changed_defaults(data: dict) -> None:
    """Tell a user whose file relied on a default that is now off, instead of silently dropping it.

    ``[nmea_server]`` and ``[gpsd]`` used to default to enabled, and ``[tnc]`` to a 600 s beacon.
    """
    from loguru import logger

    for table in ("nmea_server", "gpsd"):
        section = data.get(table)
        if isinstance(section, dict) and "enabled" not in section:
            logger.warning(
                f"[{table}] has no 'enabled' key: it is now off by default (it used to be on). "
                f"Set enabled = true to keep it."
            )
    tnc = data.get("tnc")
    if isinstance(tnc, dict) and tnc.get("enabled") and "beacon_interval" not in tnc:
        logger.warning(
            "[tnc] has no 'beacon_interval': position beacons are now off by default "
            "(they used to be sent every 600 s). Set beacon_interval = 600 to keep them."
        )


def save_config(cfg: Config, path: Path) -> None:
    import tomli_w

    with path.open("wb") as f:
        tomli_w.dump(cfg.model_dump(exclude_none=True), f)
