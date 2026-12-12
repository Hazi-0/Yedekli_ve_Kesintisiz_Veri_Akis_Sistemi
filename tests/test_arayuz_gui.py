"""Masaüstü arayüzünün ekransız (Xvfb) testleri.

Ekran yoksa (DISPLAY tanımsız) veya tkinter/customtkinter kurulu değilse atlanır.
CI'da ``xvfb-run`` ile çalıştırılır.
"""

import os
import time

import pytest

if not os.environ.get("DISPLAY"):
    pytest.skip("ekran yok (DISPLAY tanımsız)", allow_module_level=True)
pytest.importorskip("tkinter")
pytest.importorskip("customtkinter")

from iha import arayuz  # noqa: E402
from iha import config as cfg  # noqa: E402
from iha.izleme import SunucuDurumu  # noqa: E402


@pytest.fixture
def uygulama(ayarlar, fabrika, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = arayuz.Uygulama(ayarlar, redis_fabrika=fabrika, dinleyici_baslat=False)
    app.withdraw()
    yield app
    app._kapat()


def isle(app, *olaylar):
    for o in olaylar:
        app.kuyruk.put(o)
    app._dongu()
    app.update_idletasks()


def sonuc(seq, iha="IHA-1", sunucu="sunucu-1", **ek):
    v = {"ts": time.time(), "seq": seq, "hiz": 200.0, "irtifa": 3000.0, "batarya": 80.0, "x": 39.5, "y": 32.5}
    return (
        "islenmis",
        {
            "veri": {**v, "iha_id": iha},
            "iha_id": iha,
            "bulgular": [],
            "seviye": "NORMAL",
            "sunucu": sunucu,
            "gecikme_s": 0.012,
            **ek,
        },
    )


def kume(**ek):
    return (
        "kume",
        {
            "lider": "sunucu-1",
            "sistem": "CALISIYOR",
            "sunucular": [SunucuDurumu(id="sunucu-1", rol="AKTIF"), SunucuDurumu(id="sunucu-2", rol="YEDEK")],
            **ek,
        },
    )


def test_canli_veri_kartlar_ve_mod(uygulama):
    isle(uygulama, ("baglanti", (True, "bağlı")), kume(), sonuc(1), sonuc(2))
    assert uygulama.lbl_mod.cget("text") == "NORMAL"
    assert uygulama.lbl_lider.cget("text") == "Lider: sunucu-1"
    assert set(uygulama.kartlar) == {"sunucu-1", "sunucu-2"}
    assert "AKTİF ★" in uygulama.kartlar["sunucu-1"].rol.cget("text")
    assert "Gecikme: 12 ms" in uygulama.lbl_kaynak.cget("text")
    isle(uygulama, sonuc(3, menzil={"kalan_s": 600, "donus_s": 120, "mesafe_km": 6.7}))
    assert "Kalan 10.0 dk • Eve 2.0 dk (6.7 km)" in uygulama.lbl_kaynak.cget("text")


def test_bolumlemeli_kume_ve_gecis(uygulama):
    isle(
        uygulama,
        ("baglanti", (True, "bağlı")),
        kume(
            lider="sunucu-1, sunucu-2",
            shard_sayisi=3,
            shard_liderleri={0: "sunucu-1", 1: "sunucu-2", 2: "sunucu-1"},
            bolumleme={"nesil": 1, "durum": "GECIS", "onceki_sayi": 2},
        ),
    )
    metin = uygulama.lbl_lider.cget("text")
    assert "Shard liderleri: 0:sunucu-1  1:sunucu-2  2:sunucu-1" in metin
    assert "yeniden bölümleme: 2 → 3" in metin


def test_acil_stop_onayla_ve_iptal(uygulama, r, monkeypatch):
    class Dialog:
        cevap = "iptal"

        def __init__(self, *a, **k):
            pass

        def get_input(self):
            return Dialog.cevap

    monkeypatch.setattr(arayuz.ctk, "CTkInputDialog", Dialog)
    uygulama._acil_stop()
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) is None
    assert "iptal" in uygulama.lbl_durum.cget("text")
    Dialog.cevap = "onay"
    uygulama._acil_stop()
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "DURDURULDU"
    uygulama._devam()
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "CALISIYOR"


def test_csv_kaydi(uygulama, tmp_path):
    uygulama._kayit_degistir()
    isle(uygulama, sonuc(1), sonuc(2), sonuc(3))
    uygulama._kayit_degistir()
    dosyalar = list((tmp_path / "kayitlar").glob("ucus_*.csv"))
    assert len(dosyalar) == 1
    assert len(dosyalar[0].read_text(encoding="utf-8").strip().splitlines()) == 4  # başlık + 3 satır


def test_olay_gunlugu(uygulama):
    isle(uygulama, ("olay", {"tur": "FAILOVER", "mesaj": "FAILOVER: sunucu-1 -> sunucu-2", "zaman": time.time()}))
    assert "FAILOVER: sunucu-1 -> sunucu-2" in uygulama.gunluk.get("1.0", "end")


def test_rota_sekmesinde_bolgeler(ayarlar, fabrika, tmp_path, monkeypatch):
    import json

    monkeypatch.chdir(tmp_path)
    dosya = tmp_path / "b.json"
    kare = [[39.4, 32.4], [39.4, 32.6], [39.6, 32.6], [39.6, 32.4]]
    dosya.write_text(
        json.dumps({"bolgeler": [{"ad": "K", "tur": "yasak", "poligon": kare}, {"tur": "izinli", "poligon": kare}]})
    )
    ayarlar.bolge_dosyasi = str(dosya)
    app = arayuz.Uygulama(ayarlar, redis_fabrika=fabrika, dinleyici_baslat=False)
    app.withdraw()
    try:
        assert [b.tur for b in app.rota.bolgeler] == ["yasak", "izinli"]
        app.rota._bolgeleri_ciz(lambda en, boy: (boy * 10, en * 10))
        assert len(app.rota.canvas.find_withtag("bolge")) == 2
    finally:
        app._kapat()
    # Hatalı dosya arayüzü düşürmez.
    ayarlar.bolge_dosyasi = str(tmp_path / "yok.json")
    app = arayuz.Uygulama(ayarlar, redis_fabrika=fabrika, dinleyici_baslat=False)
    app.withdraw()
    try:
        assert app.rota.bolgeler == []
    finally:
        app._kapat()


def test_lider_metninde_sessiz_ihalar():
    assert "Veri gelmiyor: IHA-2, IHA-3" in arayuz.lider_metni({"lider": "s1", "sessiz_ihalar": ["IHA-2", "IHA-3"]})
    assert "Veri gelmiyor" not in arayuz.lider_metni({"lider": "s1", "sessiz_ihalar": []})


def test_lider_metninde_yakin_ciftler():
    assert "Yakınlaşma: IHA-1↔IHA-2" in arayuz.lider_metni({"lider": "s1", "yakin_ciftler": [["IHA-1", "IHA-2"]]})
