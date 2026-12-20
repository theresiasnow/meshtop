"""Tests for AprsTncSource KISS framing and APRS dispatch."""

from meshtop.sources.aprs_tnc import (
    _aprs_position_str,
    _kiss_unwrap,
    _kiss_wrap,
)
from meshtop.position import Position
from datetime import UTC, datetime


def test_kiss_wrap_unwrap_roundtrip():
    """Data wrapped then unwrapped returns original bytes."""
    original = b"\x82\xa0\xa4\xa6\x40\x40\xe0\x9e\x6e\x98\x8a\x9a\x61\x03\xf0Hello"
    wrapped = _kiss_wrap(original)
    assert wrapped[0] == 0xC0
    assert wrapped[1] == 0x00  # CMD_DATA
    assert wrapped[-1] == 0xC0
    recovered = _kiss_unwrap(wrapped[1:-1])  # strip outer FENDs, pass inner
    assert recovered == original


def test_kiss_wrap_escapes_fend():
    """FEND bytes inside payload are escaped."""
    payload_with_fend = b"\xC0\x00\xC0"  # contains FEND bytes
    wrapped = _kiss_wrap(payload_with_fend)
    # The C0 bytes in payload should be escaped as DB DC
    assert b"\xDB\xDC" in wrapped


def test_kiss_wrap_escapes_fesc():
    """FESC bytes inside payload are escaped."""
    payload_with_fesc = b"\xDB"
    wrapped = _kiss_wrap(payload_with_fesc)
    assert b"\xDB\xDD" in wrapped


def test_kiss_unwrap_returns_none_for_non_data_cmd():
    """Non-data KISS commands (lower nibble != 0) are ignored."""
    # 0x01 = TXDELAY command (lower nibble 1), not a data frame
    frame = bytes([0x01]) + b"some data"
    result = _kiss_unwrap(frame)
    assert result is None


def test_kiss_unwrap_too_short():
    assert _kiss_unwrap(b"") is None
    assert _kiss_unwrap(b"\x00") is None


def test_aprs_position_str_north_east():
    pos = Position(lat=59.3293, lon=18.0686, alt=10.0, fix=True, timestamp=datetime.now(UTC))
    result = _aprs_position_str(pos, "SM0ABC")
    assert result.startswith("!")
    assert "N" in result
    assert "E" in result


def test_aprs_position_str_south_west():
    pos = Position(lat=-33.8688, lon=-70.6693, alt=500.0, fix=True, timestamp=datetime.now(UTC))
    result = _aprs_position_str(pos, "CE3ABC")
    assert "S" in result
    assert "W" in result


def test_aprs_position_str_format():
    """Position string should match APRS uncompressed format: !DDMM.MMN/DDDMM.MME>"""
    pos = Position(lat=48.8566, lon=2.3522, fix=True, timestamp=datetime.now(UTC))
    s = _aprs_position_str(pos, "F4ABC")
    # Should start with ! and contain lat/lon separator /
    assert s[0] == "!"
    assert "/" in s


def _beaconing_tnc():
    """A TNC source with a fresh fix and a recorder in place of the radio."""
    from meshtop.config import TncSourceConfig
    from meshtop.sources.aprs_tnc import AprsTncSource

    src = AprsTncSource(TncSourceConfig(enabled=True, callsign="N0CALL", beacon_interval=600))
    sent = []
    src.send_position = sent.append  # type: ignore[method-assign]
    src._connected = True
    src._last_pos = Position(lat=59.0, lon=18.0, alt=10.0, fix=True, timestamp=datetime.now(UTC))
    return src, sent


def test_beacon_once_transmits_a_fresh_fix_by_default():
    """Positive control for the switch test below: the same setup does transmit."""
    src, sent = _beaconing_tnc()
    src._beacon_once()
    assert sent == [src._last_pos]


def test_beacon_off_stops_the_tnc_rf_beacon():
    """`beacon off` must silence the RF path too, not only APRS-IS (#50)."""
    src, sent = _beaconing_tnc()
    src.beacon_enabled = False
    src._beacon_once()
    assert sent == []
    src.beacon_enabled = True
    src._beacon_once()
    assert len(sent) == 1


def test_beacon_loop_goes_through_the_switch(monkeypatch):
    """The thread that keys the radio must honour `beacon off`, not only the helper (#50)."""
    import meshtop.sources.aprs_tnc as mod

    for enabled, expected in ((False, 0), (True, 1)):
        src, sent = _beaconing_tnc()
        src.beacon_enabled = enabled
        src._running = True
        sleeps = []

        def fake_sleep(_s, src=src, sleeps=sleeps):
            sleeps.append(_s)
            if len(sleeps) >= 2:  # initial delay, then one tick
                src._running = False

        monkeypatch.setattr(mod.time, "sleep", fake_sleep)
        src._beacon_loop()
        assert len(sent) == expected


def test_beacons_property_follows_the_interval():
    from meshtop.config import TncSourceConfig
    from meshtop.sources.aprs_tnc import AprsTncSource

    assert AprsTncSource(TncSourceConfig(enabled=True)).beacons is False
    assert AprsTncSource(TncSourceConfig(enabled=True, beacon_interval=600)).beacons is True


def _tui_stub(*, aprs=None, tnc=None):
    from types import SimpleNamespace

    notes = []
    stub = SimpleNamespace(
        _aprs=aprs,
        _tnc=tnc,
        _beacon_enabled=True,
        _refresh_sinks=lambda: None,
        notify=lambda msg, **kw: notes.append(msg),
    )
    return stub, notes


def _switch(beacons=True):
    from types import SimpleNamespace

    return SimpleNamespace(beacon_enabled=True, beacons=beacons)


def test_tui_beacon_off_reaches_the_tnc_without_an_aprs_is_sink():
    from meshtop.tui import MeshtopApp

    tnc = _switch()
    stub, notes = _tui_stub(tnc=tnc)
    MeshtopApp._cmd_beacon(stub, ["off"])
    assert tnc.beacon_enabled is False
    assert stub._beacon_enabled is False
    assert "TNC" in notes[-1]  # the notice says what was silenced
    assert "APRS-IS" not in notes[-1]  # ...and only what exists
    MeshtopApp._cmd_beacon(stub, ["on"])
    assert tnc.beacon_enabled is True
    assert stub._beacon_enabled is True


def test_tui_beacon_switches_both_paths_together_in_both_directions():
    from meshtop.tui import MeshtopApp

    aprs, tnc = _switch(), _switch()
    stub, _ = _tui_stub(aprs=aprs, tnc=tnc)
    MeshtopApp._cmd_beacon(stub, ["off"])
    assert (aprs.beacon_enabled, tnc.beacon_enabled, stub._beacon_enabled) == (False,) * 3
    MeshtopApp._cmd_beacon(stub, ["on"])
    assert (aprs.beacon_enabled, tnc.beacon_enabled, stub._beacon_enabled) == (True,) * 3


def test_tui_beacon_bad_argument_changes_nothing():
    """A typo like `beacon of` must not flip any transmit switch, in either state."""
    from meshtop.tui import MeshtopApp

    for start in (True, False):
        aprs, tnc = _switch(), _switch()
        aprs.beacon_enabled = tnc.beacon_enabled = start
        stub, notes = _tui_stub(aprs=aprs, tnc=tnc)
        stub._beacon_enabled = start
        MeshtopApp._cmd_beacon(stub, ["of"])
        assert (aprs.beacon_enabled, tnc.beacon_enabled, stub._beacon_enabled) == (start,) * 3
        assert notes[-1].startswith("Usage:")


def test_tui_beacon_tnc_that_never_beacons_is_not_reported_as_transmitting():
    """[tnc] with beacon_interval = 0 has no beacon thread: `beacon on` must not claim TX."""
    from meshtop.tui import MeshtopApp

    tnc = _switch(beacons=False)
    stub, notes = _tui_stub(tnc=tnc)
    MeshtopApp._cmd_beacon(stub, ["on"])
    assert "transmitted" not in notes[-1]
    assert "beacon_interval" in notes[-1]


def test_tui_beacon_with_nothing_configured_says_so():
    from meshtop.tui import MeshtopApp

    stub, notes = _tui_stub()
    MeshtopApp._cmd_beacon(stub, ["off"])
    assert notes == ["APRS not configured"]


def _render_sinks(*, beacon_enabled, tnc_beacons, aprs=None):
    from types import SimpleNamespace

    from meshtop.tui import SinksPanel

    shown = []
    panel = SimpleNamespace(update=shown.append)
    SinksPanel.render_data(
        panel,
        src_connected=True,
        src_type="serial",
        src_detail="COM3",
        aprs=aprs,
        nmea=None,
        gpsd=None,
        rigtop=None,
        beacon_count=0,
        beacon_enabled=beacon_enabled,
        tnc_enabled=True,
        tnc_connected=True,
        tnc_beacons=tnc_beacons,
    )
    return shown[0].plain


def test_sinks_panel_shows_beacon_off_on_the_tnc_row():
    assert "[beacon OFF]" in _render_sinks(beacon_enabled=False, tnc_beacons=True)
    assert "[beacon OFF]" not in _render_sinks(beacon_enabled=True, tnc_beacons=True)
    # a TNC that never beacons has nothing to mark
    assert "[beacon OFF]" not in _render_sinks(beacon_enabled=False, tnc_beacons=False)


def test_sinks_panel_shows_beacon_off_on_an_offline_aprs_is_row():
    from types import SimpleNamespace

    aprs = SimpleNamespace(connected=False, last_beacon=0.0)
    assert "[beacon OFF]" in _render_sinks(beacon_enabled=False, tnc_beacons=False, aprs=aprs)
