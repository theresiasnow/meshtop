"""MeshState: the runtime-held, UI-independent view of the mesh."""

import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta

from meshtop.config import Config
from meshtop.position import Position
from meshtop.runtime import ConnectionState, Listener, Runtime
from meshtop.sources.meshtastic import DeviceMetrics, NodeInfo, TextMessage
from meshtop.state import EventLog, MeshState
from tests.mesh_fakes import LOCAL, OTHER, Factory


def _pos(node_id, source="mesh", lat=59.0, age_s=0):
    return Position(
        lat=lat,
        lon=18.0,
        fix=True,
        node_id=node_id,
        source=source,
        timestamp=datetime.now(UTC) - timedelta(seconds=age_s),
    )


def _cfg() -> Config:
    return Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server={"enabled": False},
        gpsd={"enabled": False},
    )


def _connected_runtime(monkeypatch):
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.0)
    factory = Factory()
    rt = Runtime(_cfg(), source_factory=factory)
    rt.sinks = []
    assert rt.connect() is None
    return rt, factory


# ── nodes ────────────────────────────────────────────────────────────────────


def test_nodeinfo_dedupes_into_one_node_and_keeps_known_fields():
    st = MeshState()
    st.on_nodeinfo(NodeInfo(node_id=OTHER, long_name="Other", snr=7.5, hops_away=2))
    st.on_nodeinfo(NodeInfo(node_id=OTHER, long_name="Other", role="ROUTER"))
    (rec,) = st.nodes()
    assert rec.info.snr == 7.5 and rec.info.hops_away == 2  # not erased by a sparse packet
    assert rec.info.role == "ROUTER"


def test_mqtt_nodes_are_marked_and_aprs_traffic_is_excluded():
    st = MeshState()
    st.on_nodeinfo(NodeInfo(node_id="!00000001", source_type="mqtt"))
    st.on_nodeinfo(NodeInfo(node_id="K1ABC", source_type="aprs"))
    st.on_nodeinfo(NodeInfo(node_id="N0CALL", source_type="js8call"))
    assert [(n.info.node_id, n.heard_via) for n in st.nodes()] == [("!00000001", "mqtt")]


def test_readers_get_copies():
    st = MeshState()
    st.on_nodeinfo(NodeInfo(node_id=OTHER, long_name="Other"))
    st.nodes()[0].info.long_name = "tampered"
    assert st.node(OTHER).info.long_name == "Other"


# ── telemetry ────────────────────────────────────────────────────────────────


def test_telemetry_is_kept_per_node_and_anonymous_metrics_are_dropped():
    st = MeshState()
    st.on_telemetry(DeviceMetrics(node_id=LOCAL, battery_level=90))
    st.on_telemetry(DeviceMetrics(node_id=OTHER, battery_level=10))
    st.on_telemetry(DeviceMetrics(node_id="", battery_level=50))
    assert st.node(LOCAL).telemetry.battery_level == 90
    assert st.node(OTHER).telemetry.battery_level == 10
    assert len(st.nodes()) == 2


# ── positions: observations, never the station's own ─────────────────────────


def test_local_and_remote_positions_stay_separate():
    st = MeshState()
    st.on_connection_state(ConnectionState.CONNECTED)
    st.on_local_node_id(LOCAL)
    st.on_observed_position(_pos(OTHER, lat=60.0))
    st.on_position(_pos(LOCAL, lat=59.0))
    assert st.node(OTHER).position.kind == "remote"
    assert st.node(LOCAL).position.kind == "local"
    assert st.local_fix().node_id == LOCAL and st.local_fix().lat == 59.0


def test_a_remote_observation_never_becomes_the_local_fix():
    st = MeshState()
    st.on_local_node_id(LOCAL)
    st.on_observed_position(_pos(OTHER))
    assert st.local_fix() is None


def test_non_mesh_and_invalid_positions_are_not_observed():
    st = MeshState()
    st.on_observed_position(_pos("K1ABC", source="aprs"))
    st.on_observed_position(Position(lat=0.0, lon=0.0, fix=True, node_id=OTHER, source="mesh"))
    st.on_observed_position(Position(lat=59.0, lon=18.0, fix=False, node_id=OTHER, source="mesh"))
    assert st.nodes() == []


def test_position_before_local_id_is_relabelled_once_the_id_is_known():
    st = MeshState()
    st.on_observed_position(_pos(LOCAL))
    assert st.node(LOCAL).position.kind == "remote"  # unknown identity fails closed
    st.on_local_node_id(LOCAL)
    assert st.node(LOCAL).position.kind == "local"


def test_losing_the_link_drops_the_fix_and_a_late_fix_is_ignored():
    st = MeshState()
    st.on_connection_state(ConnectionState.CONNECTED)
    st.on_local_node_id(LOCAL)
    st.on_position(_pos(LOCAL))
    st.on_connection_state(ConnectionState.DISCONNECTED, "link lost")
    assert st.local_fix() is None
    st.on_position(_pos(LOCAL))  # accepted by the gate just before the drop
    assert st.local_fix() is None


def test_clearing_the_local_identity_relabels_positions_as_remote():
    st = MeshState()
    st.on_local_node_id(LOCAL)
    st.on_observed_position(_pos(LOCAL))
    assert st.node(LOCAL).position.kind == "local"
    st.on_local_node_id("")
    assert st.local_node_id == "" and st.node(LOCAL).position.kind == "remote"


def test_runtime_teardown_clears_the_state_identity(monkeypatch):
    rt, _ = _connected_runtime(monkeypatch)
    try:
        assert rt.mesh.local_node_id == LOCAL
        rt.disconnect()
        assert rt.mesh.local_node_id == ""
        assert rt.mesh.node(LOCAL).position.kind == "remote"
    finally:
        rt.stop()


def test_an_older_replayed_position_does_not_overwrite_a_newer_one():
    st = MeshState()
    st.on_observed_position(_pos(OTHER, lat=60.0, age_s=0))
    st.on_observed_position(_pos(OTHER, lat=61.0, age_s=500))
    assert st.node(OTHER).position.lat == 60.0


# ── messages ─────────────────────────────────────────────────────────────────


def test_messages_are_newest_first_and_filterable():
    st = MeshState()
    st.on_text(TextMessage(from_id=OTHER, to_id=LOCAL, text="one"))
    st.on_text(TextMessage(from_id=LOCAL, to_id=OTHER, text="two"))
    assert [m.text for m in st.messages()] == ["two", "one"]
    assert [m.text for m in st.messages(peer=OTHER)] == ["one"]
    assert [m.text for m in st.messages(limit=1)] == ["two"]
    first_rev = st.messages()[1].rev
    assert [m.text for m in st.messages(since=first_rev)] == ["two"]
    assert st.messages(state="acked") == []


def test_message_ring_is_bounded_and_evicted_ids_can_repeat():
    st = MeshState(max_messages=3)
    for i in range(5):
        st.on_text(TextMessage(from_id=OTHER, text=str(i), msg_id=str(i)))
    assert [m.text for m in st.messages()] == ["4", "3", "2"]
    st.on_text(TextMessage(from_id=OTHER, text="again", msg_id="0"))  # evicted: accepted again
    assert st.messages()[0].text == "again"


def test_the_same_packet_via_device_and_mqtt_is_one_message():
    st = MeshState()
    st.on_text(TextMessage(from_id=OTHER, text="hi", msg_id="77", source_type="mesh"))
    st.on_text(TextMessage(from_id=OTHER, text="hi", msg_id="77", source_type="mqtt"))
    assert len(st.messages()) == 1


def test_aprs_and_js8call_messages_are_excluded():
    st = MeshState()
    st.on_text(TextMessage(from_id="K1ABC", text="x", source_type="aprs"))
    st.on_text(TextMessage(from_id="N0CALL", text="y", source_type="js8call"))
    assert st.messages() == []


# ── events ───────────────────────────────────────────────────────────────────


def test_event_ids_strictly_increase_and_name_what_changed():
    st = MeshState()
    st.on_nodeinfo(NodeInfo(node_id=OTHER))
    st.on_telemetry(DeviceMetrics(node_id=OTHER))
    st.on_text(TextMessage(from_id=OTHER, text="x"))
    st.on_connection_state(ConnectionState.CONNECTED)
    first = st.events.latest_id - 3  # the node.updated event
    evs = st.events.replay(first)
    assert [e.type for e in evs] == ["telemetry.updated", "message.created", "transport.changed"]
    assert [e.data for e in evs[:2]] == [{"node_id": OTHER}, {"message_id": st.messages()[0].id}]
    ids = [first, *[e.id for e in evs]]
    assert ids == sorted(set(ids))


def test_replay_resyncs_on_a_gap_a_future_id_and_a_previous_instance():
    log = EventLog(size=3)
    first = log.publish("a", {}).id
    for _ in range(5):
        log.publish("a", {})
    assert log.replay(first) is None  # ring no longer holds first+1
    assert log.replay(log.latest_id + 1) is None  # from the future
    assert log.replay(first - 1000) is None  # before this instance's first event
    assert log.replay(log.latest_id) == []
    fresh = EventLog()
    start = fresh.latest_id  # an id handed out before the first event is a valid resume point
    assert fresh.replay(start) == []
    fresh.publish("a", {})
    assert [e.type for e in fresh.replay(start)] == ["a"]
    assert [e.id for e in log.replay(log.latest_id - 1)] == [log.latest_id]


def test_state_is_safe_under_concurrent_updates():
    st = MeshState()

    def work(k):
        for i in range(200):
            st.on_nodeinfo(NodeInfo(node_id=f"!{k:02d}{i % 10:06d}"))
            st.on_text(TextMessage(from_id=OTHER, text="x"))

    threads = [threading.Thread(target=work, args=(k,)) for k in range(8)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert len(st.nodes()) == 80
    assert len(st.messages(limit=1000)) == 1000
    assert not any(t.is_alive() for t in threads)


# ── through the Runtime: headless and TUI share one state ────────────────────


def test_runtime_always_holds_state_and_a_second_view_sees_the_same(monkeypatch):
    rt, factory = _connected_runtime(monkeypatch)
    try:
        seen: list[str] = []

        class View(Listener):
            def on_nodeinfo(self, n):
                # registered after the runtime's own state: it is already updated here
                seen.append(rt.mesh.node(n.node_id).info.long_name)

        rt.add_listener(View())
        factory.last.emit_node(NodeInfo(node_id=OTHER, long_name="Other"))
        assert seen == ["Other"]
        assert {n.info.node_id for n in rt.mesh.nodes()} >= {OTHER}
    finally:
        rt.stop()


def test_node_db_drain_fills_state_and_marks_the_local_node(monkeypatch):
    rt, _ = _connected_runtime(monkeypatch)
    try:
        assert rt.mesh.local_node_id == LOCAL
        assert rt.mesh.node(LOCAL).position.kind == "local"
        assert rt.mesh.node(OTHER).position.kind == "remote"
        assert rt.mesh.local_fix() is None or rt.mesh.local_fix().node_id == LOCAL
    finally:
        rt.stop()


def test_dropped_link_is_reported_not_live(monkeypatch):
    rt, factory = _connected_runtime(monkeypatch)
    try:
        assert rt.mesh.link().live
        factory.last.drop_link()
        link = rt.mesh.link()
        assert not link.live and link.state is ConnectionState.DISCONNECTED
    finally:
        rt.stop()


def test_importing_state_does_not_pull_in_the_ui():
    code = "import sys, meshtop.state; sys.exit('textual' in sys.modules)"
    assert subprocess.run([sys.executable, "-I", "-c", code], check=False).returncode == 0


def test_an_mqtt_position_claiming_the_local_id_is_never_local():
    st = MeshState()
    st.on_local_node_id(LOCAL)
    st.on_observed_position(_pos(LOCAL, source="mqtt"))
    assert st.node(LOCAL).position.kind == "remote"
    st.on_local_node_id(LOCAL)  # a relabel must not promote it either
    assert st.node(LOCAL).position.kind == "remote"
    st.on_observed_position(_pos(LOCAL, source="mesh"))
    assert st.node(LOCAL).position.kind == "local"


def test_the_node_table_is_bounded_and_keeps_the_local_node():
    st = MeshState(max_nodes=3)
    st.on_local_node_id(LOCAL)
    st.on_nodeinfo(NodeInfo(node_id=LOCAL))  # never heard, yet must survive
    now = datetime.now(UTC)
    for i in range(1, 6):
        st.on_nodeinfo(NodeInfo(node_id=f"!0000000{i}", last_heard=now + timedelta(seconds=i)))
    ids = {n.info.node_id for n in st.nodes()}
    assert len(ids) == 3 and LOCAL in ids
    assert {"!00000004", "!00000005"} <= ids  # the most recently heard stay
