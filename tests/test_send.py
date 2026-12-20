"""Runtime-owned mesh send: validation, delivery tracking, expiry, no hidden connections."""

import threading
import time
from types import SimpleNamespace

import pytest

from meshtop.config import Config
from meshtop.runtime import MeshSendError, Runtime
from meshtop.state import MeshState
from tests.mesh_fakes import LOCAL, OTHER, Factory

LOCAL_NUM = 0xAAAAAAAA
OTHER_NUM = 0xBBBBBBBB


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.0)


def _cfg() -> Config:
    return Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server={"enabled": False},
        gpsd={"enabled": False},
    )


@pytest.fixture
def rt():
    factory = Factory()
    runtime = Runtime(_cfg(), source_factory=factory)
    runtime.sinks = []
    runtime.factory = factory
    assert runtime.connect() is None
    runtime.iface_ = factory.last._iface
    yield runtime
    runtime.stop()


def _state(rt, rec) -> str:
    return rt.mesh.message(rec.id).state


# ── validation and refusal ───────────────────────────────────────────────────


def test_no_live_link_refuses_and_opens_no_connection(monkeypatch):
    rt = Runtime(_cfg(), source_factory=Factory())  # never connected
    opened = []
    monkeypatch.setattr("meshtop.mesh_sender._fallback_iface", lambda *a: opened.append(a))
    with pytest.raises(MeshSendError) as err:
        rt.send_mesh_text(OTHER, "hi")
    assert err.value.code == "transport_unavailable" and opened == []
    assert rt.mesh.messages() == []  # nothing was recorded as sent


@pytest.mark.parametrize(
    "dest",
    [
        "^all",
        "!ffffffff",
        LOCAL,
        "Bob",
        "!bbbbbbb",
        "meshtastic:!bbbbbbbb",
        "",
        "!bbbbbbbb\n",
        "!bbbbbbbb ",
        "!bbbbbbbbb",
    ],
)
def test_only_one_explicit_node_is_a_valid_destination(rt, dest):
    with pytest.raises(MeshSendError) as err:
        rt.send_mesh_text(dest, "hi")
    assert err.value.code == "invalid_destination"
    assert rt.iface_.sent == []


@pytest.mark.parametrize("ch", [-1, 8])
def test_channel_index_is_bounded(rt, ch):
    with pytest.raises(MeshSendError) as err:
        rt.send_mesh_text(OTHER, "hi", ch)
    assert err.value.code == "invalid_channel"


@pytest.mark.parametrize("text", ["", "x" * 201, "\u00e5" * 101, "\x00\x01"])
def test_text_is_bounded_and_controls_are_stripped(rt, text):
    with pytest.raises(MeshSendError) as err:
        rt.send_mesh_text(OTHER, text)
    assert err.value.code == "invalid_text" and rt.iface_.sent == []


def test_control_characters_are_stripped_from_what_is_sent(rt):
    rt.send_mesh_text(OTHER, "a\x1b[0mb\x07")
    assert rt.iface_.sent[0].data == b"a[0mb"


def test_the_operator_may_broadcast_when_the_caller_says_so(rt):
    rec = rt.send_mesh_text("^all", "hello all", allow_broadcast=True)
    assert rt.iface_.sent[0].dest == "^all" and rec.peer == "^all"


# ── sending ──────────────────────────────────────────────────────────────────


def test_a_send_asks_for_an_ack_and_is_recorded_as_queued(rt):
    rec = rt.send_mesh_text(OTHER, "hello", 2)
    (sent,) = rt.iface_.sent
    assert sent.dest == OTHER and sent.data == b"hello" and sent.channelIndex == 2
    assert sent.wantAck is True and sent.onResponseAckPermitted is True
    assert rec.state == "queued_to_radio" and rec.direction == "out"
    assert rec.native_id == str(sent.id) and rec.channel_index == 2
    assert [m.id for m in rt.mesh.messages(direction="out")] == [rec.id]
    assert rt.mesh.messages(state="queued_to_radio")[0].id == rec.id


def test_an_explicit_ack_from_the_destination_is_acked(rt):
    rec = rt.send_mesh_text(OTHER, "hi")
    assert rt.iface_.respond(rt.iface_.sent[0].id, frm=OTHER_NUM)
    assert _state(rt, rec) == "acked"


def test_an_implicit_ack_from_our_own_node_is_only_relayed(rt):
    rec = rt.send_mesh_text(OTHER, "hi")
    rt.iface_.respond(rt.iface_.sent[0].id, frm=LOCAL_NUM)
    assert _state(rt, rec) == "relayed"


def test_a_nak_is_failed_with_its_reason(rt):
    rec = rt.send_mesh_text(OTHER, "hi")
    rt.iface_.respond(rt.iface_.sent[0].id, frm=OTHER_NUM, reason="MAX_RETRANSMIT")
    got = rt.mesh.message(rec.id)
    assert got.state == "failed" and got.detail == "MAX_RETRANSMIT"


def test_an_ack_from_neither_the_destination_nor_us_is_not_delivery(rt):
    rec = rt.send_mesh_text(OTHER, "hi")
    rt.iface_.respond(rt.iface_.sent[0].id, frm=0xCCCCCCCC)
    assert _state(rt, rec) == "relayed"


def test_the_destinations_ack_still_counts_after_an_implicit_one(rt):
    rec = rt.send_mesh_text(OTHER, "hi")
    packet_id = rt.iface_.sent[0].id
    rt.iface_.respond(packet_id, frm=LOCAL_NUM)  # the library drops its handler here...
    assert _state(rt, rec) == "relayed"
    rt.iface_.respond(packet_id, frm=OTHER_NUM)  # ...so we must have asked it to keep listening
    assert _state(rt, rec) == "acked"


def test_a_response_that_beats_the_record_is_buffered_and_applied(rt):
    from meshtop.runtime import _Pending

    pending = _Pending(OTHER)
    ack = {"from": OTHER_NUM, "decoded": {"portnum": "ROUTING_APP", "routing": {}}}
    rt._on_mesh_response(pending, ack)  # arrives before any record exists
    rec = rt.mesh.add_outbound(dest=OTHER, text="x", channel_index=0, state="queued_to_radio")
    for early in pending.attach(rec.id):
        rt._apply_response(pending, early)
    assert _state(rt, rec) == "acked"


def test_uppercase_node_ids_are_normalised(rt):
    rec = rt.send_mesh_text("!BBBBBBBB", "hi")
    assert rec.peer == OTHER and rt.iface_.sent[0].dest == OTHER


def test_a_broadcast_does_not_ask_for_an_ack_and_a_relayed_one_never_expires(rt):
    rec = rt.send_mesh_text("^all", "hello", allow_broadcast=True, ack_timeout=0.1)
    assert rt.iface_.sent[0].wantAck is False
    rt.iface_.respond(rt.iface_.sent[0].id, frm=LOCAL_NUM)
    time.sleep(0.3)
    assert _state(rt, rec) == "relayed"


def test_a_finished_message_drops_its_timer(rt):
    rec = rt.send_mesh_text(OTHER, "hi", ack_timeout=60)
    assert rec.id in rt._ack_timers
    rt.iface_.respond(rt.iface_.sent[0].id, frm=OTHER_NUM)
    assert rt._ack_timers == {}


def test_a_library_exit_is_a_failed_send_not_a_dead_thread(rt):
    rt.iface_.fail_with = SystemExit(1)
    with pytest.raises(MeshSendError) as err:
        rt.send_mesh_text(OTHER, "hi")
    assert err.value.code == "transmit_failed" and err.value.record.state == "failed"


def test_a_data_reply_is_not_an_acknowledgement(rt):
    rec = rt.send_mesh_text(OTHER, "hi")
    cb, _ = rt.iface_._handlers[rt.iface_.sent[0].id]
    cb({"from": OTHER_NUM, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "pong"}})
    assert _state(rt, rec) == "queued_to_radio"


def test_a_failing_interface_records_a_failed_message_and_raises(rt):
    rt.iface_.fail_with = OSError("device gone")
    with pytest.raises(MeshSendError) as err:
        rt.send_mesh_text(OTHER, "hi")
    assert err.value.code == "transmit_failed" and err.value.record.state == "failed"
    assert rt.mesh.message(err.value.record.id).detail == "OSError"


# ── expiry and state ordering ────────────────────────────────────────────────


def _wait_for(rt, rec, state, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _state(rt, rec) == state:
            return True
        time.sleep(0.02)
    return False


def test_no_answer_expires_and_a_relayed_message_expires_too(rt):
    first = rt.send_mesh_text(OTHER, "a", ack_timeout=0.1)
    second = rt.send_mesh_text(OTHER, "b", ack_timeout=0.1)
    rt.iface_.respond(rt.iface_.sent[1].id, frm=LOCAL_NUM)
    assert _wait_for(rt, first, "expired") and _wait_for(rt, second, "expired")


def test_an_acked_message_never_expires(rt):
    rec = rt.send_mesh_text(OTHER, "a", ack_timeout=0.1)
    rt.iface_.respond(rt.iface_.sent[0].id, frm=OTHER_NUM)
    time.sleep(0.3)
    assert _state(rt, rec) == "acked"


def test_delivery_state_only_moves_forward():
    st = MeshState()
    rec = st.add_outbound(dest=OTHER, text="x", channel_index=0, state="queued_to_radio")
    assert st.set_message_state(rec.id, "relayed")
    assert st.set_message_state(rec.id, "acked")
    assert not st.set_message_state(rec.id, "relayed")
    assert not st.set_message_state(rec.id, "expired")
    assert not st.set_message_state(rec.id, "failed")
    assert st.message(rec.id).state == "acked"


def test_inbound_messages_have_no_delivery_state_to_change():
    from meshtop.sources.meshtastic import TextMessage

    st = MeshState()
    st.on_text(TextMessage(from_id=OTHER, text="hi", msg_id="1"))
    assert not st.set_message_state(st.messages()[0].id, "acked")


def test_send_and_update_are_published_as_events(rt):
    before = rt.mesh.events.latest_id
    rec = rt.send_mesh_text(OTHER, "hi")
    rt.iface_.respond(rt.iface_.sent[0].id, frm=OTHER_NUM)
    evs = rt.mesh.events.replay(before)
    assert [(e.type, e.data["message_id"]) for e in evs] == [
        ("message.created", rec.id),
        ("message.updated", rec.id),
    ]


def test_stopping_cancels_pending_ack_timers():
    factory = Factory()
    runtime = Runtime(_cfg(), source_factory=factory)
    runtime.sinks = []
    assert runtime.connect() is None
    runtime.send_mesh_text(OTHER, "hi", ack_timeout=60)
    runtime.stop()
    assert not [t for t in threading.enumerate() if isinstance(t, threading.Timer) and t.is_alive()]


def test_concurrent_sends_each_get_their_own_record(rt):
    recs = []

    def work(i):
        recs.append(rt.send_mesh_text(OTHER, f"m{i}", ack_timeout=60))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join(5) for t in threads]
    assert len({r.id for r in recs}) == 8 and len(rt.iface_.sent) == 8
    assert len({s.id for s in rt.iface_.sent}) == 8


# ── TUI parity ───────────────────────────────────────────────────────────────


def _tui_app(**over):
    calls, notes = [], []
    app = SimpleNamespace(
        _resolve_node=lambda d: d,
        _last_msg_dest="",
        _get_iface=lambda: object(),
        _send_mesh=lambda *a, **k: calls.append((a, k)),
        _cfg=SimpleNamespace(source=SimpleNamespace(lora=None)),
        _serial_port="",
        query_one=lambda *a: SimpleNamespace(write=lambda s: None),
        notify=lambda *a, **k: notes.append(a),
        call_from_thread=lambda fn, *a: fn(*a),
    )
    app.__dict__.update(over)
    return app, calls, notes


def _run_cmd_msg(app, args):
    from meshtop.tui import MeshtopApp

    before = threading.active_count()
    MeshtopApp._cmd_msg(app, args)
    end = time.monotonic() + 3
    while threading.active_count() > before and time.monotonic() < end:
        time.sleep(0.01)


def test_tui_msg_goes_through_the_runtime_on_a_live_link():
    app, calls, _ = _tui_app()
    _run_cmd_msg(app, ["#3", OTHER, "hi", "there"])
    assert calls == [((OTHER, "hi there", 3), {"allow_broadcast": True})]


def test_tui_msg_reports_a_refused_send():
    def refuse(*a, **k):
        raise MeshSendError("transport_unavailable", "the mesh link is down")

    app, _, notes = _tui_app(_send_mesh=refuse)
    _run_cmd_msg(app, [OTHER, "hi"])
    assert notes and "the mesh link is down" in notes[0][0]
