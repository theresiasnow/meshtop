"""Only a fresh, valid fix from the local node may reach GPS outputs / beacons."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from meshtop.local_fix import LocalFixGate
from meshtop.position import Position
from meshtop.sources._mesh_decode import decode_packet, fire_initial_nodes, get_local_node_id

LOCAL = "!aaaaaaaa"
OTHER = "!bbbbbbbb"


def _pkt(from_int: int, lat=59.0, lon=18.0, t: int | None = None, rx: int | None = None) -> dict:
    pos = {"latitudeI": int(lat * 1e7), "longitudeI": int(lon * 1e7), "altitude": 10}
    if t is not None:
        pos["time"] = t
    pkt = {"from": from_int, "decoded": {"portnum": "POSITION_APP", "position": pos}}
    if rx is not None:
        pkt["rxTime"] = rx
    return pkt


def _now() -> int:
    return int(datetime.now(UTC).timestamp())


class _Pipeline:
    """Mimics cli._dispatch_position: gate, then record what reaches GPS outputs."""

    def __init__(self, local_id: str = LOCAL):
        self.gate = LocalFixGate()
        self.gate.local_node_id = local_id
        self.outputs: list[Position] = []

    def on_position(self, pos: Position) -> None:
        if self.gate.accept(pos):
            self.outputs.append(pos)


def _iface(nodes: dict):
    return SimpleNamespace(localNode=SimpleNamespace(nodeNum=0xAAAAAAAA), nodes=nodes)


def _replay(iface) -> _Pipeline:
    pipe = _Pipeline(local_id="")

    def set_id(n: str) -> None:
        pipe.gate.local_node_id = n

    fire_initial_nodes(iface, on_position=pipe.on_position, on_my_node_id=set_id)
    return pipe


def _decode(pipe: _Pipeline, packet: dict) -> None:
    decode_packet(packet, pipe.on_position, None, None, None, source_tag="t")


def test_only_local_node_reaches_outputs():
    pipe = _Pipeline()
    _decode(pipe, _pkt(0xAAAAAAAA, t=_now()))
    _decode(pipe, _pkt(0xBBBBBBBB, lat=60.0, t=_now()))
    assert [p.node_id for p in pipe.outputs] == [LOCAL]


def test_radio_observation_rejected():
    pipe = _Pipeline()
    for src in ("aprs", "js8call", "mqtt"):
        pipe.on_position(
            Position(lat=59.0, lon=18.0, fix=True, node_id=LOCAL, source=src,
                     timestamp=datetime.now(UTC))
        )  # fmt: skip
    pipe.on_position(
        Position(lat=1.0, lon=2.0, fix=True, node_id="SM0ABC", source="aprs",
                 timestamp=datetime.now(UTC))
    )  # fmt: skip
    assert pipe.outputs == []


def test_unknown_local_identity_rejects_everything():
    pipe = _Pipeline(local_id="")
    _decode(pipe, _pkt(0xAAAAAAAA, t=_now()))
    assert pipe.outputs == []


def test_stale_fix_rejected_and_observation_time_preserved():
    pipe = _Pipeline()
    old = _now() - 3600
    _decode(pipe, _pkt(0xAAAAAAAA, t=old))
    assert pipe.outputs == []
    # no embedded time: falls back to rxTime, not "now"
    _decode(pipe, _pkt(0xAAAAAAAA, rx=old))
    assert pipe.outputs == []
    # no timing information at all: unknown age is rejected
    _decode(pipe, _pkt(0xAAAAAAAA))
    assert pipe.outputs == []


def test_invalid_fixes_rejected():
    gate = LocalFixGate()
    gate.local_node_id = LOCAL
    now = datetime.now(UTC)

    def make(**kw):
        base = {"lat": 59.0, "lon": 18.0, "fix": True, "node_id": LOCAL, "source": "mesh",
                "timestamp": now}  # fmt: skip
        return Position(**{**base, **kw})

    assert gate.accept(make())
    assert not gate.accept(make(fix=False))
    assert not gate.accept(make(lat=91.0))
    assert not gate.accept(make(lon=181.0))
    assert not gate.accept(make(lat=0.0, lon=0.0))
    assert not gate.accept(make(timestamp=now - timedelta(seconds=gate.max_age_s + 5)))


def test_startup_db_replay_only_fresh_local_fix_passes():
    nodes = {
        LOCAL: {
            "user": {"id": LOCAL},
            "position": {"latitudeI": 590000000, "longitudeI": 180000000, "time": _now()},
        },
        OTHER: {
            "user": {"id": OTHER},
            "position": {"latitudeI": 600000000, "longitudeI": 190000000, "time": _now()},
        },
        "!cccccccc": {
            "user": {"id": "!cccccccc"},
            "lastHeard": _now() - 7200,
            "position": {"latitudeI": 610000000, "longitudeI": 200000000},
        },
    }
    iface = _iface(nodes)
    assert get_local_node_id(iface) == LOCAL
    pipe = _replay(iface)
    assert [p.node_id for p in pipe.outputs] == [LOCAL]


def test_local_node_stale_in_db_rejected():
    iface = _iface(
        {
            LOCAL: {
                "user": {"id": LOCAL},
                "lastHeard": _now() - 7200,
                "position": {"latitudeI": 590000000, "longitudeI": 180000000},
            }
        }
    )
    pipe = _replay(iface)
    assert pipe.outputs == []
