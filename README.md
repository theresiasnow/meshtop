# meshtop

GPS bridge for Meshtastic devices — reads position, telemetry and messages via Bluetooth (BLE), USB serial or LoRa/MQTT and forwards to pi-star, APRS-IS, gpsd, and rigtop.

## Terminal requirements

meshtop uses a full-screen TUI that requires a terminal with **true color** and **Unicode** support.

| Platform | Recommended | Works | Avoid |
|---|---|---|---|
| Windows | [Windows Terminal](https://aka.ms/terminal) | Git Bash (mintty), WSL | cmd.exe, PowerShell 5 console |
| macOS | [iTerm2](https://iterm2.com) | Terminal.app (macOS 12+) | — |
| Linux | Any modern terminal (GNOME Terminal, Konsole, Alacritty, kitty) | — | — |

**Font:** use a monospace font that includes Unicode box-drawing characters — most system defaults work (Consolas, SF Mono, DejaVu Sans Mono). [Nerd Fonts](https://www.nerdfonts.com) give the best look but are not required.

**Color:** the TUI requires 256-color or true-color (24-bit) support. In Windows Terminal this is on by default. In other terminals set `COLORTERM=truecolor` if colors look wrong.

## Connecting via Bluetooth (BLE)

Before connecting from meshtop, two things must be true:

1. **Disable Bluetooth PIN on the device.**
   In the Meshtastic app: *Radio Config → Bluetooth → Pairing Mode → No PIN* (or Fixed with PIN disabled).
   With PIN enabled, Windows pairing fails silently and the app cannot connect.

2. **Disconnect any other app first.**
   Meshtastic devices only allow one BLE connection at a time. Close the Meshtastic mobile app (or turn off Bluetooth on the phone) before running `ble on` in meshtop.

## Connecting via USB serial

Enable Serial Console on the device:
*Radio Config → Module Config → Serial → Enabled: ON*

Without this the device does not speak the Meshtastic protocol over USB and the connection will time out.

## Usage

```
uv run meshtop                        # start with TUI (reads meshtop.toml)
uv run meshtop --source ble           # connect via Bluetooth on startup
uv run meshtop --source serial --port COM4
uv run meshtop --no-tui --debug       # plain console output with debug logging
```

`--no-tui` runs the same runtime as the TUI: it starts every enabled sink and radio source (a
Direwolf TNC with `beacon_interval > 0` **beacons on RF**, JS8Call, rigctld), the message bridge
when `[[bridge.routes]]` are configured, and the MQTT observer when `source.lora.observe` is set.
It prints an "Active outputs" list at startup. A failed startup connect (after
`source.connect_attempts` tries) exits with code 1; Ctrl-C or SIGTERM exits normally.

### TUI commands

| Command | Description |
|---|---|
| `ble on` | Scan for nearby Meshtastic devices and connect via BLE |
| `ble off` | Disconnect BLE |
| `serial on` | Pick a serial port and connect |
| `serial off` | Disconnect serial |
| `tcp <HOST>` | Set TCP node for sending (e.g. `tcp 192.168.1.100`); on MQTT source keeps receiving via MQTT |
| `tcp off` | Clear TCP send target |
| `beacon on/off` | Stop or resume position beacons on every path: APRS-IS and the RF TNC beacon (this session only) |
| `msg [#<ch>] <NODE\|^all> <text>` | Send a text message — node can be short name, hex suffix or full ID; `#1` selects secondary channel |
| `! <text>` | Send to last `msg` recipient (shortcut) |
| `pos send <NODE>` | Send your current position to a node |
| `trace <NODE>` | Send a traceroute request |
| `info <NODE>` | Send node info request |
| `channel` | Open channel encryption settings |
| `node` | List all heard nodes |
| `log` | Dump recent event log |
| `help` | List all commands |

Up/down arrows in the command bar navigate command history.

## Configuration

meshtop reads `meshtop.toml` from the current directory (or pass `--config <path>`). Copy `meshtop.example.toml` as a starting point.

**Nothing listens or transmits unless you turn it on.** With no config file, meshtop opens no
NMEA, gpsd or rigtop port, uploads nothing to APRS-IS and does not beacon on RF. Enable each output
explicitly: `[nmea_server]`, `[gpsd]`, `[rigtop]`, `[aprs]`, and a Direwolf `[tnc]` with
`beacon_interval > 0`. `beacon_interval` is `0` (off) or at least 60 seconds.

`[aprs]` and `[tnc]` beaconing are legacy: APRS is moving to APRSd (see issue #22), so prefer
beaconing from APRSd for new setups.

> **Upgrading:** `[nmea_server]` and `[gpsd]` used to default to enabled, and `[tnc]` to a 600 s
> beacon. If you relied on that, add `enabled = true` to `[nmea_server]` / `[gpsd]` and
> `beacon_interval = 600` to `[tnc]`. A config that already sets these keys is unchanged. The
> rigtop sink uses its own port (10111), so it does not conflict with a standalone Rigtop that
> serves NMEA/gpsd on 10110/2947.

### APRSd (optional: read-only inbound and/or outbound)

APRS messaging belongs to the standalone [APRSd](https://github.com/theresiasnow/aprsd) service.
meshtop talks to it over its local HTTP API with two **separate, independent opt-ins**, both off
by default:

- `inbound = true` — **read-only**. Shows APRSd's inbound messages, settles bridge deliveries
  from its ACKs and shows route state. It only issues `GET` requests, so it cannot transmit.
  It needs just `url` and `token_file`. If APRSd is down the mesh side is unaffected.
- `enabled = true` — **outbound**. Lets a `[[bridge.routes]]` entry targeting `aprs` hand
  messages to APRSd instead of meshtop's own TNC (needs `route` and `acknowledge_public` too).

#### Inbound (read-only)

```toml
[aprsd]
inbound       = true
token_file    = "/path/to/aprsd/token"   # the token file APRSd wrote; the URL rules below apply
poll_interval = 5.0                      # seconds between lists while the event stream is down
```

meshtop lists APRSd's messages once, then follows its event stream and resumes from the last
event it saw. Inbound messages are **shown only**: nothing is forwarded from them (forwarding is
a separate opt-in). The status line in the sinks panel says what the data is:

| Status | Meaning |
|---|---|
| `connecting` | nothing heard from APRSd yet |
| `live` | following the event stream |
| `polling` | the stream is unavailable (or not offered); the list is re-read every `poll_interval` |
| `down` | APRSd or the network failed; what is shown is stale, retries back off to a minute |
| `unauthorized` | APRSd rejected the token (check `token_file`) |
| `incompatible` | APRSd answers, but not with API v1 and the `messages` capability |

Delivery state of what the bridge hands to APRSd is kept per forward:

| State | Meaning |
|---|---|
| `queued` | not yet handed over |
| `sent` | APRSd reports it was written to the route |
| `accepted (queued_to_tnc)` | APRSd took it (written to the KISS TNC) but it is **not** known to be on the air or delivered; an unknown state APRSd reports is shown the same way |
| `acked` | APRSd's own `acked` event (or its stored record) says the message was acknowledged. It never comes from anything meshtop assumes |
| `failed` | refused, unreachable, or APRSd reports it `rejected` / `expired` / `failed`; a message that already left is never re-sent |

#### Outbound

An outbound message is only handed to APRSd when every one of these is set, so nothing is ever
sent by accident:

```toml
[aprsd]
enabled            = true
token_file         = "/path/to/aprsd/token"   # the token file APRSd wrote
route              = "rf"                     # "aprs-is" or "rf": required, there is no default
acknowledge_public = true                     # required: see the warning below

[[bridge.routes]]
source = "mesh"
target = "aprs"
from_id = "!a1b2c3d4"
to_id = "SM0ABC-7"
```

> **Forwarded messages are public.** The bridge relays direct messages that were private on the
> mesh. With `route = "rf"` the sender id and text go out **in the clear on the air**; with
> `route = "aprs-is"` they are **published on the internet and archived** (for example by
> aprs.fi), whatever their privacy on the mesh. `acknowledge_public = true` records that you
> accept this for the routes you configure. Check your licence and local rules first.

- The URL must be a plain `http://` loopback **IP** address (default `http://127.0.0.1:8745`);
  `localhost` and other names are refused. The bearer token is sent to whatever process listens
  on that port, so on a machine shared with other users keep APRSd running (another user could
  otherwise bind the port and receive the token).
- Use `[aprsd]` **or** `[tnc]`, not both: APRSd owns the station's APRS/KISS session. The config
  is rejected otherwise, and `[tnc]` is then not available as an APRS position or message source.
- A message counts as `sent` only when APRSd confirms it wrote it to the route; a refusal (route
  disabled, rate limit, transmit failure, loop, invalid text) is recorded as `failed` with
  APRSd's code. Invalid text and loops are not retried. `acked` comes only from APRSd's events
  or its stored record when `inbound = true` (see the state table above); without it a delivery
  stays `sent` or `accepted`.
- Every send carries an idempotency key, so a repeat of the same forward cannot send twice. The
  bridge does not yet retry failed forwards on its own.
- APRS text is ASCII only, one line, up to 67 characters and none of `{ | ~`: a forward that
  breaks this fails permanently **before** any request is made and is never altered. Gateway
  forwards start with `[gw] <sender>: `, so the text itself gets 67 minus that prefix.
- The request has a total deadline (`timeout`, default 5 s). Forwarding runs on its own worker
  thread, so a stalled APRSd or mesh link never delays receive; the worker queue is bounded
  (200). A message that does not fit is recorded as a failed delivery (`bridge queue full`) for
  each matching route and counted in the sinks panel.

### APRS <-> Meshtastic gateway (optional, off by default)

`[bridge.gateway]` turns the bridge into an explicit gateway through APRSd, one direction at a
time. All gates are decided in one place (`meshtop/gateway.py`) from facts the adapters report.

```toml
[bridge.gateway]
aprs_to_mesh         = false   # needs [aprsd] inbound = true
mesh_to_aprs         = false   # needs [aprsd] enabled = true
allowed_channels     = []      # channel NAMES, as the device reports them
max_age_s            = 600
aprs_to_mesh_per_min = 3       # per route
```

- **APRS -> mesh:** a *new* message (not the first history listing; a later list while polling
  counts) from a mapped callsign, with a trustworthy APRSd timestamp at most `max_age_s` old,
  becomes a mesh DM to the mapped node, at most `aprs_to_mesh_per_min` per route (the rest are
  dropped and counted). A message with a missing or invalid timestamp is shown, never forwarded.
- **Mesh -> APRS** publishes mesh text on a public network, so each route opts in itself:
  `channel = "<name>"` forwards that channel's *broadcasts* (the channel must be listed in
  `allowed_channels`; the device must report it under that name, unencrypted or on the default
  key, and not via MQTT; a packet with no channel field or on an unnamed channel never goes), or
  `publish_direct_messages = true` forwards direct messages to this station from that node.
- **Breaking change:** a plain `mesh -> aprs` route (no `channel`, no `publish_direct_messages`)
  used to relay direct messages. It is now refused at load, and `mesh_to_aprs = true` (which
  needs `[aprsd] enabled`, not `[tnc]`) is required for either kind of route.
- A mapped mesh node or callsign is a **claim**, not an authentication: anyone who can transmit
  on that channel or callsign can be forwarded. A forward starts with `[gw] ` and anything that
  already does is never forwarded again (loop guard). `sent` on a gateway leg means only that the
  target network accepted it; only APRSd's own ACK makes it `acked`.

### Local API (optional, off by default)

`[api] enabled = true` serves MeshTop's runtime state (nodes, telemetry, positions, messages and a
live event stream) to other programs on this machine over a small versioned HTTP/JSON and SSE API:
loopback only, bearer-token authenticated, read-only unless you also set `allow_send = true`, and a
send always names exactly one node (no broadcast, no default route). See [docs/api.md](docs/api.md).

### Encryption keys (PSK)

Keys are base64-encoded and set in the TOML file or via the `channel` command in the TUI.

| Value | Meaning |
|---|---|
| `AQ==` | Meshtastic default 128-bit key (1-byte shorthand, same as the default in the app) |
| 16-byte base64 | AES-128 custom key (e.g. `6h/2yRlqjfzqGza/0C0SgQ==`) |
| 32-byte base64 | AES-256 custom key |
| *(empty)* | No encryption |

The primary channel (index 0) uses `primary_key` in `[source.lora]`. Named secondary channels each have their own `key` under `[source.lora.channels.NAME]`.

```toml
[source.lora]
primary_key = "AQ=="               # default Meshtastic key

[source.lora.channels.TSS]
enabled   = true
encrypted = true
key       = "6h/2yRlqjfzqGza/0C0SgQ=="   # 16-byte AES-128
```

To generate a random AES-128 key:
```
python -c "import os, base64; print(base64.b64encode(os.urandom(16)).decode())"
```