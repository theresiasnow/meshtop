"""Message bridge: relays direct messages between transports over explicit routes.

Forwarding is opt-in and fail-closed:

* nothing is relayed unless a ``[[bridge.routes]]`` entry matches the sender;
* only messages addressed *directly to this station* are relayed — broadcasts,
  group traffic and mail overheard for other stations are never forwarded;
* the destination is the route's fixed, validated ``to_id`` (never the sender);
* every forward is tracked as a ``Delivery`` (queued / sent / failed / acked).
"""

from __future__ import annotations

import hashlib
import itertools
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from loguru import logger

from meshtop.config import BridgeConfig, BridgeRoute, normalize_address
from meshtop.sources.meshtastic import TextMessage

_DEDUP_WINDOW_S = 60.0  # same sender+text without a protocol id
_ECHO_WINDOW_S = 600.0  # how long our own outbound text is remembered for loop detection
_MAX_TRACKED = 2000
_MAX_BODY = {"aprs": 67, "mesh": 200}  # APRS message text / Meshtastic payload bytes


class Sender(Protocol):
    def send_message(self, dest: str, text: str) -> None: ...


@dataclass(frozen=True)
class Origin:
    """Where a forwarded message came from, for adapters that keep cross-network identity."""

    network: str  # the route's source transport ("mesh", "aprs", ...)
    id: str  # sender on that transport
    message_id: str  # the source protocol's message id ("" when it has none)
    delivery_id: int = 0  # this bridge's own id for the forward; stable across its retries


@runtime_checkable
class ForwardingSender(Protocol):
    """Optional richer sender: gets the origin so a retry can be made idempotent.

    Returns the remote network's own id for the message ("" when it has none).
    """

    def send_forwarded(self, dest: str, text: str, origin: Origin) -> str: ...


class DeliveryState(StrEnum):
    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    ACKED = "acked"


@dataclass
class Delivery:
    id: int
    route: BridgeRoute
    origin_id: str  # sender on the source transport
    msg_id: str  # source message id ("" when the protocol has none)
    body: str
    state: DeliveryState = DeliveryState.QUEUED
    attempts: int = 0
    error: str = ""
    remote_id: str = ""  # the target network's id for the message, when its sender reports one


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


class MessageBridge:
    """Routes incoming messages across transports per ``BridgeConfig.routes``.

    ``local_ids`` returns, per transport, this station's own addresses (mesh node
    id, callsigns). A message is only relayed if it was addressed to one of them.
    """

    def __init__(
        self,
        config: BridgeConfig,
        senders: dict[str, Any],
        local_ids: Callable[[], dict[str, set[str]]] | None = None,
        on_delivery: Callable[[Delivery], None] | None = None,
    ) -> None:
        self._cfg = config
        self._senders = senders
        self._local_ids = local_ids or (dict)
        self._on_delivery = on_delivery
        self._lock = threading.Lock()
        self._seen: OrderedDict[tuple, float] = OrderedDict()
        self._echo: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._counter = itertools.count(1)
        self.deliveries: deque[Delivery] = deque(maxlen=200)

    # ------------------------------------------------------------------ public

    def route(self, msg: TextMessage) -> list[Delivery]:
        """Called for every incoming message. Returns the deliveries it created."""
        routes = self._matching_routes(msg)
        if not routes:
            return []
        if not self._addressed_to_us(msg):
            logger.debug(f"Bridge: {msg.source_type} message from {msg.from_id} not direct")
            return []
        if self._is_echo(msg) or not self._first_seen(msg):
            return []
        return [self._forward(msg, r) for r in routes]

    def retry_failed(self) -> list[Delivery]:
        """Re-attempt failed deliveries that have attempts left (e.g. once reconnected)."""
        with self._lock:
            pending = [
                d
                for d in self.deliveries
                if d.state is DeliveryState.FAILED and d.attempts < self._cfg.max_attempts
            ]
        for d in pending:
            self._attempt(d)
        return pending

    def mark_acked(self, delivery_id: int) -> bool:
        """Adapters call this when the target network confirms receipt."""
        with self._lock:
            for d in self.deliveries:
                if d.id == delivery_id and d.state is DeliveryState.SENT:
                    d.state = DeliveryState.ACKED
                    break
            else:
                return False
        self._notify(d)
        return True

    def settle_remote(self, remote_id: str, state: str) -> bool:
        """The target network reports the final state of a message we handed it.

        Only ``acked`` makes a delivery ACKED. ``rejected``, ``expired`` and ``failed`` make it
        FAILED and never retryable: the message already left, so a retry would send it again.
        A delivery only moves on from SENT; an event replayed later changes nothing.
        """
        if not remote_id:
            return False
        with self._lock:
            for d in self.deliveries:
                if d.remote_id == remote_id and d.state is DeliveryState.SENT:
                    break
            else:
                return False
            if state == "acked":
                d.state = DeliveryState.ACKED
            elif state in ("rejected", "expired", "failed"):
                d.state = DeliveryState.FAILED
                d.attempts = self._cfg.max_attempts
                d.error = f"the {d.route.target} network reports the message {state}"
            else:
                return False
        self._notify(d)
        return True

    # ----------------------------------------------------------------- private

    def _matching_routes(self, msg: TextMessage) -> list[BridgeRoute]:
        try:
            sender = normalize_address(msg.source_type, msg.from_id)
        except ValueError:
            return []
        return [r for r in self._cfg.routes if r.source == msg.source_type and r.from_id == sender]

    def _addressed_to_us(self, msg: TextMessage) -> bool:
        mine = self._local_ids().get(msg.source_type, set())
        try:
            to = normalize_address(msg.source_type, msg.to_id)
        except ValueError:  # broadcast, @ALLCALL, CQ, empty ...
            return False
        return to in {self._norm(msg.source_type, m) for m in mine if m}

    @staticmethod
    def _norm(transport: str, value: str) -> str:
        try:
            return normalize_address(transport, value)
        except ValueError:
            return ""

    def _is_echo(self, msg: TextMessage) -> bool:
        """Drop text we ourselves relayed (loop across transports)."""
        now = time.monotonic()
        with self._lock:
            self._expire(self._echo, now, _ECHO_WINDOW_S)
            hit = (msg.source_type, _digest(msg.text)) in self._echo
        if hit:
            logger.debug(f"Bridge: dropping echo of relayed text from {msg.from_id}")
        return hit

    def _first_seen(self, msg: TextMessage) -> bool:
        """Dedup on the protocol message id, else on sender + full text in a short window."""
        now = time.monotonic()
        if msg.msg_id:
            key: tuple = (msg.source_type, msg.from_id.upper(), msg.msg_id)
            window = _ECHO_WINDOW_S
        else:
            key = (msg.source_type, msg.from_id.upper(), msg.to_id.upper(), _digest(msg.text))
            window = _DEDUP_WINDOW_S
        with self._lock:
            self._expire(self._seen, now, window)
            if key in self._seen:
                logger.debug(f"Bridge: dropping duplicate from {msg.from_id}")
                return False
            self._seen[key] = now
            while len(self._seen) > _MAX_TRACKED:
                self._seen.popitem(last=False)
        return True

    @staticmethod
    def _expire(table: OrderedDict, now: float, window: float) -> None:
        while table:
            oldest = next(iter(table.values()))
            if now - oldest <= window:
                break
            table.popitem(last=False)

    def _forward(self, msg: TextMessage, route: BridgeRoute) -> Delivery:
        body = f"{msg.from_id}: {msg.text}"
        d = Delivery(
            id=next(self._counter),
            route=route,
            origin_id=msg.from_id,
            msg_id=msg.msg_id,
            body=body,
        )
        with self._lock:
            self.deliveries.append(d)
        self._notify(d)
        self._attempt(d)
        return d

    def _attempt(self, d: Delivery) -> None:
        target = d.route.target
        d.attempts += 1
        try:
            limit = _MAX_BODY.get(target)
            size = len(d.body.encode("utf-8")) if target == "mesh" else len(d.body)
            if limit and size > limit:
                d.attempts = self._cfg.max_attempts  # retrying cannot shorten it
                raise ValueError(f"message too long for {target} ({size} > {limit})")
            sender = self._senders.get(target)
            if sender is None:
                raise ConnectionError(f"no {target} adapter configured")
            if isinstance(sender, ForwardingSender):
                origin = Origin(
                    network=d.route.source,
                    id=d.origin_id,
                    message_id=d.msg_id,
                    delivery_id=d.id,
                )
                d.remote_id = sender.send_forwarded(d.route.to_id, d.body, origin) or ""
            else:
                sender.send_message(d.route.to_id, d.body)
        except Exception as e:
            if getattr(e, "permanent", False):
                d.attempts = self._cfg.max_attempts  # retrying cannot succeed
            d.state = DeliveryState.FAILED
            d.error = str(e)
            logger.warning(
                f"Bridge #{d.id} {d.route.source}→{target} failed "
                f"(attempt {d.attempts}/{self._cfg.max_attempts}): {e}"
            )
        else:
            d.state = DeliveryState.SENT
            d.error = ""
            with self._lock:
                self._echo[(target, _digest(d.body))] = time.monotonic()
                while len(self._echo) > _MAX_TRACKED:
                    self._echo.popitem(last=False)
            logger.info(f"Bridge #{d.id} {d.route.source}→{target}: sent to {d.route.to_id}")
        self._notify(d)

    def _notify(self, d: Delivery) -> None:
        if self._on_delivery:
            try:
                self._on_delivery(d)
            except Exception as e:
                logger.debug(f"Bridge on_delivery error: {e}")
