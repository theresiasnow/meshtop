# meshtop — local verify gate

Run before committing review fixes, from the repo root (or the worktree being reviewed). Mirrors
the jobs in `.github/workflows/ci.yml`. Report each as `passed` / `failed` / `not run` /
`blocked` (shared `references/verify-states.md`).

```bash
uv run ruff check meshtop/
uv run ruff format --check meshtop/
uv run pytest tests/ -q
uv run meshtop --help
uv run cz check --rev-range origin/main..HEAD
```

| # | Check | Applies when |
|---|---|---|
| 1 | `ruff check meshtop/` | any `meshtop/**/*.py` changed |
| 2 | `ruff format --check meshtop/` | any `meshtop/**/*.py` changed (CI fails on this) |
| 3 | `pytest tests/ -q` | any `.py` changed, or `pyproject.toml` / `uv.lock` |
| 4 | `meshtop --help` (CI's smoke job also runs an import check on a bare `uv sync`) | `cli.py`, `config.py`, packaging, entry points or imports changed |
| 5 | `cz check` on the commit range | before pushing (CI `Commit messages` job, PR-only) |

Notes:
- CI lints and format-checks `meshtop/` only, not `tests/`. Also run `uv run ruff check tests/`
  as hygiene, but a finding there is not a CI failure.
- If `uv run` fails because the exe is locked (meshtop running), add `--no-sync`. On at least
  one Windows setup `uv run pytest` fails with "Failed to canonicalize script path"; use
  `uv run python -m pytest tests/ -q` there.
- `uv run` can rewrite `uv.lock` (a different lock `revision` on an older uv). If `git status`
  shows it modified and the PR did not intend that, restore it (`git checkout -- uv.lock`).
- New `tests/test_*.py` files are git-ignored: check that they are actually staged (`git add -f`).
- CI runs lint on Ubuntu and smoke + tests on Ubuntu **and Windows**. Judge new tests for
  path-separator, CRLF and POSIX-only assumptions.
- `pylint` is a dev dependency with config in `pyproject.toml` but **is not run in CI** and is
  not part of this gate. There is no mypy or coverage configuration.
- A gate that did not run (tool missing, no network) is `blocked`, not clean.

## Test quality (shared `references/test-quality.md`)

- **Fault-probe method.** No mutation tool is configured and none is required. For a high-risk
  invariant (transmit opt-in, local-fix-only gating, direct-message-only bridging, loopback
  default binds, no payload logging) inject one representative fault by hand, watch the named
  test go RED, restore, watch it go GREEN. Typical probes: make `LocalFixGate.is_local` return
  `True`; drop the `_addressed_to_us` check in `MessageBridge.route`; bind `0.0.0.0` in
  `listen_socket`; log `text` in `_handle_text`. Do the injection in a scratch copy or a
  throwaway process, never by leaving the source edited. Report the probe and its RED/GREEN
  result; trivial changes need none.
- **PR gate that enforces test quality.** None. CI runs lint, format, smoke and `pytest`; there
  is no coverage or mutation gate, so falsifiability rests on the review. (The global
  80%-coverage rule applies only where coverage is configured; it is not configured here.)
- **Testing authority.** The shared [testing strategy](https://github.com/theresiasnow/radio-ops/blob/main/TESTING.md).
  `CLAUDE.md` and the existing tests are the pattern: fake adapters and
  senders (`tests/test_bridge.py`), a pipeline harness (`tests/test_local_fix.py`), loopback
  sockets on port 0 and captured loguru output (`tests/test_network_exposure.py`).

Evidence tiers stay apart: these are unit and simulator tests. They support no claim about real
Meshtastic hardware, BLE pairing, a TNC or an RF transmission; report anything involving real
hardware or an on-air transmission as `not run` unless it was actually exercised.
