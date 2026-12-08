"""Aktif/yedek işleme sunucusu: lider seçimi, heartbeat ve otomatik failover.

Birden fazla sunucu aynı anda çalıştırılır (ör. ``sunucu-1`` ve ``sunucu-2``).
Hepsi Redis'te ``iha:lider`` anahtarı için yarışır; anahtarı ``SET NX PX``
ile alan sunucu AKTİF olur ve kirayı düzenli olarak yeniler. Aktif sunucu
çökerse kira süresi dolar ve yedek sunucu birkaç saniye içinde devralır.

Telemetri ``iha:telemetri`` Stream'inden tüketici grubu ile okunur ve ancak
işlendikten sonra ``XACK`` ile onaylanır. Aktif sunucu bir paketi işlerken
ölürse, paket onaylanmamış (pending) kalır; yeni lider ``XAUTOCLAIM`` ile bu
paketleri sahiplenip işler. Böylece failover sırasında veri kaybı olmaz.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import config as cfg
from . import telemetri as tm
from .anomali import KRITIK, CokluDedektor
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan_bekle

log = logging.getLogger("iha.sunucu")

AKTIF = "AKTIF"
YEDEK = "YEDEK"
OLAY_GECMISI = "iha:olay_gecmisi"
OLAY_GECMISI_UZUNLUK = 200


def olay_yayinla(r: Any, tur: str, sunucu: str, mesaj: str, **ek: Any) -> dict[str, Any]:
    olay = {"tur": tur, "sunucu": sunucu, "zaman": time.time(), "mesaj": mesaj, **ek}
    govde = json.dumps(olay, ensure_ascii=False)
    try:
        pipe = r.pipeline(transaction=False)
        pipe.publish(cfg.KANAL_OLAYLAR, govde)
        pipe.lpush(OLAY_GECMISI, govde)
        pipe.ltrim(OLAY_GECMISI, 0, OLAY_GECMISI_UZUNLUK - 1)
        pipe.execute()
    except Exception as e:  # noqa: BLE001
        log.debug("Olay yayınlanamadı: %s", e)
    return olay


TEKRAR_PENCERESI = 20000  # oturum başına hatırlanan son seq sayısı
TEKRAR_TTL_S = 24 * 3600


def _kimlik(veri: Any) -> tuple[str, int] | None:
    """Tekrar ayıklama için (anahtar, seq). Oturum bilgisi yoksa None (ayıklanmaz)."""
    if not isinstance(veri, dict) or not veri.get("oturum"):
        return None
    try:
        seq = int(veri["seq"])
    except (KeyError, TypeError, ValueError):
        return None
    return f"{cfg.ONEK_ISLENEN}{tm.iha_kimligi(veri)}:{veri['oturum']}", seq


class Sunucu:
    def __init__(
        self,
        sunucu_id: str,
        ayarlar: cfg.Ayarlar | None = None,
        redis_fabrika: Callable[[], Any] | None = None,
    ) -> None:
        self.id = sunucu_id
        self.ayarlar = ayarlar or cfg.Ayarlar()
        self._fabrika = redis_fabrika
        self.r: Any | None = None
        self.rol = YEDEK
        self.donem = 0
        self.bitir = threading.Event()
        self.dedektor = CokluDedektor()
        self._devret_bekle_kadar = 0.0
        self._son_heartbeat = 0.0
        self._son_sahiplenme = 0.0
        self._komut_ps: Any | None = None
        self.baslangic = time.time()
        # metrikler
        self.islenen = 0
        self.anomali_sayisi = 0
        self.liderlik_sayisi = 0
        self.sahiplenilen = 0
        self.reddedilen_yazma = 0
        self.atlanan_tekrar = 0
        self.redis_bagli = False

    # --- bağlantı ------------------------------------------------------------
    def _baglan(self) -> bool:
        if self.r is not None:
            return True
        self.r = redis_baglan_bekle(self.ayarlar.redis, durdur=self.bitir, fabrika=self._fabrika)
        if self.r is None:
            return False
        self.redis_bagli = True
        try:
            self.r.xgroup_create(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU, id="0", mkstream=True)
        except Exception as e:  # noqa: BLE001
            if "BUSYGROUP" not in str(e):
                raise
        self._komut_ps = self.r.pubsub(ignore_subscribe_messages=True)
        self._komut_ps.subscribe(cfg.KANAL_KOMUT)
        return True

    def _baglanti_koptu(self, e: Exception) -> None:
        log.warning("Redis bağlantısı koptu: %s", e)
        if self.rol == AKTIF:
            log.warning("Liderlik bırakıldı (Redis erişilemez).")
        self.rol = YEDEK
        self.redis_bagli = False
        for nesne in (self._komut_ps, self.r):
            try:
                if nesne is not None:
                    nesne.close()
            except Exception:  # noqa: BLE001
                pass
        self._komut_ps = None
        self.r = None

    # --- heartbeat -----------------------------------------------------------
    def heartbeat(self) -> None:
        assert self.r is not None
        anahtar = cfg.ANAHTAR_SUNUCU_ONEK + self.id
        pipe = self.r.pipeline(transaction=False)
        pipe.hset(
            anahtar,
            mapping={
                "id": self.id,
                "rol": self.rol,
                "donem": self.donem,
                "islenen": self.islenen,
                "anomali": self.anomali_sayisi,
                "kayip": self.dedektor.kayip_paket,
                "son_seq": self.dedektor.son_seq if self.dedektor.son_seq is not None else -1,
                "zaman": time.time(),
                "baslangic": self.baslangic,
                "host": socket.gethostname(),
                "pid": os.getpid(),
            },
        )
        pipe.expire(anahtar, self.ayarlar.failover.heartbeat_ttl_s)
        pipe.sadd(cfg.ANAHTAR_SUNUCU_KUMESI, self.id)
        pipe.execute()
        self._son_heartbeat = time.monotonic()

    # --- lider seçimi --------------------------------------------------------
    def liderlik_dene(self) -> None:
        assert self.r is not None
        kira = self.ayarlar.failover.lider_kira_ms
        if self.rol == AKTIF:
            if not self._kira_yenile(kira):
                self._dusur("Liderlik kirası kaybedildi")
            return
        if time.monotonic() < self._devret_bekle_kadar:
            return
        if self.r.set(cfg.ANAHTAR_LIDER, self.id, nx=True, px=kira):
            self._lider_ol()

    def _kira_yenile(self, kira_ms: int) -> bool:
        assert self.r is not None
        with self.r.pipeline() as pipe:
            try:
                pipe.watch(cfg.ANAHTAR_LIDER)
                if pipe.get(cfg.ANAHTAR_LIDER) != self.id:
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.pexpire(cfg.ANAHTAR_LIDER, kira_ms)
                pipe.execute()
                return True
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "WatchError":
                    return False
                raise

    def _lider_ol(self) -> None:
        assert self.r is not None
        onceki_lider = None
        self.donem = int(self.r.incr(cfg.ANAHTAR_LIDER_DONEMI))
        son = self.r.hget("iha:lider_bilgi", "id")
        if son and son != self.id:
            onceki_lider = son
        self.r.hset("iha:lider_bilgi", mapping={"id": self.id, "donem": self.donem, "zaman": time.time()})
        self.rol = AKTIF
        self.liderlik_sayisi += 1
        self._durumu_geri_yukle()
        if onceki_lider:
            mesaj = f"FAILOVER: {onceki_lider} -> {self.id} (dönem {self.donem})"
            log.warning(mesaj)
            olay_yayinla(self.r, "FAILOVER", self.id, mesaj, onceki=onceki_lider, donem=self.donem)
        else:
            mesaj = f"{self.id} AKTİF oldu (dönem {self.donem})"
            log.info(mesaj)
            olay_yayinla(self.r, "LIDER", self.id, mesaj, donem=self.donem)
        self.heartbeat()
        self._sahipsizleri_al()

    def _durumu_geri_yukle(self) -> None:
        """Önceki liderin kaldığı yeri okuyarak dedektörü 'sıcak' başlatır."""
        assert self.r is not None
        self.dedektor.sifirla()
        try:
            gorulen: set[str] = set()
            for _, alanlar in self.r.xrevrange(cfg.STREAM_ISLENMIS, count=500):
                try:
                    veri = json.loads(alanlar["veri"])
                    iha_id = tm.iha_kimligi(veri)
                    if iha_id in gorulen:
                        continue
                    self.dedektor.durum_yukle(veri)
                    gorulen.add(iha_id)
                except (KeyError, json.JSONDecodeError, tm.TelemetriHatasi):
                    continue
        except Exception as e:  # noqa: BLE001
            log.debug("Durum geri yüklenemedi: %s", e)

    def _dusur(self, neden: str) -> None:
        if self.rol != AKTIF:
            return
        self.rol = YEDEK
        log.warning("%s: %s YEDEK konumuna geçti.", neden, self.id)
        if self.r is not None:
            olay_yayinla(self.r, "YEDEK", self.id, f"{self.id} YEDEK oldu: {neden}", donem=self.donem)

    def liderligi_birak(self, neden: str, bekle_s: float | None = None) -> None:
        """Liderliği gönüllü bırakır (kapanış veya manuel devretme)."""
        if self.r is None or self.rol != AKTIF:
            return
        try:
            with self.r.pipeline() as pipe:
                pipe.watch(cfg.ANAHTAR_LIDER)
                if pipe.get(cfg.ANAHTAR_LIDER) == self.id:
                    pipe.multi()
                    pipe.delete(cfg.ANAHTAR_LIDER)
                    pipe.execute()
                else:
                    pipe.unwatch()
        except Exception as e:  # noqa: BLE001
            log.debug("Liderlik bırakılamadı: %s", e)
        if bekle_s is None:
            bekle_s = self.ayarlar.failover.lider_kira_ms / 1000.0
        self._devret_bekle_kadar = time.monotonic() + bekle_s
        self._dusur(neden)

    # --- işleme --------------------------------------------------------------
    def _sahipsizleri_al(self) -> None:
        """Ölen tüketicilerin onaylamadığı paketleri devralır ve işler."""
        assert self.r is not None
        self._son_sahiplenme = time.monotonic()
        baslangic = "0-0"
        min_bosta = self.ayarlar.failover.sahiplen_min_bosta_ms
        toplam = 0
        while True:
            sonuc = self.r.xautoclaim(
                cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU, self.id, min_bosta, baslangic, count=100
            )
            baslangic, mesajlar = sonuc[0], sonuc[1]
            if mesajlar:
                if not self._isle(mesajlar):
                    return
                toplam += len(mesajlar)
            if not mesajlar or baslangic in ("0-0", b"0-0"):
                break
        # Aynı kimlikle yeniden başlatıldıysak kendi bekleyen mesajlarımız
        kendi = self.r.xreadgroup(cfg.TUKETICI_GRUBU, self.id, {cfg.STREAM_TELEMETRI: "0"}, count=1000)
        for _, mesajlar in kendi or []:
            if mesajlar:
                if not self._isle(mesajlar):
                    return
                toplam += len(mesajlar)
        if toplam:
            self.sahiplenilen += toplam
            mesaj = f"{self.id}, yarım kalan {toplam} paketi devraldı ve işledi"
            log.warning(mesaj)
            olay_yayinla(self.r, "DEVRALMA", self.id, mesaj, adet=toplam)

    def _isle(self, mesajlar: list[tuple[str, dict[str, str]]]) -> bool:
        """Bir grup mesajı işler ve sonuçları tek bir atomik işlemle yazar.

        Sonuçların yazılması, son sıra numaralarının güncellenmesi ve ``XACK``
        aynı ``MULTI/EXEC`` içindedir; ``iha:lider`` ve ``iha:son_kimlik``
        anahtarları ``WATCH`` edilir:

        * Sunucu EXEC'ten önce ölürse hiçbiri uygulanmaz; paketler bekleyen
          listede kalır ve yeni lider onları bir kez işler.
        * Liderlik bu sırada başka sunucuya geçtiyse EXEC iptal olur; eski
          lider hiçbir şey yazamaz (fencing / "split-brain" koruması).
        * Üretici bir paketi iki kez gönderdiyse (ör. yanıtı kaybolan bir
          XADD'in yeniden denenmesi), ``(iha_id, oturum, seq)`` üçlüsü
          ``iha:islenen:<iha>:<oturum>`` kümesinde bulunur ve sonuç ikinci
          kez yazılmaz. Küme bir "su seviyesi" değil gerçek bir kümedir; bu
          sayede failover sonrası sırası karışan paketler yanlışlıkla
          tekrar sanılmaz.

        Yazma yapıldıysa True döner.
        """
        assert self.r is not None
        cozulmus: list[tuple[str, Any, str | None]] = []
        for mesaj_id, alanlar in mesajlar:
            if not alanlar:  # maxlen ile silinmiş, artık içeriği yok
                cozulmus.append((mesaj_id, None, None))
                continue
            ham = alanlar.get("veri")
            try:
                veri: Any = json.loads(ham) if ham is not None else None
            except (json.JSONDecodeError, TypeError):
                veri = ham
            cozulmus.append((mesaj_id, veri, ham))

        gruplar: dict[str, list[int]] = {}
        for _, veri, _ in cozulmus:
            k = _kimlik(veri)
            if k:
                gruplar.setdefault(k[0], []).append(k[1])

        try:
            with self.r.pipeline() as pipe:
                pipe.watch(cfg.ANAHTAR_LIDER, *gruplar)
                if pipe.get(cfg.ANAHTAR_LIDER) != self.id:
                    pipe.unwatch()
                    self._dusur("Yazmadan önce liderliğin kaybedildiği görüldü")
                    self.dedektor.sifirla()
                    return False
                islenmis: set[tuple[str, int]] = set()
                for anahtar, seqler in gruplar.items():
                    skorlar = pipe.zmscore(anahtar, [str(x) for x in seqler])
                    islenmis.update((anahtar, sq) for sq, sk in zip(seqler, skorlar, strict=True) if sk is not None)
                yazilacak, anomalili, tekrar, yeni = self._sonuclari_hazirla(cozulmus, islenmis)
                pipe.multi()
                for mesaj_id, cikti, govde in yazilacak:
                    if cikti is not None:
                        pipe.xadd(
                            cfg.STREAM_ISLENMIS,
                            {"veri": json.dumps(cikti["veri"], ensure_ascii=False), "sonuc": govde},
                            maxlen=self.ayarlar.failover.stream_maxlen,
                            approximate=True,
                        )
                        pipe.publish(cfg.KANAL_ISLENMIS, govde)
                        veri = cikti["veri"]
                        if "seq" in veri:
                            pipe.set(cfg.ANAHTAR_SON_SEQ, veri["seq"])
                            pipe.hset(cfg.ANAHTAR_SON_SEQ_IHA, cikti["iha_id"], veri["seq"])
                    pipe.xack(cfg.STREAM_TELEMETRI, cfg.TUKETICI_GRUBU, mesaj_id)
                for anahtar, seqler in yeni.items():
                    pipe.zadd(anahtar, {str(sq): sq for sq in seqler})
                    pipe.zremrangebyrank(anahtar, 0, -(TEKRAR_PENCERESI + 1))
                    pipe.expire(anahtar, TEKRAR_TTL_S)
                pipe.execute()
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ != "WatchError":
                raise
            self._dusur("Yazma sırasında liderlik başka sunucuya geçti")
            self.dedektor.sifirla()
            self.reddedilen_yazma += 1
            return False
        self.islenen += sum(1 for _, c, _ in yazilacak if c is not None)
        self.anomali_sayisi += anomalili
        if tekrar:
            self.atlanan_tekrar += tekrar
            log.info("%d tekrar gönderilmiş paket atlandı.", tekrar)
        return True

    def _sonuclari_hazirla(
        self, cozulmus: list[tuple[str, Any, str | None]], islenmis: set[tuple[str, int]]
    ) -> tuple[list[tuple[str, dict[str, Any] | None, str]], int, int, dict[str, list[int]]]:
        """Tekrarları ayıklar ve dedektörü çalıştırır.

        ``islenmis`` daha önce işlenmiş ``(anahtar, seq)`` çiftleridir; aynı grup
        içindeki tekrarlar da yerinde eklenerek ayıklanır.
        """
        yazilacak: list[tuple[str, dict[str, Any] | None, str]] = []
        yeni: dict[str, list[int]] = {}
        anomalili = tekrar = 0
        for mesaj_id, veri, ham in cozulmus:
            if veri is None and ham is None:
                yazilacak.append((mesaj_id, None, ""))
                continue
            k = _kimlik(veri)
            if k is not None:
                if k in islenmis:
                    tekrar += 1
                    yazilacak.append((mesaj_id, None, ""))
                    continue
                islenmis.add(k)
                yeni.setdefault(k[0], []).append(k[1])
            bulgular = self.dedektor.kontrol(veri)
            anomalili += bool(bulgular)
            cikti = {
                "veri": veri if isinstance(veri, dict) else {"ham": str(ham)},
                "iha_id": tm.iha_kimligi(veri),
                "bulgular": [b.sozluk() for b in bulgular],
                "seviye": (
                    KRITIK if any(b.seviye == KRITIK for b in bulgular) else ("UYARI" if bulgular else "NORMAL")
                ),
                "sunucu": self.id,
                "donem": self.donem,
                "islenme_zamani": time.time(),
                "stream_id": mesaj_id,
            }
            yazilacak.append((mesaj_id, cikti, json.dumps(cikti, ensure_ascii=False)))
            if bulgular:
                log.info(
                    "%s seq=%s: %s",
                    cikti["iha_id"],
                    veri.get("seq") if isinstance(veri, dict) else "?",
                    "; ".join(b.mesaj for b in bulgular),
                )
        return yazilacak, anomalili, tekrar, yeni

    def _komutlari_oku(self) -> None:
        if self._komut_ps is None:
            return
        while True:
            m = self._komut_ps.get_message(timeout=0)
            if not m:
                return
            if m.get("type") != "message":
                continue
            komut = str(m.get("data", "")).strip()
            hedef = ""
            if ":" in komut:
                komut, _, hedef = komut.partition(":")
            komut = komut.upper()
            if komut == "DEVRET" and self.rol == AKTIF and hedef in ("", self.id):
                log.warning("DEVRET komutu alındı, liderlik bırakılıyor.")
                self.liderligi_birak("Manuel devretme komutu")

    def adim(self) -> None:
        """Ana döngünün bir turu (testlerde doğrudan çağrılabilir)."""
        if not self._baglan():
            return
        try:
            self._komutlari_oku()
            if time.monotonic() - self._son_heartbeat >= self.ayarlar.failover.heartbeat_s or self.rol == AKTIF:
                self.liderlik_dene()
                self.heartbeat()
            if self.rol == AKTIF and time.monotonic() - self._son_sahiplenme > 5.0:
                self._sahipsizleri_al()
            if self.rol == AKTIF:
                blok_ms = max(50, int(self.ayarlar.failover.heartbeat_s * 1000 / 2))
                cevap = self.r.xreadgroup(
                    cfg.TUKETICI_GRUBU, self.id, {cfg.STREAM_TELEMETRI: ">"}, count=200, block=blok_ms
                )
                for _, mesajlar in cevap or []:
                    if mesajlar:
                        self._isle(mesajlar)
            else:
                self.bitir.wait(min(0.25, self.ayarlar.failover.heartbeat_s / 4))
        except Exception as e:  # noqa: BLE001
            self._baglanti_koptu(e)
            self.bitir.wait(0.5)

    def calistir(self) -> None:
        log.info(
            "%s başlatıldı (kira=%dms, heartbeat=%.1fs).",
            self.id,
            self.ayarlar.failover.lider_kira_ms,
            self.ayarlar.failover.heartbeat_s,
        )
        while not self.bitir.is_set():
            self.adim()
        self.kapat()

    def kapat(self) -> None:
        self.bitir.set()
        if self.r is not None:
            self.liderligi_birak("Sunucu kapatılıyor", bekle_s=0)
            try:
                self.r.delete(cfg.ANAHTAR_SUNUCU_ONEK + self.id)
                olay_yayinla(self.r, "KAPANDI", self.id, f"{self.id} düzgün şekilde kapandı")
            except Exception:  # noqa: BLE001
                pass

    # --- sağlık / metrikler --------------------------------------------------
    def saglik(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rol": self.rol,
            "donem": self.donem,
            "redis_bagli": self.redis_bagli,
            "calisma_suresi_s": round(time.time() - self.baslangic, 1),
            "islenen": self.islenen,
            "anomali": self.anomali_sayisi,
            "sahiplenilen": self.sahiplenilen,
            "reddedilen_yazma": self.reddedilen_yazma,
            "atlanan_tekrar": self.atlanan_tekrar,
            **{f"dedektor_{k}": v for k, v in self.dedektor.istatistik().items()},
        }

    def metrikler(self) -> str:
        etiket = f'sunucu="{self.id}"'
        satirlar = [
            "# HELP iha_aktif Sunucu lider ise 1",
            "# TYPE iha_aktif gauge",
            f"iha_aktif{{{etiket}}} {1 if self.rol == AKTIF else 0}",
            "# TYPE iha_redis_bagli gauge",
            f"iha_redis_bagli{{{etiket}}} {1 if self.redis_bagli else 0}",
            "# TYPE iha_islenen_paket_toplam counter",
            f"iha_islenen_paket_toplam{{{etiket}}} {self.islenen}",
            "# TYPE iha_anomali_toplam counter",
            f"iha_anomali_toplam{{{etiket}}} {self.anomali_sayisi}",
            "# TYPE iha_kayip_paket_toplam counter",
            f"iha_kayip_paket_toplam{{{etiket}}} {self.dedektor.kayip_paket}",
            "# TYPE iha_liderlik_toplam counter",
            f"iha_liderlik_toplam{{{etiket}}} {self.liderlik_sayisi}",
            "# TYPE iha_reddedilen_yazma_toplam counter",
            f"iha_reddedilen_yazma_toplam{{{etiket}}} {self.reddedilen_yazma}",
            "# TYPE iha_atlanan_tekrar_toplam counter",
            f"iha_atlanan_tekrar_toplam{{{etiket}}} {self.atlanan_tekrar}",
            "# TYPE iha_izlenen_iha gauge",
            f"iha_izlenen_iha{{{etiket}}} {len(self.dedektor.dedektorler)}",
            "# TYPE iha_sahiplenilen_paket_toplam counter",
            f"iha_sahiplenilen_paket_toplam{{{etiket}}} {self.sahiplenilen}",
        ]
        return "\n".join(satirlar) + "\n"


def saglik_sunucusu_baslat(sunucu: Sunucu, port: int) -> ThreadingHTTPServer:
    class Isleyici(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/saglik") or self.path.startswith("/health"):
                durum = sunucu.saglik()
                kod = 200 if durum["redis_bagli"] else 503
                self._yanit(kod, "application/json", json.dumps(durum, ensure_ascii=False))
            elif self.path.startswith("/metrik") or self.path.startswith("/metrics"):
                self._yanit(200, "text/plain; version=0.0.4", sunucu.metrikler())
            else:
                self._yanit(404, "text/plain", "bulunamadi\n")

        def _yanit(self, kod: int, tur: str, govde: str) -> None:
            veri = govde.encode("utf-8")
            self.send_response(kod)
            self.send_header("Content-Type", f"{tur}; charset=utf-8")
            self.send_header("Content-Length", str(len(veri)))
            self.end_headers()
            self.wfile.write(veri)

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("0.0.0.0", port), Isleyici)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="saglik-http").start()
    log.info("Sağlık/metrik uç noktası: http://0.0.0.0:%d/saglik , /metrikler", httpd.server_address[1])
    return httpd


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Yedekli işleme sunucusu (aktif/yedek)")
    p.add_argument("--id", default=os.environ.get("IHA_SUNUCU_ID", f"sunucu-{socket.gethostname()}-{os.getpid()}"))
    p.add_argument("--saglik-portu", type=int, help="Sağlık/metrik HTTP portu (0=kapalı)")
    p.add_argument("--kira-ms", type=int, help="Lider kira süresi (ms)")
    a = p.parse_args(argv)

    ayarlar = cfg.Ayarlar()
    if a.kira_ms:
        ayarlar.failover.lider_kira_ms = a.kira_ms
    loglama_kur(ayarlar.log_seviyesi)
    sunucu = Sunucu(a.id, ayarlar)

    def _sinyal(*_: Any) -> None:
        sunucu.bitir.set()

    signal.signal(signal.SIGTERM, _sinyal)
    signal.signal(signal.SIGINT, _sinyal)
    port = a.saglik_portu if a.saglik_portu is not None else ayarlar.saglik_portu
    if port:
        saglik_sunucusu_baslat(sunucu, port)
    sunucu.calistir()


if __name__ == "__main__":
    main()
