"""Runtime-held view of the mesh: nodes, telemetry, positions, messages and link state.

``MeshState`` is a ``Listener`` the ``Runtime`` always owns, so headless and TUI runs see the same
facts, and the local API (#40) can serve them without importing a UI. It is bounded, thread-safe
and in memory only; #24 can back it with storage later without changing its readers.

Scope: Meshtastic traffic only (``source_type`` "mesh" or "mqtt"). APRS and JS8Call traffic belongs
to their own owners and never enters this store.

Positions are kept as observations. A remote node's coordinates are never the station's own
position: ``local_fix`` holds only the fix the runtime's ``LocalFixGate`` accepted.

Change events carry references (a node or message id), not copies: a reader resolves the id
against the state when it serves the event, so it always sees current data.
"""

from __future__ import annotations

import dataclasses
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from meshtop.local_fix import is_valid_fix
from meshtop.position import Position
from meshtop.runtime import ConnectionState, Listener
from meshtop.sources.meshtastic import DeviceMetrics, NodeInfo, TextMessage

MESH_SOURCES = frozenset({"mesh", "mqtt"})
DEFAULT_MAX_MESSAGES = 1000
DEFAULT_MAX_EVENTS = 1000
DEFAULT_MAX_NODES = 5000


@dataclass(frozen=True)
class Event:
    id: int
    type: str
    data: dict[str, Any]


class EventLog:
    """Bounded, thread-safe log of change events with strictly increasing integer ids.

    Ids start from the clock so they still increase across a restart without persistence;
    ``instance_id`` changes per boot so a client can tell the ids belong to a new life.
    """

    def __init__(self, size: int = DEFAULT_MAX_EVENTS) -> None:
        self.instance_id = uuid.uuid4().hex
        self._lock = threading.Condition()
        self._ring: deque[Event] = deque(maxlen=size)
        self._latest = time.time_ns() // 1000 - 1  # the id before the first event
        self._first = self._latest + 1

    @property
    def latest_id(self) -> int:
        with self._lock:
            return self._latest

    def publish(self, type_: str, data: dict[str, Any]) -> Event:
        with self._lock:
            self._latest += 1
            ev = Event(self._latest, type_, data)
            self._ring.append(ev)
            self._lock.notify_all()
            return ev

    def replay(self, last_id: int) -> list[Event] | None:
        """Events after ``last_id``, oldest first; None when the client must resync.

        Resync is needed when the id is in the future, is from before this instance's first event
        (a previous boot), or the ring no longer holds the event right after it.
        """
        with self._lock:
            return self._replay(last_id)

    def _replay(self, last_id: int) -> list[Event] | None:
        if last_id > self._latest or last_id < self._first - 1:
            return None
        if last_id == self._latest:
            return []
        if self._ring[0].id > last_id + 1:
            return None
        return [e for e in self._ring if e.id > last_id]

    def wait(self, last_id: int, timeout: float) -> tuple[list[Event], bool]:
        """Block up to ``timeout`` s for events after ``last_id``: (events, resync_needed).

        An empty list with no resync means the wait timed out."""
        with self._lock:
            if last_id == self._latest:
                self._lock.wait(timeout)
            events = self._replay(last_id)
            return ([], True) if events is None else (events, False)


@dataclass
class ObservedPosition:
    lat: float
    lon: float
    alt: float
    observed: datetime  # when the position was observed, never "now"
    source: str  # "mesh" | "mqtt"
    kind: str  # "local" (this device's own node) | "remote"


@dataclass
class NodeRecord:
    info: NodeInfo
    heard_via: str = "device"  # "device" | "mqtt"
    telemetry: DeviceMetrics | None = None
    position: ObservedPosition | None = None


@dataclass
class MessageRecord:
    id: str
    direction: str  # "in" | "out"
    state: str  # inbound: "received"
    peer: str
    to_id: str
    text: str
    channel: str
    timestamp: datetime
    timestamp_known: bool
    source_type: str
    via_mqtt: bool
    native_id: str = ""
    rev: int = 0
    updated: datetime | None = None
    channel_index: int | None = None
    detail: str = ""  # why a message failed (e.g. a routing error name)


# Outbound delivery: a state only moves forward. Only "acked" means the destination confirmed it.
_RANK = {"queued_to_radio": 0, "relayed": 1, "acked": 2, "failed": 2, "expired": 2}


@dataclass(frozen=True)
class LinkStatus:
    state: ConnectionState
    detail: str
    live: bool  # data is arriving over a connected device link right now


def _heard_key(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.min.replace(tzinfo=UTC)  # never heard: first to go
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _heard_via(source_type: str) -> str:
    return "mqtt" if source_type == "mqtt" else "device"


class MeshState(Listener):
    def __init__(
        self,
        *,
        max_messages: int = DEFAULT_MAX_MESSAGES,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> None:
        self.events = EventLog(max_events)
        self._lock = threading.RLock()
        self._nodes: dict[str, NodeRecord] = {}
        self._messages: OrderedDict[str, MessageRecord] = OrderedDict()
        self._by_native: dict[tuple[str, str], str] = {}
        self._max_messages = max_messages
        self._max_nodes = max_nodes
        self._local_id = ""
        self._local_fix: Position | None = None
        self._state = ConnectionState.IDLE
        self._detail = ""

    # ------------------------------------------------------------------ readers

    @property
    def local_node_id(self) -> str:
        with self._lock:
            return self._local_id

    def link(self) -> LinkStatus:
        with self._lock:
            return LinkStatus(
                self._state, self._detail, live=self._state is ConnectionState.CONNECTED
            )

    def local_fix(self) -> Position | None:
        """The trusted local fix the runtime accepted, or None. Never a remote observation."""
        with self._lock:
            return dataclasses.replace(self._local_fix) if self._local_fix else None

    def nodes(self) -> list[NodeRecord]:
        with self._lock:
            return [self._copy_node(n) for n in self._nodes.values()]

    def node(self, node_id: str) -> NodeRecord | None:
        with self._lock:
            rec = self._nodes.get(node_id)
            return self._copy_node(rec) if rec else None

    def messages(
        self,
        *,
        direction: str = "",
        state: str = "",
        peer: str = "",
        since: int = 0,
        limit: int = 100,
    ) -> list[MessageRecord]:
        """Matching messages, newest first. ``since`` keeps only those changed after that rev."""
        with self._lock:
            out: list[MessageRecord] = []
            for rec in reversed(self._messages.values()):
                if direction and rec.direction != direction:
                    continue
                if state and rec.state != state:
                    continue
                if peer and rec.peer != peer:
                    continue
                if rec.rev <= since:
                    continue
                out.append(dataclasses.replace(rec))
                if len(out) >= limit:
                    break
            return out

    def message(self, message_id: str) -> MessageRecord | None:
        with self._lock:
            rec = self._messages.get(message_id)
            return dataclasses.replace(rec) if rec else None

    @staticmethod
    def _copy_node(rec: NodeRecord) -> NodeRecord:
        return NodeRecord(
            info=dataclasses.replace(rec.info),
            heard_via=rec.heard_via,
            telemetry=dataclasses.replace(rec.telemetry) if rec.telemetry else None,
            position=dataclasses.replace(rec.position) if rec.position else None,
        )

    # ------------------------------------------------------------------ Listener

    def on_local_node_id(self, node_id: str) -> None:
        with self._lock:
            self._set_local_id(node_id)

    def _set_local_id(self, node_id: str) -> None:
        self._local_id = node_id
        # Observations stored before the id was known may belong to the local node.
        for nid, rec in self._nodes.items():
            if rec.position:
                rec.position.kind = self._kind(nid, rec.position.source, node_id)

    def on_connection_state(self, state: ConnectionState, detail: str = "") -> None:
        with self._lock:
            self._state, self._detail = state, detail
            if state is not ConnectionState.CONNECTED:
                self._local_fix = None  # a fix from a link that is gone is not current
            self.events.publish("transport.changed", {"state": str(state), "detail": detail})

    def on_nodeinfo(self, n: NodeInfo) -> None:
        if not n.node_id or n.source_type not in MESH_SOURCES:
            return
        new = dataclasses.replace(n)
        with self._lock:
            rec = self._nodes.get(new.node_id)
            if rec:
                old = rec.info
                # A packet that does not carry a field must not erase what we already know.
                for name in ("snr", "rssi", "hops_away", "last_heard", "battery_level", "voltage"):
                    if getattr(new, name) is None:
                        setattr(new, name, getattr(old, name))
                if not new.role:
                    new.role = old.role
                rec.info = new
                rec.heard_via = _heard_via(n.source_type)
            else:
                self._make_room()
                self._nodes[new.node_id] = NodeRecord(new, _heard_via(n.source_type))
            self.events.publish("node.updated", {"node_id": new.node_id})

    def on_telemetry(self, m: DeviceMetrics) -> None:
        if not m.node_id:
            return  # cannot say whose metrics these are
        with self._lock:
            self._node(m.node_id).telemetry = dataclasses.replace(m)
            self.events.publish("telemetry.updated", {"node_id": m.node_id})

    def on_position(self, pos: Position) -> None:
        """A fix the runtime accepted as this station's own."""
        with self._lock:
            if self._state is not ConnectionState.CONNECTED:
                return  # accepted just before the link dropped: not current any more
            self._local_fix = dataclasses.replace(pos)
            self._observe(pos)

    def on_observed_position(self, pos: Position) -> None:
        """Any other position heard on the mesh: an observation, never the station's own."""
        if pos.source in MESH_SOURCES and is_valid_fix(pos):
            with self._lock:
                self._observe(pos)

    def on_text(self, m: TextMessage) -> None:
        if m.source_type not in MESH_SOURCES:
            return
        with self._lock:
            key = (m.from_id, m.msg_id)
            if m.msg_id and key in self._by_native:
                return  # the same packet reached us twice (device and MQTT)
            rec = MessageRecord(
                id=str(uuid.uuid7()),
                direction="in",
                state="received",
                peer=m.from_id,
                to_id=m.to_id,
                text=m.text,
                channel=m.channel_name or m.channel,
                timestamp=m.timestamp,
                timestamp_known=m.timestamp_known,
                source_type=m.source_type,
                via_mqtt=m.via_mqtt,
                native_id=m.msg_id,
            )
            rec.rev = self.events.publish("message.created", {"message_id": rec.id}).id
            self._store_message(rec)

    def add_outbound(
        self,
        *,
        dest: str,
        text: str,
        channel_index: int,
        state: str,
        native_id: str = "",
        detail: str = "",
    ) -> MessageRecord:
        """Record a message this station sent (or tried to). ``state`` is a delivery state."""
        now = datetime.now(UTC)
        with self._lock:
            rec = MessageRecord(
                id=str(uuid.uuid7()),
                direction="out",
                state=state,
                peer=dest,
                to_id=dest,
                text=text,
                channel="",
                timestamp=now,
                timestamp_known=True,
                source_type="mesh",
                via_mqtt=False,
                native_id=native_id,
                updated=now,
                channel_index=channel_index,
                detail=detail,
            )
            rec.rev = self.events.publish("message.created", {"message_id": rec.id}).id
            self._store_message(rec)
            return dataclasses.replace(rec)

    def set_message_state(self, message_id: str, state: str, detail: str = "") -> bool:
        """Advance an outbound message's delivery state; False when it would not move forward."""
        with self._lock:
            rec = self._messages.get(message_id)
            if rec is None or rec.direction != "out":
                return False
            if _RANK.get(state, -1) <= _RANK.get(rec.state, 2):
                return False
            rec.state, rec.detail = state, detail
            rec.updated = datetime.now(UTC)
            rec.rev = self.events.publish("message.updated", {"message_id": rec.id}).id
            return True

    # ------------------------------------------------------------------ internals

    def _store_message(self, rec: MessageRecord) -> None:
        self._messages[rec.id] = rec
        if rec.direction == "in" and rec.native_id:
            self._by_native[(rec.peer, rec.native_id)] = rec.id
        while len(self._messages) > self._max_messages:
            _, old = self._messages.popitem(last=False)
            if old.direction == "in" and old.native_id:
                self._by_native.pop((old.peer, old.native_id), None)

    @staticmethod
    def _kind(node_id: str, source: str, local_id: str) -> str:
        # Only a position that came over the device link can be the local node's own: an MQTT
        # packet may carry any node id, including ours.
        return "local" if local_id and node_id == local_id and source == "mesh" else "remote"

    def _node(self, node_id: str) -> NodeRecord:
        rec = self._nodes.get(node_id)
        if rec is None:
            self._make_room()
            rec = self._nodes[node_id] = NodeRecord(NodeInfo(node_id=node_id))
        return rec

    def _make_room(self) -> None:
        """Keep the node table bounded: drop the longest-silent node, never the local one."""
        if len(self._nodes) < self._max_nodes:
            return
        oldest = min(
            (nid for nid in self._nodes if nid != self._local_id),
            key=lambda nid: _heard_key(self._nodes[nid].info.last_heard),
            default=None,
        )
        if oldest is not None:
            del self._nodes[oldest]

    def _observe(self, pos: Position) -> None:
        if not pos.node_id:
            return
        ts = pos.timestamp if pos.timestamp.tzinfo else pos.timestamp.replace(tzinfo=UTC)
        rec = self._node(pos.node_id)
        if rec.position and ts < rec.position.observed:
            return  # a replayed cached position must not overwrite a newer live one
        rec.position = ObservedPosition(
            lat=pos.lat,
            lon=pos.lon,
            alt=pos.alt,
            observed=ts,
            source=pos.source,
            kind=self._kind(pos.node_id, pos.source, self._local_id),
        )
        self.events.publish("position.updated", {"node_id": pos.node_id})


__all__ = [
    "MESH_SOURCES",
    "Event",
    "EventLog",
    "LinkStatus",
    "MeshState",
    "MessageRecord",
    "NodeRecord",
    "ObservedPosition",
]
