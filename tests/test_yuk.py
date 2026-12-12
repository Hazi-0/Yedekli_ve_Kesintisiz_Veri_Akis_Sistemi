from iha.sunucu import Sunucu
from iha.yuk import yuk_testi


def test_yuk_testi_raporu(ayarlar, fabrika, r):
    ayarlar.shard_sayisi = 2
    ayarlar.failover.dengeleme_s = 0.0
    s1, s2 = Sunucu("sunucu-1", ayarlar, fabrika), Sunucu("sunucu-2", ayarlar, fabrika)
    for _ in range(20):
        s1.adim()
        s2.adim()

    def tur():
        s1.adim()
        s2.adim()

    rapor = yuk_testi(r, iha_sayisi=6, hiz=300, sure_s=1.0, bekle_s=5.0, her_tur=tur)
    assert rapor["gonderilen"] > 100
    assert rapor["eksik"] == 0 and rapor["tekrar"] == 0
    assert rapor["islenen"] == rapor["gonderilen"]
    assert rapor["gecikme_ms"]["p50"] is not None
    assert set(rapor["shardlar"]) == {"0", "1"}
    assert sum(rapor["sunucular"].values()) == rapor["islenen"]
