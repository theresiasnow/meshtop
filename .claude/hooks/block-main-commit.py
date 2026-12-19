"""PreToolUse(Bash) guard: refuse `git commit` while the TARGET repo is on main/master.

Reads the hook's JSON from stdin. It decides from the repo the command actually targets
(`git -C <dir>`, a preceding `cd <dir>`, else the session's cwd), not from the session's own
branch, so a commit in another repo or worktree is judged on that repo's branch.

It answers with a PreToolUse *deny*, which refuses only this one command and tells Claude why.
The old `{"continue": false}` answer halted the whole turn. The script fails open: if it cannot
tell, it allows the command and says so on stderr.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

PROTECTED = {"main", "master"}
SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\||\n")
# git [global options] commit ...   (-C <dir>, -c k=v, --git-dir=..., --no-pager, ...)
GIT_COMMIT = re.compile(
    r"""^\s*git
        (?P<opts>(?:\s+(?:-C\s+(?:"[^"]*"|'[^']*'|\S+)|-c\s+\S+|--[\w-]+(?:=\S+)?|-[A-Za-z]))*)
        \s+commit(?:\s|$)""",
    re.VERBOSE,
)
C_OPTION = re.compile(r"""-C\s+(?:"([^"]*)"|'([^']*)'|(\S+))""")
CD_CMD = re.compile(r"""^\s*cd\s+(?:"([^"]*)"|'([^']*)'|(\S+))\s*$""")


def _first(match: re.Match) -> str:
    return next(g for g in match.groups() if g is not None)


def _resolve(base: Path, target: str) -> Path:
    p = Path(target)
    return p if p.is_absolute() else base / p


def commit_targets(command: str, cwd: Path) -> list[Path]:
    """Directories in which a `git commit` in ``command`` would run."""
    here = cwd
    found: list[Path] = []
    for segment in SEGMENT_SPLIT.split(command):
        cd = CD_CMD.match(segment)
        if cd:
            here = _resolve(here, _first(cd))
            continue
        m = GIT_COMMIT.match(segment)
        if not m:
            continue
        target = here
        for c in C_OPTION.finditer(m.group("opts")):
            target = _resolve(target, _first(c))
        found.append(target)
    return found


def branch_of(repo: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def decide(payload: dict) -> str | None:
    """Return a denial reason, or None to allow."""
    if payload.get("tool_name") not in (None, "Bash"):
        return None
    command = (payload.get("tool_input") or {}).get("command") or ""
    cwd = Path(payload.get("cwd") or ".")
    for repo in commit_targets(command, cwd):
        branch = branch_of(repo)
        if branch in PROTECTED:
            return (
                f"Direct commits to {branch} are not allowed (repo: {repo}). Create a "
                "feat/*, fix/* or chore/* branch first per CLAUDE.md."
            )
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        reason = decide(payload)
    except Exception as exc:  # fail open: a broken guard must not block all work
        print(f"block-main-commit: could not evaluate ({exc}); allowing", file=sys.stderr)
        return 0
    if reason:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
