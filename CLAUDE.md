# meshtop — Claude Code instructions

## Product architecture

Read [AGENTS.md](AGENTS.md), then [ARCHITECTURE.md](ARCHITECTURE.md) and [ROADMAP.md](ROADMAP.md), before changing inter-app boundaries, transport selection or runtime ownership. The shared suite architecture lives in [radio-ops](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md); it is the target design, not proof that future interfaces exist. Follow the existing implementation contracts until explicitly migrated.


## Project layout

```
meshtop/
  __init__.py
  __main__.py
  cli.py           # entry point, argument parsing; console and TUI are thin views of the runtime
  runtime.py       # UI-independent core: sinks, radio sources, bridge, source connect/retry/stop
  config.py        # Pydantic models + TOML loader
  position.py      # Position dataclass (lat, lon, alt, speed, course, fix)
  sources/
    __init__.py
    serial.py      # USB-serial (Meshtastic device, pyserial)
    tcp.py         # TCP source (Meshtastic TCPInterface)
    ble.py         # BLE source (bleak + meshtastic BLEInterface)
    lora.py        # LoRa-gateway via MQTT (paho-mqtt)
    aprsd_api.py   # outbound messaging adapter for the standalone APRSd HTTP API (bridge sender)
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
