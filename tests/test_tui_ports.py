from types import SimpleNamespace

from meshtop.config import GpsdConfig, NmeaServerConfig, RigtopConfig
from meshtop.sinks.gpsd import GpsdSink
from meshtop.sinks.nmea_server import NmeaServer
from meshtop.sinks.rigtop import RigtopSink
from meshtop.tui import SinksPanel


def _render(nmea, gpsd, rigtop) -> str:
    captured = []
    panel = SimpleNamespace(update=captured.append)
    SinksPanel.render_data(
        panel,
        src_connected=True,
        src_type="serial",
        src_detail="COM3",
        aprs=None,
        nmea=nmea,
        gpsd=gpsd,
        rigtop=rigtop,
        beacon_count=0,
        beacon_enabled=False,
    )
    return captured[-1].plain


def test_status_rows_show_configured_ports():
    nmea = NmeaServer(NmeaServerConfig(enabled=True, port=20110))
    gpsd = GpsdSink(GpsdConfig(enabled=True, port=22947))
    rigtop = RigtopSink(RigtopConfig(enabled=True, port=20111))

    text = _render(nmea, gpsd, rigtop)

    assert ":20110" in text
    assert ":22947" in text
    assert ":20111" in text
    for default in (":10110", ":2947 ", ":10111"):
        assert default not in text
