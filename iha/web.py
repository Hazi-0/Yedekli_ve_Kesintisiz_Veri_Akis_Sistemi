"""Tarayıcı tabanlı uzaktan izleme arayüzü (yalnızca standart kütüphane).

    python -m iha web --port 8080            # http://127.0.0.1:8080

* ``GET /``            tek sayfalık arayüz
* ``GET /akis``        Server-Sent Events: işlenmiş paketler, olaylar, küme durumu
* ``GET /api/durum``   anlık küme durumu (JSON)
* ``GET /api/rapor.html`` uçuş raporu (indirme), ``GET /api/kayit.csv`` işlenmiş kayıt
* ``POST /api/komut``  ``{"komut": "stop" | "devam" | "devret"}``

Komutlar sistemi durdurabildiği için varsayılan olarak yalnızca 127.0.0.1'de
dinlenir. Başka makinelerden erişim açılacaksa (``--host 0.0.0.0``) komutlar
için ``IHA_WEB_TOKEN`` tanımlanmalıdır; tanımlı değilse komutlar reddedilir.
"""

from __future__ import annotations

import argparse
import collections
import csv
import hmac
import io
import json
import logging
import os
import queue
import threading
import time
from dataclasses import asdict, is_dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any

from . import config as cfg
from . import kayit as kayit_mod
from . import komut as komut_mod
from . import rapor
from .arayuz_model import RedisDinleyici
from .bolge import Bolge, BolgeHatasi, bolgeleri_yukle
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan

log = logging.getLogger("iha.web")

ISTEMCI_KUYRUK = 500
KALP_ATISI_S = 15.0
# Aynı anda en fazla bu kadar canlı akış (SSE) bağlantısı; fazlası 503 alır.
AZAMI_ISTEMCI = int(os.environ.get("IHA_WEB_AZAMI_ISTEMCI", "100"))
# İndirilen rapor/CSV için okunacak en fazla işlenmiş kayıt
AZAMI_INDIRME = 50_000
YEREL_ADLAR = {"127.0.0.1", "localhost", "::1"}
# Sayfa yalnızca kendi kaynağından betik/bağlantı kullanır; harita karoları için https görüntülere izin var.
CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https: http:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'none'"
)


def _host_adi(deger: str) -> str:
    """``Host`` / ``Origin`` değerinden yalnızca makine adını çıkarır."""
    deger = deger.strip().lower()
    if "://" in deger:
        deger = deger.split("://", 1)[1]
    deger = deger.split("/", 1)[0]
    if deger.startswith("["):  # [::1]:8080
        return deger[1:].split("]", 1)[0]
    return deger.rsplit(":", 1)[0] if deger.count(":") == 1 else deger


def _jsonla(veri: Any) -> Any:
    if is_dataclass(veri) and not isinstance(veri, type):
        d = asdict(veri)
        if hasattr(veri, "cevrimici"):
            d["cevrimici"] = veri.cevrimici
        return d
    if isinstance(veri, dict):
        return {k: _jsonla(v) for k, v in veri.items()}
    if isinstance(veri, (list, tuple)):
        return [_jsonla(v) for v in veri]
    return veri


class Yayinlayici:
    """Tek Redis dinleyicisinden gelenleri tüm SSE istemcilerine dağıtır."""

    def __init__(self, ayarlar: cfg.Ayarlar, redis_fabrika: Any = None) -> None:
        self.kaynak: queue.Queue = queue.Queue()
        self.dinleyici = RedisDinleyici(self.kaynak, ayarlar, redis_fabrika)
        self._istemciler: set[queue.Queue] = set()
        self._kilit = threading.Lock()
        self.son_kume: dict[str, Any] = {}
        self.son_olaylar: collections.deque = collections.deque(maxlen=50)
        self.bagli = False
        self.bitir = threading.Event()
        self._thread = threading.Thread(target=self._dagit, daemon=True, name="web-dagitici")

    def baslat(self) -> None:
        self.dinleyici.start()
        self._thread.start()

    def durdur(self) -> None:
        self.bitir.set()
        self.dinleyici.bitir.set()

    def abone_ol(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=ISTEMCI_KUYRUK)
        with self._kilit:
            self._istemciler.add(q)
        if self.son_kume:
            q.put_nowait(("kume", self.son_kume))
        q.put_nowait(("baglanti", {"bagli": self.bagli}))
        for o in list(self.son_olaylar):
            q.put_nowait(("olay", o))
        return q

    def abonelikten_cik(self, q: queue.Queue) -> None:
        with self._kilit:
            self._istemciler.discard(q)

    @property
    def istemci_sayisi(self) -> int:
        return len(self._istemciler)

    def _dagit(self) -> None:
        while not self.bitir.is_set():
            try:
                tur, veri = self.kaynak.get(timeout=0.5)
            except queue.Empty:
                continue
            if tur == "kume":
                veri = _jsonla(veri)
                self.son_kume = veri
            elif tur == "olay":
                self.son_olaylar.append(veri)
            elif tur == "baglanti":
                self.bagli = bool(veri[0])
                veri = {"bagli": veri[0], "mesaj": veri[1]}
            with self._kilit:
                hedefler = list(self._istemciler)
            for q in hedefler:
                try:
                    q.put_nowait((tur, veri))
                except queue.Full:
                    # Yavaş istemci: en eskiyi at, yenisini koy (canlı veri önemli)
                    try:
                        q.get_nowait()
                        q.put_nowait((tur, veri))
                    except (queue.Empty, queue.Full):
                        pass


VARSAYILAN_HARITA = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
STATIK_TURLER = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".png": "image/png"}


def _sayfa() -> bytes:
    return resources.files("iha").joinpath("web_static/index.html").read_bytes()


def _statik(yol: str) -> tuple[bytes, str] | None:
    """``/vendor/...`` altındaki gömülü dosyaları güvenli şekilde döner."""
    parcalar = [p for p in yol.split("/") if p]
    if len(parcalar) < 2 or parcalar[0] != "vendor" or any(p in ("..", ".") or "\\" in p for p in parcalar):
        return None
    uzanti = "." + parcalar[-1].rsplit(".", 1)[-1] if "." in parcalar[-1] else ""
    if uzanti not in STATIK_TURLER:
        return None
    dosya = resources.files("iha").joinpath("web_static", *parcalar)
    if not dosya.is_file():
        return None
    return dosya.read_bytes(), STATIK_TURLER[uzanti]


def harita_ayarlari() -> dict[str, str]:
    """Rota için harita altlığı. ``IHA_HARITA_KATMANI=kapali`` ile kapatılır (çevrimdışı)."""
    katman = os.environ.get("IHA_HARITA_KATMANI", VARSAYILAN_HARITA)
    if katman.lower() in ("", "kapali", "0", "off"):
        return {"katman": "", "atif": ""}
    atif = os.environ.get("IHA_HARITA_ATIF", "© OpenStreetMap katkıda bulunanlar")
    return {"katman": katman, "atif": atif}


def _bolge_nesneleri(ayarlar: cfg.Ayarlar) -> list[Bolge]:
    if not ayarlar.bolge_dosyasi:
        return []
    try:
        return bolgeleri_yukle(ayarlar.bolge_dosyasi, ayarlar.bolge_tampon_m)
    except BolgeHatasi as e:
        log.warning("Bölgeler yüklenemedi: %s", e)
        return []


def bolge_listesi(ayarlar: cfg.Ayarlar) -> list[dict[str, Any]]:
    """Haritada çizilecek coğrafi sınırlar; dosya hatalıysa uyarı verip boş döner."""
    return [b.sozluk() for b in _bolge_nesneleri(ayarlar)]


def isleyici_olustur(
    yayinlayici: Yayinlayici, ayarlar: cfg.Ayarlar, token: str | None, redis_fabrika: Any = None
) -> type:
    sayfa = _sayfa()
    bolgeler = bolge_listesi(ayarlar)

    class Isleyici(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def _gonder(self, kod: int, tur: str, govde: bytes, dosya_adi: str | None = None) -> None:
            self.send_response(kod)
            self.send_header("Content-Type", tur)
            if dosya_adi:
                self.send_header("Content-Disposition", f'attachment; filename="{dosya_adi}"')
            self.send_header("Content-Length", str(len(govde)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if tur.startswith("text/html"):
                self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            self.wfile.write(govde)

        def _json(self, kod: int, veri: Any) -> None:
            self._gonder(kod, "application/json; charset=utf-8", json.dumps(veri, ensure_ascii=False).encode())

        def do_GET(self) -> None:  # noqa: N802
            yol = self.path.split("?", 1)[0]
            if yol in ("/", "/index.html"):
                self._gonder(200, "text/html; charset=utf-8", sayfa)
            elif yol == "/akis":
                self._akis()
            elif yol == "/api/durum":
                self._json(
                    200,
                    {
                        "bagli": yayinlayici.bagli,
                        "kume": yayinlayici.son_kume,
                        "komut_yetkili": token is not None or self._yerel(),
                        "harita": harita_ayarlari(),
                        "bolgeler": bolgeler,
                    },
                )
            elif yol in ("/api/rapor.html", "/api/kayit.csv"):
                self._indir(yol)
            elif yol.startswith("/vendor/") and (statik := _statik(yol)) is not None:
                self._gonder(200, statik[1], statik[0])
            else:
                self._gonder(404, "text/plain; charset=utf-8", b"bulunamadi\n")

        def _indir(self, yol: str) -> None:
            """Uçuş raporu (HTML) veya işlenmiş kayıt (CSV) indirme."""
            r = redis_baglan(ayarlar.redis, redis_fabrika)
            if r is None:
                self._json(503, {"hata": "Redis bağlı değil"})
                return
            try:
                damga = time.strftime("%Y%m%d_%H%M")
                if yol.endswith(".html"):
                    kayitlar = rapor.redisten_oku(r, AZAMI_INDIRME)
                    bolge_nesneleri = _bolge_nesneleri(ayarlar)
                    govde = rapor.html_rapor(rapor.grupla(kayitlar), bolge_nesneleri, "web arayüzü").encode()
                    self._gonder(200, "text/html; charset=utf-8", govde, f"ucus_raporu_{damga}.html")
                else:
                    tampon = io.StringIO()
                    yazici = csv.DictWriter(tampon, fieldnames=kayit_mod.ALANLAR, extrasaction="ignore")
                    yazici.writeheader()
                    for _, alanlar in r.xrange(cfg.STREAM_ISLENMIS, count=AZAMI_INDIRME):
                        try:
                            yazici.writerow(kayit_mod.csv_satiri(json.loads(alanlar.get("sonuc") or "{}")))
                        except (json.JSONDecodeError, AttributeError):
                            continue
                    self._gonder(200, "text/csv; charset=utf-8", tampon.getvalue().encode(), f"ucus_{damga}.csv")
            finally:
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    pass

        def _yerel(self) -> bool:
            return self.client_address[0] in ("127.0.0.1", "::1")

        def _istek_guvenli(self) -> str | None:
            """Tarayıcı üzerinden yapılan saldırılara karşı komut isteğini denetler.

            * CSRF: Başka bir sitenin sayfası operatörün tarayıcısından
              ``/api/komut``'a istek atamasın diye ``Content-Type`` JSON olmalı
              (tarayıcı bunun için CORS ön kontrolü yapar, biz izin vermeyiz) ve
              ``Origin`` başlığı varsa bu sunucuyla aynı olmalı.
            * DNS rebinding: Anahtar yokken (yalnızca yerel komut) ``Host``
              başlığı yerel bir ad olmalı.
            Sorun yoksa None, varsa hata mesajı döner.
            """
            tur = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if tur != "application/json":
                return "Content-Type application/json olmalı"
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            if origin is not None and (origin == "null" or origin.strip().lower().split("://", 1)[-1] != host.lower()):
                return "farklı kaynaktan gelen istek"
            if token is None and _host_adi(host) not in YEREL_ADLAR:
                return "yerel olmayan Host başlığı"
            return None

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] != "/api/komut":
                self._gonder(404, "text/plain; charset=utf-8", b"bulunamadi\n")
                return
            try:
                uzunluk = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                uzunluk = -1
            if uzunluk < 0:
                self._json(400, {"hata": "geçersiz Content-Length"})
                return
            if uzunluk > 4096:
                self._json(413, {"hata": "istek çok büyük"})
                return
            if (sorun := self._istek_guvenli()) is not None:
                log.warning("Komut isteği reddedildi (%s): %s", self.client_address[0], sorun)
                self._json(403, {"hata": sorun})
                return
            try:
                istek = json.loads(self.rfile.read(uzunluk) or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._json(400, {"hata": "geçersiz JSON"})
                return
            if not isinstance(istek, dict):
                self._json(400, {"hata": "geçersiz istek"})
                return
            if token is not None:
                verilen = self.headers.get("X-IHA-Token", "")
                if not hmac.compare_digest(verilen.encode("utf-8", "surrogateescape"), token.encode()):
                    self._json(403, {"hata": "geçersiz anahtar"})
                    return
            elif not self._yerel():
                self._json(403, {"hata": "uzaktan komut için IHA_WEB_TOKEN tanımlanmalı"})
                return
            komut = istek.get("komut")
            if komut not in ("stop", "devam", "devret"):
                self._json(400, {"hata": "bilinmeyen komut"})
                return
            r = redis_baglan(ayarlar.redis, redis_fabrika)
            if r is None:
                self._json(503, {"hata": "Redis bağlı değil"})
                return
            kaynak = f"web:{self.client_address[0]}"
            try:
                if komut == "stop":
                    komut_mod.acil_stop(r, kaynak)
                elif komut == "devam":
                    komut_mod.devam(r, kaynak)
                else:
                    komut_mod.devret(r, kaynak=kaynak)
            except Exception as e:  # noqa: BLE001
                log.error("Komut gönderilemedi: %s", e)
                self._json(503, {"hata": "komut Redis'e yazılamadı"})
                return
            finally:
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    pass
            log.warning("Web üzerinden '%s' komutu gönderildi (%s).", komut, kaynak)
            self._json(200, {"tamam": True, "komut": komut})

        def _akis(self) -> None:
            if yayinlayici.istemci_sayisi >= AZAMI_ISTEMCI:
                self._gonder(503, "text/plain; charset=utf-8", b"cok fazla baglanti\n")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = yayinlayici.abone_ol()
            son_yazma = time.monotonic()
            try:
                while not yayinlayici.bitir.is_set():
                    try:
                        tur, veri = q.get(timeout=1.0)
                    except queue.Empty:
                        if time.monotonic() - son_yazma > KALP_ATISI_S:
                            self.wfile.write(b": kalp\n\n")
                            self.wfile.flush()
                            son_yazma = time.monotonic()
                        continue
                    govde = json.dumps(veri, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(f"event: {tur}\ndata: {govde}\n\n".encode())
                    self.wfile.flush()
                    son_yazma = time.monotonic()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                yayinlayici.abonelikten_cik(q)
                self.close_connection = True

    return Isleyici


def web_sunucusu(
    host: str, port: int, ayarlar: cfg.Ayarlar | None = None, redis_fabrika: Any = None, token: str | None = None
) -> tuple[ThreadingHTTPServer, Yayinlayici]:
    ayarlar = ayarlar or cfg.Ayarlar()
    yayinlayici = Yayinlayici(ayarlar, redis_fabrika)
    yayinlayici.baslat()
    httpd = ThreadingHTTPServer((host, port), isleyici_olustur(yayinlayici, ayarlar, token, redis_fabrika))
    httpd.daemon_threads = True
    return httpd, yayinlayici


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Tarayıcı tabanlı izleme arayüzü")
    p.add_argument("--host", default=os.environ.get("IHA_WEB_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("IHA_WEB_PORT", "8080")))
    a = p.parse_args(argv)
    ayarlar = cfg.Ayarlar()
    loglama_kur(ayarlar.log_seviyesi)
    token = os.environ.get("IHA_WEB_TOKEN") or None
    if a.host not in ("127.0.0.1", "localhost", "::1") and token is None:
        log.warning("Dış ağa açık ve IHA_WEB_TOKEN yok: izleme açık, komutlar yalnızca bu makineden kabul edilir.")
    httpd, yayinlayici = web_sunucusu(a.host, a.port, ayarlar, token=token)
    log.info("Web arayüzü: http://%s:%d", a.host, httpd.server_address[1])
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        yayinlayici.durdur()
        httpd.server_close()


if __name__ == "__main__":
    main()
