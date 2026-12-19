# meshtop — review mandates

Overlay for the shared `pr-review-and-fix` spine. meshtop is a Python 3.14 bridge between
Meshtastic devices (serial / BLE / TCP / MQTT) and ham-radio tooling (APRS-IS, a KISS TNC
via Direwolf, JS8Call, gpsd/NMEA servers for pi-star and rigtop, a Textual TUI). Some paths
can put a transmission on the air or publish the operator's location, so "wrong" can mean an
RF packet or a leaked position, not only a bad display.

## Reviewer types

No repo-defined reviewer types (there is no `.claude/agents/`): use `general-purpose` for all
five slots.

## Review-shape trigger paths

Added to the spine's absolute triggers (a hit means full fanout):

```bash
git diff --name-only origin/main...HEAD | grep -nE \
  'meshtop/(bridge|local_fix|mesh_sender|position|config)\.py|meshtop/sinks/|meshtop/sources/(aprs_tnc|js8call|meshtastic)\.py'
```

## Shared prompt preamble (give every agent this, plus its mandate below)

> You are reviewing a pull request to meshtop. You are read-only: do not edit files.
> Inputs: the diff, the PR title and the PR body. Read surrounding code when the diff alone is
> not enough, and read `CLAUDE.md` for conventions. Report only defects you can point at
> (file and line) and justify; do not report style that `ruff` already enforces. Return a JSON
> array (empty array if nothing) of
> `{"lens": "<your lens>", "severity": "Critical|Important|Minor", "file": "...", "line": N,
> "description": "...", "suggestion": "..."}`.

## Agent 1 — correctness (`lens: correctness`)

Logic errors, wrong or missing handling of `None`/empty/error returns, unit errors (m/s vs
knots, degrees vs NMEA `ddmm.mmmm`, 1e-7 fixed-point lat/lon), time handling (observation time
vs receive time; naive vs aware `datetime`; `time.monotonic()` for durations), exception
handling that swallows an error a caller needs to see (senders must raise, not log-and-return),
resource leaks (sockets, serial ports, threads not joined, `paho` clients), and state that goes
stale after a reconnect. Python 3.14 syntax such as `except A, B:` (no parentheses) is valid
here — do not flag it. Also: does the code do what the PR body says it does?

## Agent 2 — architecture (`lens: architecture`)

The conventions in `CLAUDE.md`: config is loaded once in `cli.main()` and passed down, never
re-read at runtime; sources produce `Position` / `NodeInfo` / `TextMessage` through callbacks
and sinks consume them; `meshtop/position.py` is the shared data contract and no sink imports a
source or the reverse; sinks run as background threads and the main thread owns the source
loop. Flag a second implementation of something that exists (`LocalFixGate`, `normalize_address`,
`listen_socket`, `get_local_node_id`), UI logic added to `cli.py` or orchestration added to
`tui.py` (~1,500 lines) that belongs in a source/sink/helper, and new coupling between sinks.
Desktop/TUI code must not reach into another component's private state.

## Agent 3 — security (`lens: security`)

Network surface: the NMEA, gpsd and rigtop servers must bind loopback unless the user sets
`host`; no new listener without a `host` option. The MQTT observer and any broker connection
must stay opt-in (`source.lora.observe`); defaults in `LoraSourceConfig` are public Meshtastic
credentials, not secrets. Secrets and private data must not be logged or echoed: APRS-IS
passcode, channel PSKs, and message text (INFO logs carry lengths only). Untrusted bytes parsed
from the network, serial or radio (KISS framing, AX.25, aprslib output, JS8 JSON, Meshtastic
protobufs): length, encoding, malformed frames. Address inputs must go through
`normalize_address`. Anything that lets a remote peer cause transmission or choose a
destination. Do not accept a silent downgrade of BLE pairing/link security.

## Agent 4 — tests (`lens: tests`)

Do the tests fail when the behaviour is broken? Look for tests that mock the very thing under
test, assertions a regression would still satisfy, and fixed `sleep`s instead of conditions.
Tests must never transmit on RF, open real serial/BLE devices, or connect to a real broker or
APRS-IS: use fake senders/adapters, `SimpleNamespace` interfaces, and sockets on `127.0.0.1`
port 0 (see `tests/test_bridge.py`, `tests/test_local_fix.py`,
`tests/test_network_exposure.py`). CI runs tests on Linux and Windows: no hardcoded path
separators, CRLF assumptions or POSIX-only calls. New behaviour needs a test; a bug fix needs
one that fails without the fix. New test files match `.gitignore`'s `test_*.py` and must be
force-added (`git add -f`): flag a PR whose new tests are not in the diff. Apply the shared
`references/test-quality.md` contract.

## Agent 5 — domain risk: transmit, location privacy and exposure (`lens: domain`)

This repo's fifth agent. Cover only what the diff touches; return `[]` otherwise.

- **Transmission is opt-in and explicit.** No automatic TX on startup, reconnect or receive.
  The message bridge relays only over a configured `[[bridge.routes]]` entry, only for messages
  addressed directly to this station, only to the route's fixed `to_id`; broadcasts, group
  addresses (`@ALLCALL`) and overheard traffic must never be forwarded; broker-sourced (`mqtt`)
  events are never a bridge transport. Delivery state must be truthful: a failed or
  disconnected send is `failed`, never `sent`.
- **Location privacy.** Only a fresh, valid fix from the *local* node (`LocalFixGate`) may reach
  GPS outputs (NMEA/gpsd/rigtop/APRS) or a beacon cache. Remote nodes, APRS/JS8/MQTT
  observations, unknown local identity, stale (default >10 min) or `0,0` fixes must be
  rejected; a DB replay must keep its original observation time, never "now".
- **Protocol framing.** KISS FEND/FESC escaping, AX.25 callsign/SSID encoding, APRS message
  limits (67 chars) and `{seq`/`msgNo` handling, NMEA checksum and hemisphere/sign, Maidenhead
  precision, Meshtastic PSK expansion (`AQ==` shorthand) and node-id format `!xxxxxxxx`.
- **Threads and lifecycle.** Callbacks arrive on device, pubsub, MQTT and socket threads; the
  Textual UI may only be touched through `post_message` / `call_from_thread`. Every started
  socket/thread/client needs a matching stop that is safe to call twice; no unbounded waits or
  retry loops on the main thread; do not add `os._exit` or hide errors at shutdown.
