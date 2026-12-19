# meshtop — stack conventions for fix agents

Python 3.14, managed with `uv`. Read `CLAUDE.md` for the rest. Review **fix agents** touch only
their assigned file; implementation agents (`implement-and-ship`) own the files in their task.

- **Style:** `ruff`, line length 100, rule set in `pyproject.toml` (E, F, W, I, UP, B, SIM, RUF,
  PTH, PIE, TRY, G, C4, PERF). `ruff format` is enforced by CI on `meshtop/`. Python 3.14
  `except A, B:` (no parentheses) is valid and is what `ruff format` produces here.
- **Do not silence the checker to make a finding go away.** No new `# noqa`, `# type: ignore`,
  `# fmt: skip`, and do not extend the `ignore` list in `[tool.ruff.lint]` or the pylint
  `disable` list. Fix the code. An existing suppression stays unless the finding is about it.
- **Logging:** `loguru`. Never log message text, passcodes, PSKs or tokens at INFO or above
  (lengths and ids only). Do not turn a `ConnectionError` raised by a sender into a log line.
- **Config:** pydantic models in `meshtop/config.py`; validate at the boundary. A new option
  needs a default that is safe (listeners `127.0.0.1`, anything that connects out or transmits
  `False`) and an entry, commented, in `meshtop.example.toml`. Config is loaded once in
  `cli.main()`.
- **Data contract:** `meshtop/position.py` (`Position` carries `node_id`, `source`, observation
  `timestamp`). Do not add a field without updating every constructor in `sources/`. Sources and
  sinks do not import each other.
- **Product boundaries:** meshtop is an independent TUI and runtime, not a RigTop plugin: never
  import `rigtop` or `aprsd`. Another service is reached only through an explicitly configured
  HTTP/SSE client adapter, and APRS stays in APRSd: add no new APRS implementation (radio-ops
  [ARCHITECTURE.md](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md)).
- **Addresses:** validate mesh node ids and callsigns with `config.normalize_address`; never
  forward to a sender-supplied destination.
- **Sockets / threads:** new listeners go through `sinks/_net.listen_socket`; every `start()`
  needs an idempotent `stop()`; background threads are daemon threads with a name.
- **Tests:** `tests/`, fakes only — nothing may transmit, touch hardware or use the network
  beyond `127.0.0.1`. New files named `test_*.py` are git-ignored: stage with `git add -f`.
  Must pass on Linux and Windows.
- **Do not hand-edit** `CHANGELOG.md` or the `version` in `pyproject.toml` (the Release
  workflow's `cz bump` owns them). `uv.lock` is regenerated, never hand-edited: only the
  dependency task runs `uv lock` / `uv add`; everyone else restores an incidental rewrite.
- **Commit messages:** Conventional Commits, checked by `cz check` in CI.
