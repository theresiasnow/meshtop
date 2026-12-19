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
hardware line for a change that cannot affect a device, TNC or transmission path. The repo's
`.github/PULL_REQUEST_TEMPLATE.md` has its own `## Testing` checklist (config validators, sinks as
background threads); keep both in the body, and `- [ ] CI green` stays the last item.
