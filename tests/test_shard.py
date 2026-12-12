"""İHA'ların sunuculara bölümlenmesi (sharding) testleri."""

import json
import time
from collections import Counter

import pytest

from iha import config as cfg
from iha.izleme import kume_durumu
from iha.simulator import Yayinci
from iha.sunucu import AKTIF, Sunucu

N = 4
IHALAR = [f"IHA-{i}" for i in range(1, 13)]


@pytest.fixture
def shard_ayarlar(ayarlar):
    ayarlar.shard_sayisi = N
    ayarlar.failover.dengeleme_s = 0.0
    return ayarlar


def gonder(r, seq, ihalar=IHALAR, oturum="o1"):
    for iha in ihalar:
        v = {
            "ts": float(seq),
            "seq": seq,
            "hiz": 200.0,
            "irtifa": 3000.0,
            "batarya": 80.0,
            "x": 39.5,
            "y": 32.5,
            "iha_id": iha,
            "oturum": oturum,
        }
        r.xadd(cfg.telemetri_stream(iha, N), {"veri": json.dumps(v)})


def islenen(r):
    paketler = [json.loads(v["veri"]) for _, v in r.xrange(cfg.STREAM_ISLENMIS)]
    return Counter((p["iha_id"], p["seq"]) for p in paketler)


def calistir(sunucular, sure_s):
    bitis = time.monotonic() + sure_s
    while time.monotonic() < bitis:
        for s in sunucular:
            s.adim()


def dagilim(sunucular):
    return sorted(len(s.lider_shardlar) for s in sunucular)


def test_shard_no_kararli_ve_dagitik():
    assert cfg.shard_no("IHA-1", 1) == 0
    assert cfg.shard_no("IHA-7", N) == cfg.shard_no("IHA-7", N)
    assert len({cfg.shard_no(i, N) for i in IHALAR}) == N
    assert cfg.telemetri_stream("IHA-1", 1) == cfg.STREAM_TELEMETRI
    assert cfg.telemetri_stream("IHA-1", N).startswith(cfg.STREAM_TELEMETRI + ":")


def test_yayinci_dogru_shard_streamine_yazar(shard_ayarlar, fabrika, r):
    y = Yayinci(shard_ayarlar, fabrika)
    for i, iha in enumerate(IHALAR):
        y.gonder({"ts": 1.0, "seq": i, "hiz": 1.0, "irtifa": 1.0, "batarya": 50.0, "x": 39.0, "y": 32.0, "iha_id": iha})
    for iha in IHALAR:
        akis = cfg.telemetri_stream(iha, N)
        assert any(json.loads(v["veri"])["iha_id"] == iha for _, v in r.xrange(akis))
    assert r.xlen(cfg.STREAM_TELEMETRI) == 0


def test_iki_sunucu_shardlari_paylasir_ve_hepsini_isler(shard_ayarlar, fabrika, r):
    s1, s2 = Sunucu("sunucu-1", shard_ayarlar, fabrika), Sunucu("sunucu-2", shard_ayarlar, fabrika)
    calistir([s1, s2], 1.5)
    assert dagilim([s1, s2]) == [2, 2]
    assert s1.rol == s2.rol == AKTIF
    gonder(r, 1)
    gonder(r, 2)
    calistir([s1, s2], 0.3)
    sayim = islenen(r)
    assert set(sayim) == {(i, q) for i in IHALAR for q in (1, 2)}
    assert max(sayim.values()) == 1
    assert s1.islenen > 0 and s2.islenen > 0
    d = kume_durumu(r)
    assert d["shard_sayisi"] == N and d["lidersiz_shard"] == 0
    assert set(d["shard_liderleri"].values()) == {"sunucu-1", "sunucu-2"}
    assert d["lider"] == "sunucu-1, sunucu-2"
    assert sorted(sum((s.shardlar for s in d["sunucular"]), [])) == list(range(N))


def test_olen_sunucunun_shardlari_devralinir_ve_paket_kaybolmaz(shard_ayarlar, fabrika, r):
    s1, s2 = Sunucu("sunucu-1", shard_ayarlar, fabrika), Sunucu("sunucu-2", shard_ayarlar, fabrika)
    calistir([s1, s2], 1.5)
    assert dagilim([s1, s2]) == [2, 2]
    # s2'nin shard'larına veri gelir, s2 okur ama işlemeden "ölür"
    gonder(r, 1)
    for sh in s2.lider_shardlar:
        r.xreadgroup(cfg.TUKETICI_GRUBU, s2.id, {sh.a.stream: ">"}, count=100)
    gonder(r, 2)
    calistir([s1], 2.0)  # s2 artık adım atmıyor
    assert len(s1.lider_shardlar) == N
    sayim = islenen(r)
    assert set(sayim) == {(i, q) for i in IHALAR for q in (1, 2)}
    assert max(sayim.values()) == 1
    assert kume_durumu(r)["lidersiz_shard"] == 0


def test_yeni_katilan_sunucuya_yuk_dengelenir(shard_ayarlar, fabrika, r):
    s1 = Sunucu("sunucu-1", shard_ayarlar, fabrika)
    calistir([s1], 0.5)
    assert len(s1.lider_shardlar) == N
    s2 = Sunucu("sunucu-2", shard_ayarlar, fabrika)
    calistir([s1, s2], 3.0)
    assert dagilim([s1, s2]) == [2, 2]
    assert s1.dengeleme_sayisi >= 2
    olaylar = [json.loads(o)["tur"] for o in r.lrange("iha:olay_gecmisi", 0, -1)]
    assert olaylar.count("DENGELEME") >= 2 and "FAILOVER" not in olaylar
    gonder(r, 5)
    calistir([s1, s2], 0.3)
    assert len(islenen(r)) == len(IHALAR)


def test_devret_komutu_tum_shardlari_birakir(shard_ayarlar, fabrika, r):
    s1, s2 = Sunucu("sunucu-1", shard_ayarlar, fabrika), Sunucu("sunucu-2", shard_ayarlar, fabrika)
    calistir([s1, s2], 1.5)
    r.publish(cfg.KANAL_KOMUT, "DEVRET:sunucu-1")
    calistir([s1, s2], 0.2)
    assert s1.lider_shardlar == []
    calistir([s1, s2], 1.0)
    assert len(s2.lider_shardlar) + len(s1.lider_shardlar) == N


def test_shard_sayisi_kumeye_yazilir(shard_ayarlar, fabrika, r):
    s1 = Sunucu("sunucu-1", shard_ayarlar, fabrika)
    s1.adim()
    d = cfg.duzen_oku(r)
    assert (d.sayi, d.nesil, d.durum) == (N, 0, cfg.TAMAM)
    assert s1.saglik()["shard_sayisi"] == N
    assert "iha_lider_shard" in s1.metrikler()


def test_kumedeki_shard_sayisi_ortam_degiskenine_ustun(shard_ayarlar, ayarlar, fabrika, r):
    Sunucu("sunucu-1", shard_ayarlar, fabrika).adim()
    import copy

    farkli = copy.deepcopy(shard_ayarlar)
    farkli.shard_sayisi = 2
    s2 = Sunucu("sunucu-2", farkli, fabrika)
    s2.adim()
    assert len(s2.shardlar) == N


def test_eski_surumun_shard_sayisi_tasinir(ayarlar, fabrika, r):
    r.set(cfg.ANAHTAR_SHARD_SAYISI, 3)
    s = Sunucu("sunucu-1", ayarlar, fabrika)
    s.adim()
    assert len(s.shardlar) == 3 and cfg.duzen_oku(r).sayi == 3
