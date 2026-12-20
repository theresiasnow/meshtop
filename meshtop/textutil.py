"""Small text helpers for showing text that came from outside (mesh, APRS) in a terminal."""

from __future__ import annotations

import re

# C0 and C1 control characters and DEL, except tab and newline. A terminal acts on these
# (cursor moves, title changes, a 0x9b CSI): text from the public network must not reach it.
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def strip_controls(value: object) -> str:
    """``value`` as text with every control character removed (``\\t`` and ``\\n`` are kept)."""
    return _CONTROLS.sub("", str(value))
