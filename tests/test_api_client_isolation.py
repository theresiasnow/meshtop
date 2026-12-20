"""A client can use the API with only the standard library: it never imports meshtop."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from meshtop.config import Config
from meshtop.runtime import Runtime
from tests.mesh_fakes import OTHER, Factory

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "api_client_example.py"
TOKEN = "t" * 32


@pytest.fixture
def rt(tmp_path, monkeypatch):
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
    runtime = Runtime(cfg, source_factory=factory)
    runtime.sinks = []
    runtime.token_file = tok
    runtime.factory = factory
    runtime.start()
    assert runtime.connect() is None
    yield runtime
    runtime.stop()


def _run(rt, *extra):
    cmd = [
        sys.executable,
        "-I",  # isolated: no cwd or user site on the path, so it cannot find meshtop by accident
        str(SCRIPT),
        "--url",
        f"http://127.0.0.1:{rt.api_server.port}",
        "--token-file",
        str(rt.token_file),
        *extra,
    ]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


def test_a_stdlib_client_reads_follows_and_sends_without_importing_meshtop(rt):
    out = _run(rt, "--send", OTHER, "hello from a client")
    info, nodes, sent, event, flag = out
    assert info["info"]["api_version"] == "1" and "send" in info["info"]["capabilities"]
    assert nodes["live"] is True and nodes["nodes"] >= 2
    assert sent["sent"] == 201 and sent["state"] == "queued_to_radio"
    assert event["event"] == "message.created"
    assert flag == {"imported_meshtop": False}
    # the explicit destination is what reached the radio
    assert rt.factory.last._iface.sent[0].dest == OTHER
