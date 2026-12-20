"""Bridge routing: explicit routes, direct-only, validated addresses, delivery state.

Only fake adapters are used — nothing here can transmit on RF.
"""

import pytest
from pydantic import ValidationError

from meshtop.bridge import GW_MARK, DeliveryState, MessageBridge
from meshtop.config import BridgeConfig, BridgeRoute
from meshtop.sources.meshtastic import TextMessage

NODE_A = "!a1b2c3d4"
NODE_ME = "!0000beef"
LOCAL = {"mesh": {NODE_ME}, "aprs": {"N0BCK-7"}, "js8call": {"N0BCK"}}


class _FakeSender:
    def __init__(self, fail: bool = False):
        self.sent: list[tuple[str, str]] = []
        self.fail = fail

    def send_message(self, dest: str, text: str) -> None:
        if self.fail:
            raise ConnectionError("TNC not connected")
        self.sent.append((dest, text))


def _route(source="mesh", target="aprs", from_id=NODE_A, to_id="SM0ABC-9") -> dict:
    route = {"source": source, "target": target, "from_id": from_id, "to_id": to_id}
    if (source, target) == ("mesh", "aprs"):  # publishes on APRS: the route has to say so
        route["publish_direct_messages"] = True
    return route


def _bridge(routes, senders=None, **kw) -> tuple[MessageBridge, dict]:
    senders = senders if senders is not None else {"mesh": _FakeSender(), "aprs": _FakeSender()}
    kw.setdefault("gateway", {"mesh_to_aprs": True})
    cfg = BridgeConfig(routes=routes, **kw)
    return MessageBridge(cfg, senders, local_ids=lambda: LOCAL), senders


def _mesh(text="hello", frm=NODE_A, to=NODE_ME, msg_id="") -> TextMessage:
    return TextMessage(from_id=frm, to_id=to, text=text, source_type="mesh", msg_id=msg_id)


def _aprs(text="hi", frm="SM0ABC-9", to="N0BCK-7", msg_id="") -> TextMessage:
    return TextMessage(from_id=frm, to_id=to, text=text, source_type="aprs", msg_id=msg_id)


# ── opt-in / addressing ──────────────────────────────────────────────────────


def test_no_routes_means_no_forwarding():
    bridge, s = _bridge([])
    assert bridge.route(_mesh()) == []
    assert s["aprs"].sent == []


def test_forwards_to_route_destination_not_sender():
    bridge, s = _bridge([_route()])
    [d] = bridge.route(_mesh("ping"))
    assert d.state is DeliveryState.SENT
    # dest is route.to_id; a route that publishes on APRS carries the gateway loop marker
    assert s["aprs"].sent == [("SM0ABC-9", f"{GW_MARK}{NODE_A}: ping")]


def test_unmapped_sender_not_forwarded():
    bridge, s = _bridge([_route()])
    bridge.route(_mesh(frm="!deadbeef"))
    assert s["aprs"].sent == []


def test_broadcast_and_other_station_traffic_never_forwarded():
    bridge, s = _bridge([_route()])
    bridge.route(_mesh(to="broadcast"))
    bridge.route(_mesh(to="!12345678"))  # direct, but to someone else
    assert s["aprs"].sent == []


def test_aprs_message_for_other_station_not_forwarded():
    bridge, s = _bridge([_route("aprs", "mesh", "SM0ABC-9", NODE_A)])
    bridge.route(_aprs(to="W1AW"))
    bridge.route(_aprs(to="N0BCK-7"))
    assert s["mesh"].sent == [(NODE_A, "SM0ABC-9: hi")]


def test_unknown_local_identity_fails_closed():
    cfg = BridgeConfig(routes=[_route()], gateway={"mesh_to_aprs": True})
    s = {"aprs": _FakeSender()}
    bridge = MessageBridge(cfg, s, local_ids=lambda: {"mesh": set()})
    bridge.route(_mesh())
    assert s["aprs"].sent == []


def test_js8_group_destination_never_matches():
    bridge, s = _bridge([_route("js8call", "mesh", "SM0ABC", NODE_A)], {"mesh": _FakeSender()})
    bridge.route(TextMessage("SM0ABC", "@ALLCALL", "cq", source_type="js8call"))
    assert s["mesh"].sent == []


# ── route validation ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        _route(to_id="broadcast"),
        _route(to_id="@ALLCALL"),
        _route(to_id="not a call"),
        _route(target="mesh", to_id="SM0ABC"),  # callsign is not a mesh id
        _route(from_id="SM0ABC"),  # callsign is not a mesh id
        _route(target="mesh", to_id="!xyz"),
        _route(source="aprs", target="aprs", from_id="SM0ABC", to_id="SM0DEF"),
    ],
)
def test_invalid_routes_rejected(bad):
    with pytest.raises(ValidationError):
        BridgeRoute(**bad)


def test_route_addresses_normalised():
    r = BridgeRoute(**_route(from_id="!A1B2C3D4", to_id="sm0abc-9"))
    assert (r.from_id, r.to_id) == (NODE_A, "SM0ABC-9")


# ── identity, dedup, loops ───────────────────────────────────────────────────


def test_distinct_messages_sharing_a_prefix_both_forwarded():
    bridge, s = _bridge([_route()])
    prefix = "x" * 40
    bridge.route(_mesh(prefix + "one"))
    bridge.route(_mesh(prefix + "two"))
    assert len(s["aprs"].sent) == 2


def test_same_message_id_deduped_even_if_text_differs():
    bridge, s = _bridge([_route()])
    bridge.route(_mesh("first", msg_id="77"))
    bridge.route(_mesh("first (retransmit)", msg_id="77"))
    assert len(s["aprs"].sent) == 1


def test_same_text_without_id_deduped_in_window():
    bridge, s = _bridge([_route()])
    bridge.route(_mesh("dup"))
    bridge.route(_mesh("dup"))
    assert len(s["aprs"].sent) == 1


def test_loop_between_transports_is_stopped():
    routes = [_route(), _route("aprs", "mesh", "SM0ABC-9", NODE_A)]
    bridge, s = _bridge(routes)
    [d] = bridge.route(_mesh("hello"))
    # the relayed text comes back over the other transport, from the mapped sender
    echoed = _aprs(text=d.body, frm="SM0ABC-9")
    assert bridge.route(echoed) == []
    assert s["mesh"].sent == []


# ── delivery state ───────────────────────────────────────────────────────────


def test_failure_is_reported_not_swallowed():
    bridge, _ = _bridge([_route()], {"aprs": _FakeSender(fail=True)})
    [d] = bridge.route(_mesh())
    assert d.state is DeliveryState.FAILED
    assert "not connected" in d.error


def test_missing_adapter_is_a_failure():
    bridge, _ = _bridge([_route()], {})
    [d] = bridge.route(_mesh())
    assert d.state is DeliveryState.FAILED


def test_retry_after_reconnect_then_ack():
    seen = []
    sender = _FakeSender(fail=True)
    cfg = BridgeConfig(routes=[_route()], gateway={"mesh_to_aprs": True})
    bridge = MessageBridge(
        cfg, {"aprs": sender}, lambda: LOCAL, on_delivery=lambda d: seen.append(d.state)
    )
    [d] = bridge.route(_mesh())
    assert d.state is DeliveryState.FAILED and d.attempts == 1
    sender.fail = False
    bridge.retry_failed()
    assert d.state is DeliveryState.SENT and d.attempts == 2
    assert bridge.mark_acked(d.id) and d.state is DeliveryState.ACKED
    assert seen == [
        DeliveryState.QUEUED,
        DeliveryState.FAILED,
        DeliveryState.SENT,
        DeliveryState.ACKED,
    ]


def test_retries_are_bounded():
    bridge, _ = _bridge([_route()], {"aprs": _FakeSender(fail=True)}, max_attempts=2)
    [d] = bridge.route(_mesh())
    for _ in range(5):
        bridge.retry_failed()
    assert d.attempts == 2 and d.state is DeliveryState.FAILED


def test_oversize_aprs_message_fails_explicitly():
    bridge, s = _bridge([_route()])
    [d] = bridge.route(_mesh("x" * 100))
    assert d.state is DeliveryState.FAILED and "too long" in d.error
    assert s["aprs"].sent == []


def test_broken_adapter_does_not_raise():
    class _Broken:
        def send_message(self, dest, text):
            raise RuntimeError("boom")

    bridge, _ = _bridge([_route()], {"aprs": _Broken()})
    [d] = bridge.route(_mesh())
    assert d.state is DeliveryState.FAILED


# ── adapters and config ──────────────────────────────────────────────────────


def test_disconnected_adapters_raise_instead_of_pretending():
    from meshtop.config import Js8CallSourceConfig, TncSourceConfig
    from meshtop.sources.aprs_tnc import AprsTncSource
    from meshtop.sources.js8call import Js8CallSource

    with pytest.raises(ConnectionError):
        AprsTncSource(TncSourceConfig()).send_message("SM0ABC", "hi")
    with pytest.raises(ConnectionError):
        Js8CallSource(Js8CallSourceConfig()).send_message("SM0ABC", "hi")


def test_js8_band_activity_is_not_addressed_to_us():
    from meshtop.config import Js8CallSourceConfig
    from meshtop.sources.js8call import Js8CallSource

    got: list[TextMessage] = []
    src = Js8CallSource(Js8CallSourceConfig(callsign="N0BCK"), on_text=got.append)
    src._handle_rx({"FROM": "SM0ABC", "TEXT": "overheard"}, directed=False)
    src._handle_rx({"FROM": "SM0ABC", "TEXT": "for us"}, directed=True)
    assert [(m.to_id, m.text) for m in got] == [("", "overheard"), ("N0BCK", "for us")]


def test_routes_survive_config_roundtrip(tmp_path):
    from meshtop.config import Config, load_config, save_config

    cfg = Config(bridge=BridgeConfig(routes=[_route(target="js8call")]))
    path = tmp_path / "c.toml"
    save_config(cfg, path)
    assert load_config(path).bridge.routes == cfg.bridge.routes


def test_legacy_flags_load_but_enable_nothing(tmp_path):
    from meshtop.config import load_config

    path = tmp_path / "c.toml"
    path.write_text("[bridge]\nmesh_to_aprs = true\n", encoding="utf-8")
    assert load_config(path).bridge.routes == []
