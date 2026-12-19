"""PreToolUse(Bash) guard: refuse `git commit` while the TARGET repo is on main/master.

Reads the hook's JSON from stdin. It decides from the repo the command actually targets
(`git -C <dir>`, `--git-dir`/`--work-tree`, a preceding `cd`/`pushd`, else the session's cwd),
not from the session's own branch, so a commit in another repo or worktree is judged on that
repo's branch.

The command is tokenised with `shlex` (linear time, quoting aware), so text inside quotes or a
heredoc is never mistaken for a command, and prefixes such as `SKIP=x git commit`,
`(cd X && git commit)`, `command git commit` or `bash -c 'git commit'` are still seen.

It answers with a PreToolUse *deny*, which refuses only this one command and tells Claude why
(the old `{"continue": false}` answer halted the whole turn). It is a guard against accidents,
not a sandbox: if it cannot evaluate a command it allows it and says so on stderr.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

PROTECTED = {"main", "master"}
MAX_COMMAND = 200_000  # characters analysed; longer input is allowed with a note
MAX_DEPTH = 3  # nested `bash -c '...'` levels followed

PUNCTUATION = ";&|()<>\n"  # command separators and redirections, as shlex punctuation
SEPARATORS = {";", "&", "&&", "||", "|", "\n", "(", ")", "|&", ";;"}
# shlex groups adjacent punctuation (")" + ";" -> ");"): split it back into single operators
OPERATOR = re.compile(r"&&|\|\||\|&|;;|[;&|()\n<>]")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
WRAPPERS = {"command", "exec", "sudo", "time", "nohup", "env", "nice", "{", "}", "!", "$"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC = re.compile(r"""<<-?\s*(["']?)(\w+)\1""")
MSYS_DRIVE = re.compile(r"^/([A-Za-z])(?:/|$)")
# git global options that take a value in the NEXT token (the `--opt=value` form is one token)
GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}


class Target(NamedTuple):
    repo: Path | None  # None: the path could not be resolved safely, so it is not probed
    git_dir: str | None = None
    work_tree: str | None = None


def _is_network_path(text: str) -> bool:
    return text.startswith(("\\\\", "//"))


def resolve_path(base: Path, text: str) -> Path | None:
    """Resolve a path from a command against ``base``; None for a network (UNC) path."""
    if _is_network_path(text):
        return None
    if text.startswith("~"):
        text = Path(text).expanduser().as_posix()
    if os.name == "nt":  # Git Bash writes C:\ drives as /c/...
        m = MSYS_DRIVE.match(text)
        if m:
            text = f"{m.group(1)}:/" + text[m.end() :]
    path = Path(text)
    return path if path.is_absolute() else base / path


def strip_heredocs(command: str) -> str:
    """Drop heredoc bodies (and their terminator line); keep the line that opens them."""
    lines = command.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        out.append(lines[i])
        m = HEREDOC.search(lines[i])
        i += 1
        if not m:
            continue
        end = next((j for j in range(i, len(lines)) if lines[j].strip() == m.group(2)), None)
        if end is not None:  # only when the terminator exists, so stray `<<` cannot hide lines
            i = end + 1
    return "\n".join(out)


def _tokens(command: str) -> list[str]:
    lex = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    out: list[str] = []
    for tok in lex:
        if tok and all(c in PUNCTUATION for c in tok):
            out.extend(OPERATOR.findall(tok))
        else:
            out.append(tok)
    return out


def _basename(word: str) -> str:
    name = re.split(r"[\\/]", word)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _git_target(words: list[str], here: Path | None) -> Target | None:
    """If ``words`` (starting at `git`) is a `git ... commit`, where would it run?"""
    repo, git_dir, work_tree = here, None, None
    i = 1
    while i < len(words):
        w = words[i]
        if w == "-C" and i + 1 < len(words):
            repo = None if repo is None else resolve_path(repo, words[i + 1])
            i += 2
        elif w in GIT_VALUE_OPTS and i + 1 < len(words):
            if w == "--git-dir":
                git_dir = words[i + 1]
            elif w == "--work-tree":
                work_tree = words[i + 1]
            i += 2
        elif w.startswith("--git-dir="):
            git_dir = w.split("=", 1)[1]
            i += 1
        elif w.startswith("--work-tree="):
            work_tree = w.split("=", 1)[1]
            i += 1
        elif w.startswith("-"):
            i += 1  # --no-pager, -p, --bare, --exec-path=..., ...
        else:
            return Target(repo, git_dir, work_tree) if w == "commit" else None
    return None


def _scan(command: str, cwd: Path | None, depth: int) -> list[Target]:
    try:
        tokens = _tokens(strip_heredocs(command))
    except ValueError:  # unbalanced quotes: judge each line on its own, best effort
        found: list[Target] = []
        for line in command.split("\n"):
            try:
                found += _scan_tokens(_tokens(line), cwd, depth)
            except ValueError:
                continue
        return found
    return _scan_tokens(tokens, cwd, depth)


def _scan_tokens(tokens: list[str], cwd: Path | None, depth: int) -> list[Target]:
    found: list[Target] = []
    here = cwd
    stack: list[Path | None] = []  # directory to restore at each ")"
    words: list[str] = []

    def flush() -> None:
        nonlocal here, words
        ws = words
        words = []
        while ws and (ASSIGNMENT.match(ws[0]) or ws[0] in WRAPPERS):
            ws = ws[1:]
        if not ws:
            return
        name = _basename(ws[0])
        if name in {"cd", "pushd"}:
            arg = next((w for w in ws[1:] if not w.startswith("-")), None)
            if arg and arg != "-":
                here = None if here is None else resolve_path(here, arg)
        elif name == "git":
            target = _git_target(ws, here)
            if target:
                found.append(target)
        elif name in SHELLS and depth < MAX_DEPTH and "-c" in ws[1:]:
            idx = ws.index("-c", 1)
            if idx + 1 < len(ws):
                found.extend(_scan(ws[idx + 1], here, depth + 1))

    for tok in tokens:
        if tok == "(":
            flush()
            stack.append(here)
        elif tok == ")":
            flush()
            if stack:
                here = stack.pop()
        elif tok in SEPARATORS:
            flush()
        else:
            words.append(tok)
    flush()
    return found


def commit_targets(command: str, cwd: Path) -> list[Target]:
    """Where each `git commit` in ``command`` would run."""
    return _scan(command, cwd, 0)


def branch_of(target: Target) -> str | None:
    """Current branch of the target (also on an unborn branch); None if not a repo/detached."""
    if target.repo is None:  # network path: never touch it
        return None
    argv = ["git", "-C", str(target.repo)]
    if target.git_dir:
        argv.append(f"--git-dir={target.git_dir}")
    if target.work_tree:
        argv.append(f"--work-tree={target.work_tree}")
    argv += ["symbolic-ref", "--short", "-q", "HEAD"]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
    except OSError, subprocess.SubprocessError:
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def decide(payload: dict) -> str | None:
    """Return a denial reason, or None to allow."""
    if payload.get("tool_name") not in (None, "Bash"):
        return None
    command = (payload.get("tool_input") or {}).get("command") or ""
    if not isinstance(command, str):
        return None
    if len(command) > MAX_COMMAND:
        print("block-main-commit: command too long to analyse; allowing", file=sys.stderr)
        return None
    cwd = Path(payload.get("cwd") or ".")
    for target in commit_targets(command, cwd):
        branch = branch_of(target)
        if branch in PROTECTED:
            where = target.work_tree or target.git_dir or target.repo
            return (
                f"This repo's guard refuses `git commit` on {branch} (repo: {where}), hotfixes "
                "included. Switch to a feat/*, fix/* or chore/* branch first, or commit by hand "
                "outside Claude."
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
