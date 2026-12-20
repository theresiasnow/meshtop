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

    rows = {}
    for line in _render(nmea, gpsd, rigtop).splitlines():
        for label in ("NMEA srv", "gpsd", "rigtop"):
            if label in line:
                rows[label] = line.rstrip()

    assert rows["NMEA srv"].endswith(":20110")
    assert rows["gpsd"].endswith(":22947")
    assert rows["rigtop"].endswith(":20111")
