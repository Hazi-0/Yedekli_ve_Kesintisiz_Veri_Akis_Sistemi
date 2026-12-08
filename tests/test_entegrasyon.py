"""Gerçek Redis ve gerçek süreçlerle uçtan uca kaos testi.

Aktif sunucu ``kill -9`` ile öldürülür; yedek sunucunun devraldığı ve
simülatörün ürettiği her paketin işlendiği doğrulanır.
``redis-server`` yoksa test atlanır.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

KOK = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("redis-server") is None, reason="redis-server yok")


def bos_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def redis_sunucu():
    port = bos_port()
    p = subprocess.Popen(
        ["redis-server", "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import redis

    r = redis.Redis(port=port, decode_responses=True)
    for _ in range(50):
        try:
            r.ping()
            break
        except Exception:
            time.sleep(0.1)
    yield port, r
    p.terminate()
    p.wait(5)


def baslat(port: int, *arg: str) -> subprocess.Popen:
    env = {
        **os.environ,
        "IHA_REDIS_PORT": str(port),
        "IHA_LIDER_KIRA_MS": "1000",
        "IHA_HEARTBEAT_S": "0.25",
        "IHA_HEARTBEAT_TTL_S": "2",
        "IHA_SAHIPLEN_MS": "500",
        "IHA_LOG": "WARNING",
        "PYTHONPATH": str(KOK),
    }
    return subprocess.Popen([sys.executable, "-m", "iha", *arg], env=env, cwd=KOK)


def bekle(kosul, sure=15.0):
    bitis = time.time() + sure
    while time.time() < bitis:
        if kosul():
            return True
        time.sleep(0.1)
    return False


def test_kill9_failover_veri_kaybi_yok(redis_sunucu):
    port, r = redis_sunucu
    surecler = {
        "sunucu-1": baslat(port, "sunucu", "--id", "sunucu-1"),
        "sunucu-2": baslat(port, "sunucu", "--id", "sunucu-2"),
    }
    try:
        assert bekle(lambda: r.get("iha:lider") is not None)
        ADET = 120
        sim = baslat(port, "simulator", "--periyot", "0.05", "--adet", str(ADET), "--seed", "7", "--iha-sayisi", "2")
        surecler["simulator"] = sim

        assert bekle(lambda: r.xlen("iha:islenmis") >= 30)
        ilk_lider = r.get("iha:lider")
        surecler[ilk_lider].send_signal(signal.SIGKILL)
        surecler[ilk_lider].wait(5)

        yedek = "sunucu-2" if ilk_lider == "sunucu-1" else "sunucu-1"
        assert bekle(lambda: r.get("iha:lider") == yedek), "yedek devralmadı"
        sim.wait(30)

        beklenen = {(iha, s) for iha in ("IHA-1", "IHA-2") for s in range(1, ADET + 1)}

        def islenenler():
            return [(v["iha_id"], v["seq"]) for v in (json.loads(x["veri"]) for _, x in r.xrange("iha:islenmis"))]

        assert bekle(lambda: set(islenenler()) == beklenen, 20), "bazı paketler işlenmedi"
        # tam olarak bir kez: hiçbir paket iki kez işlenmemeli
        assert len(islenenler()) == len(beklenen)
        assert r.xpending("iha:telemetri", "isleyiciler")["pending"] == 0
        olaylar = [json.loads(o)["tur"] for o in r.lrange("iha:olay_gecmisi", 0, -1)]
        assert "FAILOVER" in olaylar
    finally:
        for p in surecler.values():
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()


def test_stop_simulatoru_durdurur(redis_sunucu):
    port, r = redis_sunucu
    sim = baslat(port, "simulator", "--periyot", "0.05", "--stop-cikis")
    try:
        assert bekle(lambda: r.xlen("iha:telemetri") >= 5)
        subprocess.run(
            [sys.executable, "-m", "iha", "komut", "stop"],
            cwd=KOK,
            check=True,
            env={**os.environ, "IHA_REDIS_PORT": str(port), "PYTHONPATH": str(KOK)},
            stdout=subprocess.DEVNULL,
        )
        assert sim.wait(10) == 0
    finally:
        if sim.poll() is None:
            sim.kill()
