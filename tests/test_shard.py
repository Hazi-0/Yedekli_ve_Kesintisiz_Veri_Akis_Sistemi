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


def _yakinlik_olaylari(r):
    from iha.izleme import olay_gecmisi

    return [o for o in olay_gecmisi(r, 200) if o["tur"] == "YAKINLIK"]


def _konumlu(r, iha, seq, x, y, irtifa=3000.0, ts=None):
    v = {"ts": float(seq) if ts is None else ts, "seq": seq, "hiz": 200.0, "irtifa": irtifa, "batarya": 80.0}
    v.update(x=x, y=y, iha_id=iha, oturum="o1")
    r.xadd(cfg.telemetri_stream(iha, N), {"veri": json.dumps(v)})


def test_farkli_shardlardaki_ihalarin_yakinligi_bir_kez_bildirilir(shard_ayarlar, fabrika, r):
    a, b = "IHA-1", next(i for i in IHALAR if cfg.shard_no(i, N) != cfg.shard_no("IHA-1", N))
    c = next(i for i in IHALAR if i not in (a, b))
    sunucular = [Sunucu(f"s{k}", shard_ayarlar, fabrika) for k in range(2)]
    calistir(sunucular, 1.0)
    assert all(s.lider_shardlar for s in sunucular)
    # a ile b 0.001° boylam (~86 m) arayla aynı irtifada; c 2 km uzakta; ayrıca a'nın 50 m
    # yakınında ama 500 m yukarıda bir İHA (dikey ayrım yeterli).
    d = next(i for i in IHALAR if i not in (a, b, c))
    for seq in (1, 2, 3):
        _konumlu(r, a, seq, 39.5, 32.5)
        _konumlu(r, b, seq, 39.5, 32.501)
        _konumlu(r, c, seq, 39.52, 32.5)
        _konumlu(r, d, seq, 39.5004, 32.5, irtifa=3500.0)
        calistir(sunucular, 0.4)
        for s in sunucular:
            for sh in s.shardlar:
                sh.son_yakinlik.clear()  # testte 1 sn sınırını beklememek için
    olaylar = _yakinlik_olaylari(r)
    assert len(olaylar) == 1, olaylar
    assert olaylar[0]["ihalar"] == sorted([a, b]) and 80 <= olaylar[0]["mesafe_m"] <= 95
    assert sum(s.yakinlik_sayisi for s in sunucular) == 1
    assert any("iha_yakinlik_toplam" in s.metrikler() for s in sunucular)


def test_eski_konumla_yakinlik_bildirilmez(shard_ayarlar, fabrika, r):
    s = Sunucu("s0", shard_ayarlar, fabrika)
    calistir([s], 0.5)
    _konumlu(r, "IHA-1", 1, 39.5, 32.5, ts=1000.0)
    calistir([s], 0.3)
    _konumlu(r, "IHA-2", 1, 39.5, 32.5005, ts=1100.0)  # komşunun son konumu 100 sn eski
    calistir([s], 0.3)
    assert _yakinlik_olaylari(r) == []
    shard_ayarlar.yakinlik_m = 0  # kapalıyken konum da yazılmaz
    _konumlu(r, "IHA-3", 1, 10.0, 10.0)
    calistir([s], 0.3)
    assert r.geopos(cfg.ANAHTAR_KONUM, "IHA-3") == [None]


def test_yakin_ciftler_kume_durumunda_gorunur(shard_ayarlar, fabrika, r):
    from iha.izleme import kume_durumu

    s = Sunucu("s0", shard_ayarlar, fabrika)
    calistir([s], 0.5)
    _konumlu(r, "IHA-1", 1, 39.5, 32.5)
    _konumlu(r, "IHA-2", 1, 39.5, 32.5005)
    calistir([s], 0.4)
    assert kume_durumu(r)["yakin_ciftler"] == [["IHA-1", "IHA-2"]]
    # Eski kayıt artık yakın sayılmaz.
    r.zadd(cfg.ANAHTAR_YAKIN_CIFTLER, {"IHA-1|IHA-2": time.time() - 60})
    assert kume_durumu(r)["yakin_ciftler"] == []
