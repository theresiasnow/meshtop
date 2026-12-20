"""The v1 wire contract: live responses must keep the shape of the committed samples.

``tests/fixtures/api/*.json`` are the samples other components (APRSd, RigTop) build against. A
shape change (a key added, removed or retyped) fails here; regenerate on purpose with
``UPDATE_API_FIXTURES=1 uv run python -m pytest tests/test_api_contract.py``.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from meshtop.config import Config
from meshtop.position import Position
from meshtop.runtime import Runtime
from meshtop.sources.meshtastic import DeviceMetrics, NodeInfo, TextMessage
from tests.mesh_fakes import LOCAL, OTHER, Factory
from tests.test_api import call
from tests.test_api_events import Stream
from tests.test_api_send import post

FIXTURES = Path(__file__).parent / "fixtures" / "api"
TOKEN = "t" * 32
LOCAL_NUM, OTHER_NUM = 0xAAAAAAAA, 0xBBBBBBBB


def shape(value):
    if isinstance(value, dict):
        return {k: shape(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return "null" if value is None else type(value).__name__


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setattr("meshtop.config.MIN_RETRY_DELAY", 0.0)
    tok = tmp_path / "token"
    tok.write_text(TOKEN + "\n", encoding="ascii")
    if os.name != "nt":
        tok.chmod(0o600)
    cfg = Config(
        source={"type": "serial", "retry_delay": 0},
        nmea_server={"enabled": False},
        gpsd={"enabled": False},
        api={"enabled": True, "port": 0, "token_file": str(tok), "allow_send": True},
    )
    factory = Factory()
    rt = Runtime(cfg, source_factory=factory)
    rt.sinks = []
    rt.start()
    assert rt.connect() is None
    src = factory.last
    out: dict = {}

    stream = Stream(rt)
    stream.frame()  # retry + connected
    now = datetime.now(UTC)
    src.emit_node(NodeInfo(node_id=OTHER, long_name="Other", short_name="OT", snr=5.5, rssi=-90))
    src.emit_telemetry(DeviceMetrics(node_id=LOCAL, battery_level=90, voltage=4.1))
    src.emit_telemetry(DeviceMetrics(node_id=OTHER, battery_level=50, voltage=3.8))
    src.emit_position(Position(60.0, 19.0, fix=True, node_id=OTHER, source="mesh", timestamp=now))
    src.emit_text(TextMessage(from_id=OTHER, to_id=LOCAL, text="hi", msg_id="7"))
    _, sent, _ = post(rt, {"dest": OTHER, "text": "hello", "client_ref": "c1"})
    src._iface.respond(src._iface.sent[0].id, frm=OTHER_NUM)
    out["info"] = call(rt)[1]
    out["transports"] = call(rt, path="/v1/transports")[1]
    out["nodes"] = call(rt, path="/v1/nodes")[1]
    out["node"] = call(rt, path=f"/v1/nodes/meshtastic:{OTHER}")[1]
    out["position"] = call(rt, path="/v1/position")[1]
    out["messages"] = call(rt, path="/v1/messages")[1]
    out["message_sent"] = sent
    out["message_acked"] = call(rt, path=f"/v1/messages/{sent['id']}")[1]
    out["error_unauthorized"] = call(rt, token="wrong")[1]
    src.drop_link()
    while True:  # every kind of event, up to the link drop
        ev = stream.event()
        out.setdefault(f"event_{ev['event'].replace('.', '_')}", ev["data"])
        if ev["event"] == "transport.changed":
            break
    stream.close()
    old = Stream(rt, last_id=1)
    old.frame()
    out["event_resync"] = old.event()["data"]
    old.close()
    yield out
    rt.stop()


def test_live_responses_keep_the_shape_of_the_committed_samples(scenario):
    if os.environ.get("UPDATE_API_FIXTURES"):
        FIXTURES.mkdir(parents=True, exist_ok=True)
        for name, doc in scenario.items():
            (FIXTURES / f"{name}.json").write_text(
                json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
            )
    stored = {p.stem for p in FIXTURES.glob("*.json")}
    assert stored == set(scenario), f"fixtures and scenario differ: {stored ^ set(scenario)}"
    for name, live in scenario.items():
        sample = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
        assert shape(live) == shape(sample), name


def test_the_samples_say_what_the_docs_promise(scenario):
    assert scenario["message_sent"]["state"] == "queued_to_radio"
    assert scenario["message_acked"]["state"] == "acked"
    assert scenario["event_transport_changed"]["connected"] is False
    assert scenario["event_resync"]["instance_id"] == scenario["info"]["instance_id"]
    assert scenario["position"]["fix"]["node_id"] == f"meshtastic:{LOCAL}"
