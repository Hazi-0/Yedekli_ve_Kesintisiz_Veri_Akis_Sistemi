"""Çalışan kümede shard sayısını değiştirme (yeniden bölümleme) testleri."""

import json
import time
from collections import Counter, defaultdict

import pytest

from iha import config as cfg
from iha.bolumle import BolumlemeHatasi, yeniden_bolumle
from iha.izleme import kume_durumu
from iha.simulator import Yayinci
from iha.sunucu import AKTIF, Sunucu

IHALAR = [f"IHA-{i}" for i in range(1, 9)]


@pytest.fixture
def b_ayarlar(ayarlar):
    ayarlar.shard_sayisi = 2
    ayarlar.failover.dengeleme_s = 0.0
    ayarlar.failover.bolumleme_bekle_s = 0.3
    ayarlar.failover.duzen_yenile_s = 0.0
    return ayarlar


def paket(iha, seq):
    return {
        "ts": float(seq),
        "seq": seq,
        "hiz": 200.0,
        "irtifa": 3000.0,
        "batarya": 80.0,
        "x": 39.5,
        "y": 32.5,
        "iha_id": iha,
        "oturum": "o1",
    }


def gonder(yayinci, seqler):
    for seq in seqler:
        for iha in IHALAR:
            assert yayinci.gonder(paket(iha, seq))


def islenenler(r):
    return [json.loads(v["veri"]) for _, v in r.xrange(cfg.STREAM_ISLENMIS)]


def calistir(sunucular, sure_s, kosul=None):
    bitis = time.monotonic() + sure_s
    while time.monotonic() < bitis:
        for s in sunucular:
            s.adim()
        if kosul is not None and kosul():
            return True
    return kosul is None


def sira_korundu(paketler):
    son = defaultdict(int)
    for p in paketler:
        if p["seq"] <= son[p["iha_id"]]:
            return False
        son[p["iha_id"]] = p["seq"]
    return True


def test_yeniden_bolumleme_kayipsiz_tekrarsiz_ve_sirali(b_ayarlar, fabrika, r):
    s1, s2 = Sunucu("sunucu-1", b_ayarlar, fabrika), Sunucu("sunucu-2", b_ayarlar, fabrika)
    y = Yayinci(b_ayarlar, fabrika)
    calistir([s1, s2], 1.0)
    gonder(y, range(1, 4))
    calistir([s1, s2], 0.3)
    # Eski düzende işlenmemiş paketler varken geçiş başlar
    gonder(y, range(4, 7))
    yeni = yeniden_bolumle(r, 4)
    assert yeni.gecis and yeni.nesil == 1
    gonder(y, range(7, 10))  # bunlar yeni düzenin stream'lerine gider
    assert r.xlen(cfg.telemetri_stream("IHA-1", 4, 1)) > 0

    assert calistir([s1, s2], 10.0, lambda: not cfg.duzen_oku(r).gecis), "geçiş tamamlanmadı"
    calistir([s1, s2], 1.5)
    gonder(y, range(10, 12))
    calistir([s1, s2], 0.5)

    paketler = islenenler(r)
    sayim = Counter((p["iha_id"], p["seq"]) for p in paketler)
    assert set(sayim) == {(i, q) for i in IHALAR for q in range(1, 12)}
    assert max(sayim.values()) == 1
    assert sira_korundu(paketler), "bir İHA'nın paketleri sırasız işlendi"
    assert sorted(len(s.lider_shardlar) for s in (s1, s2)) == [2, 2]
    assert s1.eski == [] and s2.eski == []
    # Eski düzenin stream'leri boşaltılıp silindi
    for k in range(2):
        assert not r.exists(cfg.shard_anahtarlari(k, 2).stream)
    olaylar = [json.loads(o) for o in r.lrange("iha:olay_gecmisi", 0, -1)]
    assert any(o["tur"] == "BOLUMLEME" and "tamamlandı" in o["mesaj"] for o in olaylar)
    assert kume_durumu(r)["bolumleme"]["durum"] == cfg.TAMAM


def test_gecis_bitmeden_yeni_shardlar_islemez(b_ayarlar, fabrika, r):
    b_ayarlar.failover.bolumleme_bekle_s = 60.0  # eski düzen "boşalmış" sayılamaz
    s1 = Sunucu("sunucu-1", b_ayarlar, fabrika)
    y = Yayinci(b_ayarlar, fabrika)
    calistir([s1], 0.5)
    yeniden_bolumle(r, 3)
    gonder(y, [1])
    calistir([s1], 1.0)
    assert islenenler(r) == []
    assert s1.rol == AKTIF and s1.duzen.gecis
    d = kume_durumu(r)
    assert d["bolumleme"]["durum"] == cfg.GECIS and d["okunmamis"] == len(IHALAR)


def test_gecis_sirasinda_baslayan_sunucu_bosaltmaya_katilir(b_ayarlar, fabrika, r):
    y = Yayinci(b_ayarlar, fabrika)
    s1 = Sunucu("sunucu-1", b_ayarlar, fabrika)
    calistir([s1], 0.5)
    gonder(y, [1, 2])
    s1.kapat()  # tek sunucu kapandı, eski düzende işlenmemiş paket kaldı
    r.delete(cfg.ANAHTAR_SUNUCU_ONEK + s1.id)
    yeniden_bolumle(r, 1)
    gonder(y, [3])
    s2 = Sunucu("sunucu-2", b_ayarlar, fabrika)
    assert calistir([s2], 10.0, lambda: not cfg.duzen_oku(r).gecis)
    calistir([s2], 0.5)
    paketler = islenenler(r)
    assert len(paketler) == 3 * len(IHALAR) and sira_korundu(paketler)


def test_tek_shard_klasik_kumeden_bolumlemeye(ayarlar, fabrika, r):
    ayarlar.failover.bolumleme_bekle_s = 0.3
    ayarlar.failover.duzen_yenile_s = 0.0
    s1, s2 = Sunucu("sunucu-1", ayarlar, fabrika), Sunucu("sunucu-2", ayarlar, fabrika)
    y = Yayinci(ayarlar, fabrika)
    calistir([s1, s2], 0.5)
    gonder(y, [1])
    assert r.xlen(cfg.STREAM_TELEMETRI) > 0
    yeniden_bolumle(r, 2)
    gonder(y, [2])
    assert calistir([s1, s2], 10.0, lambda: not cfg.duzen_oku(r).gecis)
    calistir([s1, s2], 1.0)
    gonder(y, [3])
    calistir([s1, s2], 0.5)
    paketler = islenenler(r)
    assert len(paketler) == 3 * len(IHALAR) and sira_korundu(paketler)
    assert {s.id for s in (s1, s2) if s.lider_shardlar} == {"sunucu-1", "sunucu-2"}


def test_gecis_surerken_ikinci_bolumleme_reddedilir(b_ayarlar, fabrika, r):
    Sunucu("sunucu-1", b_ayarlar, fabrika).adim()
    yeniden_bolumle(r, 3)
    with pytest.raises(BolumlemeHatasi):
        yeniden_bolumle(r, 5)


def test_ayni_sayiya_bolumleme_reddedilir(b_ayarlar, fabrika, r):
    Sunucu("sunucu-1", b_ayarlar, fabrika).adim()
    with pytest.raises(BolumlemeHatasi):
        yeniden_bolumle(r, 2)


def test_art_arda_bolumleme(b_ayarlar, fabrika, r):
    s1, s2 = Sunucu("sunucu-1", b_ayarlar, fabrika), Sunucu("sunucu-2", b_ayarlar, fabrika)
    y = Yayinci(b_ayarlar, fabrika)
    calistir([s1, s2], 0.5)
    seq = 0
    for hedef in (4, 1, 3):
        seq += 1
        gonder(y, [seq])
        yeniden_bolumle(r, hedef)
        seq += 1
        gonder(y, [seq])
        assert calistir([s1, s2], 10.0, lambda: not cfg.duzen_oku(r).gecis), f"{hedef} geçişi bitmedi"
        calistir([s1, s2], 1.0)
        assert len(s1.shardlar) == hedef and cfg.duzen_oku(r).sayi == hedef
    paketler = islenenler(r)
    assert len(paketler) == seq * len(IHALAR) and sira_korundu(paketler)
    assert cfg.duzen_oku(r).nesil == 3
