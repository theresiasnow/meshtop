## v0.17.1 (2026-12-21)

### Fix

- **config**: print short errors for any config file that cannot be loaded (#75)

## v0.17.0 (2026-12-21)

### Feat

- **api**: authenticated explicit send, docs and contract samples (#72)

## v0.16.0 (2026-12-20)

### Feat

- **runtime**: owned mesh send with delivery tracking (#71)

## v0.15.0 (2026-12-20)

### Feat

- **api**: SSE event stream with replay and resync (#70)

## v0.14.0 (2026-12-20)

### Feat

- **api**: read-only local HTTP/JSON API for runtime state (#69)

## v0.13.0 (2026-12-20)

### Feat

- **state**: runtime-held MeshState for nodes, telemetry, positions and messages (#68)

## v0.12.6 (2026-12-20)

### Fix

- **telemetry**: attribute device metrics to the node that sent them (#67)

## v0.12.5 (2026-12-20)

### Fix

- **cli**: show short config errors instead of a pydantic traceback (#65)

## v0.12.4 (2026-12-20)

### Fix

- **config**: put a floor of 0.5 s on source.retry_delay (#63)

## v0.12.3 (2026-12-20)

### Fix

- **config**: bound listener ports and report the bound port (#62)

## v0.12.2 (2026-12-20)

### Fix

- **tui**: show configured sink ports in status rows (#60)

## v0.12.1 (2026-12-20)

### Fix

- **tui**: make `beacon off` stop the TNC RF beacon too (#59)

## v0.12.0 (2026-12-20)

### Feat

- **bridge**: opt-in APRS <-> Meshtastic gateway through APRSd (#57)

## v0.11.0 (2026-12-20)

### Feat

- **aprsd**: follow APRSd messages, ACKs and route state read-only (#56)

## v0.10.0 (2026-12-20)

### Feat

- **aprsd**: add an opt-in outbound messaging adapter for APRSd (#52)

## v0.9.0 (2026-12-20)

### BREAKING CHANGE

- [nmea_server].enabled and [gpsd].enabled now default to false
(they were true), and [tnc].beacon_interval now defaults to 0 (it was 600).
To keep the old behaviour set enabled = true under [nmea_server] and [gpsd],
and beacon_interval = 600 under [tnc]. Configs that already set these keys are
unchanged.

### Fix

- **config**: make NMEA, gpsd and TNC beaconing opt-in (#49)

## v0.8.6 (2026-12-19)

### Fix

- **claude**: make the main-commit guard deny one command, on the target repo's branch (#39)

## v0.8.5 (2026-12-19)

### Fix

- **cli**: never persist the live connection target when saving config (#37)

## v0.8.4 (2026-12-19)

### Fix

- **runtime**: share one connection lifecycle between console and TUI (#30)

## v0.8.3 (2026-12-19)

### Fix

- **bridge**: explicit routes, direct-only relay and tracked delivery (#27)

## v0.8.2 (2026-12-19)

### Fix

- **network**: opt-in MQTT observer, loopback listeners, quieter logs (#28)

## v0.8.1 (2026-12-19)

### Fix

- **position**: only trusted local fixes feed GPS outputs and beacons (#26)

## v0.8.0 (2026-05-19)

### Feat

- **radio**: Direwolf TNC, JS8Call, rigctld and message bridge (#16)

## v0.7.0 (2026-03-27)

### Feat

- **tui**: move local node identity to subtitle bar (#13)

## v0.6.0 (2026-03-27)

### Feat

- **tui**: add SNR, hops, battery and last-heard to nodes panel (#12)

## v0.5.0 (2026-03-27)

### Feat

- **release**: add PyInstaller Windows installer, align with rigtop (#11)

## v0.4.1 (2026-03-27)

### Fix

- **tui**: rename wifi command to tcp (#10)

## v0.4.0 (2026-03-24)

### Feat

- **tui**: improve messaging UX and channel receive via MQTT observer

## v0.3.0 (2026-03-24)

### Feat

- **tui**: add channel encryption UI, msg history, and ! shortcut
- add WiFi/TCP source for devices with WiFi enabled
- **tui**: exchange positions and user info with specific nodes
- **tui**: add pos send, traceroute, and live-iface msg commands

### Fix

- **tui**: replace tooltips with visible cmd-hint bar
- **tui**: rename LorabridgeApp to MeshtopApp; add MQTT observer, log viewer, BLE watchdog

## v0.2.0 (2026-03-24)

### Feat

- **tui**: add Textual TUI with BLE/serial sources and multi-sink support
- **source**: implement Meshtastic MQTT source with protobuf decoding

### Fix

- **tui**: use localNode.nodeNum to identify local node for top-right panel
- **ble**: force clean exit; timeout BLE close to prevent hang on quit
- **tui**: show local node in top-right panel; update header on source change

### Refactor

- rename project from lorabridge to meshtop
