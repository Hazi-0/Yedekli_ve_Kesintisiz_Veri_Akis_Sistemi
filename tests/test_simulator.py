import json
import threading

from iha import config as cfg
from iha.simulator import Yayinci, calistir


class KopukRedis:
    """Bağlanamayan Redis'i taklit eder."""

    def ping(self):
        raise ConnectionError("yok")


def test_yayinci_stream_ve_kanala_yazar(ayarlar, fabrika, r):
    ps = r.pubsub(ignore_subscribe_messages=True)
    ps.subscribe(cfg.KANAL_TELEMETRI)
    y = Yayinci(ayarlar, redis_fabrika=fabrika)
    assert y.gonder({"seq": 1, "x": 1})
    kayitlar = r.xrange(cfg.STREAM_TELEMETRI)
    assert len(kayitlar) == 1 and json.loads(kayitlar[0][1]["veri"])["seq"] == 1
    m = None
    for _ in range(10):
        m = ps.get_message(timeout=0.1)
        if m:
            break
    assert json.loads(m["data"])["seq"] == 1


def test_redis_yokken_tamponlar_gelince_sirayla_gonderir(ayarlar, fabrika, r):
    bagli = {"durum": False}

    def degisken_fabrika():
        return fabrika() if bagli["durum"] else KopukRedis()

    y = Yayinci(ayarlar, redis_fabrika=degisken_fabrika)
    for i in range(1, 6):
        assert y.gonder({"seq": i}) is False
    assert len(y.tampon) == 5
    bagli["durum"] = True
    assert y.gonder({"seq": 6})
    seqler = [json.loads(v["veri"])["seq"] for _, v in r.xrange(cfg.STREAM_TELEMETRI)]
    assert seqler == [1, 2, 3, 4, 5, 6]
    assert not y.tampon


def test_tampon_dolunca_en_eskiyi_atar(ayarlar):
    y = Yayinci(ayarlar, redis_fabrika=KopukRedis, tampon_boyutu=3)
    for i in range(5):
        y.gonder({"seq": i})
    assert [p["seq"] for p in y.tampon] == [2, 3, 4]
    assert y.tampondan_dusen == 2


def test_calistir_adet_kadar_paket_uretir(ayarlar, fabrika, r, monkeypatch):
    import iha.redis_baglanti as rb
    import iha.simulator as sim

    monkeypatch.setattr(sim, "Yayinci", lambda a: Yayinci(a, redis_fabrika=fabrika))
    orijinal = rb.redis_baglan_bekle
    monkeypatch.setattr(sim, "redis_baglan_bekle", lambda a, durdur=None: orijinal(a, durdur, fabrika))
    ayarlar.publish_periyodu_s = 0.01
    y = calistir(ayarlar, adet=20, seed=3, bitir=threading.Event())
    assert y.gonderilen == 20
    assert r.xlen(cfg.STREAM_TELEMETRI) == 20


def test_coklu_iha_simulasyonu(ayarlar, fabrika, r, monkeypatch):
    import iha.redis_baglanti as rb
    import iha.simulator as sim

    monkeypatch.setattr(sim, "Yayinci", lambda a: Yayinci(a, redis_fabrika=fabrika))
    orijinal = rb.redis_baglan_bekle
    monkeypatch.setattr(sim, "redis_baglan_bekle", lambda a, durdur=None: orijinal(a, durdur, fabrika))
    ayarlar.publish_periyodu_s = 0.01
    calistir(ayarlar, adet=10, seed=3, bitir=threading.Event(), iha_sayisi=3)
    paketler = [json.loads(v["veri"]) for _, v in r.xrange(cfg.STREAM_TELEMETRI)]
    assert len(paketler) == 30
    for iha in ("IHA-1", "IHA-2", "IHA-3"):
        assert [p["seq"] for p in paketler if p["iha_id"] == iha] == list(range(1, 11))
