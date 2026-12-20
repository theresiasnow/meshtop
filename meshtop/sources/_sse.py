"""A small ``text/event-stream`` client, standard library only.

``http.client`` and ``urllib`` cannot be woken from another thread on every platform (on
Windows ``shutdown()`` does not wake a blocked buffered reader, and a read timeout poisons them),
so this reads the socket itself: ``recv()`` uses a short timeout and checks a stop flag each
time, which makes a stop request take effect within ``poll`` seconds everywhere, and a peer that
goes silent is declared dead after ``idle_limit``.

Everything the peer sends is untrusted: header size, line length, event size and chunk framing
are all bounded. No redirect is followed and no proxy is used (the socket goes straight to the
host in the URL).
"""

from __future__ import annotations

import socket
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass

MAX_HEAD = 64 * 1024  # response header
MAX_LINE = 64 * 1024  # one body line
MAX_EVENT = 256 * 1024  # the data of one event
_MAX_CHUNK_SIZE_LINE = 32


def ascii_int(value: str) -> int | None:
    """``int(value)`` for plain ASCII digits only (``str.isdigit()`` is wider than ``int()``)."""
    if value.isascii() and value.isdigit():
        return int(value)
    return None


@dataclass(frozen=True)
class SseEvent:
    id: str
    event: str
    data: str


def iter_sse(resp) -> Iterator[SseEvent | float | None]:
    """Parse an event-stream body from an object with ``readline()``.

    Yields an :class:`SseEvent` per dispatched event, a float (seconds) for a ``retry:`` hint
    and ``None`` for every line read (so the caller can tell a quiet stream from a dead one).
    Ends when the stream closes. Raises ValueError if one event's data outgrows ``MAX_EVENT``.
    """
    event, data, size, last_id = "message", [], 0, ""
    while True:
        raw = resp.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        yield None
        if line == "":
            if data:
                yield SseEvent(last_id, event, "\n".join(data))
            event, data, size = "message", [], 0
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            event = value
        elif name == "data":
            size += len(value) + 1
            if size > MAX_EVENT:
                raise ValueError("event stream sent an oversized event")
            data.append(value)
        elif name == "id" and "\0" not in value:
            last_id = value
        elif name == "retry":
            ms = ascii_int(value)
            if ms is not None:
                yield ms / 1000


class StreamReader:
    """One HTTP/1.1 response read straight off a socket, line by line.

    Handles close-delimited and chunked bodies. ``readline()`` raises OSError on a stop request
    or malformed/oversized framing, and TimeoutError after ``idle_limit`` seconds without a byte.
    """

    def __init__(self, sock, stop: threading.Event, idle_limit: float, poll: float = 0.5):
        self._sock = sock
        self._stop = stop
        self._idle_limit = idle_limit
        self._sock.settimeout(poll)
        self._raw = bytearray()  # bytes off the wire, not yet decoded
        self._data = bytearray()  # decoded body bytes
        self._chunked = False
        self._chunk_left = -1  # -1: expecting a size line
        self._eof = False
        self.status = 0
        self.headers: dict[str, str] = {}

    def _recv(self) -> bytes:
        idle_since = time.monotonic()
        while True:
            if self._stop.is_set():
                raise OSError("stopped")
            try:
                return self._sock.recv(4096)
            except TimeoutError:
                if time.monotonic() - idle_since > self._idle_limit:
                    raise TimeoutError("event stream went silent") from None

    def read_head(self, timeout: float = 10.0) -> None:
        """Read the status line and headers. ``timeout`` bounds the whole header, so a peer that
        trickles one byte at a time cannot hold the caller."""
        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in self._raw:
            if len(self._raw) > MAX_HEAD:
                raise OSError("peer sent an oversized response header")
            if time.monotonic() > deadline:
                raise TimeoutError("peer took too long to send its response header")
            chunk = self._recv()
            if not chunk:
                raise OSError("peer closed the connection before answering")
            self._raw += chunk
        head, _, rest = bytes(self._raw).partition(b"\r\n\r\n")
        self._raw = bytearray(rest)
        lines = head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/") or ascii_int(parts[1]) is None:
            raise OSError("peer sent a broken reply")
        self.status = int(parts[1])
        for line in lines[1:]:
            name, _, value = line.partition(":")
            self.headers[name.strip().lower()] = value.strip()
        self._chunked = "chunked" in self.headers.get("transfer-encoding", "").lower()

    def _decode(self) -> bool:
        """Move complete chunk payloads from ``_raw`` to ``_data``; False: need more input."""
        while True:
            if self._chunk_left == -1:
                end = self._raw.find(b"\r\n")
                if end < 0:
                    if len(self._raw) > _MAX_CHUNK_SIZE_LINE:
                        raise OSError("peer sent a malformed chunk")
                    return False
                size = bytes(self._raw[:end]).split(b";", 1)[0].strip()
                if (
                    len(size) > 8
                    or not size
                    or not all(c in b"0123456789abcdefABCDEF" for c in size)
                ):
                    raise OSError("peer sent a malformed chunk")
                self._chunk_left = int(size, 16)
                del self._raw[: end + 2]
                if self._chunk_left == 0:
                    self._eof = True
                    return True
            if self._chunk_left > 0:
                if not self._raw:
                    return False
                take = bytes(self._raw[: self._chunk_left])
                del self._raw[: len(take)]
                self._data += take
                self._chunk_left -= len(take)
                if self._chunk_left > 0:
                    return False
            if self._chunk_left == 0:  # the CRLF that closes a chunk
                if len(self._raw) < 2:
                    return False
                if bytes(self._raw[:2]) != b"\r\n":
                    raise OSError("peer sent a malformed chunk")
                del self._raw[:2]
                self._chunk_left = -1
                if self._data:
                    return True

    def readline(self) -> bytes:
        while True:
            nl = self._data.find(b"\n")
            if nl >= 0:
                line = bytes(self._data[: nl + 1])
                del self._data[: nl + 1]
                return line
            if len(self._data) > MAX_LINE:
                raise OSError("peer sent an oversized event line")
            if self._eof:
                line, self._data = bytes(self._data), bytearray()
                return line
            if self._chunked:
                had = len(self._data)
                if self._raw and (self._decode() or len(self._data) != had):
                    continue  # progress: look for a line again before touching the socket
                if self._eof:
                    continue
            elif self._raw:
                self._data += self._raw
                self._raw.clear()
                continue
            chunk = self._recv()
            if not chunk:
                self._eof = True
                continue
            self._raw += chunk

    def wake(self) -> None:
        """Make a blocked ``readline()`` return soon, from another thread. The reader's own
        thread closes the socket; closing it here could race a descriptor reuse."""
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def open_event_stream(
    url: str,
    path: str,
    headers: dict[str, str],
    stop: threading.Event,
    idle_limit: float,
    on_open: Callable[[StreamReader], None] | None = None,
    connect_timeout: float = 5.0,
) -> StreamReader:
    """GET ``url`` + ``path`` and return a reader positioned after the response header.

    The caller judges ``reader.status`` and ``reader.headers``. ``on_open`` gets the reader as
    soon as the socket exists, so another thread can ``wake()`` it while the request is still
    being answered. Redirects are not followed. Raises OSError (or ValueError for a line break
    in a header value); the socket is closed on any failure.
    """
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    if parsed.scheme != "http" or not host:
        raise ValueError("the event stream needs a plain http:// url with a host")
    full_path = f"{parsed.path.rstrip('/')}{path}"
    for value in (full_path, host, *headers.values()):
        if "\r" in value or "\n" in value:
            raise ValueError("url or header contains a line break")
    port = parsed.port or 80
    sock = socket.create_connection((host, port), timeout=connect_timeout)
    reader = StreamReader(sock, stop, idle_limit)
    try:
        if on_open is not None:
            on_open(reader)
        shown = f"[{host}]" if ":" in host else host  # an IPv6 literal needs its brackets back
        authority = f"{shown}:{parsed.port}" if parsed.port else shown
        lines = [f"GET {full_path} HTTP/1.1", f"Host: {authority}"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        lines += ["Connection: close", "", ""]
        sock.sendall("\r\n".join(lines).encode("ascii"))
        reader.read_head()
    except BaseException:
        reader.close()
        raise
    return reader
