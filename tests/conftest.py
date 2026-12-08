from __future__ import annotations

import sys
from pathlib import Path

import fakeredis
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from iha import config as cfg  # noqa: E402


@pytest.fixture
def fake_server():
    return fakeredis.FakeServer()


@pytest.fixture
def fabrika(fake_server):
    """Aynı sahte Redis sunucusuna bağlanan yeni istemciler üretir."""

    def _f():
        return fakeredis.FakeRedis(server=fake_server, decode_responses=True)

    return _f


@pytest.fixture
def r(fabrika):
    return fabrika()


@pytest.fixture
def ayarlar():
    a = cfg.Ayarlar()
    a.failover.lider_kira_ms = 300
    a.failover.heartbeat_s = 0.05
    a.failover.heartbeat_ttl_s = 1
    a.failover.sahiplen_min_bosta_ms = 0
    return a
