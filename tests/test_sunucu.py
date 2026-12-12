import json
import time

import pytest

from iha import config as cfg
from iha import komut
from iha.izleme import CEVRIMDISI, kume_durumu, olay_gecmisi
from iha.sunucu import AKTIF, YEDEK, Sunucu


def gonder(r, seq_baslangic, adet):
    for seq in range(seq_baslangic, seq_baslangic + adet):
        v = {"ts": float(seq), "seq": seq, "hiz": 200.0, "irtifa": 3000.0, "batarya": 80.0, "x": 39.5, "y": 32.5}
        r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps(v)})


def islenen_seqler(r):
    return [json.loads(v["veri"])["seq"] for _, v in r.xrange(cfg.STREAM_ISLENMIS)]


def tur(*sunucular, n=3):
    for _ in range(n):
        for s in sunucular:
            s.adim()


@pytest.fixture
def ikili(ayarlar, fabrika):
    s1 = Sunucu("sunucu-1", ayarlar, fabrika)
    s2 = Sunucu("sunucu-2", ayarlar, fabrika)
    yield s1, s2
    s1.bitir.set()
    s2.bitir.set()


def test_tek_lider_secilir(ikili, r):
    s1, s2 = ikili
    tur(s1, s2)
    roller = sorted([s1.rol, s2.rol])
    assert roller == [AKTIF, YEDEK]
    lider = s1 if s1.rol == AKTIF else s2
    assert r.get(cfg.ANAHTAR_LIDER) == lider.id
    d = kume_durumu(r)
    assert d["lider"] == lider.id
    assert {s.id for s in d["sunucular"]} == {"sunucu-1", "sunucu-2"}


def test_lider_paketleri_isler_ve_onaylar(ikili, r):
    s1, s2 = ikili
    tur(s1, s2)
    gonder(r, 1, 10)
    tur(s1, s2)
    assert islenen_seqler(r) == list(range(1, 11))
    assert r.xpending(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU)["pending"] == 0
    assert r.get(cfg.ANAHTAR_SON_SEQ) == "10"
    assert s1.islenen + s2.islenen == 10


def test_lider_olunce_yedek_devralir_ve_paket_kaybolmaz(ikili, r, ayarlar):
    s1, s2 = ikili
    s1.adim()
    assert s1.rol == AKTIF
    s2.adim()
    assert s2.rol == YEDEK
    gonder(r, 1, 5)
    s1.adim()
    # s1 paketleri okur ama işleyemeden "çöker": onaylanmamış kalırlar
    gonder(r, 6, 5)
    r.xreadgroup(cfg.TUKETICI_GRUBU, "sunucu-1", {cfg.STREAM_TELEMETRI: ">"}, count=3)
    assert r.xpending(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU)["pending"] == 3
    # s1 artık hiç adım atmıyor; kira süresi dolsun
    time.sleep(ayarlar.failover.lider_kira_ms / 1000 + 0.1)
    gonder(r, 11, 5)
    tur(s2, n=4)
    assert s2.rol == AKTIF
    assert sorted(islenen_seqler(r)) == list(range(1, 16))
    assert r.xpending(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU)["pending"] == 0
    turler = [o["tur"] for o in olay_gecmisi(r)]
    assert "FAILOVER" in turler and "DEVRALMA" in turler
    # Failover sonrası sahte "kayıp paket" alarmı olmamalı
    assert s2.dedektor.kayip_paket == 0


def test_eski_lider_geri_gelince_yedek_olur(ikili, r, ayarlar):
    s1, s2 = ikili
    s1.adim()
    time.sleep(ayarlar.failover.lider_kira_ms / 1000 + 0.1)
    tur(s2)
    assert s2.rol == AKTIF
    s1.adim()
    assert s1.rol == YEDEK
    assert r.get(cfg.ANAHTAR_LIDER) == "sunucu-2"


def test_manuel_devret(ikili, r):
    s1, s2 = ikili
    tur(s1, s2)
    lider, yedek = (s1, s2) if s1.rol == AKTIF else (s2, s1)
    komut.devret(r)
    tur(lider, yedek, n=4)
    assert lider.rol == YEDEK and yedek.rol == AKTIF


def test_duzgun_kapanis_aninda_devreder(ikili, r):
    s1, s2 = ikili
    tur(s1, s2)
    lider, yedek = (s1, s2) if s1.rol == AKTIF else (s2, s1)
    lider.kapat()
    assert r.get(cfg.ANAHTAR_LIDER) is None
    time.sleep(0.06)  # bir heartbeat aralığı
    yedek.adim()
    assert yedek.rol == AKTIF
    d = kume_durumu(r)
    durumlar = {s.id: s.rol for s in d["sunucular"]}
    assert durumlar[lider.id] == CEVRIMDISI


def test_bozuk_paket_kritik_olarak_islenir(ikili, r):
    s1, s2 = ikili
    tur(s1, s2)
    r.xadd(cfg.STREAM_TELEMETRI, {"veri": "{bozuk"})
    tur(s1, s2)
    son = r.xrevrange(cfg.STREAM_ISLENMIS, count=1)[0][1]
    sonuc = json.loads(son["sonuc"])
    assert sonuc["seviye"] == "KRITIK" and sonuc["bulgular"][0]["kod"] == "FORMAT"


def test_stop_ve_devam(r):
    komut.acil_stop(r)
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "DURDURULDU"
    komut.devam(r)
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "CALISIYOR"


def test_saglik_ve_metrikler(ikili):
    s1, s2 = ikili
    tur(s1, s2)
    assert s1.saglik()["redis_bagli"] is True
    m = s1.metrikler()
    assert 'iha_aktif{sunucu="sunucu-1"}' in m


def test_saglik_http(ikili):
    import urllib.request

    from iha.sunucu import saglik_sunucusu_baslat

    s1, _ = ikili
    s1.adim()
    httpd = saglik_sunucusu_baslat(s1, 0)
    try:
        port = httpd.server_address[1]
        veri = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/saglik", timeout=2).read())
        assert veri["id"] == "sunucu-1"
        metrik = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrikler", timeout=2).read().decode()
        assert "iha_islenen_paket_toplam" in metrik
    finally:
        httpd.shutdown()


def gonder_iha(r, iha_id, seq_baslangic, adet):
    for seq in range(seq_baslangic, seq_baslangic + adet):
        v = {
            "iha_id": iha_id,
            "ts": float(seq),
            "seq": seq,
            "hiz": 200.0,
            "irtifa": 3000.0,
            "batarya": 80.0,
            "x": 39.5,
            "y": 32.5,
        }
        r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps(v)})


def test_eski_lider_yazamaz_fencing(ikili, r):
    s1, s2 = ikili
    s1.adim()
    assert s1.rol == AKTIF
    gonder(r, 1, 5)
    mesajlar = r.xreadgroup(cfg.TUKETICI_GRUBU, "sunucu-1", {cfg.STREAM_TELEMETRI: ">"}, count=5)[0][1]
    # s1 "donmuşken" kirası doldu ve s2 lider oldu
    r.set(cfg.ANAHTAR_LIDER, "sunucu-2")
    assert s1._isle(mesajlar) is False
    assert s1.rol == YEDEK
    assert r.xlen(cfg.STREAM_ISLENMIS) == 0
    assert r.xpending(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU)["pending"] == 5


def test_failover_sonrasi_tekrar_islenen_paket_yok(ikili, r, ayarlar):
    s1, s2 = ikili
    s1.adim()
    s2.adim()
    gonder(r, 1, 10)
    s1.adim()
    gonder(r, 11, 10)
    r.xreadgroup(cfg.TUKETICI_GRUBU, "sunucu-1", {cfg.STREAM_TELEMETRI: ">"}, count=4)
    time.sleep(ayarlar.failover.lider_kira_ms / 1000 + 0.1)
    tur(s2, n=4)
    # eski lider geri gelir, yazmaya çalışsa bile reddedilir
    tur(s1, s2, n=3)
    seqler = islenen_seqler(r)
    assert sorted(seqler) == list(range(1, 21))
    assert len(seqler) == len(set(seqler))


def test_coklu_iha_failoverda_durum_korunur(ikili, r, ayarlar):
    s1, s2 = ikili
    s1.adim()
    s2.adim()
    for seq in range(1, 6):
        for iha in ("IHA-1", "IHA-2"):
            gonder_iha(r, iha, seq, 1)
    s1.adim()
    time.sleep(ayarlar.failover.lider_kira_ms / 1000 + 0.1)
    for seq in range(6, 9):
        for iha in ("IHA-1", "IHA-2"):
            gonder_iha(r, iha, seq, 1)
    tur(s2, n=4)
    assert s2.rol == AKTIF
    assert s2.dedektor.kayip_paket == 0
    assert r.hgetall(cfg.ANAHTAR_SON_SEQ_IHA) == {"IHA-1": "8", "IHA-2": "8"}
    assert kume_durumu(r)["ihalar"] == {"IHA-1": 8, "IHA-2": 8}


def test_ureticinin_tekrar_gonderdigi_paket_bir_kez_islenir(ikili, r):
    s1, s2 = ikili
    tur(s1, s2)
    v = {
        "iha_id": "IHA-1",
        "oturum": "abc",
        "ts": 1.0,
        "seq": 1,
        "hiz": 200.0,
        "irtifa": 3000.0,
        "batarya": 80.0,
        "x": 39.5,
        "y": 32.5,
    }
    for _ in range(3):  # yanıtı kaybolan XADD'in yeniden denenmesi
        r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps(v)})
    r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps({**v, "seq": 2, "ts": 2.0})})
    tur(s1, s2)
    assert islenen_seqler(r) == [1, 2]
    lider = s1 if s1.rol == AKTIF else s2
    assert lider.atlanan_tekrar == 2
    assert r.xpending(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU)["pending"] == 0
    # Üretici yeniden başladı: yeni oturum, seq yine 1'den
    r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps({**v, "oturum": "yeni", "ts": 3.0})})
    tur(s1, s2)
    assert islenen_seqler(r) == [1, 2, 1]


def test_failoverdan_sonra_gec_gelen_eski_paket_tekrar_sanilmaz(ikili, r, ayarlar):
    """Yeni lider yeni paketleri işledikten sonra devralınan eski paketler de işlenmeli."""
    s1, s2 = ikili
    s1.adim()
    s2.adim()
    v = {"iha_id": "IHA-1", "oturum": "x", "hiz": 200.0, "irtifa": 3000.0, "batarya": 80.0, "x": 39.5, "y": 32.5}
    for seq in range(1, 4):
        r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps({**v, "seq": seq, "ts": float(seq)})})
    r.xreadgroup(cfg.TUKETICI_GRUBU, "sunucu-1", {cfg.STREAM_TELEMETRI: ">"}, count=3)  # s1 okudu, öldü
    for seq in range(4, 7):
        r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps({**v, "seq": seq, "ts": float(seq)})})
    # s2 önce yeni paketleri işlesin (eski paketlerin boşta kalma süresi henüz dolmadı)
    s2.ayarlar.failover.sahiplen_min_bosta_ms = 10_000
    time.sleep(ayarlar.failover.lider_kira_ms / 1000 + 0.1)
    tur(s2, n=3)
    assert sorted(islenen_seqler(r)) == [4, 5, 6]
    s2.ayarlar.failover.sahiplen_min_bosta_ms = 0
    s2._sahipsizleri_al()
    assert sorted(islenen_seqler(r)) == [1, 2, 3, 4, 5, 6]


def test_isleme_geride_kalsa_da_paket_kaybolmaz_ve_stream_kirpilir(ayarlar, fabrika, r):
    """Sunucu yokken biriken paketler eski maxlen sınırını aşsa bile silinmez;
    işlendikten sonra stream yalnızca onaylanan kısım kadar kırpılır."""
    from iha.simulator import Yayinci

    ayarlar.failover.stream_maxlen = 50
    y = Yayinci(ayarlar, fabrika)
    for seq in range(1, 501):
        v = {"ts": float(seq), "seq": seq, "hiz": 200.0, "irtifa": 3000.0, "batarya": 80.0, "x": 39.5, "y": 32.5}
        assert y.gonder({**v, "oturum": "o1"})
    assert r.xlen(cfg.STREAM_TELEMETRI) == 500
    s = Sunucu("sunucu-1", ayarlar, fabrika)
    for _ in range(10):
        s.adim()
    assert s.islenen == 500
    s.shardlar[0].kirp()
    assert r.xlen(cfg.STREAM_TELEMETRI) < 100  # yaklaşık kırpma (~)
    assert r.xpending(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU)["pending"] == 0


def test_kirpma_onay_bekleyenleri_silmez(ayarlar, fabrika, r):
    gonder(r, 1, 10)
    s = Sunucu("sunucu-1", ayarlar, fabrika)
    s.adim()
    r.xreadgroup(cfg.TUKETICI_GRUBU, "olu-sunucu", {cfg.STREAM_TELEMETRI: ">"}, count=10)  # okundu, onaylanmadı
    s.shardlar[0].kirp()
    assert r.xlen(cfg.STREAM_TELEMETRI) == 10


def test_baglanti_hazirligindaki_hata_sureci_cokertmez(ayarlar, fabrika, r, monkeypatch):
    s = Sunucu("sunucu-1", ayarlar, fabrika)
    cagri = {"n": 0}
    asil = s.shardlar[0].grup_olustur

    def bozuk():
        cagri["n"] += 1
        if cagri["n"] == 1:
            raise ConnectionError("Connection reset by peer")
        asil()

    monkeypatch.setattr(s.shardlar[0], "grup_olustur", bozuk)
    s.adim()  # hata yutulur, bağlantı sıfırlanır
    assert s.r is None and not s.redis_bagli
    for _ in range(3):
        s.adim()
    assert s.rol == AKTIF


def test_sonucta_eve_donus_tahmini(ikili, r):
    s1, s2 = ikili
    tur(s1, s2)
    for seq in range(1, 31):
        v = {"ts": float(seq), "seq": seq, "hiz": 200.0, "irtifa": 3000.0, "batarya": 90.0 - 0.1 * seq}
        v.update(x=39.0 + 0.0005 * seq, y=32.0, ev_x=39.0, ev_y=32.0)
        r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps(v)})
    tur(s1, s2)
    son = json.loads(r.xrevrange(cfg.STREAM_ISLENMIS, count=1)[0][1]["sonuc"])
    assert son["menzil"]["kalan_s"] == pytest.approx(770, rel=0.05)
    assert son["menzil"]["mesafe_km"] == pytest.approx(1.67, rel=0.05)


def _sessizlik_turu(*sunucular):
    for s in sunucular:
        s._son_sessizlik = 0.0
        s.adim()


def _olaylar(r, tur_):
    return [o for o in olay_gecmisi(r, 200) if o["tur"] == tur_]


def test_veri_gelmeyen_iha_bildirilir_ve_donunce_kapanir(ikili, r, ayarlar):
    ayarlar.iha_sessiz_s = 1.0
    ayarlar.failover.lider_kira_ms = 3000  # beklemelerde liderlik düşmesin
    s1, s2 = ikili
    tur(s1, s2)
    gonder_iha(r, "IHA-1", 1, 3)
    gonder_iha(r, "IHA-2", 1, 3)
    tur(s1, s2)
    lider = s1 if s1.rol == AKTIF else s2
    gonder_iha(r, "IHA-1", 4, 1)  # yalnızca IHA-1 yayında
    tur(lider)
    _sessizlik_turu(lider)
    assert _olaylar(r, "IHA_SESSIZ") == []
    time.sleep(1.1)
    gonder_iha(r, "IHA-1", 5, 1)
    tur(lider)
    _sessizlik_turu(lider)
    sessiz = _olaylar(r, "IHA_SESSIZ")
    assert [o["iha_id"] for o in sessiz] == ["IHA-2"] and "telemetri gelmiyor" in sessiz[0]["mesaj"]
    assert kume_durumu(r)["sessiz_ihalar"] == ["IHA-2"]
    _sessizlik_turu(lider)
    assert len(_olaylar(r, "IHA_SESSIZ")) == 1  # bir kez
    gonder_iha(r, "IHA-2", 4, 1)
    tur(lider)
    assert [o["iha_id"] for o in _olaylar(r, "IHA_DONDU")] == ["IHA-2"]
    assert kume_durumu(r)["sessiz_ihalar"] == []


def test_acil_stopta_sessizlik_bildirilmez(ikili, r, ayarlar):
    ayarlar.iha_sessiz_s = 0.2
    ayarlar.failover.lider_kira_ms = 2000  # beklemelerde liderlik düşmesin
    s1, s2 = ikili
    tur(s1, s2)
    gonder_iha(r, "IHA-1", 1, 2)
    tur(s1, s2)
    komut.acil_stop(r, "test")
    time.sleep(0.3)
    _sessizlik_turu(s1, s2)
    assert _olaylar(r, "IHA_SESSIZ") == []
    komut.devam(r, "test")
    _sessizlik_turu(s1, s2)  # süre devamdan sonra yeniden başlar
    assert _olaylar(r, "IHA_SESSIZ") == []
    time.sleep(0.3)
    _sessizlik_turu(s1, s2)
    assert len(_olaylar(r, "IHA_SESSIZ")) == 1


def test_failoverda_sessizlik_tekrar_bildirilmez(ikili, r, ayarlar):
    ayarlar.iha_sessiz_s = 0.2
    ayarlar.failover.lider_kira_ms = 1000  # beklemelerde liderlik düşmesin
    s1, s2 = ikili
    s1.adim()
    assert s1.rol == AKTIF
    s2.adim()
    gonder_iha(r, "IHA-1", 1, 2)
    gonder_iha(r, "IHA-2", 1, 2)
    tur(s1)
    time.sleep(0.3)
    _sessizlik_turu(s1)
    assert len(_olaylar(r, "IHA_SESSIZ")) == 2
    # s1 donar; s2 kira dolunca devralır
    time.sleep(ayarlar.failover.lider_kira_ms / 1000 + 0.1)
    tur(s2, n=4)
    assert s2.rol == AKTIF
    assert s2.shardlar[0].sessiz == {"IHA-1", "IHA-2"}
    time.sleep(0.3)
    _sessizlik_turu(s2)
    assert len(_olaylar(r, "IHA_SESSIZ")) == 2
    gonder_iha(r, "IHA-1", 3, 1)
    tur(s2)
    assert [o["iha_id"] for o in _olaylar(r, "IHA_DONDU")] == ["IHA-1"]
