# Claiming — meshtop

- **Branch names:** `feat/<slug>`, `fix/<slug>`, `chore/<slug>` (see `CLAUDE.md`; a hook blocks
  commits on `main`). Pass the same branch to the claim:
  `scripts/claim_issue.sh <issue> fix/<slug>`.
- **When:** after you have chosen the issue and before you create the worktree
  (`.claude/worktrees/<type>-<slug>`), as the first step of `implement-and-ship` or of any
  hand-started branch. Claim the slice, never an umbrella issue.
- **Closing:** the PR says `Closes #N` for complete work (the merge closes the issue and no
  release is needed) or `Refs #N` for partial work; then release with
  `scripts/claim_issue.sh --release <issue> <branch>`.
- **Defaults are used:** no `.claude/claim-issue.conf`, so the repo comes from the `origin` URL,
  the claim label is `in progress` (it must exist, see `labels.md`: a missing label makes the
  claim fail with exit 1 and it is withdrawn) and a claim goes stale after 12 hours.
- **Needs** an authenticated `gh` and a **working `python3` on PATH** (the script uses it for
  JSON handling and dies with exit 1 without it). On the maintainer's Windows machine
  `python3` resolves to the Microsoft Store stub under `WindowsApps`, which fails to launch
  (error `0x80070780`): until a real `python3` is first on PATH, a claim exits 1 and
  `scripts/claim_issue.sh --self-test` fails most cases. Fix the environment; never edit the
  vendored script.
