from types import SimpleNamespace

from meshtop.sources._mesh_decode import decode_packet, fire_initial_nodes
from meshtop.sources.meshtastic import DeviceMetrics
from meshtop.tui import MeshtopApp, TelemetryPanel

DM = {"batteryLevel": 80, "voltage": 4.1, "uptimeSeconds": 5}


def test_live_telemetry_carries_the_sending_node():
    got = []
    packet = {
        "from": 0xA1B2C3D4,
        "decoded": {"portnum": "TELEMETRY_APP", "telemetry": {"deviceMetrics": DM}},
    }
    decode_packet(packet, None, got.append, None, None)
    assert [m.node_id for m in got] == ["!a1b2c3d4"]


def test_node_db_drain_attributes_each_nodes_metrics():
    got = []
    iface = SimpleNamespace(
        nodes={
            "!00000001": {"user": {"id": "!00000001"}, "deviceMetrics": DM},
            "!00000002": {"deviceMetrics": DM},
        },
        myInfo=None,
    )
    fire_initial_nodes(iface, None, None, got.append, source_tag="t")
    assert sorted(m.node_id for m in got) == ["!00000001", "!00000002"]


def _panel_app(local_id):
    shown = []
    panel = SimpleNamespace(render_data=shown.append)
    log = SimpleNamespace(write=lambda _s: None)
    app = SimpleNamespace(
        _local_node_id=local_id,
        query_one=lambda sel, cls=None: panel if cls is TelemetryPanel else log,
    )
    return app, shown


def test_panel_shows_only_the_local_nodes_metrics():
    app, shown = _panel_app("!00000001")
    MeshtopApp._handle_telemetry(app, DeviceMetrics(node_id="!00000002", battery_level=5))
    assert shown == []
    local = DeviceMetrics(node_id="!00000001", battery_level=90)
    MeshtopApp._handle_telemetry(app, local)
    assert shown == [local]


def test_panel_ignores_metrics_until_the_local_node_is_known():
    app, shown = _panel_app("")
    MeshtopApp._handle_telemetry(app, DeviceMetrics(node_id="!00000002"))
    assert shown == []
