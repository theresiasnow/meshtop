"""Shared listen-socket helper: loopback unless the user configures otherwise."""

from __future__ import annotations

import socket

from loguru import logger

from meshtop.netutil import is_loopback


def listen_socket(name: str, host: str, port: int) -> socket.socket:
    """Bind and listen on host:port, warning when the address is reachable off-machine."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(5)
    except OSError:
        sock.close()
        raise
    bound = sock.getsockname()[1]  # the real port when the caller asked for 0
    if not is_loopback(host):
        logger.warning(
            f"{name} listening on {host}:{bound} — reachable from other machines, no authentication"
        )
    else:
        logger.info(f"{name} listening on {host}:{bound}")
    return sock
