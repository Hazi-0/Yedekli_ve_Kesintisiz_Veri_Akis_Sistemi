"""ACL rolleri ve TLS: gerçek redis-server ile uçtan uca doğrulama."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time

import pytest

from iha import config as cfg
from iha import guvenlik, komut
from iha.izleme import kume_durumu
from iha.redis_baglanti import redis_baglan
from iha.simulator import Yayinci
from iha.sunucu import AKTIF, Sunucu

pytestmark = pytest.mark.skipif(
    shutil.which("redis-server") is None or shutil.which("openssl") is None, reason="redis-server/openssl yok"
)


def bos_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_acl_dosyasi_parola_icermez():
    metin = guvenlik.acl_dosyasi({rol: "cok-gizli-parola" for rol in guvenlik.ROLLER})
    assert "cok-gizli-parola" not in metin
    assert metin.startswith("user default off")


@pytest.fixture(scope="module")
def guvenli_redis(tmp_path_factory):
    klasor = tmp_path_factory.mktemp("guvenlik")
    parolalar = guvenlik.uret(klasor, tls=True)
    port = bos_port()
    p = subprocess.Popen(
        [
            "redis-server",
            "--port",
            "0",
            "--tls-port",
            str(port),
            "--tls-cert-file",
            str(klasor / "redis.crt"),
            "--tls-key-file",
            str(klasor / "redis.key"),
            "--tls-ca-cert-file",
            str(klasor / "ca.crt"),
            "--tls-auth-clients",
            "yes",
            "--aclfile",
            str(klasor / "users.acl"),
            "--save",
            "",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def ayar(rol: str | None, tls: bool = True, istemci_sertifikasi: bool = True) -> cfg.RedisAyarlari:
        return cfg.RedisAyarlari(
            host="127.0.0.1",
            port=port,
            username=rol,
            password=parolalar.get(rol or "", None),
            tls=tls,
            tls_ca=str(klasor / "ca.crt"),
            tls_sertifika=str(klasor / "istemci.crt") if istemci_sertifikasi else None,
            tls_anahtar=str(klasor / "istemci.key") if istemci_sertifikasi else None,
            connect_timeout_s=1,
            socket_timeout_s=2,
        )

    for _ in range(50):
        if redis_baglan(ayar("yonetici")) is not None:
            break
        time.sleep(0.1)
    yield ayar
    p.terminate()
    p.wait(5)


def yasak(r, *komut_) -> bool:
    try:
        r.execute_command(*komut_)
    except Exception as e:  # noqa: BLE001
        return "permission" in str(e).lower() or "noperm" in str(e).lower()
    return False


def test_roller_isini_yapabilir(guvenli_redis):
    ayarlar = cfg.Ayarlar()
    ayarlar.redis = guvenli_redis("sunucu")
    ayarlar.failover.heartbeat_s = 0.05
    s = Sunucu("sunucu-1", ayarlar)
    s.adim()
    assert s.rol == AKTIF

    sim_ayar = cfg.Ayarlar()
    sim_ayar.redis = guvenli_redis("simulator")
    y = Yayinci(sim_ayar)
    for seq in range(1, 6):
        assert y.gonder(
            {
                "iha_id": "IHA-1",
                "oturum": "t",
                "ts": float(seq),
                "seq": seq,
                "hiz": 200.0,
                "irtifa": 3000.0,
                "batarya": 80.0,
                "x": 39.5,
                "y": 32.5,
            }
        )
    for _ in range(3):
        s.adim()
    assert s.islenen == 5

    izleyici = redis_baglan(guvenli_redis("izleyici"))
    d = kume_durumu(izleyici)
    assert d["lider"] == "sunucu-1" and d["ihalar"] == {"IHA-1": 5}
    komut.acil_stop(izleyici, "test")
    komut.devam(izleyici, "test")
    assert izleyici.xlen(cfg.STREAM_ISLENMIS) == 5
    ps = izleyici.pubsub()
    ps.subscribe(cfg.KANAL_ISLENMIS, cfg.KANAL_OLAYLAR)

    bildirim = redis_baglan(guvenli_redis("bildirim"))
    assert bildirim.set("iha:bildirim:abc", "1", nx=True, px=1000)
    bildirim.pubsub().subscribe(cfg.KANAL_ISLENMIS, cfg.KANAL_OLAYLAR)
    s.kapat()


def test_yetkisiz_islemler_engellenir(guvenli_redis):
    sim = redis_baglan(guvenli_redis("simulator"))
    assert yasak(sim, "GET", "iha:lider")
    assert yasak(sim, "SET", cfg.ANAHTAR_SISTEM_DURUMU, "x")
    assert yasak(sim, "XRANGE", cfg.STREAM_ISLENMIS, "-", "+")
    assert yasak(sim, "FLUSHALL")

    izleyici = redis_baglan(guvenli_redis("izleyici"))
    assert yasak(izleyici, "XADD", cfg.STREAM_TELEMETRI, "*", "veri", json.dumps({}))
    assert yasak(izleyici, "SET", cfg.ANAHTAR_LIDER, "sahte")
    assert yasak(izleyici, "KEYS", "*")

    bildirim = redis_baglan(guvenli_redis("bildirim"))
    assert yasak(bildirim, "GET", cfg.ANAHTAR_LIDER)
    assert yasak(bildirim, "SET", cfg.ANAHTAR_LIDER, "sahte")
    assert yasak(bildirim, "PUBLISH", cfg.KANAL_KOMUT, "STOP")

    sunucu = redis_baglan(guvenli_redis("sunucu"))
    assert yasak(sunucu, "FLUSHALL")
    assert yasak(sunucu, "CONFIG", "GET", "*")
    assert yasak(sunucu, "SET", "baska:anahtar", "x")


def test_kimliksiz_veya_sertifikasiz_baglanti_reddedilir(guvenli_redis):
    assert redis_baglan(guvenli_redis(None)) is None  # default kullanıcı kapalı
    assert redis_baglan(guvenli_redis("sunucu", istemci_sertifikasi=False)) is None  # mTLS zorunlu
    assert redis_baglan(guvenli_redis("sunucu", tls=False)) is None  # düz TCP yok
