"""The one gateway policy: every gate for the APRS <-> Meshtastic gateway lives here.

Adapters and the runtime only report **facts** about a message (:class:`GatewayFacts`: was it a
broadcast, did it arrive live, how old is it and is that age known, which channel name did the
device report and is that channel public, did it come via MQTT). :class:`GatewayPolicy` makes
the decision, once per (message, route), and returns the reason when it refuses. The bridge
asks it and does nothing else about the gateway: there is no "the caller already checked" flag.

Fail closed: a fact that is missing (no timestamp, no channel name, no key information) never
passes a gate.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

if TYPE_CHECKING:
    from meshtop.config import BridgeRoute, GatewayConfig
    from meshtop.sources.meshtastic import TextMessage

GW_MARK = "[gw] "  # loop marker: a message that starts with it was already forwarded by a gateway
FUTURE_SKEW_S = 60.0  # a timestamp further ahead than this is not trusted

# The marker at the start of the text, or right after a "sender: " prefix (a relay that rewrote
# the text), in any case.
_MARKED = re.compile(r"^\s*(?:[^\s:]{1,40}:\s+)?\[gw\]\s", re.IGNORECASE)


def is_marked(text: str) -> bool:
    return bool(_MARKED.match(text))


@dataclass(frozen=True)
class GatewayFacts:
    """What the adapters know about a message. The defaults are the safe reading of "unknown"."""

    is_broadcast: bool = False
    from_aprsd: bool = False  # arrived through the APRSd inbound adapter
    live: bool = False  # not found by the first (history) listing
    age_known: bool = False  # the source gave a trustworthy timestamp
    age_s: float = 0.0  # seconds since it was made (only meaningful when age_known)
    channel_name: str = ""  # the device's current name for the channel it arrived on ("" unknown)
    channel_public: bool = False  # the device reports it unencrypted or on the default key
    via_mqtt: bool = False  # the packet reached the device through an MQTT gateway


def mesh_facts(msg: TextMessage) -> GatewayFacts:
    """Facts for a message from a mesh source (the source fills the channel facts)."""
    return GatewayFacts(
        is_broadcast=msg.to_id == "broadcast",
        channel_name=msg.channel_name,
        channel_public=msg.channel_public,
        via_mqtt=msg.via_mqtt,
    )


def facts_for(msg: TextMessage) -> GatewayFacts:
    """The facts when the runtime did not supply any: mesh messages read their own."""
    return mesh_facts(msg) if msg.source_type == "mesh" else GatewayFacts()


class GatewayPolicy:
    """Decides whether a message may cross the gateway on a route. Thread-safe."""

    def __init__(
        self,
        cfg: GatewayConfig,
        clock: Callable[[], float] = time.monotonic,
        on_rate_drop: Callable[[], None] | None = None,
    ) -> None:
        self._cfg = cfg  # read live: a switched-off direction takes effect at once
        self._clock = clock
        self._on_rate_drop = on_rate_drop
        self._lock = threading.Lock()
        self._buckets: dict[tuple, tuple[float, float]] = {}  # route -> (tokens, last)
        self.rate_dropped = 0

    @staticmethod
    def is_gateway(route: BridgeRoute, facts: GatewayFacts) -> bool:
        """True when this forward crosses the gateway: it then carries the loop marker."""
        if (route.source, route.target) == ("mesh", "aprs"):
            return True
        return (route.source, route.target) == ("aprs", "mesh") and facts.from_aprsd

    def decide(self, route: BridgeRoute, msg: TextMessage, facts: GatewayFacts) -> str | None:
        """None to allow, else why the message is refused on this route."""
        if is_marked(msg.text):
            return "already forwarded by a gateway (loop marker)"
        if (route.source, route.target) == ("mesh", "aprs"):
            return self._mesh_to_aprs(route, facts)
        if (route.source, route.target) == ("aprs", "mesh") and facts.from_aprsd:
            return self._aprs_to_mesh(route, msg, facts)
        return None

    # ----------------------------------------------------------------- private

    def _mesh_to_aprs(self, route: BridgeRoute, facts: GatewayFacts) -> str | None:
        gw = self._cfg
        if not gw.mesh_to_aprs:
            return "[bridge.gateway] mesh_to_aprs is off"
        if not route.channel:  # a direct message to this station, published on request
            if not route.publish_direct_messages:
                return "direct route without publish_direct_messages"
            return "a broadcast never takes a direct route" if facts.is_broadcast else None
        if not facts.is_broadcast:
            return "a direct message never takes a channel route"
        if route.channel not in gw.allowed_channels:
            return f"channel {route.channel!r} is not in allowed_channels"
        if facts.channel_name != route.channel:
            return "the device does not report this channel under the configured name"
        if not facts.channel_public:
            return "the channel is encrypted with a non-default key (not public)"
        if facts.via_mqtt:
            return "the packet came via MQTT, not from this mesh"
        return None

    def _aprs_to_mesh(
        self, route: BridgeRoute, msg: TextMessage, facts: GatewayFacts
    ) -> str | None:
        gw = self._cfg
        if not gw.aprs_to_mesh:
            return "[bridge.gateway] aprs_to_mesh is off"
        if not facts.live:
            return "found by the first listing (history), not new"
        if not facts.age_known:
            logger.info(f"gateway: not forwarding {msg.msg_id}: APRSd gave no usable timestamp")
            return "no trustworthy timestamp"
        if facts.age_s > gw.max_age_s or facts.age_s < -FUTURE_SKEW_S:
            logger.info(f"gateway: not forwarding {msg.msg_id} (timestamp {facts.age_s:.0f}s old)")
            return "too old or from the future"
        if not self._take_token(route):
            with self._lock:
                self.rate_dropped += 1
            logger.info(f"gateway: rate limit for {route.from_id}: dropped {msg.msg_id}")
            if self._on_rate_drop is not None:
                self._on_rate_drop()
            return "rate limit"
        return None

    def _take_token(self, route: BridgeRoute) -> bool:
        """Per-route token bucket: ``aprs_to_mesh_per_min`` tokens, refilled evenly."""
        per_min = self._cfg.aprs_to_mesh_per_min
        key = (route.source, route.from_id, route.target, route.to_id)
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(per_min), now))
            tokens = min(float(per_min), tokens + (now - last) * per_min / 60.0)
            if tokens < 1.0:
                self._buckets[key] = (tokens, now)
                return False
            self._buckets[key] = (tokens - 1.0, now)
            return True
