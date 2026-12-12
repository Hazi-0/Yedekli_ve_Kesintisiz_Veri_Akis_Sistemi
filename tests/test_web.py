import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from iha import config as cfg
from iha.web import web_sunucusu


@pytest.fixture
def web(ayarlar, fabrika):
    olusturulanlar = []

    def _baslat(token=None):
        httpd, yay = web_sunucusu("127.0.0.1", 0, ayarlar, redis_fabrika=fabrika, token=token)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        olusturulanlar.append((httpd, yay))
        return f"http://127.0.0.1:{httpd.server_address[1]}", yay

    yield _baslat
    for httpd, yay in olusturulanlar:
        yay.durdur()
        httpd.shutdown()
        httpd.server_close()


def komut(url, ad, token=None):
    istek = urllib.request.Request(
        url + "/api/komut", data=json.dumps({"komut": ad}).encode(), headers={"Content-Type": "application/json"}
    )
    if token:
        istek.add_header("X-IHA-Token", token)
    try:
        with urllib.request.urlopen(istek, timeout=3) as y:
            return y.status, json.loads(y.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_sayfa_ve_durum(web):
    url, _ = web()
    sayfa = urllib.request.urlopen(url + "/", timeout=3).read().decode()
    assert "Yedekli Kesintisiz Veri Akışı" in sayfa and "EventSource" in sayfa
    d = json.loads(urllib.request.urlopen(url + "/api/durum", timeout=3).read())
    assert d["komut_yetkili"] is True
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(url + "/yok", timeout=3)


def test_yerel_komutlar(web, r):
    url, _ = web()
    assert komut(url, "stop")[0] == 200
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "DURDURULDU"
    assert komut(url, "devam")[0] == 200
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "CALISIYOR"
    assert komut(url, "rm -rf")[0] == 400


def test_token_zorunlu(web, r):
    url, _ = web(token="gizli")
    assert komut(url, "stop")[0] == 403
    assert komut(url, "stop", token="yanlis")[0] == 403
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) is None
    assert komut(url, "stop", token="gizli")[0] == 200


def test_sse_akisi(web, r):
    url, yay = web()
    olaylar = []

    def oku():
        with urllib.request.urlopen(url + "/akis", timeout=5) as y:
            tur = None
            for satir in y:
                satir = satir.decode().strip()
                if satir.startswith("event:"):
                    tur = satir.split(":", 1)[1].strip()
                elif satir.startswith("data:") and tur:
                    olaylar.append((tur, json.loads(satir.split(":", 1)[1])))
                    if tur == "islenmis":
                        return

    t = threading.Thread(target=oku, daemon=True)
    t.start()
    bitis = time.time() + 5
    while time.time() < bitis and t.is_alive():
        r.publish(cfg.KANAL_ISLENMIS, json.dumps({"veri": {"seq": 1, "iha_id": "IHA-7"}, "bulgular": []}))
        time.sleep(0.1)
    t.join(1)
    turler = {t for t, _ in olaylar}
    assert "islenmis" in turler and "baglanti" in turler
    assert any(v.get("veri", {}).get("iha_id") == "IHA-7" for t, v in olaylar if t == "islenmis")


def test_gomulu_leaflet_ve_harita_ayari(web, monkeypatch):
    url, _ = web()
    js = urllib.request.urlopen(url + "/vendor/leaflet/leaflet.js", timeout=3)
    assert js.headers["Content-Type"].startswith("text/javascript") and b"Leaflet" in js.read()[:400]
    for kotu in ("/vendor/../web.py", "/vendor/leaflet/LICENSE", "/vendor/%2e%2e/web.py"):
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(url + kotu, timeout=3)
    d = json.loads(urllib.request.urlopen(url + "/api/durum", timeout=3).read())
    assert d["harita"]["katman"].startswith("https://")
    monkeypatch.setenv("IHA_HARITA_KATMANI", "kapali")
    d = json.loads(urllib.request.urlopen(url + "/api/durum", timeout=3).read())
    assert d["harita"]["katman"] == ""


def ham_komut(url, govde=b'{"komut": "stop"}', **basliklar):
    import http.client
    from urllib.parse import urlparse

    u = urlparse(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=3)
    c.request("POST", "/api/komut", body=govde, headers=basliklar)
    y = c.getresponse()
    kod = y.status
    y.read()
    c.close()
    return kod


def test_csrf_korumasi(web, r):
    url, _ = web()
    host = url.split("://", 1)[1]
    # Başka sitenin sayfasından gelebilecek "basit" istek (ön kontrol yok)
    assert ham_komut(url, **{"Content-Type": "text/plain"}) == 403
    assert ham_komut(url, **{"Content-Type": "application/json", "Origin": "https://kotu.example"}) == 403
    assert ham_komut(url, **{"Content-Type": "application/json", "Origin": "null"}) == 403
    # DNS rebinding: yerel olmayan Host adı
    assert ham_komut(url, **{"Content-Type": "application/json", "Host": "kotu.example:80"}) == 403
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) is None
    # Aynı kaynaktan gelen meşru istek
    assert ham_komut(url, **{"Content-Type": "application/json", "Origin": f"http://{host}"}) == 200
    assert r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "DURDURULDU"


def test_hatali_istekler_cokertmez(web):
    url, _ = web(token="gizli")
    j = {"Content-Type": "application/json"}
    assert ham_komut(url, **j, **{"X-IHA-Token": "yanl\xe9s"}) == 403
    assert ham_komut(url, govde=b"[1,2]", **j, **{"X-IHA-Token": "gizli"}) == 400
    assert ham_komut(url, govde=b"\xff\xfe", **j, **{"X-IHA-Token": "gizli"}) == 400


def test_guvenlik_basliklari(web):
    url, _ = web()
    with urllib.request.urlopen(url + "/", timeout=3) as y:
        assert "frame-ancestors 'none'" in y.headers["Content-Security-Policy"]
        assert y.headers["X-Frame-Options"] == "DENY"


def test_azami_akis_baglantisi(web, monkeypatch):
    from iha import web as web_mod

    monkeypatch.setattr(web_mod, "AZAMI_ISTEMCI", 0)
    url, _ = web()
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(url + "/akis", timeout=3)
    assert e.value.code == 503


def test_bolgeler_durumda_doner(web, ayarlar, tmp_path):
    dosya = tmp_path / "b.json"
    dosya.write_text(
        json.dumps({"bolgeler": [{"ad": "<b>X</b>", "tur": "yasak", "poligon": [[39, 32], [39, 33], [40, 33]]}]}),
        encoding="utf-8",
    )
    ayarlar.bolge_dosyasi = str(dosya)
    url, _ = web()
    d = json.loads(urllib.request.urlopen(url + "/api/durum", timeout=3).read())
    assert d["bolgeler"] == [
        {"ad": "<b>X</b>", "tur": "yasak", "poligon": [[39.0, 32.0], [39.0, 33.0], [40.0, 33.0]], "tampon_m": 500.0}
    ]
    sayfa = urllib.request.urlopen(url + "/", timeout=3).read().decode()
    assert "L.polygon" in sayfa and "textContent" in sayfa


def test_hatali_bolge_dosyasi_web_i_dusurmez(web, ayarlar, tmp_path):
    ayarlar.bolge_dosyasi = str(tmp_path / "yok.json")
    url, _ = web()
    d = json.loads(urllib.request.urlopen(url + "/api/durum", timeout=3).read())
    assert d["bolgeler"] == []


def test_rapor_ve_csv_indirme(web, r):
    url, _ = web()
    for seq in range(1, 4):
        v = {"iha_id": "IHA-1", "ts": 1000.0 + seq, "seq": seq, "hiz": 200.0, "irtifa": 3000.0}
        v.update(batarya=80.0, x=39.5, y=32.5)
        s = {
            "veri": v,
            "iha_id": "IHA-1",
            "seviye": "UYARI",
            "bulgular": [{"kod": "K", "seviye": "UYARI", "mesaj": "a,b"}],
        }
        r.xadd(cfg.STREAM_ISLENMIS, {"veri": json.dumps(v), "sonuc": json.dumps(s)})
    y = urllib.request.urlopen(url + "/api/rapor.html", timeout=5)
    assert y.headers["Content-Disposition"].startswith('attachment; filename="ucus_raporu_')
    sayfa = y.read().decode()
    assert "<h2>IHA-1</h2>" in sayfa and "web arayüzü" in sayfa
    y = urllib.request.urlopen(url + "/api/kayit.csv", timeout=5)
    assert y.headers["Content-Type"].startswith("text/csv")
    import csv
    import io

    satirlar = list(csv.DictReader(io.StringIO(y.read().decode())))
    assert [s["seq"] for s in satirlar] == ["1", "2", "3"] and satirlar[0]["bulgular"] == "a,b"
    sayfa = urllib.request.urlopen(url + "/", timeout=3).read().decode()
    assert 'href="api/rapor.html"' in sayfa and 'href="api/kayit.csv"' in sayfa


def test_indirme_redis_yokken_503(ayarlar):
    from iha.web import web_sunucusu

    def kopuk():
        raise ConnectionError("yok")

    httpd, yay = web_sunucusu("127.0.0.1", 0, ayarlar, redis_fabrika=kopuk)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/api/kayit.csv", timeout=5)
        assert e.value.code == 503
    finally:
        yay.durdur()
        httpd.shutdown()
        httpd.server_close()
