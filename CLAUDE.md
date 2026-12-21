# meshtop — Claude Code instructions

## Product architecture

Read [AGENTS.md](AGENTS.md), then [ARCHITECTURE.md](ARCHITECTURE.md) and [ROADMAP.md](ROADMAP.md), before changing inter-app boundaries, transport selection or runtime ownership. **For cross-product, backend, transport or plugin changes, read the four canonical radio-ops documents linked in AGENTS.md** (architecture, contracts, plugin architecture and suite roadmap), resolving them as described there. They are the target design, not proof that future interfaces exist. Follow the existing implementation contracts until explicitly migrated.

For shared review workflows, use the installed [pr-review-and-fix skill](https://github.com/Anaxiatech-AB/claude-skills/blob/main/pr-review-and-fix/SKILL.md) with this repo's [review mandates](.claude/skills/pr-review-and-fix/references/review-mandates.md) and other local overlays; preserve the repository's existing PR rules.


## Project layout

```
meshtop/
  __init__.py
  __main__.py
  cli.py           # entry point, argument parsing; console and TUI are thin views of the runtime
  runtime.py       # UI-independent core: sinks, radio sources, bridge, source connect/retry/stop
  config.py        # Pydantic models + TOML loader
  position.py      # Position dataclass (lat, lon, alt, speed, course, fix)
  gateway.py       # GatewayPolicy + GatewayFacts: every APRS <-> mesh gateway gate, decided in one place
  textutil.py      # strip_controls: C0/C1 removal for text from outside shown in a terminal
  sources/
    __init__.py
    serial.py      # USB-serial (Meshtastic device, pyserial)
    tcp.py         # TCP source (Meshtastic TCPInterface)
    ble.py         # BLE source (bleak + meshtastic BLEInterface)
    lora.py        # LoRa-gateway via MQTT (paho-mqtt)
    aprsd_api.py   # standalone APRSd HTTP API: outbound bridge sender + read-only inbound follower (messages, ACKs, route state)
    _sse.py        # small stdlib text/event-stream client (stop flag, bounded framing) used by the inbound follower
  sinks/
    __init__.py
    nmea_server.py # TCP NMEA server for pi-star (default port 10110)
    aprs.py        # APRS-IS beacon (callsign, passcode, interval)
    gpsd.py        # gpsd-compatible JSON server (port 2947)
    rigtop.py      # NMEA TCP server consumed by rigtop as gps2ip source
tests/
  test_config.py
  test_nmea.py
```

## Key conventions

- Config is loaded once in `cli.main()` — pass values down, don't re-read TOML at runtime
- Orchestration lives in `Runtime`; views implement `runtime.Listener` and never start/stop adapters themselves. No `os._exit` — shut down via `Runtime.stop()`
- Sources produce `Position` objects via callback; sinks consume them
- All sinks run as background threads; `Runtime` owns the source lifecycle (connect on a worker thread, bounded retries) and the main thread runs the view (Textual, or a wait loop with `--no-tui`)
- `position.py` is the shared data contract — no sink/source imports the other
- Read the shared [testing strategy](https://github.com/theresiasnow/radio-ops/blob/main/TESTING.md) before writing or reviewing tests
- A `PreToolUse` hook (`.claude/hooks/block-main-commit.py`) refuses `git commit` on `main`/`master` from Claude, hotfixes included: branch first (`feat/*`, `fix/*`, `chore/*`), or commit by hand outside Claude. It judges the repo the command targets, not the session directory

## Running

`make help` lists shortcuts; `make check` runs what CI runs (lint, format check, tests). Plain `uv` commands below work without make.

```
uv run meshtop --help
uv run meshtop --source serial --port COM3
uv run meshtop --source tcp --config meshtop.toml
uv run pytest tests/
uv run ruff check meshtop/
```
