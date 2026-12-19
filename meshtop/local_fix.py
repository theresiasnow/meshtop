"""Gate deciding which positions may feed GPS outputs and beacons.

Only a fresh, valid fix reported by the *local* Meshtastic node (the device
this app is connected to) qualifies. Remote nodes, MQTT/APRS/JS8 observations,
stale DB replays and unknown local identity are all rejected.
"""

from __future__ import annotations

from datetime import UTC, datetime

from meshtop.position import Position

DEFAULT_MAX_AGE_S = 600.0


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def is_fresh(pos: Position, max_age_s: float = DEFAULT_MAX_AGE_S) -> bool:
    age = (datetime.now(UTC) - _aware(pos.timestamp)).total_seconds()
    return age <= max_age_s


def is_valid_fix(pos: Position) -> bool:
    return (
        pos.fix
        and -90.0 <= pos.lat <= 90.0
        and -180.0 <= pos.lon <= 180.0
        and not (pos.lat == 0.0 and pos.lon == 0.0)
    )


class LocalFixGate:
    def __init__(self, max_age_s: float = DEFAULT_MAX_AGE_S) -> None:
        self.max_age_s = max_age_s
        self.local_node_id = ""

    def is_local(self, pos: Position) -> bool:
        return bool(
            self.local_node_id and pos.source == "mesh" and pos.node_id == self.local_node_id
        )

    def accept(self, pos: Position) -> bool:
        """True only for a trusted, valid, fresh fix from the local node."""
        return self.is_local(pos) and is_valid_fix(pos) and is_fresh(pos, self.max_age_s)
