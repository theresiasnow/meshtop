# CI gates — meshtop

The checks that run on PRs in this project. Most live in the single `CI` workflow
(`.github/workflows/ci.yml`); CodeQL and the Copilot review are separate workflows.

| Check | What it tests |
|---|---|
| Commit messages | `uv run cz check` over the PR's commit range — commitizen/conventional format. **PR-only**; does not run on pushes to a branch. |
| Lint | `uv run ruff check meshtop/` and `uv run ruff format --check meshtop/` |
| Smoke test (matrix) | `uv sync`, an import smoke test, and `uv run meshtop --help` |
| Tests (matrix) | `uv run pytest tests/ -v --tb=short` |
| Build wheel | packaging build. **Main-only**: it shows `skipping` on every PR; do not wait for it |
| CodeQL | security/quality analysis — **non-blocking and not seen on recent PRs** (see notes) |
| Copilot review | advisory AI review; skips on draft PRs and non-`main` bases |

Notes:

- **Smoke and Tests run as a matrix** over `ubuntu-latest` + `windows-latest` on
  Python 3.14, so each appears more than once in `gh pr checks`. A single red cell
  fails the gate — read which OS before assuming the code is broken everywhere;
  a Windows-only failure is usually a path or line-ending issue.
- **Commit messages only runs on `pull_request`.** A green CI on a branch push does
  not mean your commit messages pass; the check first appears when the PR opens.
- **Copilot review is advisory** — it does not block merge. Read it, but a red or
  missing Copilot check is not a reason to hold the PR.
- **CodeQL is not a gate here.** The job is `continue-on-error: true` and needs "Code scanning"
  enabled in repo settings. No CodeQL check appeared on PRs #26-#28; its recent runs are the
  Monday cron. Do not wait for it, and do not read a green as "scanned".

## What does not exist (do not look for it)

- **No branch protection and no required status checks on `main`** (`gh api
  repos/theresiasnow/meshtop/branches/main/protection` returns 404). The only ruleset
  (`default`, blocks deletion and non-fast-forward on the default branch) has
  `enforcement: disabled`. Nothing mechanically stops a merge, so "never merge with red
  checks" is a rule you apply, not one GitHub enforces.
- **No draft gate.** CI runs on every push to `main`, `feat/**`, `fix/**`, `refactor/**`,
  `chore/**` and `docs/**`, and again on the PR; there is no required check that fails on a
  draft. Opening the PR as a draft does not save a CI run, it only delays the Copilot review.
- **Release is automatic after a releasable merge.** A push to `main` runs the Release workflow
  (`cz bump`). When the merged commits are releasable (`feat`/`fix`/`perf`/`refactor`...) it adds
  a `bump:` commit that updates `CHANGELOG.md`, `pyproject.toml` and `uv.lock`, then publishes;
  for `ci`/`docs`/`chore`/`test`-only history `cz bump` exits 21 and nothing is released. Pull
  `main` after a merge; do not hand-edit the version or changelog.
