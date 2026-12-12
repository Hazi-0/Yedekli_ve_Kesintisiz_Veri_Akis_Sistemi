import queue

from iha.arayuz_model import (
    MOD_BAGLANTI_YOK,
    MOD_DEGRADE,
    MOD_DURDURULDU,
    MOD_NORMAL,
    MOD_YEDEKSIZ,
    ArayuzModeli,
    RedisDinleyici,
)
from iha.izleme import CEVRIMDISI, SunucuDurumu


def paket(seq, **kw):
    v = {"ts": float(seq), "seq": seq, "hiz": 200.0, "irtifa": 3000.0, "batarya": 80.0, "x": 39.5, "y": 32.5}
    v.update(kw)
    return v


def kume(*roller, lider="sunucu-1", sistem="CALISIYOR"):
    return {
        "lider": lider,
        "sistem": sistem,
        "sunucular": [SunucuDurumu(id=f"sunucu-{i + 1}", rol=r) for i, r in enumerate(roller)],
    }


def test_modlar():
    m = ArayuzModeli()
    assert m.mod(100) == MOD_BAGLANTI_YOK
    m.isle("baglanti", (True, "Bağlı"))
    m.isle("kume", kume("AKTIF", "YEDEK"))
    m.isle("islenmis", {"veri": paket(1), "bulgular": [], "seviye": "NORMAL", "sunucu": "sunucu-1"}, 100)
    assert m.mod(100.5) == MOD_NORMAL
    m.isle("kume", kume("AKTIF", CEVRIMDISI))
    assert m.mod(100.5) == MOD_YEDEKSIZ
    m.isle("kume", kume(CEVRIMDISI, CEVRIMDISI, lider=None))
    assert m.mod(100.5) == MOD_DEGRADE
    m.isle("kume", kume("AKTIF", "YEDEK", sistem="DURDURULDU"))
    assert m.mod(100.5) == MOD_DURDURULDU


def test_sunucu_yokken_arayuz_ham_veriyi_kendisi_isler():
    m = ArayuzModeli()
    m.isle("baglanti", (True, "Bağlı"))
    m.isle("kume", kume("AKTIF", "YEDEK"))
    m.isle("islenmis", {"veri": paket(1), "bulgular": [], "seviye": "NORMAL", "sunucu": "sunucu-1"}, 100)
    # Sunucu çalışırken gelen ham veri yok sayılır
    m.isle("ham", paket(2), 100.5)
    assert m.son_veri["seq"] == 1
    # 3 saniyeden uzun işlenmiş veri gelmezse yerel moda geçilir
    m.isle("ham", paket(3), 105)
    m.isle("ham", paket(4, hiz=400.0), 106)
    assert m.son_veri["seq"] == 4
    assert m.isleyen.startswith("ARAYÜZ")
    assert any(b["kod"] == "HIZ_SINIR" for b in m.son_bulgular)
    assert m.mod(106.1) == MOD_DEGRADE


def test_gecmis_ve_kayit_dinleyicisi():
    m = ArayuzModeli()
    alinan = []
    m.kayit_dinleyicileri.append(alinan.append)
    for i in range(1, 6):
        m.isle("islenmis", {"veri": paket(i, hiz=200.0 + i), "bulgular": [], "seviye": "NORMAL"}, float(i))
    assert list(m.gecmis["hiz"]) == [201.0, 202.0, 203.0, 204.0, 205.0]
    assert len(alinan) == 5 and m.paket == 5


def test_olay_sayaci():
    m = ArayuzModeli()
    for i in range(400):
        m.isle("olay", {"tur": "X", "mesaj": str(i)})
    assert m.olay_sayaci == 400 and len(m.olaylar) == 300


def test_redis_dinleyici_kuyruga_aktarir(ayarlar, fabrika, r):
    import json
    import time

    from iha import config as cfg

    q = queue.Queue()
    d = RedisDinleyici(q, ayarlar, redis_fabrika=fabrika, kume_periyodu_s=0.05)
    d.start()
    try:
        turler = set()
        bitis = time.time() + 3
        while time.time() < bitis and not {"baglanti", "kume", "ham"} <= turler:
            r.publish(cfg.KANAL_TELEMETRI, json.dumps(paket(1)))
            try:
                while True:
                    turler.add(q.get(timeout=0.05)[0])
            except queue.Empty:
                pass
        assert {"baglanti", "kume", "ham"} <= turler
    finally:
        d.bitir.set()


def test_coklu_iha_secimi():
    m = ArayuzModeli()
    for seq in range(1, 4):
        for iha in ("IHA-2", "IHA-10", "IHA-1"):
            m.isle(
                "islenmis",
                {"veri": paket(seq, iha_id=iha, hiz=200.0 + seq), "bulgular": [], "seviye": "NORMAL", "iha_id": iha},
                float(seq),
            )
    assert m.iha_listesi() == ["IHA-1", "IHA-2", "IHA-10"]
    assert m.secili_iha == "IHA-2"  # ilk gelen
    assert m.secili_paket == 3 and m.paket == 9
    m.iha_sec("IHA-10")
    assert m.son_veri["iha_id"] == "IHA-10"
    assert len(m.secili.rota) == 3
    m.iha_sec("YOK")
    assert m.secili_iha == "IHA-10"


def test_rota_projeksiyonu_olcek_ve_yon():
    from iha.arayuz_model import rota_projeksiyonu

    rotalar = {
        "IHA-1": [(39.0, 32.0, False), (39.1, 32.0, False)],  # kuzeye 0.1°
        "IHA-2": [(39.0, 32.0, False), (39.0, 32.1, True)],  # doğuya 0.1°
    }
    proj, km_px = rota_projeksiyonu(rotalar, 400, 400, kenar=0)
    (x0, y0, _), (x1, y1, _) = proj["IHA-1"]
    assert y1 < y0 and abs(x1 - x0) < 1e-6  # kuzey yukarı
    (a0, b0, _), (a1, b1, an) = proj["IHA-2"]
    assert a1 > a0 and abs(b1 - b0) < 1e-6 and an is True
    # boylam derecesi enlemde kısalır: doğu adımı kuzey adımından kısa çizilmeli
    assert (a1 - a0) < (y0 - y1)
    assert 0 < km_px < 1
    assert rota_projeksiyonu({}, 100, 100) == ({}, 0.0)


def test_projeksiyon_rota_ile_tutarli():
    from iha.arayuz_model import projeksiyon, rota_projeksiyonu

    rotalar = {"IHA-1": [(39.0, 32.0, False), (39.2, 32.3, False)]}
    donustur, km = projeksiyon(rotalar, 300, 200, kenar=10)
    proj, km2 = rota_projeksiyonu(rotalar, 300, 200, kenar=10)
    assert km == km2
    assert [donustur(x, y) for x, y, _ in rotalar["IHA-1"]] == [(a, b) for a, b, _ in proj["IHA-1"]]
    assert projeksiyon({}, 300, 200) is None


def test_menzil_metni():
    from iha.arayuz_model import menzil_metni

    assert menzil_metni({"kalan_s": 600, "donus_s": 246, "mesafe_km": 13.66}) == "Kalan 10.0 dk • Eve 4.1 dk (13.7 km)"
    assert menzil_metni(None) == "" and menzil_metni({"kalan_s": "x"}) == ""
