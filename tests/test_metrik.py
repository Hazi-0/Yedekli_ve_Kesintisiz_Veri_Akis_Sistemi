import json
import time

from iha import config as cfg
from iha.metrik import Histogram
from iha.sunucu import Sunucu


def test_histogram_kovalari_ve_yuzdelik():
    h = Histogram((0.1, 1.0))
    for d in (0.05, 0.05, 0.5, 5.0):
        h.gozlem(d)
    satirlar = h.satirlar("x", 'a="b"')
    assert 'x_bucket{a="b",le="0.1"} 2' in satirlar
    assert 'x_bucket{a="b",le="1"} 3' in satirlar
    assert 'x_bucket{a="b",le="+Inf"} 4' in satirlar
    assert 'x_count{a="b"} 4' in satirlar
    assert h.yuzdelik(0.5) == 0.1
    assert h.yuzdelik(0.75) == 1.0
    assert h.yuzdelik(1.0) == float("inf")
    assert Histogram().yuzdelik(0.5) is None


def test_sunucu_uctan_uca_gecikmeyi_olcer(ayarlar, fabrika, r):
    s = Sunucu("sunucu-1", ayarlar, fabrika)
    s.adim()
    simdi = time.time()
    for seq, ts in ((1, simdi - 0.2), (2, simdi - 0.2), (3, simdi - 7200)):  # sonuncusu eski kayıt
        v = {"ts": ts, "seq": seq, "hiz": 200.0, "irtifa": 3000.0, "batarya": 80.0, "x": 39.5, "y": 32.5}
        r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps(v)})
    for _ in range(3):
        s.adim()
    assert s.gecikme.sayi == 2
    assert 0.2 <= s.gecikme.toplam / 2 < 1.0
    sonuclar = [json.loads(v["sonuc"]) for _, v in r.xrange(cfg.STREAM_ISLENMIS)]
    assert "gecikme_s" in sonuclar[0] and "gecikme_s" not in sonuclar[2]
    m = s.metrikler()
    assert 'iha_uctan_uca_gecikme_saniye_count{sunucu="sunucu-1"} 2' in m
    assert s.saglik()["gecikme_p95_s"] == 0.25
