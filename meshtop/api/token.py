"""The API bearer token: generated on first start, kept in a file only the owner can read."""

from __future__ import annotations

import os
import re
import secrets
import stat
from pathlib import Path

MIN_TOKEN = 16
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_BAD = "does not hold a valid token; delete it to regenerate"


class ApiTokenError(RuntimeError):
    """The token file is unreadable, unsafe or malformed."""


def new_token() -> str:
    return secrets.token_urlsafe(32)


def default_token_path() -> Path:
    """``api-token`` in the per-user meshtop config directory."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "meshtop" / "api-token"


def load_or_create_token(path: Path) -> str:
    """Read the token, creating it (owner-only, never overwriting) if the file is missing.

    On POSIX an existing file readable by group or others is refused. On Windows the file
    inherits the permissions of the user profile directory, which is private by default.
    """
    try:
        return _read(path)
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    token = new_token()
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:  # created by another process between the read and now
        return _read(path)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as fh:
        fh.write(token + "\n")
    return token


def _read(path: Path) -> str:
    if os.name != "nt" and path.exists() and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ApiTokenError(f"{path} is readable by other users; run: chmod 600 {path}")
    try:
        token = path.read_text(encoding="ascii").strip()
    except UnicodeDecodeError:
        raise ApiTokenError(f"{path} {_BAD}") from None
    if len(token) < MIN_TOKEN or not _TOKEN_RE.match(token):
        raise ApiTokenError(f"{path} {_BAD}")
    return token
