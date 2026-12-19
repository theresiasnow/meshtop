# meshtop — test plan checklist

Paste into the PR body's `## Test plan`:

```markdown
- [ ] `uv run ruff check meshtop/` clean
- [ ] `uv run ruff format --check meshtop/` clean (CI fails on formatting drift)
- [ ] `uv run pytest tests/` passes; new behaviour has a test that fails without the change
- [ ] New `tests/test_*.py` files are included in the diff (they are git-ignored: `git add -f`)
- [ ] `uv run meshtop --help` works from a bare `uv sync`
- [ ] Commit messages follow Conventional Commits (`cz check`)
- [ ] Nothing in the tests transmits on RF or touches real hardware, a broker or APRS-IS
- [ ] Hardware / on-air behaviour: tested on a real device, or stated as not run
```

Notes: there is no coverage, mypy or pylint gate, so none of them belongs on the list. Drop the
hardware line for a change that cannot affect a device, TNC or transmission path. CI itself is
the last box (`- [ ] CI green`) in the PR template.
