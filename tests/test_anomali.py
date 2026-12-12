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


def donus_paketi(seq, batarya, x, ev=(39.0, 32.0), hiz=200.0):
    return paket(seq, ts=float(seq), batarya=batarya, x=x, y=32.0, hiz=hiz, ev_x=ev[0], ev_y=ev[1])


def test_eve_donus_siniri():
    # Kalkış 39.0'da; İHA kuzeye uzaklaşırken batarya saniyede %0.1 düşüyor.
    # Her saniye ~0.0005° (≈55 m, 200 km/sa) ilerler.
    d = AnomaliDedektoru()
    uyarilar = []
    for seq in range(1, 801):
        bat = 90.0 - 0.1 * seq
        x = 39.0 + 0.0005 * seq
        for b in d.kontrol(donus_paketi(seq, round(bat, 1), x)):
            if b.kod == "EVE_DONUS_SINIRI":
                uyarilar.append((seq, b))
    assert len(uyarilar) == 1, uyarilar  # sınır geçilince bir kez
    seq, b = uyarilar[0]
    assert b.seviye == KRITIK and "dk" in b.mesaj
    # Beklenen an: kalan (90-0.1s-10)/0.1 s  <=  1.25 * mesafe/hız
    #   mesafe(s) ≈ 0.0005*s*111.2 km, dönüş(s) ≈ mesafe/200*3600*1.25 ≈ 1.25 s  =>  800 - s <= 1.25 s  =>  s ≈ 356
    assert 330 <= seq <= 380, seq
    assert d.son_donus is not None and d.son_donus["kalan_s"] <= d.son_donus["donus_s"]


def test_eve_donus_ev_alani_yoksa_ilk_konum_ve_sicrama_tahmini_bozmaz():
    d = AnomaliDedektoru()
    for seq in range(1, 60):
        p = paket(seq, batarya=round(90.0 - 0.05 * seq, 2), x=39.0, y=32.0)
        d.kontrol(p)
    assert d.ev == (39.0, 32.0)
    hiz = d.tuketim_hizi
    assert hiz == pytest.approx(0.05, rel=0.05)
    # Ani batarya düşüşü (anomali) tüketim tahminini bozmaz
    d.kontrol(paket(60, batarya=60.0, x=39.0, y=32.0))
    for seq in range(61, 100):
        d.kontrol(paket(seq, batarya=round(60.0 - 0.05 * (seq - 60), 2), x=39.0, y=32.0))
    assert d.tuketim_hizi == pytest.approx(0.05, rel=0.1)
    # Yerinde dururken (mesafe 0) uyarı yok
    assert d.son_donus["mesafe_km"] == 0


def test_eve_donus_hatali_ev_alani_yok_sayilir():
    d = AnomaliDedektoru()
    d.kontrol(paket(1, ev_x="kuzey", ev_y=32.0))
    assert d.ev == (39.5, 32.5)
    d.kontrol(paket(2, ev_x=200.0, ev_y=32.0))
    assert d.ev == (39.5, 32.5)
    d.kontrol(paket(3, ev_x=39.1, ev_y=32.1))
    assert d.ev == (39.1, 32.1)


def test_simulator_kalkis_noktasini_gonderir():
    rng = random.Random(3)
    st = baslangic_durumu(rng, t0=0.0)
    p1 = telemetri_uret(st, 1.0, 1, rng, anomali_periyodu=0, t=1.0)
    p2 = telemetri_uret(st, 1.0, 2, rng, anomali_periyodu=0, t=2.0)
    assert (p1["ev_x"], p1["ev_y"]) == (p2["ev_x"], p2["ev_y"]) and p2["x"] != p2["ev_x"]
