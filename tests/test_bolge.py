import json
from pathlib import Path

import pytest

from iha import config as cfg
from iha.anomali import KRITIK, UYARI, AnomaliDedektoru, CokluDedektor
from iha.bolge import BolgeHatasi, bolgeleri_coz, bolgeleri_yukle, nokta_poligonda
from iha.sunucu import AKTIF, Sunucu

KARE = {"ad": "Kare", "tur": "yasak", "poligon": [[39.4, 32.4], [39.4, 32.6], [39.6, 32.6], [39.6, 32.4]]}
ALAN = {"ad": "Alan", "tur": "izinli", "poligon": [[39.0, 32.0], [39.0, 33.0], [40.0, 33.0], [40.0, 32.0]]}
ORNEK = Path(__file__).resolve().parent.parent / "deploy" / "bolgeler.ornek.json"


def paket(seq, x, y, iha="IHA-1"):
    v = {"ts": float(seq), "seq": seq, "hiz": 200.0, "irtifa": 3000.0, "batarya": 80.0, "x": x, "y": y}
    return {"iha_id": iha, **v}


BOLGE_KODLARI = ("YASAK_BOLGE", "IZINLI_ALAN_DISI")


def kodlar(bulgular):
    # Testlerdeki konum adımları büyük olduğundan KONUM_SICRAMA gibi bulgular yok sayılır.
    return [b.kod for b in bulgular if b.kod in BOLGE_KODLARI]


def test_nokta_poligonda_icbukey():
    # "U" biçimli (içbükey) poligon: ortadaki girinti dışarıda sayılmalı.
    u = ((0, 0), (0, 3), (3, 3), (3, 2), (1, 2), (1, 1), (3, 1), (3, 0))
    assert nokta_poligonda(0.5, 0.5, u)
    assert nokta_poligonda(2.5, 2.5, u)
    assert not nokta_poligonda(2.0, 1.5, u)  # girintinin ortası
    assert not nokta_poligonda(5, 5, u)


def test_dosya_dogrulama(tmp_path):
    assert [b.ad for b in bolgeleri_coz({"bolgeler": [KARE, ALAN]})] == ["Kare", "Alan"]
    # Kapalı halka (ilk nokta = son nokta) kabul edilir.
    halka = dict(KARE, poligon=KARE["poligon"] + [KARE["poligon"][0]])
    assert len(bolgeleri_coz([halka])[0].poligon) == 4
    for kotu in (
        {"bolgeler": "x"},
        [dict(KARE, tur="belki")],
        [dict(KARE, poligon=[[1, 2], [3, 4]])],
        [dict(KARE, poligon=[[1, 2], [3, 4], [95, 0]])],
        [dict(KARE, poligon=[[1, 2], [3, 4], ["a", 0]])],
        [KARE, KARE],
    ):
        with pytest.raises(BolgeHatasi):
            bolgeleri_coz(kotu)
    with pytest.raises(BolgeHatasi):
        bolgeleri_yukle(tmp_path / "yok.json")
    (tmp_path / "bozuk.json").write_text("{", encoding="utf-8")
    with pytest.raises(BolgeHatasi):
        bolgeleri_yukle(tmp_path / "bozuk.json")


def test_ornek_dosya_gecerli():
    bolgeler = bolgeleri_yukle(ORNEK)
    assert {b.tur for b in bolgeler} == {"yasak", "izinli"}


def test_yasak_bolge_yalnizca_giriste_bildirilir():
    d = AnomaliDedektoru(bolgeler=bolgeleri_coz([KARE]))
    assert kodlar(d.kontrol(paket(1, 39.3, 32.5))) == []
    giris = d.kontrol(paket(2, 39.41, 32.5))
    assert kodlar(giris) == ["YASAK_BOLGE"] and giris[0].seviye == KRITIK and "Kare" in giris[0].mesaj
    assert kodlar(d.kontrol(paket(3, 39.42, 32.5))) == []  # içeride kalmak yeniden bildirilmez
    assert kodlar(d.kontrol(paket(4, 39.39, 32.5))) == []  # çıkış
    assert kodlar(d.kontrol(paket(5, 39.41, 32.5))) == ["YASAK_BOLGE"]  # yeniden giriş


def test_izinli_alan_disi():
    d = AnomaliDedektoru(bolgeler=bolgeleri_coz([ALAN]))
    assert kodlar(d.kontrol(paket(1, 39.99, 32.5))) == []
    disari = d.kontrol(paket(2, 40.001, 32.5))
    assert kodlar(disari) == ["IZINLI_ALAN_DISI"] and disari[0].seviye == UYARI
    assert kodlar(d.kontrol(paket(3, 40.002, 32.5))) == []
    assert kodlar(d.kontrol(paket(4, 39.99, 32.5))) == []
    # Uçuşa izinli alanın dışında başlamak da bildirilir.
    d2 = AnomaliDedektoru(bolgeler=bolgeleri_coz([ALAN]))
    assert kodlar(d2.kontrol(paket(1, 41.0, 32.5))) == ["IZINLI_ALAN_DISI"]


def test_bolge_yoksa_katman_sessiz():
    d = AnomaliDedektoru()
    assert d.kontrol(paket(1, 0.0, 0.0)) == []


def test_devralmada_ayni_ihlal_tekrar_bildirilmez():
    bolgeler = bolgeleri_coz([KARE])
    c = CokluDedektor(bolgeler=bolgeler)
    c.durum_yukle(paket(5, 39.5, 32.5))  # önceki lider bölgedeyken bıraktı
    assert kodlar(c.kontrol(paket(6, 39.5, 32.5))) == []
    c2 = CokluDedektor(bolgeler=bolgeler)
    assert kodlar(c2.kontrol(paket(1, 39.5, 32.5, iha="IHA-2"))) == ["YASAK_BOLGE"]


def test_sunucu_bolge_ihlalini_isler(tmp_path, ayarlar, fabrika, r):
    dosya = tmp_path / "bolgeler.json"
    dosya.write_text(json.dumps({"bolgeler": [KARE]}), encoding="utf-8")
    ayarlar.bolge_dosyasi = str(dosya)
    s = Sunucu("sunucu-1", ayarlar, fabrika)
    try:
        s.adim()
        assert s.rol == AKTIF
        for seq, x in ((1, 39.3), (2, 39.31), (3, 39.45)):
            r.xadd(cfg.STREAM_TELEMETRI, {"veri": json.dumps(paket(seq, x, 32.5))})
        for _ in range(3):
            s.adim()
        cikti = [json.loads(v["sonuc"]) for _, v in r.xrange(cfg.STREAM_ISLENMIS)]
        assert [[b["kod"] for b in c["bulgular"] if b["kod"] in BOLGE_KODLARI] for c in cikti] == [
            [],
            [],
            ["YASAK_BOLGE"],
        ]
        assert cikti[-1]["seviye"] == KRITIK
    finally:
        s.bitir.set()


def test_hatali_bolge_dosyasi_sunucuyu_baslatmaz(tmp_path, ayarlar, fabrika):
    dosya = tmp_path / "bolgeler.json"
    dosya.write_text('{"bolgeler": [{"tur": "yasak", "poligon": []}]}', encoding="utf-8")
    ayarlar.bolge_dosyasi = str(dosya)
    with pytest.raises(BolgeHatasi):
        Sunucu("sunucu-1", ayarlar, fabrika)


def test_cfg_ortam_degiskeni(monkeypatch):
    monkeypatch.setenv("IHA_BOLGE_DOSYASI", "/tmp/x.json")
    assert cfg.Ayarlar().bolge_dosyasi == "/tmp/x.json"
