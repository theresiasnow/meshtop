# meshtop — serialize rules

Task classes that must **never** be dispatched to parallel agents in this repo. "Two tasks
touching the same file" is already in the shared body.

- **Dependency and version files.** `pyproject.toml`, `uv.lock`, `CHANGELOG.md`. The Release
  workflow (`cz bump`) owns `version` and the changelog on `main` (a bump also rewrites
  `uv.lock`'s package version); agents must not edit them.
  Dependency changes (and the resulting lock) are one owner. `uv run` may rewrite `uv.lock`
  locally: restore it unless the task is about dependencies.
- **The data contract.** `meshtop/position.py` (and `TextMessage` / `NodeInfo` in
  `meshtop/sources/meshtastic.py`). A field change touches every source, sink and the TUI, so
  it is its own task, finished before any task that consumes it.
- **Coupled files that must move together:**
  - `meshtop/config.py` ↔ `meshtop.example.toml` ↔ `save_config` round-trip (a new option and
    its documented default);
  - `meshtop/cli.py` ↔ `meshtop/tui.py` (the `_on_connect` / `_on_disconnect` / `_get_iface`
    / `_save_channels` hooks and the callback wiring);
  - `meshtop/bridge.py` ↔ `BridgeRoute` in `config.py` ↔ the senders in `sources/aprs_tnc.py`
    and `sources/js8call.py`;
  - `meshtop/local_fix.py` ↔ `sources/_mesh_decode.py` ↔ `sources/meshtastic.py` (observation
    time and `node_id`/`source` on `Position`).
- **Orchestration.** `meshtop/cli.py` startup/shutdown and connection lifecycle is single-owner:
  one task at a time, nothing else may change it concurrently.
- **`.gitignore` and `.claude/skills/**`** (overlay files and their un-ignore rules).

Branching: the repo uses `feat/*`, `fix/*`, `chore/*` branches and a PR to `main`
(`CLAUDE.md`; a hook blocks commits on `main`). `.claude/settings.json` configures worktrees,
so the worktree convention in the shared body applies.
