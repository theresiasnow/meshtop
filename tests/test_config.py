import re
from pathlib import Path

import pytest
from loguru import logger

from meshtop.config import (
    MIN_RETRY_DELAY,
    Config,
    ConfigError,
    SourceConfig,
    expand_psk,
    load_config,
)


def test_default_config():
    cfg = Config()
    assert cfg.source.type == "none"
    assert cfg.nmea_server.enabled is False
    assert cfg.gpsd.enabled is False
    assert cfg.aprs.enabled is False


def test_default_config_enables_nothing_that_listens_or_transmits():
    cfg = Config()
    assert not any(
        (
            cfg.nmea_server.enabled,
            cfg.gpsd.enabled,
            cfg.rigtop.enabled,
            cfg.aprs.enabled,
            cfg.tnc.enabled,
            cfg.js8call.enabled,
            cfg.radio.enabled,
            cfg.aprsd.enabled,
        )
    )
    assert cfg.tnc.beacon_interval == 0  # enabling the TNC alone must not key the radio
    assert cfg.bridge.routes == []


def test_example_config_is_safe_to_copy():
    """Copying meshtop.example.toml verbatim must not start a listener or transmit.

    Read as raw TOML: the file carries a placeholder PSK that ``load_config`` rightly rejects.
    """
    import tomllib
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "meshtop.example.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    for section in ("nmea_server", "gpsd", "aprs", "rigtop", "tnc", "js8call", "radio", "aprsd"):
        assert data[section]["enabled"] is False, section
    assert data["tnc"]["beacon_interval"] == 0
    assert data["source"]["retry_delay"] >= MIN_RETRY_DELAY  # a copied file must still load
    assert data["source"]["lora"]["observe"] is False  # no broker connection
    assert data.get("bridge", {}).get("routes", []) == []  # no relay onto a transmitter


def test_expand_psk_default():
    key = expand_psk("AQ==")
    assert len(key) == 16


def test_expand_psk_aes128():
    import base64

    raw = bytes(range(16))
    key = expand_psk(base64.b64encode(raw).decode())
    assert key == raw


def test_expand_psk_aes256():
    import base64

    raw = bytes(range(32))
    key = expand_psk(base64.b64encode(raw).decode())
    assert key == raw


def test_expand_psk_empty():
    assert expand_psk("") == b""


def test_expand_psk_invalid_length():
    import base64

    with pytest.raises(ValueError):
        expand_psk(base64.b64encode(bytes(5)).decode())


def test_source_config_tcp_defaults():
    cfg = SourceConfig(type="tcp")
    assert cfg.tcp.port == 4403


def test_load_config_missing_file(tmp_path):
    cfg = load_config(tmp_path / "nonexistent.toml")
    assert isinstance(cfg, Config)


def test_load_config_from_toml(tmp_path):
    toml = tmp_path / "test.toml"
    toml.write_text('[source]\ntype = "tcp"\n\n[source.tcp]\nhost = "10.0.0.1"\n')
    cfg = load_config(toml)
    assert cfg.source.type == "tcp"
    assert cfg.source.tcp.host == "10.0.0.1"


def test_tnc_default_starts_no_beacon_thread(monkeypatch):
    """Enabling the TNC to receive must not key the radio: no beacon loop at the default."""
    from meshtop.config import TncSourceConfig
    from meshtop.sources.aprs_tnc import AprsTncSource

    monkeypatch.setattr(AprsTncSource, "_loop", lambda self: None)  # no KISS connection
    monkeypatch.setattr(AprsTncSource, "_beacon_loop", lambda self: None)
    src = AprsTncSource(TncSourceConfig(enabled=True))
    src.start()
    try:
        assert src._beacon_thread is None
    finally:
        src.stop()


def test_tnc_beacon_thread_starts_only_when_interval_is_set(monkeypatch):
    """Positive control for the test above: the beacon thread does start when asked for."""
    from meshtop.config import TncSourceConfig
    from meshtop.sources.aprs_tnc import AprsTncSource

    monkeypatch.setattr(AprsTncSource, "_loop", lambda self: None)
    monkeypatch.setattr(AprsTncSource, "_beacon_loop", lambda self: None)
    src = AprsTncSource(TncSourceConfig(enabled=True, beacon_interval=600))
    src.start()
    try:
        assert src._beacon_thread is not None
    finally:
        src.stop()


@pytest.mark.parametrize("interval", [1, 6, 59, -1, -600])
def test_beacon_interval_rejects_values_that_would_flood_rf(interval):
    from pydantic import ValidationError

    from meshtop.config import TncSourceConfig

    with pytest.raises(ValidationError, match="beacon_interval"):
        TncSourceConfig(beacon_interval=interval)


@pytest.mark.parametrize("interval", [0, 60, 600])
def test_beacon_interval_accepts_off_and_sane_periods(interval):
    from meshtop.config import TncSourceConfig

    assert TncSourceConfig(beacon_interval=interval).beacon_interval == interval


def _logged(tmp_path, toml: str) -> str:
    from loguru import logger

    path = tmp_path / "meshtop.toml"
    path.write_text(toml, encoding="utf-8")
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        load_config(path)
    finally:
        logger.remove(sink)
    return "\n".join(messages)


def test_load_warns_when_a_table_relied_on_a_changed_default(tmp_path):
    out = _logged(
        tmp_path,
        "[nmea_server]\nport = 10110\n[gpsd]\nport = 2947\n[tnc]\nenabled = true\n",
    )
    assert "[nmea_server] has no 'enabled' key" in out
    assert "[gpsd] has no 'enabled' key" in out
    assert "[tnc] has no 'beacon_interval'" in out


def test_load_is_quiet_when_the_file_is_explicit(tmp_path):
    out = _logged(
        tmp_path,
        "[nmea_server]\nenabled = true\n[gpsd]\nenabled = false\n"
        "[tnc]\nenabled = true\nbeacon_interval = 0\n",
    )
    assert "no 'enabled' key" not in out and "no 'beacon_interval'" not in out


def test_load_does_not_warn_about_a_disabled_tnc_without_interval(tmp_path):
    assert "beacon_interval" not in _logged(tmp_path, "[tnc]\nenabled = false\n")


@pytest.mark.parametrize("model", ["NmeaServerConfig", "GpsdConfig", "RigtopConfig"])
@pytest.mark.parametrize("port", [-1, 65536, 100000])
def test_listener_ports_reject_values_outside_the_tcp_range(model, port):
    from pydantic import ValidationError

    from meshtop import config

    with pytest.raises(ValidationError, match="port"):
        getattr(config, model)(port=port)


@pytest.mark.parametrize("model", ["NmeaServerConfig", "GpsdConfig", "RigtopConfig"])
@pytest.mark.parametrize("port", [0, 1, 20110, 65535])
def test_listener_ports_accept_valid_values(model, port):
    from meshtop import config

    assert getattr(config, model)(port=port).port == port


@pytest.mark.parametrize("delay", [0, 0.0, 0.49, -1])
def test_retry_delay_rejects_values_that_would_hammer_the_peer(delay):
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match=r"retry_delay must be at least 0\.5"):
        SourceConfig(retry_delay=delay)


@pytest.mark.parametrize("delay", [0.5, 2.0, 300.0])
def test_retry_delay_accepts_sane_values(delay):
    assert SourceConfig(retry_delay=delay).retry_delay == delay


def test_retry_delay_above_the_cap_is_still_rejected():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="retry_delay"):
        SourceConfig(retry_delay=301)


def test_retry_delay_default_respects_the_floor():
    # Field defaults are not validated, so a bad default would otherwise slip through.
    assert SourceConfig().retry_delay >= MIN_RETRY_DELAY


def test_load_config_rejects_a_retry_delay_below_the_floor(tmp_path):
    """The path users actually hit: an existing meshtop.toml that says `retry_delay = 0`."""
    toml = tmp_path / "test.toml"
    toml.write_text("[source]\nretry_delay = 0\n")
    with pytest.raises(ConfigError, match=r"retry_delay must be at least 0\.5"):
        load_config(toml)

    toml.write_text("[source]\nretry_delay = 0.5\n")
    assert load_config(toml).source.retry_delay == 0.5


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(b"[source\n", "line 1", id="malformed-toml"),
        pytest.param(b'name = "\xff"\n', "utf-8", id="not-utf8"),
        pytest.param(b"bridge = 1\n", "^bridge: ", id="bridge-not-a-table"),
        pytest.param(b"a = " + b"[" * 5000 + b"]" * 5000, "nesting", id="nested-too-deep"),
        pytest.param(b"[bridge.gateway]\naprs_to_mesh = true\n", "^<root>: ", id="whole-file"),
    ],
)
def test_load_config_reports_an_unloadable_file_as_config_error(tmp_path, content, expected):
    toml = tmp_path / "test.toml"
    toml.write_bytes(content)
    with pytest.raises(ConfigError) as caught:
        load_config(toml)
    [problem] = caught.value.problems
    assert re.search(expected, problem), problem


def test_load_config_reports_an_unreadable_file_as_config_error(tmp_path, monkeypatch):
    toml = tmp_path / "test.toml"  # never created: stat() reports nothing, as when it is denied

    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "open", refuse)
    with pytest.raises(ConfigError) as caught:
        load_config(toml)
    assert caught.value.problems == ["Permission denied"]


def test_load_config_reports_one_problem_per_invalid_field(tmp_path):
    toml = tmp_path / "test.toml"
    toml.write_text(
        "[nmea_server]\nport = 70000\n[source]\nconnect_attempts = 0\nretry_delay = 0.1\n"
    )
    with pytest.raises(ConfigError) as caught:
        load_config(toml)
    assert sorted(problem.split(":")[0] for problem in caught.value.problems) == [
        "nmea_server.port",
        "source.connect_attempts",
        "source.retry_delay",
    ]


def test_load_config_does_not_repeat_a_password_written_into_the_aprsd_url(tmp_path):
    toml = tmp_path / "test.toml"
    toml.write_text('[aprsd]\ninbound = true\nurl = "http://u:FAKESECRET@127.0.0.1:8745"\n')
    with pytest.raises(ConfigError, match="loopback") as caught:
        load_config(toml)
    assert "FAKESECRET" not in str(caught.value)


def test_load_config_warns_about_legacy_bridge_flags(tmp_path):
    toml = tmp_path / "test.toml"
    toml.write_text("[bridge]\nmesh_to_aprs = true\n")
    messages: list[str] = []
    sink = logger.add(messages.append, level="WARNING")
    try:
        load_config(toml)
    finally:
        logger.remove(sink)
    assert any("no longer supported" in message for message in messages)
