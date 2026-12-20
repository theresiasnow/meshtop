"""The opt-in APRS <-> Meshtastic gateway: one policy, fail-closed gates, loops, per-leg state.

Senders are fakes and APRSd is the loopback fake (``tests/aprsd_fakes.py``); nothing here touches
a real network, radio or APRSd, and nothing transmits. Negative runtime checks end with a FIFO
sentinel: the worker handles messages in order, so once the sentinel is forwarded every earlier
message has been decided, and no fixed sleep is needed to prove that nothing happened.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from meshtop.bridge import GW_MARK, Delivery, DeliveryState, MessageBridge, RemoteRef
from meshtop.config import BridgeConfig, BridgeRoute, Config
from meshtop.gateway import GatewayFacts, GatewayPolicy, is_marked
from meshtop.runtime import Listener, Runtime
from meshtop.sources.meshtastic import TextMessage
from tests.aprsd_fakes import TOKEN, FakeAprsd, frame, msg, wait_for

NODE = "!a1b2c3d4"
OTHER = "!bbbbbbbb"
ME = "!00000001"
CALL = "SM0ABC-7"
STATION = "SM0XYZ-9"

CHANNEL_ROUTE = {
    "source": "mesh",
    "from_id": NODE,
    "channel": "Public",
    "target": "aprs",
    "to_id": CALL,
}
DM_ROUTE = {
    "source": "mesh",
    "from_id": NODE,
    "publish_direct_messages": True,
    "target": "aprs",
    "to_id": CALL,
}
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
        return RemoteRef(f"APRSD{len(self.sent)}", "sent")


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
        "allowed_channels": ["Public"],
        **kw.pop("gateway", {}),
    }
    routes = kw.pop("routes", [CHANNEL_ROUTE, APRS_TO_MESH])
    return BridgeConfig(routes=routes, gateway=gateway, **kw)


def make_bridge(cfg: BridgeConfig | None = None):
    aprs, mesh = FakeAprsSender(), FakeMeshSender()
    bridge = MessageBridge(
        cfg or gw_cfg(),
        {"aprs": aprs, "mesh": mesh},
        local_ids=lambda: {"mesh": {ME}, "aprs": {STATION}},
    )
    return bridge, aprs, mesh


def mesh_post(
    text="hello",
    *,
    to="broadcast",
    channel="2",
    name="Public",
    public=True,
    mqtt=False,
    frm=NODE,
    mid="9981",
) -> TextMessage:
    return TextMessage(
        from_id=frm,
        to_id=to,
        text=text,
        channel=channel,
        source_type="mesh",
        msg_id=mid,
        channel_name=name,
        channel_public=public,
        via_mqtt=mqtt,
    )


def aprs_msg(text="hi mesh", *, frm=CALL, mid="01A", to=STATION, known=True) -> TextMessage:
    return TextMessage(
        from_id=frm,
        to_id=to,
        text=text,
        channel="rf",
        source_type="aprs",
        msg_id=mid,
        timestamp_known=known,
    )


def aprs_facts(**kw) -> GatewayFacts:
    base = {"from_aprsd": True, "live": True, "age_known": True, "age_s": 5.0}
    return GatewayFacts(**{**base, **kw})


# ── configuration: off by default, explicit per direction and per route ──────


def test_the_gateway_is_off_by_default():
    gw = Config().bridge.gateway
    assert (gw.aprs_to_mesh, gw.mesh_to_aprs, gw.allowed_channels) == (False, False, [])
    assert gw.aprs_to_mesh_per_min == 3


def test_a_channel_route_needs_the_direction_enabled_and_the_channel_listed():
    with pytest.raises(ValidationError, match="mesh_to_aprs = true"):
        BridgeConfig(routes=[CHANNEL_ROUTE], gateway={"allowed_channels": ["Public"]})
    with pytest.raises(ValidationError, match="not in"):
        BridgeConfig(routes=[CHANNEL_ROUTE], gateway={"mesh_to_aprs": True})  # empty allowlist
    with pytest.raises(ValidationError, match="not in"):
        BridgeConfig(
            routes=[CHANNEL_ROUTE], gateway={"mesh_to_aprs": True, "allowed_channels": ["Other"]}
        )


def test_a_plain_mesh_to_aprs_route_is_refused_at_load():
    """The old #52 direct route published mesh DMs on APRS with no opt-in: it is now refused."""
    plain = {"source": "mesh", "from_id": NODE, "target": "aprs", "to_id": CALL}
    with pytest.raises(ValidationError, match="publish_direct_messages = true"):
        BridgeConfig(routes=[plain], gateway={"mesh_to_aprs": True})
    with pytest.raises(ValidationError, match="publish_direct_messages = true"):
        BridgeConfig(routes=[plain])


def test_a_direct_route_that_publishes_needs_the_gateway_direction_too():
    with pytest.raises(ValidationError, match="mesh_to_aprs = true"):
        BridgeConfig(routes=[DM_ROUTE])
    BridgeConfig(routes=[DM_ROUTE], gateway={"mesh_to_aprs": True})  # both opt-ins: fine


def test_the_two_kinds_of_public_route_are_exclusive_and_mesh_to_aprs_only():
    both = {**CHANNEL_ROUTE, "publish_direct_messages": True}
    gw = {"mesh_to_aprs": True, "allowed_channels": ["Public"]}
    with pytest.raises(ValidationError, match="either a channel or"):
        BridgeConfig(routes=[both], gateway=gw)
    for extra in ({"channel": "Public"}, {"publish_direct_messages": True}):
        with pytest.raises(ValidationError, match="only apply to"):
            BridgeConfig(routes=[{**APRS_TO_MESH, **extra}], gateway=gw)


def test_an_empty_channel_name_is_refused():
    with pytest.raises(ValidationError, match="empty"):
        BridgeConfig(gateway={"allowed_channels": [" "]})


def test_each_direction_needs_the_matching_aprsd_adapter():
    with pytest.raises(ValidationError, match="aprs_to_mesh needs"):
        Config(bridge={"gateway": {"aprs_to_mesh": True}})
    aprsd_out = {"enabled": True, "token_file": "t", "route": "rf", "acknowledge_public": True}
    with pytest.raises(ValidationError, match="mesh_to_aprs needs \\[aprsd\\] enabled"):
        Config(bridge={"gateway": {"mesh_to_aprs": True, "allowed_channels": ["Public"]}})
    Config(
        aprsd={**aprsd_out, "inbound": True},
        bridge={
            "gateway": {"mesh_to_aprs": True, "aprs_to_mesh": True, "allowed_channels": ["Public"]}
        },
    )


def test_an_aprs_route_that_could_never_fire_is_refused_naming_the_flag():
    inbound = {"inbound": True, "token_file": "t"}
    with pytest.raises(ValidationError, match="aprs_to_mesh = true"):
        Config(aprsd=inbound, bridge={"routes": [APRS_TO_MESH]})
    Config(aprsd=inbound, bridge={"routes": [APRS_TO_MESH], "gateway": {"aprs_to_mesh": True}})


# ── mesh -> APRS: public channel broadcasts, and DMs only on an explicit opt-in ──


def test_an_allowlisted_channel_broadcast_from_a_mapped_node_goes_to_aprs_with_its_origin():
    bridge, aprs, _mesh = make_bridge()
    (d,) = bridge.route(mesh_post("anyone on?"))
    (dest, text, origin) = aprs.sent[0]
    assert dest == CALL and text == f"{GW_MARK}{NODE}: anyone on?"
    assert (origin.network, origin.id, origin.message_id) == ("mesh", NODE, "9981")
    assert d.state is DeliveryState.SENT and d.remote_id


def test_a_direct_mesh_message_is_never_forwarded_by_a_channel_route():
    bridge, aprs, _ = make_bridge(gw_cfg(routes=[CHANNEL_ROUTE]))
    assert bridge.route(mesh_post("private", to=ME)) == []  # a DM to this station
    assert bridge.route(mesh_post("private", to=OTHER, mid="2")) == []  # a DM to someone else
    assert aprs.sent == []


@pytest.mark.parametrize(
    "kw",
    [
        {"name": "Other"},  # another channel
        {"name": ""},  # an unnamed channel never goes
        {"name": "public"},  # the name is matched exactly
        {"public": False},  # encrypted with a non-default key
        {"mqtt": True},  # the packet came via MQTT
    ],
    ids=["other", "unnamed", "case", "private-key", "via-mqtt"],
)
def test_a_channel_post_that_is_not_the_named_public_unencrypted_local_one_is_refused(kw):
    bridge, aprs, _ = make_bridge(gw_cfg(routes=[CHANNEL_ROUTE]))
    assert bridge.route(mesh_post(**kw)) == []
    assert aprs.sent == []
    assert len(bridge.route(mesh_post(mid="ok"))) == 1  # the same route does take the real one


def test_a_text_message_with_no_channel_field_is_never_taken_for_the_primary_channel():
    from meshtop.sources._mesh_decode import decode_packet

    class Chan:
        def __init__(self, index, name, psk, role=1):
            self.index, self.role = index, role
            self.settings = SimpleNamespace(name=name, psk=psk)

    iface = SimpleNamespace(
        localNode=SimpleNamespace(
            channels=[Chan(0, "Public", b"\x01"), Chan(2, "Private", b"k" * 16, 2)]
        )
    )
    got: list[TextMessage] = []
    base = {"from": 0xA1B2C3D4, "to": 0xFFFFFFFF, "id": 7}

    def rx(iface=iface, **extra):
        decoded = {"portnum": "TEXT_MESSAGE_APP", "text": "hi"}
        packet = {**base, "decoded": decoded, **extra}
        decode_packet(packet, None, None, None, got.append, iface=iface)
        return got[-1]

    absent = rx()  # the python library leaves "channel" out for index 0: not assumed primary
    assert (absent.channel_name, absent.channel_public) == ("", False)
    primary = rx(channel=0)
    assert (primary.channel_name, primary.channel_public) == ("Public", True)  # default key
    private = rx(channel=2)
    assert (private.channel_name, private.channel_public) == ("Private", False)  # custom key
    assert rx(channel=5).channel_name == ""  # not in the device's table
    assert rx(channel=0, viaMqtt=True).via_mqtt is True and primary.via_mqtt is False
    assert rx(iface=None, channel=0).channel_name == ""  # a source that cannot ask says nothing


def test_the_allowlist_is_checked_at_run_time_not_only_at_load():
    cfg = gw_cfg(routes=[CHANNEL_ROUTE])
    bridge, aprs, _ = make_bridge(cfg)
    cfg.gateway.allowed_channels = []  # emptied after load
    assert bridge.route(mesh_post()) == []
    cfg.gateway.allowed_channels = ["Public"]
    cfg.gateway.mesh_to_aprs = False  # direction switched off
    assert bridge.route(mesh_post(mid="2")) == []
    assert aprs.sent == []


def test_an_unmapped_node_is_never_forwarded():
    bridge, aprs, _ = make_bridge()
    assert bridge.route(mesh_post(frm=OTHER)) == []
    assert aprs.sent == []


def test_a_plain_mesh_to_aprs_route_creates_no_delivery_even_if_it_gets_past_the_loader():
    """RED/GREEN for the critical DM finding: a route without an opt-in never publishes."""
    bridge, aprs, _ = make_bridge(gw_cfg(routes=[]))
    bridge._cfg.routes.append(  # bypasses the load-time check on purpose
        BridgeRoute(source="mesh", from_id=NODE, target="aprs", to_id=CALL)
    )
    assert bridge.route(mesh_post("secret", to=ME)) == []
    assert aprs.sent == [] and len(bridge.deliveries) == 0


def test_an_opted_in_direct_route_publishes_only_while_the_direction_is_on():
    cfg = gw_cfg(routes=[DM_ROUTE])
    bridge, aprs, _ = make_bridge(cfg)
    (d,) = bridge.route(mesh_post("hello", to=ME))
    assert aprs.sent[0][1] == f"{GW_MARK}{NODE}: hello"  # carries the gateway marker
    assert d.state is DeliveryState.SENT
    cfg.gateway.mesh_to_aprs = False  # the route says yes, the direction says no
    assert bridge.route(mesh_post("again", to=ME, mid="2")) == []
    assert len(aprs.sent) == 1 and len(bridge.deliveries) == 1


def test_a_broadcast_does_not_take_a_dm_route_and_a_dm_does_not_take_a_channel_route():
    bridge, aprs, _ = make_bridge(gw_cfg(routes=[DM_ROUTE, CHANNEL_ROUTE]))
    assert [d.route.channel for d in bridge.route(mesh_post("chan"))] == ["Public"]
    assert [d.route.channel for d in bridge.route(mesh_post("dm", to=ME, mid="2"))] == [""]
    assert [t for _, t, _ in aprs.sent] == [f"{GW_MARK}{NODE}: chan", f"{GW_MARK}{NODE}: dm"]


@pytest.mark.parametrize(
    "text",
    ["x" * 60, "hej å", "a{b", "a|b", "a~b", "two\nlines", "tab\there"],
    ids=["too-long", "non-ascii", "brace", "pipe", "tilde", "newline", "tab"],
)
def test_text_aprs_cannot_carry_is_a_permanently_failed_leg_with_no_request(text):
    bridge, aprs, _ = make_bridge()
    (d,) = bridge.route(mesh_post(text))
    assert d.state is DeliveryState.FAILED and d.attempts == bridge._cfg.max_attempts
    assert aprs.sent == [] and bridge.retry_failed() == []


def test_a_refused_aprs_leg_is_failed_and_not_reported_sent():
    bridge, _aprs, _ = make_bridge()
    bridge._senders["aprs"] = FakeAprsSender(fail=ConnectionError("APRSd refused"))
    (d,) = bridge.route(mesh_post())
    assert d.state is DeliveryState.FAILED and d.remote_id == ""


# ── APRS -> mesh: new, timestamped, mapped, rate limited ─────────────────────


def test_a_gateway_aprs_message_becomes_a_marked_mesh_dm_to_the_mapped_node():
    bridge, _aprs, mesh = make_bridge()
    (d,) = bridge.route(aprs_msg("hello mesh"), aprs_facts())
    assert mesh.sent == [(NODE, f"{GW_MARK}{CALL}: hello mesh")]
    assert d.origin_id == CALL and d.msg_id == "01A" and d.route.target == "mesh"


def test_an_unmapped_callsign_is_never_forwarded_to_the_mesh():
    bridge, _, mesh = make_bridge()
    assert bridge.route(aprs_msg(frm="SM0EVIL"), aprs_facts()) == []
    assert mesh.sent == []


def test_a_message_not_addressed_to_this_station_is_not_forwarded():
    bridge, _, mesh = make_bridge()
    assert bridge.route(aprs_msg(to="SM0ELSE-1"), aprs_facts()) == []
    assert bridge.route(aprs_msg(to="", mid="2"), aprs_facts()) == []
    assert mesh.sent == []


@pytest.mark.parametrize(
    "facts",
    [
        aprs_facts(live=False),
        aprs_facts(age_known=False),
        aprs_facts(age_s=601.0),
        aprs_facts(age_s=-3600.0),
        GatewayFacts(from_aprsd=True),  # nothing known: fails closed
    ],
    ids=["history", "no-timestamp", "stale", "future", "unknown"],
)
def test_the_policy_refuses_a_message_that_is_not_new_fresh_and_dated(facts):
    bridge, _, mesh = make_bridge()
    assert bridge.route(aprs_msg(), facts) == []
    assert mesh.sent == []
    assert len(bridge.route(aprs_msg(mid="ok"), aprs_facts())) == 1  # the same message, fixed


def test_the_direction_flag_is_read_at_run_time():
    cfg = gw_cfg()
    bridge, _, mesh = make_bridge(cfg)
    cfg.gateway.aprs_to_mesh = False
    assert bridge.route(aprs_msg(), aprs_facts()) == [] and mesh.sent == []


def test_aprs_to_mesh_is_rate_limited_per_route_and_the_drops_are_counted():
    now = [1000.0]
    drops: list[int] = []
    bridge, _, mesh = make_bridge(gw_cfg(gateway={"aprs_to_mesh_per_min": 3}))
    bridge.policy = GatewayPolicy(
        bridge._cfg.gateway, clock=lambda: now[0], on_rate_drop=lambda: drops.append(1)
    )
    results = [bool(bridge.route(aprs_msg(mid=f"m{i}"), aprs_facts())) for i in range(5)]
    assert results == [True, True, True, False, False]  # a burst of 3, then dropped
    assert bridge.policy.rate_dropped == 2 and len(drops) == 2 and len(mesh.sent) == 3
    now[0] += 20.0  # 3 per minute: one token every 20 s
    assert bridge.route(aprs_msg(mid="later"), aprs_facts())
    assert not bridge.route(aprs_msg(mid="too-soon"), aprs_facts())


def test_each_route_has_its_own_bucket():
    other = {"source": "aprs", "from_id": "SM0DEF", "target": "mesh", "to_id": OTHER}
    cfg = gw_cfg(routes=[APRS_TO_MESH, other], gateway={"aprs_to_mesh_per_min": 1})
    bridge, _, mesh = make_bridge(cfg)
    assert bridge.route(aprs_msg(mid="1"), aprs_facts())
    assert not bridge.route(aprs_msg(mid="2"), aprs_facts())  # that callsign used its one token
    assert bridge.route(aprs_msg(frm="SM0DEF", mid="3"), aprs_facts())  # another route is free
    assert len(mesh.sent) == 2


def test_a_message_the_other_gates_refused_costs_no_token():
    bridge, _, _mesh = make_bridge(gw_cfg(gateway={"aprs_to_mesh_per_min": 1}))
    for i in range(5):
        assert bridge.route(aprs_msg(mid=f"old{i}"), aprs_facts(age_s=9999.0)) == []
    assert bridge.policy.rate_dropped == 0
    assert bridge.route(aprs_msg(mid="real"), aprs_facts())  # the one token is still there


# ── loops, echoes and duplicates ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [f"{GW_MARK}someone: hello", f"someone: {GW_MARK}hello", "  [GW] shouting", "[gw]\ttab"],
)
def test_text_a_gateway_already_forwarded_is_never_forwarded_again(text):
    assert is_marked(text)
    bridge, aprs, mesh = make_bridge(gw_cfg(routes=[CHANNEL_ROUTE, DM_ROUTE, APRS_TO_MESH]))
    assert bridge.route(mesh_post(text)) == []  # a channel post
    assert bridge.route(mesh_post(text, to=ME, mid="2")) == []  # a direct message
    assert bridge.route(aprs_msg(text), aprs_facts()) == []
    assert aprs.sent == [] and mesh.sent == [] and len(bridge.deliveries) == 0


def test_the_marker_is_checked_on_every_forward_not_only_gateway_ones():
    """A plain mesh -> JS8Call DM whose text starts with the marker is a loop too."""
    plain = {"source": "mesh", "from_id": NODE, "target": "js8call", "to_id": "SM0JS8"}
    js8 = FakeMeshSender()
    bridge = MessageBridge(
        BridgeConfig(routes=[plain]), {"js8call": js8}, local_ids=lambda: {"mesh": {ME}}
    )
    assert bridge.route(mesh_post(f"{GW_MARK}looping", to=ME)) == []
    assert len(bridge.route(mesh_post("fine", to=ME, mid="2"))) == 1


def test_our_own_forward_coming_back_is_dropped_by_the_echo_check_alone():
    """The returned text has no marker, so only the echo memory can recognise it."""
    plain = {"source": "mesh", "from_id": NODE, "target": "js8call", "to_id": "SM0JS8"}
    back = {"source": "js8call", "from_id": "SM0JS8", "target": "mesh", "to_id": NODE}
    js8, mesh = FakeMeshSender(), FakeMeshSender()
    bridge = MessageBridge(
        BridgeConfig(routes=[plain, back]),
        {"js8call": js8, "mesh": mesh},
        local_ids=lambda: {"mesh": {ME}, "js8call": {"SM0LOC"}},
    )
    reply = TextMessage(
        from_id="SM0JS8", to_id="SM0LOC", text=f"{NODE}: ping", source_type="js8call", msg_id="r"
    )
    assert len(bridge.route(reply)) == 1  # control: without our forward it would be relayed
    bridge._seen.clear()
    bridge.route(mesh_post("ping", to=ME))
    assert js8.sent[-1] == ("SM0JS8", f"{NODE}: ping") and not is_marked(js8.sent[-1][1])
    reply.msg_id = "r2"
    assert bridge.route(reply) == []  # dropped by _is_echo: not marked, new id, same text


def test_the_same_message_id_with_other_text_is_forwarded_once():
    bridge, aprs, _ = make_bridge()
    bridge.route(mesh_post("first", mid="same"))
    bridge.route(mesh_post("second", mid="same"))  # the same id: a duplicate delivery
    assert [t for _, t, _ in aprs.sent] == [f"{GW_MARK}{NODE}: first"]


def test_different_message_ids_with_the_same_text_are_both_forwarded():
    bridge, aprs, _ = make_bridge()
    bridge.route(mesh_post("73", mid="1"))
    bridge.route(mesh_post("73", mid="2"))
    assert len(aprs.sent) == 2


def test_a_ping_pong_between_two_forwards_ends_after_the_first_hop():
    bridge, aprs, mesh = make_bridge()
    bridge.route(mesh_post("start"))
    # APRS returns the marked text; were it forwarded to the mesh, the mesh would return it again
    bridge.route(aprs_msg(aprs.sent[0][1], mid="r1"), aprs_facts())
    bridge.route(mesh_post(f"{GW_MARK}{NODE}: x", mid="r2"))
    assert len(aprs.sent) == 1 and mesh.sent == []


# ── per-leg delivery state ───────────────────────────────────────────────────


def test_a_mesh_leg_accepted_is_sent_and_never_acked_by_anything_aprs_says():
    bridge, _, _ = make_bridge()
    (d,) = bridge.route(aprs_msg(), aprs_facts())
    assert d.state is DeliveryState.SENT and d.remote_id == ""
    for state in (DeliveryState.ACKED, DeliveryState.FAILED):  # APRSd's ids are for APRS messages
        assert bridge.settle_remote("aprs", "01A", state) is False
        assert bridge.settle_remote("mesh", "01A", state) is False
        assert bridge.settle_remote("aprs", "", state) is False
    assert d.state is DeliveryState.SENT


def test_an_aprs_leg_is_settled_only_by_aprsds_own_ack_for_that_message():
    bridge, _aprs, _ = make_bridge()
    (d,) = bridge.route(mesh_post())
    assert d.state is DeliveryState.SENT  # the mesh accepted nothing here: this is the APRS leg
    assert bridge.settle_remote("aprs", "some-other-message", DeliveryState.ACKED) is False
    assert d.state is DeliveryState.SENT
    assert bridge.settle_remote("aprs", d.remote_id, DeliveryState.ACKED) is True
    assert d.state is DeliveryState.ACKED


def test_a_failed_mesh_leg_does_not_touch_the_aprs_leg():
    bridge, aprs, mesh = make_bridge()
    (a,) = bridge.route(mesh_post("x"))
    mesh.send_message = lambda *_: (_ for _ in ()).throw(ConnectionError("mesh link down"))
    (b,) = bridge.route(aprs_msg(), aprs_facts())
    assert a.state is DeliveryState.SENT and b.state is DeliveryState.FAILED
    assert len(aprs.sent) == 1


def test_a_drop_is_a_failed_never_retried_delivery_for_each_matching_route():
    bridge, _aprs, _mesh = make_bridge(gw_cfg(routes=[CHANNEL_ROUTE, DM_ROUTE]))
    ds = bridge.record_drop(mesh_post("lost"), "bridge queue full")
    assert len(ds) == 2 and all(isinstance(d, Delivery) for d in ds)
    assert {d.state for d in ds} == {DeliveryState.FAILED}
    assert all(d.error == "bridge queue full" and d.body == "" for d in ds)
    assert bridge.retry_failed() == [] and len(bridge.deliveries) == 2
    assert bridge.record_drop(mesh_post(frm=OTHER), "x") == []  # no route names this sender


# ── the runtime: facts, worker, isolation ────────────────────────────────────


class Rec(Listener):
    def __init__(self) -> None:
        self.shown: list[str] = []
        self.drops: list[tuple[int, int]] = []
        self.deliveries: list[tuple[str, str]] = []

    def on_text(self, m):
        self.shown.append(m.text)

    def on_bridge_dropped(self, queue_dropped, rate_dropped):
        self.drops.append((queue_dropped, rate_dropped))

    def on_delivery(self, d):
        self.deliveries.append((d.state.value, d.error))


def _runtime(aprsd: FakeAprsd, tmp_path, **gateway) -> tuple:
    (tmp_path / "token").write_bytes((TOKEN + "\n").encode())
    cfg = Config(
        aprsd={"inbound": True, "token_file": str(tmp_path / "token"), "url": aprsd.url},
        bridge={"routes": [APRS_TO_MESH], "gateway": {"aprs_to_mesh": True, **gateway}},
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


def _sentinel(aprsd, mesh, n: int = 99) -> None:
    """Push one good message and wait for it. The worker is FIFO, so everything pushed before it
    has been decided by the time it is forwarded."""
    aprsd.push(frame(n, "message.created", _fwd(n, "SENTINEL")))
    wait_for(lambda: any("SENTINEL" in t for _, t in mesh.sent), what="the sentinel")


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


def test_history_found_by_the_first_listing_is_shown_but_never_forwarded(aprsd, tmp_path):
    aprsd.messages = [_fwd(1, "old")]
    rt, mesh = _runtime(aprsd, tmp_path)
    rt._local_ids["aprs"] = {STATION}  # so only the history rule can stop it
    rec = Rec()
    rt.add_listener(rec)
    try:
        _await_live(aprsd, rt)
        _sentinel(aprsd, mesh)
    finally:
        rt.stop()
    assert rec.shown[0] == "old" and [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: SENTINEL"]


def test_while_polling_a_new_fresh_message_is_forwarded_and_history_is_not(aprsd, tmp_path):
    aprsd.info = {**aprsd.info, "capabilities": ["messages"]}  # no event stream: polling
    aprsd.messages = [_fwd(1, "history")]
    rt, mesh = _runtime(aprsd, tmp_path)
    rt._local_ids["aprs"] = {STATION}
    try:
        rt.start()
        wait_for(lambda: rt.aprsd_inbound.status.state == "polling")
        wait_for(lambda: aprsd.paths().count("/v1/messages") >= 2, what="a second list")
        aprsd.messages = [_fwd(2, "listed later"), _fwd(1, "history")]
        wait_for(lambda: mesh.sent, what="the re-listed fresh message")
        wait_for(lambda: aprsd.paths().count("/v1/messages") >= 6, what="more polls")
    finally:
        rt.stop()
    assert [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: listed later"]  # once, not history


def test_a_stale_or_future_message_is_not_forwarded(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path, max_age_s=60)
    old = (datetime.now(UTC) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2, "stale", created=old)))
        aprsd.push(frame(3, "message.created", _fwd(3, "future", created=future)))
        _sentinel(aprsd, mesh)
    finally:
        rt.stop()
    assert [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: SENTINEL"]


def test_a_message_with_a_missing_or_garbage_created_is_shown_but_never_forwarded(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path)
    rec = Rec()
    rt.add_listener(rec)
    missing = _fwd(2, "no created")
    del missing["created"]
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", missing))
        aprsd.push(frame(3, "message.created", _fwd(3, "garbage created", created="garbage")))
        aprsd.push(frame(4, "message.created", _fwd(4, "no zone", created="2026-12-20T10:00:00")))
        _sentinel(aprsd, mesh)
    finally:
        rt.stop()
    assert {"no created", "garbage created", "no zone"} <= set(rec.shown)  # shown ...
    assert [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: SENTINEL"]  # ... never forwarded


def test_with_the_direction_off_a_live_message_is_shown_but_not_forwarded(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path)
    rec = Rec()
    rt.add_listener(rec)
    rt.cfg.bridge.gateway.aprs_to_mesh = False  # switched off after load: read at run time
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2, "visible only")))
        wait_for(lambda: rec.shown == ["visible only"])
        rt.cfg.bridge.gateway.aprs_to_mesh = True
        _sentinel(aprsd, mesh)
    finally:
        rt.stop()
    assert [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: SENTINEL"]


def test_unmapped_peers_and_marked_loops_are_not_forwarded(aprsd, tmp_path):
    rt, mesh = _runtime(aprsd, tmp_path)
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2, "stranger", peer="SM0EVIL")))
        aprsd.push(frame(3, "message.created", _fwd(3, f"{GW_MARK}{NODE}: back again")))
        _sentinel(aprsd, mesh)
    finally:
        rt.stop()
    assert [t for _, t in mesh.sent] == [f"{GW_MARK}{CALL}: SENTINEL"]


def test_an_unknown_station_callsign_fails_closed(aprsd, tmp_path):
    aprsd.info = {**aprsd.info, "callsign": ""}
    rt, mesh = _runtime(aprsd, tmp_path)
    decided: list[object] = []
    real = rt.bridge.route
    rt.bridge.route = lambda m, facts=None: decided.append(m.msg_id) or real(m, facts)
    try:
        _await_live(aprsd, rt)
        aprsd.push(frame(2, "message.created", _fwd(2)))
        wait_for(lambda: decided, what="the worker to decide")  # it ran, and refused:
    finally:
        rt.stop()
    assert mesh.sent == [] and len(rt.bridge.deliveries) == 0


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
            "routes": [CHANNEL_ROUTE, APRS_TO_MESH],
            "gateway": {"aprs_to_mesh": True, "mesh_to_aprs": True, "allowed_channels": ["Public"]},
        },
    )
    rt = Runtime(cfg)
    rt.bridge._senders["aprs"] = FakeAprsSender()
    rt.bridge._senders["mesh"] = FakeMeshSender()
    rt._local_ids["mesh"] = {ME}
    rt._local_ids["aprs"] = {STATION}
    return rt


def _aprs_in(text: str, mid: str) -> TextMessage:
    return TextMessage(
        from_id=CALL,
        to_id=STATION,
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
        assert aprs.sent == []  # the worker is stuck on the mesh send, as designed
    finally:
        mesh.gate.set()
        wait_for(lambda: aprs.sent, what="the queued post once the worker is free")
        rt.stop()
    assert mesh.sent == [(NODE, f"{GW_MARK}{CALL}: blocked")]


def test_the_worker_survives_a_failing_message_and_stops_with_the_runtime(aprsd, tmp_path):
    rt = _two_way_runtime(aprsd, tmp_path)
    mesh = rt.bridge._senders["mesh"]
    calls = {"n": 0}
    real = rt.bridge.route

    def flaky(m, facts=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bridge bug")
        return real(m, facts)

    rt.bridge.route = flaky
    rt.start()
    try:
        rt._on_aprsd_message(_aprs_in("m1", "M1"), True)
        rt._on_aprsd_message(_aprs_in("m2", "M2"), True)
        wait_for(lambda: mesh.sent, what="the second message after the first one crashed")
    finally:
        rt.stop()
    assert calls["n"] == 2 and mesh.sent == [(NODE, f"{GW_MARK}{CALL}: m2")]
    assert not any(t.name == "bridge" and t.is_alive() for t in rt._threads)


def test_a_full_queue_records_failed_deliveries_and_shows_the_drop(aprsd, tmp_path):
    rt, _mesh = _runtime(aprsd, tmp_path)  # worker not started: nothing drains
    rec = Rec()
    rt.add_listener(rec)
    m = aprs_msg()
    t0 = time.monotonic()
    for _ in range(300):
        rt._enqueue(m, aprs_facts())
    assert time.monotonic() - t0 < 1.0 and rt.bridge_dropped == 100
    dropped = [d for d in rt.bridge.deliveries if d.error == "bridge queue full"]
    assert len(dropped) == 100 and all(d.state is DeliveryState.FAILED for d in dropped)
    assert rt.bridge.retry_failed() == []  # a dropped message is not retried
    assert rec.drops[-1] == (100, 0) and ("failed", "bridge queue full") in rec.deliveries


def test_traffic_no_route_names_never_enters_the_queue(aprsd, tmp_path):
    rt, _mesh = _runtime(aprsd, tmp_path)
    for i in range(300):
        rt._enqueue(aprs_msg(frm="SM0EVIL", mid=str(i)), aprs_facts())
    assert rt._bridge_q.empty() and rt.bridge_dropped == 0


def test_rate_limit_drops_are_shown_to_the_views(aprsd, tmp_path):
    rt = _two_way_runtime(aprsd, tmp_path)
    rec = Rec()
    rt.add_listener(rec)
    rt.cfg.bridge.gateway.aprs_to_mesh_per_min = 1
    rt.start()
    try:
        for i in range(3):
            rt._on_aprsd_message(_aprs_in(f"burst{i}", f"R{i}"), True)
        wait_for(lambda: rec.drops and rec.drops[-1][1] == 2, what="the rate drops")
    finally:
        rt.stop()
    assert rt.bridge.policy.rate_dropped == 2


def test_the_sinks_panel_shows_what_the_bridge_dropped():
    from meshtop.tui import SinksPanel

    out: list = []
    fake = SimpleNamespace(update=out.append)
    SinksPanel.render_data(fake, True, "serial", "", None, None, None, None, 0, False)
    assert "dropped" not in out[-1].plain
    SinksPanel.render_data(
        fake, True, "serial", "", None, None, None, None, 0, False, bridge_dropped=(4, 3)
    )
    assert "7 dropped" in out[-1].plain and "queue full 4" in out[-1].plain
    assert "rate limit 3" in out[-1].plain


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


def test_mesh_text_reaches_aprs_through_the_worker_only_for_the_public_named_broadcast(
    aprsd, tmp_path
):
    rt = _two_way_runtime(aprsd, tmp_path)
    aprs = rt.bridge._senders["aprs"]
    rt.start()
    try:
        rt._on_text(mesh_post("private", to=ME, mid="1"))  # a DM to this station
        rt._on_text(mesh_post("wrong name", name="Other", mid="2"))
        rt._on_text(mesh_post("custom key", public=False, mid="3"))
        rt._on_text(mesh_post("via mqtt", mqtt=True, mid="4"))
        rt._on_text(mesh_post("not mapped", frm=OTHER, mid="5"))
        rt._on_text(mesh_post("public", mid="6"))
        wait_for(lambda: aprs.sent, what="the one allowed forward")
    finally:
        rt.stop()
    assert [(d, t) for d, t, _ in aprs.sent] == [(CALL, f"{GW_MARK}{NODE}: public")]
