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


def baslat(port: int, *arg: str, kira_ms: str = "1000", **ek_env: str) -> subprocess.Popen:
    env = {
        **os.environ,
        "IHA_REDIS_PORT": str(port),
        "IHA_LIDER_KIRA_MS": kira_ms,
        "IHA_HEARTBEAT_S": "0.25",
        "IHA_HEARTBEAT_TTL_S": "2",
        "IHA_SAHIPLEN_MS": "500",
        "IHA_LOG": "WARNING",
        "PYTHONPATH": str(KOK),
        **ek_env,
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


def test_bolumlenmis_kume_kill9_veri_kaybi_yok(redis_sunucu):
    """4 shard, 3 sunucu: shard'lar paylaşılır; bir sunucu ``kill -9`` ile
    ölünce shard'ları diğerlerine geçer, hiçbir paket kaybolmaz/tekrarlanmaz."""
    port, r = redis_sunucu
    shard = {"IHA_SHARD_SAYISI": "4", "IHA_DENGELEME_S": "0.5"}
    surecler = {sid: baslat(port, "sunucu", "--id", sid, **shard) for sid in ("sunucu-1", "sunucu-2", "sunucu-3")}

    def liderler():
        return [r.get(f"iha:lider:{k}") for k in range(4)]

    try:
        assert bekle(lambda: all(liderler()) and len(set(liderler())) == 3), f"dağılmadı: {liderler()}"
        ADET, IHA = 100, 6
        sim_arg = ["--periyot", "0.05", "--adet", str(ADET), "--seed", "5", "--iha-sayisi", str(IHA)]
        sim = baslat(port, "simulator", *sim_arg, **shard)
        surecler["simulator"] = sim
        assert bekle(lambda: r.xlen("iha:islenmis") >= 60)
        kurban = max(set(liderler()), key=liderler().count)
        surecler[kurban].send_signal(signal.SIGKILL)
        surecler[kurban].wait(5)
        assert bekle(lambda: all(liderler()) and kurban not in liderler()), "shard'lar devralınmadı"
        sim.wait(30)

        beklenen = {(f"IHA-{i}", s) for i in range(1, IHA + 1) for s in range(1, ADET + 1)}

        def islenenler():
            return [(v["iha_id"], v["seq"]) for v in (json.loads(x["veri"]) for _, x in r.xrange("iha:islenmis"))]

        assert bekle(lambda: set(islenenler()) == beklenen, 20), f"eksik: {len(beklenen - set(islenenler()))}"
        assert len(islenenler()) == len(beklenen), "tekrar işlenen paket var"
        assert r.xlen("iha:telemetri") == 0, "N>1 iken eski tek stream kullanılmamalı"
        for k in range(4):
            assert r.xpending(f"iha:telemetri:{k}", "isleyiciler")["pending"] == 0
    finally:
        for p in surecler.values():
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()


def test_calisirken_yeniden_bolumleme(redis_sunucu):
    """Simülatör veri basarken 2 shard'dan 3'e geçilir: kayıp, tekrar ve
    İHA başına sıra bozulması olmamalı."""
    port, r = redis_sunucu
    ortam = {
        "IHA_SHARD_SAYISI": "2",
        "IHA_DENGELEME_S": "0.5",
        "IHA_DUZEN_YENILE_S": "0.2",
        "IHA_BOLUMLEME_BEKLE_S": "1.0",
    }
    surecler = {sid: baslat(port, "sunucu", "--id", sid, **ortam) for sid in ("sunucu-1", "sunucu-2")}
    try:
        assert bekle(lambda: r.get("iha:lider:0") and r.get("iha:lider:1"))
        ADET, IHA = 120, 4
        sim_arg = ["--periyot", "0.05", "--adet", str(ADET), "--seed", "9", "--iha-sayisi", str(IHA)]
        surecler["simulator"] = baslat(port, "simulator", *sim_arg, **ortam)
        assert bekle(lambda: r.xlen("iha:islenmis") >= 100)
        sonuc = subprocess.run(
            [sys.executable, "-m", "iha", "bolumle", "--sayi", "3", "--bekle", "30"],
            cwd=KOK,
            env={**os.environ, "IHA_REDIS_PORT": str(port), "PYTHONPATH": str(KOK), "IHA_LOG": "WARNING"},
            capture_output=True,
            text=True,
            timeout=40,
        )
        assert sonuc.returncode == 0, sonuc.stderr
        assert surecler["simulator"].wait(30) == 0

        beklenen = {(f"IHA-{i}", s) for i in range(1, IHA + 1) for s in range(1, ADET + 1)}

        def paketler():
            return [json.loads(x["veri"]) for _, x in r.xrange("iha:islenmis")]

        assert bekle(lambda: {(p["iha_id"], p["seq"]) for p in paketler()} == beklenen, 20)
        assert len(paketler()) == len(beklenen), "tekrar işlenen paket var"
        son: dict[str, int] = {}
        for p in paketler():
            assert p["seq"] > son.get(p["iha_id"], 0), f"sıra bozuldu: {p['iha_id']} {p['seq']}"
            son[p["iha_id"]] = p["seq"]
        assert all(r.get(f"iha:lider:n1:{k}") for k in range(3))
        assert {r.get(f"iha:lider:n1:{k}") for k in range(3)} == {"sunucu-1", "sunucu-2"}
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


def test_ag_kaosu_altinda_tam_olarak_bir_kez(redis_sunucu):
    """Bileşenler Redis'e kaos vekili üzerinden bağlanır; vekil gecikme ekler,
    bağlantıları rastgele koparır ve periyodik olarak ağı tamamen böler."""
    port, r = redis_sunucu
    vekil_port = bos_port()
    vekil = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "iha",
            "kaos",
            "--hedef",
            f"127.0.0.1:{port}",
            "--dinle",
            f"127.0.0.1:{vekil_port}",
            "--gecikme-ms",
            "5",
            "--sapma-ms",
            "3",
            "--kopar-olasilik",
            "0.15",
            "--bolunme",
            "3:1.5",
            "--tohum",
            "1",
        ],
        cwd=KOK,
        env={**os.environ, "PYTHONPATH": str(KOK)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    surecler = [vekil]
    try:
        time.sleep(0.5)
        for sid in ("sunucu-1", "sunucu-2"):
            surecler.append(baslat(vekil_port, "sunucu", "--id", sid))
        ADET = 150
        sim = baslat(
            vekil_port, "simulator", "--periyot", "0.04", "--adet", str(ADET), "--seed", "3", "--iha-sayisi", "2"
        )
        surecler.append(sim)
        assert sim.wait(90) == 0
        beklenen = {(iha, s) for iha in ("IHA-1", "IHA-2") for s in range(1, ADET + 1)}

        def islenenler():
            return [(v["iha_id"], v["seq"]) for v in (json.loads(x["veri"]) for _, x in r.xrange("iha:islenmis"))]

        assert bekle(lambda: set(islenenler()) == beklenen, 40), f"eksik: {len(beklenen - set(islenenler()))}"
        assert len(islenenler()) == len(beklenen), "tekrar işlenen paket var"
    finally:
        for p in surecler:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()


def test_ag_kaosu_altinda_bolumlemeli_kume_ve_yeniden_bolumleme(redis_sunucu):
    """Bölümlemeli kümede (2 shard, 3 sunucu) ağ kaosu sürerken 2'den 3 shard'a
    geçilir; her paket tam olarak bir kez işlenmelidir."""
    port, r = redis_sunucu
    vekil_port = bos_port()
    vekil = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "iha",
            "kaos",
            "--hedef",
            f"127.0.0.1:{port}",
            "--dinle",
            f"127.0.0.1:{vekil_port}",
            "--gecikme-ms",
            "5",
            "--sapma-ms",
            "3",
            "--kopar-olasilik",
            "0.1",
            "--bolunme",
            "4:1.0",
            "--tohum",
            "2",
        ],
        cwd=KOK,
        env={**os.environ, "PYTHONPATH": str(KOK)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ortam = {
        "IHA_SHARD_SAYISI": "2",
        "IHA_DENGELEME_S": "0.5",
        "IHA_DUZEN_YENILE_S": "0.2",
        "IHA_BOLUMLEME_BEKLE_S": "1.0",
    }
    surecler = [vekil]
    try:
        time.sleep(0.5)
        for sid in ("sunucu-1", "sunucu-2", "sunucu-3"):
            surecler.append(baslat(vekil_port, "sunucu", "--id", sid, **ortam))
        ADET, IHA = 150, 4
        sim_arg = ["--periyot", "0.04", "--adet", str(ADET), "--seed", "4", "--iha-sayisi", str(IHA)]
        sim = baslat(vekil_port, "simulator", *sim_arg, **ortam)
        surecler.append(sim)
        assert bekle(lambda: r.xlen("iha:islenmis") >= 120, 30)
        sonuc = subprocess.run(
            [sys.executable, "-m", "iha", "bolumle", "--sayi", "3", "--bekle", "60"],
            cwd=KOK,
            env={**os.environ, "IHA_REDIS_PORT": str(port), "PYTHONPATH": str(KOK), "IHA_LOG": "WARNING"},
            capture_output=True,
            text=True,
            timeout=70,
        )

        def teshis():
            d = r.hgetall("iha:bolumleme")
            on = d.get("onceki_nesil", "0")
            akislar = {}
            for k in range(int(d.get("onceki_sayi", 0) or 0)):
                ad = f"iha:telemetri:{k}" if on == "0" else f"iha:telemetri:n{on}:{k}"
                try:
                    g = r.xinfo_groups(ad)
                    p = r.xpending(ad, "isleyiciler")
                except Exception as e:  # noqa: BLE001
                    g, p = str(e), None
                akislar[ad] = (r.exists(ad), r.xlen(ad), g, p, r.get(ad.replace("telemetri", "lider")))
            sunucular = {sid: r.hgetall(f"iha:sunucu:{sid}") for sid in ("sunucu-1", "sunucu-2", "sunucu-3")}
            return f"{d} bosalan={r.smembers('iha:bolumleme:bosalan:' + on)} akislar={akislar} sunucular={sunucular}"

        assert sonuc.returncode == 0, teshis()
        assert sim.wait(90) == 0
        beklenen = {(f"IHA-{i}", s) for i in range(1, IHA + 1) for s in range(1, ADET + 1)}

        def islenenler():
            return [(v["iha_id"], v["seq"]) for v in (json.loads(x["veri"]) for _, x in r.xrange("iha:islenmis"))]

        assert bekle(lambda: set(islenenler()) == beklenen, 40), f"eksik: {len(beklenen - set(islenenler()))}"
        assert len(islenenler()) == len(beklenen), "tekrar işlenen paket var"
    finally:
        for p in surecler:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
