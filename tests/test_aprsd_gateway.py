"""The opt-in APRS <-> Meshtastic gateway: gates, privacy, loops and per-leg delivery state.

Senders are fakes and APRSd is the loopback fake from the inbound tests; nothing here touches a
real network, radio or APRSd, and nothing transmits.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from meshtop.bridge import GW_MARK, DeliveryState, MessageBridge
from meshtop.config import BridgeConfig, Config
from meshtop.runtime import Runtime
from meshtop.sources.meshtastic import TextMessage
from tests.test_aprsd_inbound import FakeAprsd, frame, msg, wait_for
from tests.test_aprsd_inbound import aprsd as aprsd

NODE = "!a1b2c3d4"
OTHER = "!bbbbbbbb"
ME = "!00000001"
CALL = "SM0ABC-7"
TOKEN = "s3cr3t-token-value-0123456789"

MESH_TO_APRS = {"source": "mesh", "from_id": NODE, "channel": "2", "target": "aprs", "to_id": CALL}
APRS_TO_MESH = {"source": "aprs", "from_id": CALL, "target": "mesh", "to_id": NODE}


class FakeAprsSender:
    """Stands in for AprsdSender: records forwards and answers with APRSd's message id."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.sent: list[tuple[str, str, object]] = []
        self.fail = fail

    def send_forwarded(self, dest, text, origin):
        if self.fail:
            raise self.fail
        self.sent.append((dest, text, origin))
        return f"APRSD{len(self.sent)}"


class FakeMeshSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.gate: threading.Event | None = None

    def send_message(self, dest, text):
        if self.gate is not None:
            self.gate.wait(10)
        self.sent.append((dest, text))


def gw_cfg(**kw) -> BridgeConfig:
    gateway = {
        "mesh_to_aprs": True,
        "aprs_to_mesh": True,
        "allowed_channels": ["2"],
        **kw.pop("gateway", {}),
    }
    routes = kw.pop("routes", [MESH_TO_APRS, APRS_TO_MESH])
    return BridgeConfig(routes=routes, gateway=gateway, **kw)


def make_bridge(cfg: BridgeConfig | None = None):
    aprs, mesh = FakeAprsSender(), FakeMeshSender()
    bridge = MessageBridge(
        cfg or gw_cfg(),
        {"aprs": aprs, "mesh": mesh},
        local_ids=lambda: {"mesh": {ME}, "aprs": {"SM0XYZ-9"}},
    )
    return bridge, aprs, mesh


def mesh_post(text="hello", *, to="broadcast", channel="2", frm=NODE, mid="9981"):
    return TextMessage(
        from_id=frm, to_id=to, text=text, channel=channel, source_type="mesh", msg_id=mid
    )


def aprs_msg(text="hi mesh", *, frm=CALL, mid="01A", to="SM0XYZ-9"):
    return TextMessage(
        from_id=frm, to_id=to, text=text, channel="rf", source_type="aprs", msg_id=mid
    )


# ── configuration: off by default, explicit per direction ────────────────────


def test_the_gateway_is_off_by_default():
    gw = Config().bridge.gateway
    assert (gw.aprs_to_mesh, gw.mesh_to_aprs, gw.allowed_channels) == (False, False, [])


def test_a_channel_route_needs_the_direction_enabled_and_the_channel_listed():
    with pytest.raises(ValidationError, match="mesh_to_aprs = true"):
        BridgeConfig(routes=[MESH_TO_APRS], gateway={"allowed_channels": ["2"]})
    with pytest.raises(ValidationError, match="not in"):
        BridgeConfig(routes=[MESH_TO_APRS], gateway={"mesh_to_aprs": True})  # empty allowlist
    with pytest.raises(ValidationError, match="not in"):
        BridgeConfig(
            routes=[MESH_TO_APRS], gateway={"mesh_to_aprs": True, "allowed_channels": ["3"]}
        )


def test_a_channel_only_applies_to_mesh_to_aprs_routes():
    with pytest.raises(ValidationError, match="only applies"):
        BridgeConfig(
            routes=[{**APRS_TO_MESH, "channel": "2"}],
            gateway={"mesh_to_aprs": True, "allowed_channels": ["2"]},
        )


def test_an_empty_channel_name_is_refused():
    with pytest.raises(ValidationError, match="empty"):
        BridgeConfig(gateway={"allowed_channels": [" "]})


def test_each_direction_needs_the_matching_aprsd_adapter():
    with pytest.raises(ValidationError, match="aprs_to_mesh needs"):
        Config(bridge={"gateway": {"aprs_to_mesh": True}})
    aprsd_out = {"enabled": True, "token_file": "t", "route": "rf", "acknowledge_public": True}
    with pytest.raises(ValidationError, match="mesh_to_aprs needs \\[aprsd\\] enabled"):
        Config(bridge={"gateway": {"mesh_to_aprs": True, "allowed_channels": ["2"]}})
    with pytest.raises(ValidationError, match="allowed_channels"):
        Config(aprsd=aprsd_out, bridge={"gateway": {"mesh_to_aprs": True}})
    Config(
        aprsd={**aprsd_out, "inbound": True},
        bridge={"gateway": {"mesh_to_aprs": True, "aprs_to_mesh": True, "allowed_channels": ["2"]}},
    )


# ── mesh -> APRS: public channel broadcasts only ─────────────────────────────


def test_an_allowlisted_channel_broadcast_from_a_mapped_node_goes_to_aprs_with_its_origin():
    bridge, aprs, _mesh = make_bridge()
    (d,) = bridge.route(mesh_post("anyone on?"))
    (dest, text, origin) = aprs.sent[0]
    assert dest == CALL and text == f"{GW_MARK}{NODE}: anyone on?"
    assert (origin.network, origin.id, origin.message_id) == ("mesh", NODE, "9981")
    assert d.gateway and d.leg == "aprs" and d.state is DeliveryState.SENT and d.remote_id


def test_a_direct_mesh_message_is_never_forwarded_by_a_channel_route():
    bridge, aprs, _ = make_bridge(gw_cfg(routes=[MESH_TO_APRS]))
    assert bridge.route(mesh_post("private", to=ME)) == []  # a DM to this station
    assert bridge.route(mesh_post("private", to=OTHER, mid="2")) == []  # a DM to someone else
    assert aprs.sent == []


def test_a_channel_that_is_not_allowlisted_is_never_forwarded():
    bridge, aprs, _ = make_bridge(gw_cfg(routes=[MESH_TO_APRS]))
    assert bridge.route(mesh_post(channel="0")) == []
    assert bridge.route(mesh_post(channel="3", mid="2")) == []
    assert bridge.route(mesh_post(channel="", mid="3")) == []
    assert aprs.sent == []


def test_the_allowlist_is_checked_at_run_time_not_only_at_load():
    cfg = gw_cfg(routes=[MESH_TO_APRS])
    bridge, aprs, _ = make_bridge(cfg)
    cfg.gateway.allowed_channels = []  # emptied after load
    assert bridge.route(mesh_post()) == []
    cfg.gateway.allowed_channels = ["2"]
    cfg.gateway.mesh_to_aprs = False  # direction switched off
    assert bridge.route(mesh_post(mid="2")) == []
    assert aprs.sent == []


def test_an_unmapped_node_is_never_forwarded():
    bridge, aprs, _ = make_bridge()
    assert bridge.route(mesh_post(frm=OTHER)) == []
    assert aprs.sent == []


def test_a_mesh_broadcast_does_not_take_a_dm_route_and_a_dm_does_not_take_a_channel_route():
    dm_route = {"source": "mesh", "from_id": NODE, "target": "aprs", "to_id": "SM0DM-1"}
    bridge, aprs, _ = make_bridge(gw_cfg(routes=[dm_route, MESH_TO_APRS]))
    assert [d.route.to_id for d in bridge.route(mesh_post("chan"))] == [CALL]
    assert [d.route.to_id for d in bridge.route(mesh_post("dm", to=ME, mid="2"))] == ["SM0DM-1"]
    assert [t for _, t, _ in aprs.sent] == [f"{GW_MARK}{NODE}: chan", f"{NODE}: dm"]


def test_an_over_long_text_is_a_failed_leg_never_truncated():
    bridge, aprs, _ = make_bridge()
    (d,) = bridge.route(mesh_post("x" * 80))
    assert d.state is DeliveryState.FAILED and "too long" in d.error and aprs.sent == []


def test_a_refused_aprs_leg_is_failed_and_not_reported_sent():
    bridge, _aprs, _ = make_bridge()
    bridge._senders["aprs"] = FakeAprsSender(fail=ConnectionError("APRSd refused"))
    (d,) = bridge.route(mesh_post())
    assert d.state is DeliveryState.FAILED and d.remote_id == ""


# ── APRS -> mesh ─────────────────────────────────────────────────────────────


def test_a_gateway_aprs_message_becomes_a_marked_mesh_dm_to_the_mapped_node():
    bridge, _aprs, mesh = make_bridge()
    (d,) = bridge.route(aprs_msg("hello mesh"), gateway=True)
    assert mesh.sent == [(NODE, f"{GW_MARK}{CALL}: hello mesh")]
    assert d.gateway and d.leg == "mesh" and d.origin_id == CALL and d.msg_id == "01A"


def test_an_unmapped_callsign_is_never_forwarded_to_the_mesh():
    bridge, _, mesh = make_bridge()
    assert bridge.route(aprs_msg(frm="SM0EVIL"), gateway=True) == []
    assert mesh.sent == []


def test_a_message_not_addressed_to_this_station_is_not_forwarded():
    bridge, _, mesh = make_bridge()
    assert bridge.route(aprs_msg(to="SM0ELSE-1"), gateway=True) == []
    assert bridge.route(aprs_msg(to="", mid="2"), gateway=True) == []
    assert mesh.sent == []


# ── loops, echoes and duplicates ─────────────────────────────────────────────


@pytest.mark.parametrize("direction", ["mesh", "aprs"])
def test_text_a_gateway_already_forwarded_is_never_forwarded_again(direction):
    bridge, aprs, mesh = make_bridge()
    marked = f"{GW_MARK}someone: hello"
    done = (
        bridge.route(mesh_post(marked))
        if direction == "mesh"
        else bridge.route(aprs_msg(marked), gateway=True)
    )
    assert done == [] and aprs.sent == [] and mesh.sent == []


def test_our_own_forward_coming_back_from_the_other_network_is_dropped():
    bridge, aprs, _mesh = make_bridge()
    bridge.route(mesh_post("ping"))
    echoed = aprs_msg(aprs.sent[0][1], mid="echo")  # the marked text, returned by APRS
    assert bridge.route(echoed, gateway=True) == []


def test_the_same_message_twice_is_forwarded_once():
    bridge, aprs, mesh = make_bridge()
    bridge.route(mesh_post("once"))
    bridge.route(mesh_post("once"))
    bridge.route(aprs_msg("again", mid="Z1"), gateway=True)
    bridge.route(aprs_msg("again", mid="Z1"), gateway=True)
    assert len(aprs.sent) == 1 and len(mesh.sent) == 1


def test_a_ping_pong_between_two_forwards_ends_after_the_first_hop():
    bridge, aprs, mesh = make_bridge()
    bridge.route(mesh_post("start"))
    # APRS returns the marked text; were it forwarded to the mesh, the mesh would return it again
    bridge.route(aprs_msg(aprs.sent[0][1], mid="r1"), gateway=True)
    bridge.route(mesh_post(f"{GW_MARK}{NODE}: x", mid="r2"))
    assert len(aprs.sent) == 1 and mesh.sent == []


# ── per-leg delivery state ───────────────────────────────────────────────────


def test_a_mesh_leg_accepted_is_sent_and_never_acked_by_anything_aprs_says():
    bridge, _, _ = make_bridge()
    (d,) = bridge.route(aprs_msg(), gateway=True)
    assert d.state is DeliveryState.SENT and d.remote_id == ""
    for state in ("acked", "sent", "rejected"):  # APRSd's states are about APRS messages
        assert bridge.settle_remote("01A", state) is False
        assert bridge.settle_remote("", state) is False
    assert d.state is DeliveryState.SENT


def test_an_aprs_leg_is_settled_only_by_aprsds_own_ack_for_that_message():
    bridge, _aprs, _ = make_bridge()
    (d,) = bridge.route(mesh_post())
    assert d.state is DeliveryState.SENT  # the mesh accepted nothing here: this is the APRS leg
    assert bridge.settle_remote("some-other-message", "acked") is False
    assert d.state is DeliveryState.SENT
    assert bridge.settle_remote(d.remote_id, "acked") is True and d.state is DeliveryState.ACKED


def test_a_failed_mesh_leg_does_not_touch_the_aprs_leg():
    bridge, aprs, mesh = make_bridge()
    (a,) = bridge.route(mesh_post("x"))
    mesh.send_message = lambda *_: (_ for _ in ()).throw(ConnectionError("mesh link down"))
    (b,) = bridge.route(aprs_msg(), gateway=True)
    assert a.state is DeliveryState.SENT and b.state is DeliveryState.FAILED
    assert len(aprs.sent) == 1


# ── the runtime: gates, worker, isolation ────────────────────────────────────


def _runtime(aprsd: FakeAprsd, tmp_path, *, aprs_to_mesh=True, **gateway) -> tuple:
    (tmp_path / "token").write_bytes((TOKEN + "\n").encode())
    cfg = Config(
        aprsd={
            "inbound": True,
            "token_file": str(tmp_path / "token"),
            "url": aprsd.url,
        },
        bridge={
            "routes": [APRS_TO_MESH],
            "gateway": {"aprs_to_mesh": aprs_to_mesh, **gateway},
        },
    )
    cfg.aprsd.poll_interval = 0.05
    rt = Runtime(cfg)
    mesh = FakeMeshSender()
    rt.bridge._senders["mesh"] = mesh
    return rt, mesh


def _fwd(i: int, text="from rf", created=None, peer=CALL, **kw):
    created = created or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return msg(f"01{i}", text=text, rev=i, created=created, peer=peer, **kw)


def _await_live(aprsd, rt):
    rt.start()
    wait_for(lambda: rt.aprsd_inbound.status.state == "live")
    wait_for(lambda: len(aprsd.streams) >= 1)


def test_a_live_fresh_message_from_a_mapped_callsign_reaches_the_mesh(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path)
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2)))
        wait_for(lambda: mesh.sent, what="the forward")
    finally:
        rt.stop()
    assert mesh.sent == [(NODE, f"{GW_MARK}{CALL}: from rf")]
    assert aprsd.paths("POST") == []  # the gateway read APRSd, it did not write to it


def test_history_found_by_listing_is_shown_but_never_forwarded(aprsd, tmp_path):
    aprsd.messages = [_fwd(1, "old")]
    rt, mesh = _runtime(aprsd, tmp_path)
    rt._local_ids["aprs"] = {"SM0XYZ-9"}  # so only the live/listed distinction can stop it
    shown = []
    rt.add_listener(type("L", (), {"on_text": lambda self, m: shown.append(m.text)})())
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2, "live")))
        wait_for(lambda: mesh.sent)
    finally:
        rt.stop()
    assert shown[0] == "old" and [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: live"]


def test_a_stale_message_is_not_forwarded(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path, max_age_s=60)
    old = (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2, "stale", created=old)))
        aprsd.push(frame(3, "message.created", _fwd(3, "future", created=future)))
        aprsd.push(frame(4, "message.created", _fwd(4, "fresh")))
        wait_for(lambda: mesh.sent)
    finally:
        rt.stop()
    assert [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: fresh"]


def test_with_the_direction_off_a_live_message_is_shown_but_not_forwarded(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path, aprs_to_mesh=False)
    shown = []
    rt.add_listener(type("L", (), {"on_text": lambda self, m: shown.append(m.text)})())
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2, "visible only")))
        wait_for(lambda: shown == ["visible only"])
        time.sleep(0.3)
    finally:
        rt.stop()
    assert mesh.sent == []


def test_unmapped_peers_and_marked_loops_are_not_forwarded(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path)
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2, "stranger", peer="SM0EVIL")))
        aprsd.push(frame(3, "message.created", _fwd(3, f"{GW_MARK}{NODE}: back again")))
        aprsd.push(frame(4, "message.created", _fwd(4, "real")))
        wait_for(lambda: mesh.sent)
    finally:
        rt.stop()
    assert [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: real"]


def test_an_unknown_station_callsign_fails_closed(aprsd, tmp_path):
    aprsd.info = {**aprsd.info, "callsign": ""}
    rt, mesh = _runtime(aprsd, tmp_path)
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2)))
        time.sleep(0.4)
    finally:
        rt.stop()
    assert mesh.sent == []


def _two_way_runtime(aprsd: FakeAprsd, tmp_path):
    (tmp_path / "token").write_bytes((TOKEN + "\n").encode())
    cfg = Config(
        aprsd={
            "inbound": True,
            "enabled": True,
            "route": "rf",
            "acknowledge_public": True,
            "token_file": str(tmp_path / "token"),
            "url": aprsd.url,
        },
        bridge={
            "routes": [MESH_TO_APRS, APRS_TO_MESH],
            "gateway": {"aprs_to_mesh": True, "mesh_to_aprs": True, "allowed_channels": ["2"]},
        },
    )
    rt = Runtime(cfg)
    rt.bridge._senders["aprs"] = FakeAprsSender()
    rt.bridge._senders["mesh"] = FakeMeshSender()
    rt._local_ids["mesh"] = {ME}
    rt._local_ids["aprs"] = {"SM0XYZ-9"}
    return rt


def _aprs_in(text: str, mid: str) -> TextMessage:
    return TextMessage(
        from_id=CALL,
        to_id="SM0XYZ-9",
        text=text,
        source_type="aprs",
        msg_id=mid,
        timestamp=datetime.now(UTC),
    )


def test_a_slow_sender_never_blocks_the_receive_callback(aprsd, tmp_path):
    rt = _two_way_runtime(aprsd, tmp_path)
    aprs, mesh = rt.bridge._senders["aprs"], rt.bridge._senders["mesh"]
    mesh.gate = threading.Event()  # the mesh link stalls
    rt.start()
    try:
        t0 = time.monotonic()
        rt._on_aprsd_message(_aprs_in("blocked", "B1"), True)  # APRS -> mesh: sender stalls
        rt._on_text(mesh_post("queued behind it", mid="3"))  # mesh receive callback
        assert time.monotonic() - t0 < 0.5  # neither callback waited for the stalled sender
        time.sleep(0.2)
        assert aprs.sent == []  # the worker is stuck on the mesh send, as designed
    finally:
        mesh.gate.set()
        rt.stop()
    assert mesh.sent == [(NODE, f"{GW_MARK}{CALL}: blocked")]


def test_the_worker_survives_a_failing_message_and_stops_with_the_runtime(aprsd, tmp_path):
    rt = _two_way_runtime(aprsd, tmp_path)
    mesh = rt.bridge._senders["mesh"]
    calls = {"n": 0}
    real = rt.bridge.route

    def flaky(m, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bridge bug")
        return real(m, **kw)

    rt.bridge.route = flaky
    rt.start()
    try:
        rt._on_aprsd_message(_aprs_in("m1", "M1"), True)
        rt._on_aprsd_message(_aprs_in("m2", "M2"), True)
        wait_for(lambda: mesh.sent, what="the second message after the first one crashed")
    finally:
        rt.stop()
    assert not any(t.name == "bridge" and t.is_alive() for t in rt._threads)


def test_a_full_queue_drops_and_counts_instead_of_blocking(aprsd, tmp_path):
    rt, _mesh = _runtime(aprsd, tmp_path)  # worker not started: nothing drains
    m = aprs_msg()
    t0 = time.monotonic()
    for _ in range(300):
        rt._enqueue(m, gateway=True)
    assert time.monotonic() - t0 < 1.0 and rt.bridge_dropped == 100


def test_no_routes_means_no_worker_and_no_queueing(aprsd, tmp_path):
    rt = Runtime(Config())
    rt._on_text(mesh_post())
    assert rt._bridge_q.empty()
    rt.start()
    rt.stop()
    assert not any(t.name == "bridge" for t in rt._threads)


def test_the_summary_says_which_directions_are_on(aprsd, tmp_path):
    rt, _ = _runtime(aprsd, tmp_path)
    assert any("APRS -> mesh ON" in line for line in rt.active_summary())
    assert not any("mesh -> APRS" in line for line in rt.active_summary())


def test_mesh_text_reaches_aprs_through_the_worker_only_for_allowlisted_broadcasts(
    aprsd, tmp_path
):
    rt = _two_way_runtime(aprsd, tmp_path)
    aprs = rt.bridge._senders["aprs"]
    rt.start()
    try:
        rt._on_text(mesh_post("private", to=ME, mid="1"))  # a DM to this station
        rt._on_text(mesh_post("wrong channel", channel="0", mid="2"))
        rt._on_text(mesh_post("not mapped", frm=OTHER, mid="3"))
        rt._on_text(mesh_post("public", mid="4"))
        wait_for(lambda: aprs.sent, what="the one allowed forward")
        time.sleep(0.2)
    finally:
        rt.stop()
    assert [(d, t) for d, t, _ in aprs.sent] == [(CALL, f"{GW_MARK}{NODE}: public")]
