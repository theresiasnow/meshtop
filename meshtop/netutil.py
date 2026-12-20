"""Small network helpers shared by config validation and the sinks."""

from __future__ import annotations

import ipaddress


def is_loopback(host: str) -> bool:
    """True for ``localhost`` or a loopback IP literal (127.0.0.0/8, ::1)."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_ip(host: str) -> bool:
    """True only for a loopback IP literal: a name is resolved by the OS, so it is not enforced."""
    return host.lower() != "localhost" and is_loopback(host)
