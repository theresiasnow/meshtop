"""Fixtures shared by the APRSd tests."""

from __future__ import annotations

import pytest

from meshtop.sources.aprsd_api import AprsdInbound
from tests.aprsd_fakes import FakeAprsd, Sink, inbound_cfg


@pytest.fixture
def aprsd():
    srv = FakeAprsd()
    yield srv
    srv.close()


@pytest.fixture
def client(aprsd, tmp_path):
    made: list[AprsdInbound] = []

    def make(sink: Sink | None = None, **kw) -> tuple[AprsdInbound, Sink]:
        sink = sink or Sink()
        c = AprsdInbound(
            inbound_cfg(aprsd.url, tmp_path, **kw), sink.on_message, sink.on_settle, sink.on_status
        )
        made.append(c)
        return c, sink

    yield make
    for c in made:
        c.stop()
