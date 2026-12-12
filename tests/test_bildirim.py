import json
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from iha import config as cfg
from iha.bildirim import (
    Bildirici,
    BildirimAyarlari,
    _gizle,
    dinle,
    govde,
    http_gonder,
    olaydan,
    paketten,
)
from iha.sunucu import olay_yayinla


def ayar(**kw):
    a = BildirimAyarlari(webhooklar=["http://ornek/kanca"], olaylar={"FAILOVER", "STOP"}, seviye="KRITIK")
    a.aralik_s = 60.0
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def sonuc(kod="YASAK_BOLGE", seviye="KRITIK", iha="IHA-1", seq=5):
    return {
        "iha_id": iha,
        "veri": {"seq": seq, "x": 39.5, "y": 32.5},
        "bulgular": [{"kod": kod, "seviye": seviye, "mesaj": "Yasak bölgeye girildi: Kare"}],
        "seviye": seviye,
        "sunucu": "sunucu-1",
    }


def test_olay_suzme():
    assert olaydan({"tur": "LIDER", "mesaj": "x"}, {"FAILOVER"}) is None
    b = olaydan({"tur": "FAILOVER", "sunucu": "s2", "mesaj": "devraldı"}, {"FAILOVER"})
    assert b is not None and b.seviye == "KRITIK" and "s2" in b.metin


def test_paket_seviye_esigi():
    assert [b.anahtar for b in paketten(sonuc(), "KRITIK")] == ["anomali:IHA-1:YASAK_BOLGE"]
    assert paketten(sonuc(seviye="UYARI"), "KRITIK") == []
    assert len(paketten(sonuc(seviye="UYARI"), "UYARI")) == 1
    assert paketten(sonuc(), "KAPALI") == []
    assert "39.50000, 32.50000" in paketten(sonuc(), "KRITIK")[0].metin


def test_govde_bicimleri():
    b = paketten(sonuc(), "KRITIK")[0]
    assert set(govde("https://hooks.slack.com/services/a/b/c", b)) == {"text"}
    assert set(govde("https://discord.com/api/webhooks/1/x", b)) == {"content"}
    assert set(govde("https://firma.webhook.office.com/webhookb2/x", b)) == {"text"}
    # Alan adı yolda ya da başka bir alan adının parçası olarak geçiyorsa tanınmaz.
    assert "bildirim" in govde("https://kotu.com/hooks.slack.com/x", b)
    assert "bildirim" in govde("https://hooks.slack.com.kotu.com/x", b)
    assert "bildirim" in govde("https://notdiscord.com/api/webhooks/1", b)
    genel = govde("https://ornek.com/kanca", b)
    assert genel["bildirim"]["seviye"] == "KRITIK" and genel["bildirim"]["ayrinti"]["iha_id"] == "IHA-1"


def test_gizle_sirri_loglamaz():
    assert _gizle("https://hooks.slack.com/services/T0/B0/GIZLI?x=1") == "https://hooks.slack.com/…"


def test_siklik_siniri_redis_ile_paylasilir(r):
    gonderilen = []
    a, b = (Bildirici(ayar(), r, lambda u, g, t: gonderilen.append(g)) for _ in range(2))
    govde_ = json.dumps(sonuc())
    assert a.isle(cfg.KANAL_ISLENMIS, govde_) == 1
    # Aynı bulgu, ikinci bildirim sürecinden de olsa aralık dolmadan tekrar gönderilmez.
    assert b.isle(cfg.KANAL_ISLENMIS, govde_) == 0 and b.sinirlanan == 1
    # Başka İHA ya da başka bulgu ayrı sayılır.
    assert a.isle(cfg.KANAL_ISLENMIS, json.dumps(sonuc(iha="IHA-2"))) == 1
    assert a.isle(cfg.KANAL_ISLENMIS, "bozuk{") == 0
    assert a.isle("baska", govde_) == 0


def test_redis_yoksa_yerel_sinir():
    gonderici = []
    b = Bildirici(ayar(aralik_s=0.2), None, lambda u, g, t: gonderici.append(g))
    s = json.dumps(sonuc())
    assert b.isle(cfg.KANAL_ISLENMIS, s) == 1
    assert b.isle(cfg.KANAL_ISLENMIS, s) == 0
    time.sleep(0.25)
    assert b.isle(cfg.KANAL_ISLENMIS, s) == 1


def test_gonderim_yeniden_dener_ve_kalici_hatada_vazgecer(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    denemeler = []

    def gecici(url, g, t):
        denemeler.append(url)
        if len(denemeler) < 3:
            raise OSError("bağlantı reddedildi")

    b = Bildirici(ayar(), None, gecici)
    b.gonder(paketten(sonuc(), "KRITIK")[0])
    assert len(denemeler) == 3 and b.gonderilen == 1 and b.basarisiz == 0

    kalici = []

    def yasak(url, g, t):
        kalici.append(url)
        raise urllib.error.HTTPError(url, 404, "yok", {}, None)

    b2 = Bildirici(ayar(), None, yasak)
    b2.gonder(paketten(sonuc(), "KRITIK")[0])
    assert len(kalici) == 1 and b2.basarisiz == 1


class _Alici(BaseHTTPRequestHandler):
    gelenler: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers["Content-Length"])
        type(self).gelenler.append(json.loads(self.rfile.read(n)))
        self.send_response(204)
        self.end_headers()


@pytest.fixture
def alici():
    _Alici.gelenler = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Alici)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/kanca", _Alici.gelenler
    httpd.shutdown()
    httpd.server_close()


def test_http_gonder(alici):
    url, gelenler = alici
    http_gonder(url, {"text": "merhaba"}, 3)
    assert gelenler == [{"text": "merhaba"}]


def test_uctan_uca_redis_kanallarindan_webhooka(alici, fabrika, r, ayarlar):
    url, gelenler = alici
    bildirici = Bildirici(ayar(webhooklar=[url]))
    bitir = threading.Event()
    bildirici.baslat()
    t = threading.Thread(target=dinle, args=(bildirici, ayarlar, bitir, fabrika), daemon=True)
    t.start()
    try:
        son = time.time() + 5
        while time.time() < son and bildirici.r is None:
            time.sleep(0.02)
        time.sleep(0.2)  # abonelik kurulsun
        olay_yayinla(r, "FAILOVER", "sunucu-2", "Lider düştü, devralındı")
        olay_yayinla(r, "LIDER", "sunucu-2", "bildirilmez")
        r.publish(cfg.KANAL_ISLENMIS, json.dumps(sonuc()))
        r.publish(cfg.KANAL_ISLENMIS, json.dumps(sonuc(seq=6)))  # sıklık sınırına takılır
        son = time.time() + 5
        while time.time() < son and len(gelenler) < 2:
            time.sleep(0.05)
        time.sleep(0.2)
        metinler = [g["text"] for g in gelenler]
        assert len(metinler) == 2, metinler
        assert any("FAILOVER" in m for m in metinler) and any("YASAK_BOLGE" in m for m in metinler)
    finally:
        bitir.set()
        bildirici.durdur()
        t.join(3)


def test_deneme_komutu(alici, capsys):
    from iha.bildirim import main

    url, gelenler = alici
    with pytest.raises(SystemExit) as e:
        main(["--webhook", url, "--dene"])
    assert e.value.code == 0 and "Deneme" in gelenler[0]["text"]


def test_sessiz_iha_olayi_varsayilan_olarak_bildirilir():
    from iha.bildirim import VARSAYILAN_OLAYLAR

    izinli = set(VARSAYILAN_OLAYLAR.split(","))
    b = olaydan({"tur": "IHA_SESSIZ", "sunucu": "s1", "mesaj": "IHA-2: 6 sn'dir telemetri gelmiyor"}, izinli)
    assert b is not None and b.seviye == "KRITIK"
    d = olaydan({"tur": "IHA_DONDU", "sunucu": "s1", "mesaj": "IHA-2: telemetri yeniden geliyor"}, izinli)
    assert d is not None and d.seviye == "BILGI" and d.duz_metin().startswith("🔵")
