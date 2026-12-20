"""Fake mesh source for tests: stands in for Serial/BLE/TCP and records its callbacks.

Nothing here opens a device, a broker or a socket.
"""

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace

LOCAL = "!aaaaaaaa"
OTHER = "!bbbbbbbb"


class FakeMeshInterface(SimpleNamespace):
    """The part of a meshtastic interface MeshTop uses: node DB, sendData and its callbacks.

    Mirrors the library's rule that a plain routing ACK reaches ``onResponse`` only when the
    caller passed ``onResponseAckPermitted=True`` (a NAK always does)."""

    def __init__(self, **kw):
        super().__init__(sent=[], _handlers={}, _next_id=1000, fail_with=None, **kw)

    def sendData(self, data, destinationId="^all", portNum=None, wantAck=False, **kw):
        if self.fail_with is not None:
            raise self.fail_with
        packet = SimpleNamespace(id=self._next_id)
        self._next_id += 1
        self.sent.append(
            SimpleNamespace(
                id=packet.id, data=data, dest=destinationId, wantAck=wantAck, port=portNum, **kw
            )
        )
        if kw.get("onResponse"):
            self._handlers[packet.id] = (kw["onResponse"], kw.get("onResponseAckPermitted", False))
        return packet

    def _addResponseHandler(self, request_id, callback, ackPermitted=False):
        self._handlers[request_id] = (callback, ackPermitted)

    def respond(self, packet_id, *, frm, reason="NONE"):
        """Deliver a routing response for ``packet_id`` as the library would: a handler fires
        once and is then dropped, and a plain ACK only reaches one that allows it."""
        callback, ack_ok = self._handlers[packet_id]
        if reason == "NONE" and not ack_ok:
            return False
        del self._handlers[packet_id]
        callback(
            {
                "from": frm,
                "decoded": {
                    "portnum": "ROUTING_APP",
                    "requestId": packet_id,
                    "routing": {"errorReason": reason},
                },
            }
        )
        return True


class FakeSource:
    """Stands in for Serial/BLE/TCP: records its callbacks so tests can inject events."""

    def __init__(self, cfg, on_pos, on_tel, on_node, on_text, on_status, on_traceroute=None):
        self.cfg = cfg
        self.on_pos, self.on_tel, self.on_node = on_pos, on_tel, on_node
        self.on_text, self.on_status = on_text, on_status
        self.started = self.stopped = False
        self.entered: threading.Event | None = None  # set when start() is reached (blocking)
        self.gate: threading.Event | None = None  # start() blocks until this is set
        now = int(datetime.now(UTC).timestamp())
        self._iface = FakeMeshInterface(
            localNode=SimpleNamespace(nodeNum=0xAAAAAAAA),
            nodes={
                LOCAL: {
                    "user": {"id": LOCAL, "shortName": "ME", "longName": "Me"},
                    "position": {"latitudeI": 590000000, "longitudeI": 180000000, "time": now},
                },
                OTHER: {
                    "user": {"id": OTHER, "shortName": "ZZ", "longName": "Other"},
                    "position": {"latitudeI": 600000000, "longitudeI": 190000000, "time": now},
                },
            },
        )

    def start(self):
        if self.gate is not None:
            self.entered.set()
            self.gate.wait(10)  # bounded: a test that forgets to release cannot hang
        self.started = True
        self.on_status(True)

    def stop(self):
        self.stopped = True

    # Inject events as the real source would deliver them.
    def emit_node(self, n):
        self.on_node(n)

    def emit_text(self, m):
        self.on_text(m)

    def emit_telemetry(self, m):
        self.on_tel(m)

    def emit_position(self, pos):
        return self.on_pos(pos)

    def drop_link(self):
        self.on_status(False)

    def restore_link(self):
        self.on_status(True)


class Factory:
    """Builds FakeSources. ``block`` makes every start() wait on ``gate`` (after ``entered``);
    ``hooks`` maps a 1-based call number to a function that customises that source."""

    def __init__(self, fail_times: int = 0, block: bool = False):
        self.fail_times = fail_times
        self.block = block
        self.created: list[FakeSource] = []
        self.calls = 0
        self.called = threading.Event()
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.hooks: dict[int, Callable[[FakeSource], None]] = {}

    def __call__(self, cfg, *callbacks, **kw):
        self.calls += 1
        src = FakeSource(cfg, *callbacks, **kw)
        if self.block:
            src.entered, src.gate = self.entered, self.gate
        if self.calls <= self.fail_times:
            src.start = lambda: (_ for _ in ()).throw(OSError("Could not open port COM9"))
        if hook := self.hooks.get(self.calls):
            hook(src)
        self.created.append(src)
        self.called.set()
        return src

    @property
    def last(self) -> FakeSource:
        return self.created[-1]
