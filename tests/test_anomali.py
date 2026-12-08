import random

import pytest

from iha.anomali import KRITIK, AnomaliDedektoru, anomali_kontrol
from iha.simulator import baslangic_durumu, telemetri_uret


def paket(seq, ts=None, **kw):
    v = {
        "ts": float(seq if ts is None else ts),
        "seq": seq,
        "hiz": 200.0,
        "irtifa": 3000.0,
        "batarya": 80.0,
        "x": 39.5,
        "y": 32.5,
    }
    v.update(kw)
    return v


def kodlar(bulgular):
    return {b.kod for b in bulgular}


def test_simulator_normal_ucusta_yanlis_alarm_yok():
    rng = random.Random(42)
    st = baslangic_durumu(rng, t0=0.0)
    st.batarya = 100.0
    d = AnomaliDedektoru()
    for seq in range(1, 401):
        bulgular = d.kontrol(telemetri_uret(st, 1.0, seq, rng, anomali_periyodu=0, t=float(seq)))
        bulgular = [b for b in bulgular if not b.kod.startswith("BATARYA_DUSUK")]
        assert not bulgular, (seq, bulgular)


def test_enjekte_edilen_anomaliler_yakalanir():
    rng = random.Random(1)
    st = baslangic_durumu(rng, t0=0.0)
    st.batarya = 100.0
    d = AnomaliDedektoru()
    yakalanan = 0
    for seq in range(1, 301):
        p = telemetri_uret(st, 1.0, seq, rng, anomali_periyodu=10, t=float(seq))
        bulgular = [b for b in d.kontrol(p) if b.kod != "KAYNAK"]
        if p["anomali"]:
            yakalanan += bool(bulgular)
    assert yakalanan >= 28  # 30 enjeksiyonun neredeyse hepsi bağımsız olarak yakalanmalı


@pytest.mark.parametrize(
    "alan,deger,kod",
    [
        ("hiz", 400.0, "HIZ_SINIR"),
        ("irtifa", 100.0, "IRTIFA_SINIR"),
        ("batarya", 120.0, "BATARYA_SINIR"),
        ("batarya", 5.0, "BATARYA_KRITIK"),
        ("batarya", 15.0, "BATARYA_DUSUK"),
    ],
)
def test_sinirlar(alan, deger, kod):
    assert kod in kodlar(AnomaliDedektoru().kontrol(paket(1, **{alan: deger})))


def test_degisim_ve_konum():
    d = AnomaliDedektoru()
    d.kontrol(paket(1))
    b = d.kontrol(paket(2, hiz=260.0, irtifa=3100.0, x=39.9, batarya=60.0))
    assert {"HIZ_SICRAMA", "IRTIFA_SICRAMA", "KONUM_SICRAMA", "BATARYA_DUSUS"} <= kodlar(b)
    b = d.kontrol(paket(3, hiz=260.0, irtifa=3100.0, x=39.9, batarya=70.0))
    assert "BATARYA_ARTIS" in kodlar(b)


def test_sira_kontrolu():
    d = AnomaliDedektoru()
    assert d.kontrol(paket(1)) == []
    b = d.kontrol(paket(5))
    assert "KAYIP" in kodlar(b) and d.kayip_paket == 3
    assert any(x.seviye == KRITIK for x in b)
    assert "TEKRAR" in kodlar(d.kontrol(paket(5)))
    assert "SIRA_DISI" in kodlar(d.kontrol(paket(3)))
    assert "YENI_OTURUM" in kodlar(d.kontrol(paket(1, ts=100)))
    assert d.kontrol(paket(2, ts=101)) == []


def test_format_hatasi():
    b = AnomaliDedektoru().kontrol({"hiz": "x"})
    assert kodlar(b) == {"FORMAT"}


def test_geriye_uyumlu_fonksiyon():
    assert anomali_kontrol(paket(2, hiz=200.0), paket(1)) == (False, "")
    var, neden = anomali_kontrol(paket(2, hiz=270.0), paket(1))
    assert var and "Hız" in neden


def test_istatistik_katmani_sabit_esiklerin_kacirdigini_yakalar():
    rng = random.Random(5)
    st = baslangic_durumu(rng, t0=0.0)
    st.batarya = 100.0
    d = AnomaliDedektoru()
    for seq in range(1, 150):
        p = telemetri_uret(st, 1.0, seq, rng, anomali_periyodu=0, t=float(seq))
        if seq == 120:
            p["hiz"] += 20.0  # 25 (km/sa)/s sabit eşiğinin altında
        b = kodlar(d.kontrol(p))
        if seq == 120:
            assert "HIZ_ISTATISTIK" in b
            assert "HIZ_SICRAMA" not in b


def test_istatistik_katmani_normal_ucusta_sessiz():
    for seed in range(10):
        rng = random.Random(seed)
        st = baslangic_durumu(rng, t0=0.0)
        st.batarya = 100.0
        d = AnomaliDedektoru()
        for seq in range(1, 1001):
            b = d.kontrol(telemetri_uret(st, 1.0, seq, rng, anomali_periyodu=0, t=float(seq)))
            assert not [x for x in b if x.kod.endswith("ISTATISTIK")], (seed, seq, b)


def test_coklu_dedektor_ihalari_ayri_izler():
    from iha.anomali import CokluDedektor

    d = CokluDedektor()
    for seq in range(1, 6):
        for iha in ("IHA-1", "IHA-2", "IHA-3"):
            assert d.kontrol(paket(seq, iha_id=iha)) == [], (iha, seq)
    assert "KAYIP" in kodlar(d.kontrol(paket(8, iha_id="IHA-2")))
    assert d.istatistik()["iha_sayisi"] == 3
    assert d.kayip_paket == 2
