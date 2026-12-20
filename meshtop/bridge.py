"""Message bridge: relays direct messages between transports over explicit routes.

Forwarding is opt-in and fail-closed:

* nothing is relayed unless a ``[[bridge.routes]]`` entry matches the sender;
* only messages addressed *directly to this station* are relayed — broadcasts,
  group traffic and mail overheard for other stations are never forwarded;
* the destination is the route's fixed, validated ``to_id`` (never the sender);
* every forward is tracked as a ``Delivery`` (queued / sent / accepted / failed / acked).

Gateway forwards (the opt-in APRS <-> mesh gateway, see ``GatewayConfig``) add:

* mesh -> APRS only carries broadcasts on an allowlisted channel from a mapped node, never a
  direct message; APRS -> mesh only carries what the caller marks as a gateway message;
* each forward is one leg with its own state: ``SENT`` means the *target* network accepted it,
  nothing is inferred about the other network, and only the target's own ACK makes it ``ACKED``;
* the forwarded text starts with ``GW_MARK`` and anything that starts with it is never forwarded
  again, so two gateways (or an echo) cannot ping-pong a message.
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
_MAX_EARLY = 200  # remote final states that arrived before the delivery knew its remote id
GW_MARK = "[gw] "  # loop marker: a message that starts with it was already forwarded by a gateway


class Sender(Protocol):
    def send_message(self, dest: str, text: str) -> None: ...


@dataclass(frozen=True)
class Origin:
    """Where a forwarded message came from, for adapters that keep cross-network identity."""

    network: str  # the route's source transport ("mesh", "aprs", ...)
    id: str  # sender on that transport
    message_id: str  # the source protocol's message id ("" when it has none)
    delivery_id: int = 0  # this bridge's own id for the forward; stable across its retries


class RemoteRef(str):
    """The remote network's id for a message, carrying the state it reported with it.

    A plain ``str`` to every caller that only wants the id; ``state`` is what the remote said at
    the time of the hand-over (``""`` when the sender does not know).
    """

    state: str

    def __new__(cls, remote_id: str = "", state: str = "") -> RemoteRef:
        ref = super().__new__(cls, remote_id)
        ref.state = state
        return ref


@runtime_checkable
class ForwardingSender(Protocol):
    """Optional richer sender: gets the origin so a retry can be made idempotent.

    Returns the remote network's own id for the message ("" when it has none), as a
    :class:`RemoteRef` when it also knows the state the remote reported.
    """

    def send_forwarded(self, dest: str, text: str, origin: Origin) -> str: ...


class DeliveryState(StrEnum):
    QUEUED = "queued"
    SENT = "sent"  # the remote network says it left (written to the route)
    ACCEPTED = "accepted"  # the remote took it, but it is not known to have left or arrived
    FAILED = "failed"
    ACKED = "acked"


_FINAL = (DeliveryState.ACKED, DeliveryState.FAILED)
_PENDING = (DeliveryState.SENT, DeliveryState.ACCEPTED)


def _state_for(remote_state: str) -> DeliveryState:
    """What a remote's own leg state means for a delivery. Only ``acked`` is delivered, only
    ``sent`` (or a sender that reports none) is sent; ``queued_to_tnc`` and any state this client
    does not know are merely accepted: they must never read as sent or acked."""
    if remote_state == "acked":
        return DeliveryState.ACKED
    if remote_state in ("", "sent"):
        return DeliveryState.SENT
    return DeliveryState.ACCEPTED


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
    remote_state: str = ""  # the target network's own state for it (e.g. "queued_to_tnc")

    @property
    def label(self) -> str:
        """The state for display; an accepted delivery says what the remote reported."""
        if self.state is DeliveryState.ACCEPTED and self.remote_state:
            return f"{self.state} ({self.remote_state})"
        return str(self.state)

    gateway: bool = False  # forwarded by the opt-in gateway (marked, loop-protected)

    @property
    def leg(self) -> str:
        """The leg this delivery tracks: the network that must accept it, never the source's."""
        return self.route.target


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
        self._early: OrderedDict[tuple[str, str], tuple[DeliveryState, str]] = OrderedDict()
        self._counter = itertools.count(1)
        self.deliveries: deque[Delivery] = deque(maxlen=200)

    # ------------------------------------------------------------------ public

    def route(self, msg: TextMessage, *, gateway: bool = False) -> list[Delivery]:
        """Called for every incoming message. Returns the deliveries it created.

        ``gateway`` says the caller already checked the gateway's own gates (direction enabled,
        message live and fresh) for a message from APRSd.
        """
        routes = self._matching_routes(msg)
        if not routes:
            return []
        if self._addressed_to_us(msg):
            use = [r for r in routes if not r.channel]  # a direct message: never a channel route
        elif self._public_channel_post(msg):
            use = [r for r in routes if r.channel == msg.channel]
            gateway = True
        else:
            logger.debug(f"Bridge: {msg.source_type} message from {msg.from_id} not direct")
            return []
        if not use:
            return []
        if gateway and msg.text.startswith(GW_MARK):
            logger.debug(f"Bridge: not forwarding a gateway message from {msg.from_id} again")
            return []
        if self._is_echo(msg) or not self._first_seen(msg):
            return []
        return [self._forward(msg, r, gateway) for r in use]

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
                if d.id == delivery_id and d.state in _PENDING:
                    d.state = DeliveryState.ACKED
                    break
            else:
                return False
        self._notify(d)
        return True

    def settle_remote(
        self, target: str, remote_id: str, state: DeliveryState, detail: str = ""
    ) -> bool:
        """The ``target`` network reports the final state of a message we handed it.

        ``state`` is ACKED or FAILED (the adapter maps its own vocabulary; ``detail`` is the
        remote's word for a failure). A failure is never retryable: the message already left, so
        a retry would send it again. A delivery only moves on from SENT or ACCEPTED, so a replayed
        event changes nothing. Returns True when a delivery was settled. A final state for a
        message no delivery knows yet is remembered briefly: the report can overtake the sender
        returning the id (it is then applied the moment the id is recorded).
        """
        if not remote_id or state not in _FINAL:
            return False
        with self._lock:
            for d in self.deliveries:
                if d.remote_id == remote_id and d.route.target == target and d.state in _PENDING:
                    self._apply_final(d, state, detail)
                    break
            else:
                self._early[(target, remote_id)] = (state, detail)
                while len(self._early) > _MAX_EARLY:
                    self._early.popitem(last=False)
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

    def _public_channel_post(self, msg: TextMessage) -> bool:
        """A broadcast on a channel the operator allowlisted for APRS, with the direction on."""
        gw = self._cfg.gateway
        return (
            gw.mesh_to_aprs
            and msg.source_type == "mesh"
            and msg.to_id == "broadcast"  # a direct message (any other id) is never one
            and bool(msg.channel)
            and msg.channel in gw.allowed_channels
        )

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

    def _forward(self, msg: TextMessage, route: BridgeRoute, gateway: bool = False) -> Delivery:
        body = f"{GW_MARK if gateway else ''}{msg.from_id}: {msg.text}"
        d = Delivery(
            id=next(self._counter),
            route=route,
            origin_id=msg.from_id,
            msg_id=msg.msg_id,
            body=body,
            gateway=gateway,
        )
        with self._lock:
            self.deliveries.append(d)
        self._notify(d)
        self._attempt(d)
        return d

    def _apply_final(self, d: Delivery, state: DeliveryState, detail: str) -> None:
        """Caller holds the lock."""
        d.state = state
        if state is DeliveryState.ACKED:
            d.remote_state = "acked"
            d.error = ""
        else:
            d.remote_state = detail
            d.attempts = self._cfg.max_attempts  # it already left: never send it again
            d.error = f"the {d.route.target} network reports the message {detail or 'failed'}"

    def _attempt(self, d: Delivery) -> None:
        target = d.route.target
        d.attempts += 1
        ref = None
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
                ref = sender.send_forwarded(d.route.to_id, d.body, origin) or ""
            else:
                sender.send_message(d.route.to_id, d.body)
        except Exception as e:
            if getattr(e, "permanent", False):
                d.attempts = self._cfg.max_attempts  # retrying cannot succeed
            with self._lock:
                d.state = DeliveryState.FAILED
                d.error = str(e)
            logger.warning(
                f"Bridge #{d.id} {d.route.source}→{target} failed "
                f"(attempt {d.attempts}/{self._cfg.max_attempts}): {e}"
            )
        else:
            remote_id = str(ref) if ref else ""
            # The id and the state are recorded together: a report from the remote network that
            # arrives meanwhile either sees both or is held until it can.
            with self._lock:
                d.remote_id = remote_id
                d.remote_state = getattr(ref, "state", "")
                d.state = _state_for(d.remote_state)
                d.error = ""
                self._echo[(target, _digest(d.body))] = time.monotonic()
                while len(self._echo) > _MAX_TRACKED:
                    self._echo.popitem(last=False)
                early = self._early.pop((target, remote_id), None) if remote_id else None
                if early is not None and d.state in _PENDING:
                    self._apply_final(d, *early)
            logger.info(f"Bridge #{d.id} {d.route.source}→{target}: {d.label} for {d.route.to_id}")
        self._notify(d)

    def _notify(self, d: Delivery) -> None:
        if self._on_delivery:
            try:
                self._on_delivery(d)
            except Exception as e:
                logger.debug(f"Bridge on_delivery error: {e}")
