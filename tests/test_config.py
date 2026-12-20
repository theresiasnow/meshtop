import pytest

from meshtop.config import Config, SourceConfig, expand_psk, load_config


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
    for section in ("nmea_server", "gpsd", "aprs", "rigtop", "tnc", "js8call"):
        assert data[section]["enabled"] is False, section
    assert data["tnc"]["beacon_interval"] == 0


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
