"""State -> JSON for the v1 API. New fields are additive within v1; clients ignore unknown ones."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from meshtop.position import Position
from meshtop.state import LinkStatus, MessageRecord, NodeRecord

API_VERSION = "1"
TRANSPORT = "meshtastic"


def api_id(native_id: str) -> str:
    """``!a1b2c3d4`` -> ``meshtastic:!a1b2c3d4``; anything else (``^all``, "") is left alone."""
    return f"{TRANSPORT}:{native_id}" if native_id.startswith("!") else native_id


def native_id(value: str) -> str:
    """Accept an id with or without the ``meshtastic:`` prefix."""
    return value.removeprefix(f"{TRANSPORT}:")


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _age(dt: datetime | None, now: datetime) -> int | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0, int((now - dt).total_seconds()))


def _num(x: float | None) -> float | None:
    """JSON has no NaN or infinity: such a value from a remote node is reported absent."""
    return x if x is None or math.isfinite(x) else None


def node_json(rec: NodeRecord, *, local_id: str, live: bool, now: datetime) -> dict[str, Any]:
    n = rec.info
    tel = rec.telemetry
    pos = rec.position
    return {
        "id": api_id(n.node_id),
        "native_id": n.node_id,
        "is_local": bool(local_id) and n.node_id == local_id,
        "long_name": n.long_name,
        "short_name": n.short_name,
        "role": n.role,
        "hw_model": n.hw_model,
        "last_heard": iso(n.last_heard),
        "age_s": _age(n.last_heard, now),
        "heard_via": rec.heard_via,
        "live": live,
        "snr": _num(n.snr),
        "rssi": n.rssi,
        "hops_away": n.hops_away,
        "telemetry": None
        if tel is None
        else {
            "battery_level": tel.battery_level,
            "voltage": _num(tel.voltage),
            "uptime_seconds": tel.uptime_seconds,
            "channel_util": _num(tel.channel_utilization),
            "air_util_tx": _num(tel.air_util_tx),
            "observed": iso(tel.timestamp),
        },
        "position": None
        if pos is None
        else {
            "lat": _num(pos.lat),
            "lon": _num(pos.lon),
            "alt": _num(pos.alt),
            "observed": iso(pos.observed),
            "age_s": _age(pos.observed, now),
            "kind": pos.kind,
            "source": pos.source,
        },
    }


def message_json(rec: MessageRecord) -> dict[str, Any]:
    return {
        "id": rec.id,
        "transport": TRANSPORT,
        "direction": rec.direction,
        "state": rec.state,
        "peer": api_id(rec.peer),
        "to": api_id(rec.to_id),
        "channel_name": rec.channel,
        "text": rec.text,
        "native_id": rec.native_id,
        "created": iso(rec.timestamp),
        "updated": iso(rec.updated or rec.timestamp),
        "channel_index": rec.channel_index,
        "detail": rec.detail,
        "timestamp_known": rec.timestamp_known,
        "via_mqtt": rec.via_mqtt,
        "source_type": rec.source_type,
        "rev": rec.rev,
    }


def fix_json(pos: Position | None, now: datetime) -> dict[str, Any]:
    if pos is None:
        return {"fix": None}
    return {
        "fix": {
            "node_id": api_id(pos.node_id),
            "lat": _num(pos.lat),
            "lon": _num(pos.lon),
            "alt": _num(pos.alt),
            "speed_knots": _num(pos.speed),
            "course": _num(pos.course),
            "sats": pos.sats,
            "observed": iso(pos.timestamp),
            "age_s": _age(pos.timestamp, now),
        }
    }


def transports_json(
    link: LinkStatus, kind: str, *, observer: bool, can_send: bool = False
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [
        {
            "transport": TRANSPORT,
            "kind": "mqtt" if kind == "lora" else kind,
            "configured": True,
            "connected": link.live,
            "state": str(link.state),
            "detail": link.detail,
            "can_send": can_send and link.live,
        }
    ]
    if observer:
        out.append(
            {
                "transport": TRANSPORT,
                "kind": "mqtt_observer",
                "configured": True,
                "connected": None,  # the observer's broker link is not tracked
                "state": "enabled",
                "detail": "passive node observer",
                "can_send": False,
            }
        )
    return out
