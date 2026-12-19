"""Shared listen-socket helper: loopback unless the user configures otherwise."""

from __future__ import annotations

import ipaddress
import socket

from loguru import logger


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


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
    if not is_loopback(host):
        logger.warning(
            f"{name} listening on {host}:{port} — reachable from other machines, no authentication"
        )
    else:
        logger.info(f"{name} listening on {host}:{port}")
    return sock
