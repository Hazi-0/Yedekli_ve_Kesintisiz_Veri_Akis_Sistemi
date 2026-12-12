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
from .bolge import BolgeHatasi, bolgeleri_yukle
from .loglama import loglama_kur
from .metrik import Histogram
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


# Bundan eski paketler (ör. kayıttan tekrar oynatılan uçuş) gecikme ölçümüne katılmaz.
GECIKME_UST_SINIR_S = 3600.0


# Yakınlık: komşunun konumu bundan eskiyse karşılaştırılmaz; aynı çift bu süre
# boyunca yeniden bildirilmez (yakın kaldıkça uzar).
YAKINLIK_TAZELIK_S = 5.0
YAKINLIK_SURE_S = 30


def _konum(veri: Any) -> tuple[float, float] | None:
    """Geçerli (enlem, boylam) ya da None; Redis GEO enlem sınırı ±85.05."""
    if not isinstance(veri, dict):
        return None
    try:
        x, y = float(veri["x"]), float(veri["y"])
        float(veri["irtifa"]), float(veri["ts"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (-85.05 <= x <= 85.05 and -180 <= y <= 180):
        return None
    return x, y


def bulgular_format(bulgular: list[Any]) -> bool:
    return any(b.kod == "FORMAT" for b in bulgular)


def _gecikme(veri: Any, simdi: float) -> float | None:
    """Paketin üretilmesinden (``ts``) işlenmesine kadar geçen süre."""
    if not isinstance(veri, dict):
        return None
    try:
        gecikme = simdi - float(veri["ts"])
    except (KeyError, TypeError, ValueError):
        return None
    if gecikme > GECIKME_UST_SINIR_S:
        return None
    return max(0.0, gecikme)  # saat farkı nedeniyle negatif çıkabilir


def _akis_yok(e: Exception) -> bool:
    """Stream veya tüketici grubu silinmiş mi (ör. boşaltılan eski düzen shard'ı)?"""
    metin = str(e).lower()
    return "nogroup" in metin or "no such key" in metin or "requires the key to exist" in metin


def _kimlik_sirasi(stream_id: str | bytes) -> tuple[int, int]:
    metin = stream_id.decode() if isinstance(stream_id, bytes) else str(stream_id)
    ms, _, sira = metin.partition("-")
    return int(ms), int(sira or 0)


def _kimlik(veri: Any) -> tuple[str, int] | None:
    """Tekrar ayıklama için (anahtar, seq). Oturum bilgisi yoksa None (ayıklanmaz)."""
    if not isinstance(veri, dict) or not veri.get("oturum"):
        return None
    try:
        seq = int(veri["seq"])
    except (KeyError, TypeError, ValueError):
        return None
    return f"{cfg.ONEK_ISLENEN}{tm.iha_kimligi(veri)}:{veri['oturum']}", seq


class Shard:
    """Tek bir bölümün (shard) lider seçimi, devralması ve işlenmesi.

    Her shard'ın kendi telemetri stream'i, lider kilidi ve dönem sayacı vardır.
    Bir sunucu birden fazla shard'ın lideri olabilir; ``Sunucu`` hangi
    shard'ları alacağına ve bırakacağına karar verir.
    """

    def __init__(self, sunucu: Sunucu, no: int, shard_sayisi: int, nesil: int = 0, eski: bool = False) -> None:
        self.s = sunucu
        self.no = no
        self.sayi = shard_sayisi
        self.nesil = nesil
        # Yeniden bölümlemede boşaltılan önceki düzenin shard'ı mı?
        self.eski = eski
        self.a = cfg.shard_anahtarlari(no, shard_sayisi, nesil)
        self.coklu = shard_sayisi > 1 or nesil > 0
        self.rol = YEDEK
        self.donem = 0
        self.dedektor = CokluDedektor(bolgeler=sunucu.bolgeler)
        self.devret_bekle_kadar = 0.0
        self.son_sahiplenme = 0.0
        self.lidersiz_ilk = 0.0  # lidersiz görüldüğü ilk an (0 = lideri var)
        self.son_kirpma = 0.0
        # Bağlantı izleme: İHA -> son paketin işlendiği an (monotonic); sessiz kalanlar
        self.son_gorulme: dict[str, float] = {}
        self.son_yakinlik: dict[str, float] = {}  # İHA -> son yakınlık sorgusu (monotonic)
        self.sessiz: set[str] = set()

    @property
    def etiket(self) -> str:
        if not self.coklu:
            return ""
        return f" [eski shard {self.no}/n{self.nesil}]" if self.eski else f" [shard {self.no}]"

    @property
    def isleyebilir(self) -> bool:
        """Geçiş sürerken yeni düzenin shard'ları, eski düzen boşalana kadar bekler.

        Böylece bir İHA'nın eski stream'de kalan paketleri yeni stream'dekilerden
        önce işlenir ve sıra bozulmaz.
        """
        return self.eski or not self.s.duzen.gecis

    @property
    def r(self) -> Any:
        return self.s.r

    def grup_olustur(self) -> None:
        # Eski düzenin stream'i yoksa zaten boşaltılıp silinmiştir; yeniden yaratılmaz.
        try:
            self.r.xgroup_create(self.a.stream, cfg.TUKETICI_GRUBU, id="0", mkstream=not self.eski)
        except Exception as e:  # noqa: BLE001
            if "BUSYGROUP" in str(e) or (self.eski and _akis_yok(e)):
                return
            raise

    # --- lider seçimi --------------------------------------------------------
    def kira_yenile(self) -> None:
        if self.rol == AKTIF and not self._kira_yenile(self.s.ayarlar.failover.lider_kira_ms):
            self.dusur("Liderlik kirası kaybedildi")

    def almayi_dene(self) -> bool:
        if self.rol == AKTIF or time.monotonic() < self.devret_bekle_kadar:
            return False
        if self.r.set(self.a.lider, self.s.id, nx=True, px=self.s.ayarlar.failover.lider_kira_ms):
            self._lider_ol()
            return True
        return False

    def _kira_yenile(self, kira_ms: int) -> bool:
        with self.r.pipeline() as pipe:
            try:
                pipe.watch(self.a.lider)
                if pipe.get(self.a.lider) != self.s.id:
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.pexpire(self.a.lider, kira_ms)
                pipe.execute()
                return True
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "WatchError":
                    return False
                raise

    def _lider_ol(self) -> None:
        s = self.s
        onceki_lider = None
        self.donem = int(self.r.incr(self.a.donem))
        son, dengeleme = self.r.hmget(self.a.bilgi, ["id", "dengeleme"])
        if son and son != s.id:
            onceki_lider = son
        self.r.hset(self.a.bilgi, mapping={"id": s.id, "donem": self.donem, "zaman": time.time(), "dengeleme": 0})
        self.rol = AKTIF
        self.lidersiz_ilk = 0.0
        planli = bool(onceki_lider) and dengeleme in ("1", b"1")
        if planli:
            s.dengeleme_ile_alinan += 1
        else:
            s.liderlik_sayisi += 1
        self._durumu_geri_yukle()
        ek: dict[str, Any] = {"donem": self.donem}
        if self.coklu:
            ek["shard"] = self.no
        if planli:
            mesaj = f"Yük dengeleme{self.etiket}: {onceki_lider} -> {s.id} (dönem {self.donem})"
            log.info(mesaj)
            olay_yayinla(self.r, "DENGELEME", s.id, mesaj, onceki=onceki_lider, **ek)
        elif onceki_lider:
            mesaj = f"FAILOVER{self.etiket}: {onceki_lider} -> {s.id} (dönem {self.donem})"
            log.warning(mesaj)
            olay_yayinla(self.r, "FAILOVER", s.id, mesaj, onceki=onceki_lider, **ek)
        else:
            mesaj = f"{s.id} AKTİF oldu{self.etiket} (dönem {self.donem})"
            log.info(mesaj)
            olay_yayinla(self.r, "LIDER", s.id, mesaj, **ek)
        s.heartbeat()
        self.sahipsizleri_al()

    def _durumu_geri_yukle(self) -> None:
        """Önceki liderin kaldığı yeri okuyarak dedektörü 'sıcak' başlatır."""
        self.dedektor.sifirla()
        n = self.sayi
        try:
            gorulen: set[str] = set()
            for _, alanlar in self.r.xrevrange(cfg.STREAM_ISLENMIS, count=500):
                try:
                    veri = json.loads(alanlar["veri"])
                    iha_id = tm.iha_kimligi(veri)
                    if iha_id in gorulen or cfg.shard_no(iha_id, n) != self.no:
                        continue
                    self.dedektor.durum_yukle(veri)
                    gorulen.add(iha_id)
                except (KeyError, json.JSONDecodeError, tm.TelemetriHatasi):
                    continue
            # Bağlantı izleme: devralınan İHA'lar için süre şimdiden başlar; önceki liderin
            # bildirdiği sessizlik tekrar bildirilmez.
            simdi = time.monotonic()
            self.son_gorulme = dict.fromkeys(gorulen, simdi)
            self.sessiz = {i for i in self.r.smembers(cfg.ANAHTAR_SESSIZ) if cfg.shard_no(i, n) == self.no}
            for i in self.sessiz:
                self.son_gorulme.setdefault(i, simdi)
        except Exception as e:  # noqa: BLE001
            log.debug("Durum geri yüklenemedi: %s", e)

    def sessizlik_kontrol(self, beklemede: bool) -> None:
        """Belirlenen süre boyunca paketi gelmeyen İHA'ları bildirir (bağlantı kopması)."""
        esik = self.s.ayarlar.iha_sessiz_s
        if esik <= 0 or self.r is None:
            return
        simdi = time.monotonic()
        for iha, t in list(self.son_gorulme.items()):
            gecen = simdi - t
            if gecen > 3600:
                del self.son_gorulme[iha]  # uçuş bitmiş; izlemeyi bırak (sessiz kaydı kalır)
                continue
            if beklemede:
                self.son_gorulme[iha] = simdi
                continue
            if gecen > esik and iha not in self.sessiz:
                self.sessiz.add(iha)
                self.r.sadd(cfg.ANAHTAR_SESSIZ, iha)
                mesaj = f"{iha}: {gecen:.0f} sn'dir telemetri gelmiyor (bağlantı kopmuş olabilir)"
                log.warning(mesaj)
                olay_yayinla(self.r, "IHA_SESSIZ", self.s.id, mesaj, iha_id=iha, sure_s=round(gecen, 1))

    def _yakinlik_kontrol(self, yazilacak: list[tuple[str, dict[str, Any] | None, str]]) -> None:
        """İşlenen İHA'ların yakınında (tüm shard'lar dahil) başka İHA var mı?

        Konumlar Redis GEO kümesinde tutulduğundan farklı sunucuların işlediği
        İHA'lar da karşılaştırılır. Aynı çift, yakın kaldığı sürece bir kez
        bildirilir (Redis'te süreli anahtar; iki tarafın lideri de görse tek olay).
        """
        s = self.s
        esik_m = s.ayarlar.yakinlik_m
        if esik_m <= 0 or self.r is None:
            return
        son: dict[str, dict[str, Any]] = {}
        for _, c, _ in yazilacak:
            if c is not None and _konum(c["veri"]) is not None:
                son[c["iha_id"]] = c["veri"]
        simdi = time.monotonic()
        for iha, veri in son.items():
            if simdi - self.son_yakinlik.get(iha, 0.0) < 1.0:
                continue
            self.son_yakinlik[iha] = simdi
            try:
                komsular = self.r.geosearch(
                    cfg.ANAHTAR_KONUM, longitude=veri["y"], latitude=veri["x"], radius=esik_m, unit="m", withdist=True
                )
                komsular = [(k, float(d)) for k, d in komsular if k != iha]
                if not komsular:
                    continue
                bilgiler = self.r.hmget(cfg.ANAHTAR_KONUM_BILGI, [k for k, _ in komsular])
            except Exception as e:  # noqa: BLE001
                if "unknown command" in str(e).lower():
                    log.warning("Redis GEOSEARCH desteklemiyor (6.2+ gerekir); yakınlık tespiti kapatıldı.")
                    s.ayarlar.yakinlik_m = 0
                    return
                raise
            for (komsu, mesafe), ham in zip(komsular, bilgiler, strict=True):
                try:
                    bilgi = json.loads(ham or "{}")
                    irtifa_farki = abs(float(bilgi["irtifa"]) - float(veri["irtifa"]))
                    yas = abs(float(bilgi["ts"]) - float(veri["ts"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if irtifa_farki > s.ayarlar.yakinlik_irtifa_m or yas > YAKINLIK_TAZELIK_S:
                    continue
                a, b = sorted((iha, komsu))
                anahtar = f"{cfg.ONEK_YAKINLIK}{a}|{b}"
                duvar = time.time()
                pipe = self.r.pipeline(transaction=False)
                pipe.zadd(cfg.ANAHTAR_YAKIN_CIFTLER, {f"{a}|{b}": duvar})
                pipe.zremrangebyscore(cfg.ANAHTAR_YAKIN_CIFTLER, "-inf", duvar - YAKINLIK_SURE_S)
                pipe.execute()
                if self.r.set(anahtar, s.id, nx=True, ex=YAKINLIK_SURE_S):
                    s.yakinlik_sayisi += 1
                    mesaj = f"{a} ile {b} çok yakın: {mesafe:.0f} m yatay, {irtifa_farki:.0f} m dikey"
                    log.warning(mesaj)
                    olay_yayinla(
                        self.r,
                        "YAKINLIK",
                        s.id,
                        mesaj,
                        ihalar=[a, b],
                        mesafe_m=round(mesafe, 1),
                        irtifa_farki_m=round(irtifa_farki, 1),
                    )
                else:
                    self.r.expire(anahtar, YAKINLIK_SURE_S)  # hâlâ yakın: yeniden bildirme

    def _goruldu(self, ihalar: set[str]) -> None:
        simdi = time.monotonic()
        for iha in ihalar:
            self.son_gorulme[iha] = simdi
            if iha in self.sessiz and self.r is not None:
                self.sessiz.discard(iha)
                self.r.srem(cfg.ANAHTAR_SESSIZ, iha)
                olay_yayinla(self.r, "IHA_DONDU", self.s.id, f"{iha}: telemetri yeniden geliyor", iha_id=iha)

    def dusur(self, neden: str) -> None:
        if self.rol != AKTIF:
            return
        self.rol = YEDEK
        self.dedektor.sifirla()
        self.son_gorulme.clear()
        self.sessiz.clear()
        log.warning("%s%s: %s YEDEK konumuna geçti.", neden, self.etiket, self.s.id)
        if self.r is not None:
            ek: dict[str, Any] = {"donem": self.donem}
            if self.coklu:
                ek["shard"] = self.no
            olay_yayinla(self.r, "YEDEK", self.s.id, f"{self.s.id} YEDEK oldu{self.etiket}: {neden}", **ek)

    def birak(self, neden: str, bekle_s: float | None = None, dengeleme: bool = False) -> None:
        """Liderliği gönüllü bırakır (kapanış, devretme veya dengeleme).

        Dengeleme için bırakılan shard'ı alan sunucu bunu FAILOVER değil
        DENGELEME olayı olarak bildirir (sık failover uyarısını tetiklemez).
        """
        if self.r is None or self.rol != AKTIF:
            return
        try:
            with self.r.pipeline() as pipe:
                pipe.watch(self.a.lider)
                if pipe.get(self.a.lider) == self.s.id:
                    pipe.multi()
                    pipe.delete(self.a.lider)
                    pipe.hset(self.a.bilgi, "dengeleme", int(dengeleme))
                    pipe.execute()
                else:
                    pipe.unwatch()
        except Exception as e:  # noqa: BLE001
            log.debug("Liderlik bırakılamadı: %s", e)
        if bekle_s is None:
            bekle_s = self.s.ayarlar.failover.lider_kira_ms / 1000.0
        self.devret_bekle_kadar = time.monotonic() + bekle_s
        self.dusur(neden)

    # --- işleme --------------------------------------------------------------
    def kirp(self) -> int:
        """İşlenip onaylanmış girdileri stream'den siler (XTRIM MINID).

        Sınır, tüketici grubunun son teslim ettiği kimlik ile en eski
        onaylanmamış kimliğin küçüğüdür; okunmamış veya onay bekleyen hiçbir
        paket silinmez. Böylece işleme geride kalsa bile (geri basınç) veri
        kaybolmaz, stream yalnızca işlenmiş kısım kadar kısalır.
        """
        self.son_kirpma = time.monotonic()
        son_teslim = None
        try:
            gruplar = self.r.xinfo_groups(self.a.stream)
        except Exception as e:  # noqa: BLE001
            if _akis_yok(e):
                return 0
            raise
        for g in gruplar:
            if g.get("name") == cfg.TUKETICI_GRUBU:
                son_teslim = g.get("last-delivered-id")
        if not son_teslim or son_teslim in ("0-0", b"0-0"):
            return 0
        bekleyen = self.r.xpending(self.a.stream, cfg.TUKETICI_GRUBU)
        sinir = bekleyen.get("min") if bekleyen.get("pending") else None
        if not sinir or _kimlik_sirasi(sinir) > _kimlik_sirasi(son_teslim):
            sinir = son_teslim
        return int(self.r.xtrim(self.a.stream, minid=sinir, approximate=True) or 0)

    def sahipsizleri_al(self) -> None:
        """Ölen tüketicilerin onaylamadığı paketleri devralır ve işler."""
        s = self.s
        self.son_sahiplenme = time.monotonic()
        if not self.isleyebilir:
            return
        baslangic = "0-0"
        min_bosta = s.ayarlar.failover.sahiplen_min_bosta_ms
        toplam = 0
        while True:
            sonuc = self.r.xautoclaim(self.a.stream, cfg.TUKETICI_GRUBU, s.id, min_bosta, baslangic, count=100)
            baslangic, mesajlar = sonuc[0], sonuc[1]
            if mesajlar:
                if not self.isle(mesajlar):
                    return
                toplam += len(mesajlar)
            if not mesajlar or baslangic in ("0-0", b"0-0"):
                break
        # Aynı kimlikle yeniden başlatıldıysak kendi bekleyen mesajlarımız
        kendi = self.r.xreadgroup(cfg.TUKETICI_GRUBU, s.id, {self.a.stream: "0"}, count=1000)
        for _, mesajlar in kendi or []:
            if mesajlar:
                if not self.isle(mesajlar):
                    return
                toplam += len(mesajlar)
        if toplam:
            s.sahiplenilen += toplam
            mesaj = f"{s.id}, yarım kalan {toplam} paketi devraldı ve işledi{self.etiket}"
            log.warning(mesaj)
            olay_yayinla(self.r, "DEVRALMA", s.id, mesaj, adet=toplam)

    def isle(self, mesajlar: list[tuple[str, dict[str, str]]]) -> bool:
        """Bir grup mesajı işler ve sonuçları tek bir atomik işlemle yazar.

        Sonuçların yazılması, son sıra numaralarının güncellenmesi ve ``XACK``
        aynı ``MULTI/EXEC`` içindedir; shard'ın lider anahtarı ve tekrar
        ayıklama kümeleri ``WATCH`` edilir:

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
        s = self.s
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
                pipe.watch(self.a.lider, *gruplar)
                if pipe.get(self.a.lider) != s.id:
                    pipe.unwatch()
                    self.dusur("Yazmadan önce liderliğin kaybedildiği görüldü")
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
                            maxlen=s.ayarlar.failover.stream_maxlen,
                            approximate=True,
                        )
                        pipe.publish(cfg.KANAL_ISLENMIS, govde)
                        veri = cikti["veri"]
                        if "seq" in veri:
                            pipe.set(cfg.ANAHTAR_SON_SEQ, veri["seq"])
                            pipe.hset(cfg.ANAHTAR_SON_SEQ_IHA, cikti["iha_id"], veri["seq"])
                            konum = _konum(veri)
                            if konum is not None and s.ayarlar.yakinlik_m > 0:
                                pipe.geoadd(cfg.ANAHTAR_KONUM, [konum[1], konum[0], cikti["iha_id"]])
                                pipe.hset(
                                    cfg.ANAHTAR_KONUM_BILGI,
                                    cikti["iha_id"],
                                    json.dumps({"irtifa": veri["irtifa"], "ts": veri["ts"]}),
                                )
                    pipe.xack(self.a.stream, cfg.TUKETICI_GRUBU, mesaj_id)
                for anahtar, seqler in yeni.items():
                    pipe.zadd(anahtar, {str(sq): sq for sq in seqler})
                    pipe.zremrangebyrank(anahtar, 0, -(TEKRAR_PENCERESI + 1))
                    pipe.expire(anahtar, TEKRAR_TTL_S)
                pipe.execute()
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ != "WatchError":
                raise
            self.dusur("Yazma sırasında liderlik başka sunucuya geçti")
            s.reddedilen_yazma += 1
            return False
        s.islenen += sum(1 for _, c, _ in yazilacak if c is not None)
        self._goruldu({c["iha_id"] for _, c, _ in yazilacak if c is not None and "seq" in c["veri"]})
        self._yakinlik_kontrol(yazilacak)
        for _, c, _ in yazilacak:
            if c is None:
                continue
            if "gecikme_s" in c:
                s.gecikme.gozlem(c["gecikme_s"])
            for b in c["bulgular"]:
                kod_seviye = (str(b["kod"]), str(b["seviye"]))
                s.bulgu_sayaci[kod_seviye] = s.bulgu_sayaci.get(kod_seviye, 0) + 1
        s.anomali_sayisi += anomalili
        if tekrar:
            s.atlanan_tekrar += tekrar
            log.info("%d tekrar gönderilmiş paket atlandı%s.", tekrar, self.etiket)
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
            simdi = time.time()
            cikti = {
                "veri": veri if isinstance(veri, dict) else {"ham": str(ham)},
                "iha_id": tm.iha_kimligi(veri),
                "bulgular": [b.sozluk() for b in bulgular],
                "seviye": (
                    KRITIK if any(b.seviye == KRITIK for b in bulgular) else ("UYARI" if bulgular else "NORMAL")
                ),
                "sunucu": self.s.id,
                "donem": self.donem,
                "shard": self.no,
                "islenme_zamani": simdi,
                "stream_id": mesaj_id,
            }
            iha_dedektoru = self.dedektor.dedektorler.get(tm.iha_kimligi(veri))
            menzil = iha_dedektoru.son_donus if iha_dedektoru is not None and not bulgular_format(bulgular) else None
            if menzil is not None:
                cikti["menzil"] = {k: round(v, 3) for k, v in menzil.items()}
            gecikme = _gecikme(veri, simdi)
            if gecikme is not None:
                cikti["gecikme_s"] = round(gecikme, 4)
            yazilacak.append((mesaj_id, cikti, json.dumps(cikti, ensure_ascii=False)))
            if bulgular:
                log.info(
                    "%s seq=%s: %s",
                    cikti["iha_id"],
                    veri.get("seq") if isinstance(veri, dict) else "?",
                    "; ".join(b.mesaj for b in bulgular),
                )
        return yazilacak, anomalili, tekrar, yeni


class Sunucu:
    """Bir işleme sunucusu: bir veya daha fazla shard'ın lideri ya da yedeği.

    Shard sayısı 1 iken klasik aktif/yedek düzenidir. N>1 iken sunucular
    shard'ları kendi aralarında paylaşır: her sunucu ``ceil(N / canlı sunucu)``
    kotasına kadar lidersiz shard alır; bir sunucu diğerinden en az 2 fazla
    shard tutuyorsa fazlasını yavaşça bırakır (dengeleme). Bir sunucu
    öldüğünde shard'ları kira süresi dolunca hayatta kalanlara dağılır.
    """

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
        self.bitir = threading.Event()
        self.duzen = cfg.Duzen(sayi=self.ayarlar.shard_sayisi)
        self.bolgeler = (
            bolgeleri_yukle(self.ayarlar.bolge_dosyasi, self.ayarlar.bolge_tampon_m)
            if self.ayarlar.bolge_dosyasi
            else []
        )
        self.shardlar = [Shard(self, k, self.duzen.sayi) for k in range(self.duzen.sayi)]
        # Yeniden bölümleme sürerken boşaltılan önceki düzenin shard'ları
        self.eski: list[Shard] = []
        self._eski_nesli = -1  # eski shard listesinin kurulduğu geçiş nesli
        self._gecis_goruldu = 0.0
        self.bolumleme_sayisi = 0
        self._son_sessizlik = 0.0
        self._son_heartbeat = 0.0
        self._son_dengeleme = 0.0
        self._bosaltma_kadar = 0.0  # DEVRET sonrası yeni shard almama süresi
        self._komut_ps: Any | None = None
        self.baslangic = time.time()
        # metrikler
        self.islenen = 0
        self.anomali_sayisi = 0
        # (bulgu kodu, seviye) -> sayı; Prometheus'ta iha_bulgu_toplam
        self.bulgu_sayaci: dict[tuple[str, str], int] = {}
        self.yakinlik_sayisi = 0
        self.liderlik_sayisi = 0
        self.sahiplenilen = 0
        self.reddedilen_yazma = 0
        self.atlanan_tekrar = 0
        self.dengeleme_sayisi = 0
        self.dengeleme_ile_alinan = 0
        # Paketin üretilmesinden sonucun yazılmasına kadar geçen süre
        self.gecikme = Histogram()
        self.redis_bagli = False

    # --- tek shard'lı kullanım ve testler için kısayollar ---------------------
    @property
    def lider_shardlar(self) -> list[Shard]:
        return [sh for sh in self.shardlar if sh.rol == AKTIF]

    @property
    def tum_lider(self) -> list[Shard]:
        return [sh for sh in self.shardlar + self.eski if sh.rol == AKTIF]

    @property
    def _akis(self) -> dict[str, Shard]:
        return {sh.a.stream: sh for sh in self.shardlar + self.eski}

    @property
    def rol(self) -> str:
        return AKTIF if self.tum_lider else YEDEK

    @property
    def donem(self) -> int:
        return max(sh.donem for sh in self.shardlar)

    @property
    def dedektor(self) -> CokluDedektor:
        return self.shardlar[0].dedektor

    @property
    def kayip_paket(self) -> int:
        return sum(sh.dedektor.kayip_paket for sh in self.shardlar)

    def _isle(self, mesajlar: list[tuple[str, dict[str, str]]]) -> bool:
        return self.shardlar[0].isle(mesajlar)

    def _sahipsizleri_al(self) -> None:
        for sh in self.tum_lider:
            sh.sahipsizleri_al()

    # --- yeniden bölümleme -----------------------------------------------------
    def _duzen_uygula(self, yeni: cfg.Duzen) -> None:
        """Kümenin bölümleme düzenini uygular (bağlanınca ve her heartbeat'te).

        Geçiş (GECIS) sırasında önceki düzenin shard'ları ``eski`` listesinde
        tutulur: liderleri onları boşaltır, yeni düzenin shard'ları ise eski
        düzen tamamen boşalana kadar işleme yapmaz.
        """
        assert self.r is not None
        onceki = self.duzen
        if (yeni.nesil, yeni.sayi) != (onceki.nesil, onceki.sayi):
            devam = yeni.gecis and (yeni.onceki_nesil, yeni.onceki_sayi) == (onceki.nesil, onceki.sayi)
            if devam:
                for sh in self.shardlar:
                    sh.eski = True
                self.eski = self.shardlar
                self._eski_nesli = yeni.nesil
                self._gecis_goruldu = time.monotonic()
            else:
                for sh in self.shardlar + self.eski:
                    sh.birak("Bölümleme düzeni değişti", bekle_s=0)
                self.eski = []
            self.shardlar = [Shard(self, k, yeni.sayi, yeni.nesil) for k in range(yeni.sayi)]
            for sh in self.shardlar:
                sh.grup_olustur()
            log.warning(
                "%s yeni bölümleme düzenine geçti: %d shard (nesil %d)%s.",
                self.id,
                yeni.sayi,
                yeni.nesil,
                ", eski düzen boşaltılıyor" if yeni.gecis else "",
            )
        self.duzen = yeni
        if yeni.gecis:
            if self._eski_nesli != yeni.nesil:
                self.eski = [
                    Shard(self, k, yeni.onceki_sayi, yeni.onceki_nesil, eski=True) for k in range(yeni.onceki_sayi)
                ]
                for sh in self.eski:
                    sh.grup_olustur()
                self._eski_nesli = yeni.nesil
                self._gecis_goruldu = time.monotonic()
            bosalan = {int(x) for x in self.r.smembers(cfg.ONEK_BOSALAN + str(yeni.onceki_nesil)) or []}
            for sh in [x for x in self.eski if x.no in bosalan]:
                sh.birak("Eski düzen shard'ı boşaltıldı", bekle_s=0)
                self.eski.remove(sh)
            if len(bosalan) >= yeni.onceki_sayi:
                # Tüm eski shard'lar boşalmış ama geçişi bitiren sunucu (ör. bağlantısı
                # koptuğu için) TAMAM yazamamış olabilir: herhangi bir sunucu bitirir.
                self._gecisi_bitir()
        elif self.eski or onceki.gecis:
            for sh in self.eski:
                sh.birak("Yeniden bölümleme tamamlandı", bekle_s=0)
            self.eski = []
            # Eski düzen boşaldı: yeni shard'lar işleme başlamadan önce
            # dedektörleri son işlenen paketlerden yeniden yükler.
            for sh in self.lider_shardlar:
                sh._durumu_geri_yukle()
                sh.son_sahiplenme = 0.0

    def _eski_bosalt(self, sh: Shard) -> None:
        """Lideri olduğumuz eski düzen shard'ını boşaltır; boşaldıysa bildirir."""
        assert self.r is not None
        try:
            cevap = self.r.xreadgroup(cfg.TUKETICI_GRUBU, self.id, {sh.a.stream: ">"}, count=500)
        except Exception as e:  # noqa: BLE001
            if not _akis_yok(e):
                raise
            # Stream yok: başka bir sunucu boşaltıp silmiş ya da shard'a hiç veri
            # gelmemiş. İşlenecek bir şey kalmadığı için (gecikmeli yazma süresi
            # dolunca) boşalmış sayılır.
            if time.monotonic() - self._gecis_goruldu >= self.ayarlar.failover.bolumleme_bekle_s:
                self._bosaldi_isaretle(sh, sil=False)
            return
        mesajlar = cevap[0][1] if cevap else []
        if mesajlar:
            sh.isle(mesajlar)
            return
        if sh.rol != AKTIF or time.monotonic() - self._gecis_goruldu < self.ayarlar.failover.bolumleme_bekle_s:
            return
        if int(self.r.xpending(sh.a.stream, cfg.TUKETICI_GRUBU).get("pending", 0)) > 0:
            sh.sahipsizleri_al()
            return
        self._bosaldi_isaretle(sh, sil=True)

    def _bosaldi_isaretle(self, sh: Shard, sil: bool) -> None:
        assert self.r is not None
        d = self.duzen
        anahtar = cfg.ONEK_BOSALAN + str(d.onceki_nesil)
        pipe = self.r.pipeline(transaction=False)
        pipe.sadd(anahtar, sh.no)
        pipe.expire(anahtar, TEKRAR_TTL_S)
        pipe.scard(anahtar)
        biten = pipe.execute()[-1]
        if sil:
            # Boşalan eski stream'in içinde işlenmemiş veri yok; yer kaplamasın.
            # Kilit hâlâ bizdeyken silinir, sonra liderlik bırakılır.
            self.r.delete(sh.a.stream)
        sh.birak("Eski düzen shard'ı boşaltıldı", bekle_s=0)
        if sh in self.eski:
            self.eski.remove(sh)
        log.info("%s boşaltıldı (%d/%d).", sh.etiket.strip(), biten, d.onceki_sayi)
        if biten >= d.onceki_sayi:
            self._gecisi_bitir()

    def _gecisi_bitir(self) -> None:
        assert self.r is not None
        d = self.duzen
        try:
            with self.r.pipeline() as pipe:
                pipe.watch(cfg.ANAHTAR_BOLUMLEME)
                guncel = cfg.duzen_oku(pipe, d.sayi)
                if guncel.nesil != d.nesil or not guncel.gecis:
                    pipe.unwatch()
                    return
                pipe.multi()
                pipe.hset(cfg.ANAHTAR_BOLUMLEME, mapping={"durum": cfg.TAMAM, "bitis": time.time()})
                pipe.execute()
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ != "WatchError":
                raise
            return
        self.bolumleme_sayisi += 1
        mesaj = f"Yeniden bölümleme tamamlandı: {d.onceki_sayi} -> {d.sayi} shard (nesil {d.nesil})"
        log.warning(mesaj)
        olay_yayinla(self.r, "BOLUMLEME", self.id, mesaj, nesil=d.nesil, sayi=d.sayi, onceki_sayi=d.onceki_sayi)
        self._duzen_uygula(cfg.duzen_oku(self.r, d.sayi))

    # --- bağlantı ------------------------------------------------------------
    def _baglan(self) -> bool:
        if self.r is not None:
            return True
        self.r = redis_baglan_bekle(self.ayarlar.redis, durdur=self.bitir, fabrika=self._fabrika)
        if self.r is None:
            return False
        self.redis_bagli = True
        for sh in self.shardlar + self.eski:
            sh.grup_olustur()
        # Küme düzeni Redis'te tutulur; IHA_SHARD_SAYISI yalnızca ilk kurulumda kullanılır.
        cfg.duzen_kaydet_yoksa(self.r, cfg.duzen_oku(self.r, self.ayarlar.shard_sayisi))
        duzen = cfg.duzen_oku(self.r, self.ayarlar.shard_sayisi)
        if duzen.sayi != self.ayarlar.shard_sayisi:
            log.warning(
                "Kümede %d shard kayıtlı (IHA_SHARD_SAYISI=%d yok sayıldı). "
                "Değiştirmek için: python -m iha bolumle --sayi N",
                duzen.sayi,
                self.ayarlar.shard_sayisi,
            )
        self._duzen_uygula(duzen)
        self._komut_ps = self.r.pubsub(ignore_subscribe_messages=True)
        self._komut_ps.subscribe(cfg.KANAL_KOMUT)
        return True

    def _baglanti_koptu(self, e: Exception) -> None:
        log.warning("Redis bağlantısı koptu: %s", e)
        if self.lider_shardlar:
            log.warning("Liderlik bırakıldı (Redis erişilemez).")
        for sh in self.shardlar + self.eski:
            sh.rol = YEDEK
            sh.dedektor.sifirla()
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
        son_seqler = [sh.dedektor.son_seq for sh in self.shardlar if sh.dedektor.son_seq is not None]
        pipe = self.r.pipeline(transaction=False)
        pipe.hset(
            anahtar,
            mapping={
                "id": self.id,
                "rol": self.rol,
                "donem": self.donem,
                "shardlar": ",".join(str(sh.no) for sh in self.lider_shardlar),
                "eski_shardlar": ",".join(str(sh.no) for sh in self.eski if sh.rol == AKTIF),
                "nesil": self.duzen.nesil,
                "bosaltma": int(self.bosaltmada),
                "islenen": self.islenen,
                "anomali": self.anomali_sayisi,
                "kayip": self.kayip_paket,
                "son_seq": max(son_seqler) if son_seqler else -1,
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

    # --- lider seçimi ve dengeleme ---------------------------------------------
    def _diger_sunucular(self) -> dict[str, int]:
        """Canlı diğer sunucular -> tuttukları shard sayısı (heartbeat'ten)."""
        assert self.r is not None
        idler = [x for x in sorted(self.r.smembers(cfg.ANAHTAR_SUNUCU_KUMESI) or []) if x != self.id]
        if not idler:
            return {}
        pipe = self.r.pipeline(transaction=False)
        for sid in idler:
            pipe.hmget(cfg.ANAHTAR_SUNUCU_ONEK + sid, ["shardlar", "bosaltma"])
        out: dict[str, int] = {}
        for sid, (shardlar, bosaltma) in zip(idler, pipe.execute(), strict=True):
            # Heartbeat'i olmayan (ölü) ve boşaltmadaki sunucular dengelemeye katılmaz.
            if shardlar is not None and bosaltma not in ("1", b"1"):
                out[sid] = len([x for x in shardlar.split(",") if x != ""])
        return out

    @property
    def bosaltmada(self) -> bool:
        return time.monotonic() < self._bosaltma_kadar

    def liderlik_dene(self) -> None:
        assert self.r is not None
        self._duzen_uygula(cfg.duzen_oku(self.r, self.duzen.sayi))
        for sh in self.tum_lider:
            sh.kira_yenile()
        # Eski düzen shard'ları kotasız alınır: amaç yalnızca hızla boşaltmak.
        for sh in self.eski:
            sh.almayi_dene()
        n = len(self.shardlar)
        if n == 1:
            # Klasik aktif/yedek: kotaya gerek yok.
            self.shardlar[0].almayi_dene()
            return
        digerleri = self._diger_sunucular()
        kota = -(-n // (len(digerleri) + 1))
        benim = len(self.lider_shardlar)
        simdi = time.monotonic()
        tolerans = self.ayarlar.failover.lider_kira_ms / 1000.0 + 2 * self.ayarlar.failover.heartbeat_s

        bos = [sh for sh in self.shardlar if sh.rol != AKTIF]
        if bos:
            pipe = self.r.pipeline(transaction=False)
            for sh in bos:
                pipe.exists(sh.a.lider)
            for sh, var in zip(bos, pipe.execute(), strict=True):
                if var:
                    sh.lidersiz_ilk = 0.0
                elif not sh.lidersiz_ilk:
                    sh.lidersiz_ilk = simdi
        # Herkes aynı shard'a saldırmasın diye sıra sunucu kimliğine göre kaydırılır.
        kayma = cfg.shard_no(self.id, n)
        for sh in sorted(bos, key=lambda x: (x.no - kayma) % n):
            if not sh.lidersiz_ilk:
                continue
            # Kota doluysa (veya boşaltmadaysak) bile uzun süre sahipsiz kalan
            # shard'ı al: erişilebilirlik dengeden önce gelir.
            if (benim < kota and not self.bosaltmada) or simdi - sh.lidersiz_ilk > tolerans:
                if sh.almayi_dene():
                    benim += 1

        # Dengeleme: en az yüklü sunucudan 2+ fazla shard tutuyorsak birini bırak.
        bekleme = max(self.ayarlar.failover.dengeleme_s, 3 * self.ayarlar.failover.heartbeat_s)
        if digerleri and benim - min(digerleri.values()) >= 2 and simdi - self._son_dengeleme > bekleme:
            self._son_dengeleme = simdi
            sh = self.lider_shardlar[-1]
            self.dengeleme_sayisi += 1
            sh.birak("Yük dengeleme", bekle_s=bekleme * 2, dengeleme=True)

    def liderligi_birak(self, neden: str, bekle_s: float | None = None) -> None:
        """Tüm shard'ların liderliğini gönüllü bırakır (kapanış veya devretme)."""
        for sh in self.tum_lider:
            sh.birak(neden, bekle_s)

    # --- komutlar ve ana döngü -------------------------------------------------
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
                if len(self.shardlar) > 1:
                    bekleme = max(self.ayarlar.failover.dengeleme_s, 3 * self.ayarlar.failover.heartbeat_s)
                    self._bosaltma_kadar = time.monotonic() + max(
                        self.ayarlar.failover.lider_kira_ms / 1000.0, 10 * bekleme
                    )
                self.liderligi_birak("Manuel devretme komutu")

    def adim(self) -> None:
        """Ana döngünün bir turu (testlerde doğrudan çağrılabilir)."""
        try:
            if not self._baglan():
                return
        except Exception as e:  # noqa: BLE001
            # Bağlantı kurulduktan hemen sonraki hazırlık adımları (grup oluşturma,
            # düzen okuma) da ağ hatası alabilir; süreç çökmemeli, yeniden denemeli.
            self._baglanti_koptu(e)
            self.bitir.wait(0.5)
            return
        try:
            self._komutlari_oku()
            if time.monotonic() - self._son_heartbeat >= self.ayarlar.failover.heartbeat_s or self.rol == AKTIF:
                self.liderlik_dene()
                self.heartbeat()
            for sh in self.tum_lider:
                if time.monotonic() - sh.son_sahiplenme > 5.0:
                    sh.sahipsizleri_al()
                if sh.isleyebilir and time.monotonic() - sh.son_kirpma > 1.0:
                    sh.kirp()
            for sh in [x for x in self.eski if x.rol == AKTIF]:
                self._eski_bosalt(sh)
            liderler = [sh for sh in self.lider_shardlar if sh.isleyebilir]
            if liderler and self.r is not None:
                blok_ms = max(50, int(self.ayarlar.failover.heartbeat_s * 1000 / 2))
                cevap = self.r.xreadgroup(
                    cfg.TUKETICI_GRUBU, self.id, {sh.a.stream: ">" for sh in liderler}, count=200, block=blok_ms
                )
                for akis, mesajlar in cevap or []:
                    hedef = self._akis.get(akis.decode() if isinstance(akis, bytes) else akis)
                    if mesajlar and hedef is not None and hedef.rol == AKTIF:
                        hedef.isle(mesajlar)
            else:
                self.bitir.wait(min(0.25, self.ayarlar.failover.heartbeat_s / 4))
            # Okumadan sonra: bekleyen paketi olan İHA sessiz sanılmasın.
            if self.lider_shardlar and time.monotonic() - self._son_sessizlik >= 1.0 and self.r is not None:
                self._son_sessizlik = time.monotonic()
                # Acil STOP'ta ve yeniden bölümleme sürerken (yeni shard'lar henüz işlemez)
                # paket gelmemesi beklenir: sayaçlar beklemede tutulur.
                beklemede = self.duzen.gecis or self.r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "DURDURULDU"
                for sh in self.lider_shardlar:
                    sh.sessizlik_kontrol(beklemede)
        except Exception as e:  # noqa: BLE001
            self._baglanti_koptu(e)
            self.bitir.wait(0.5)

    def calistir(self) -> None:
        log.info(
            "%s başlatıldı (kira=%dms, heartbeat=%.1fs, shard=%d).",
            self.id,
            self.ayarlar.failover.lider_kira_ms,
            self.ayarlar.failover.heartbeat_s,
            self.duzen.sayi,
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
        dedektor_ist: dict[str, Any] = {}
        for sh in self.shardlar:
            for k, v in sh.dedektor.istatistik().items():
                dedektor_ist[k] = dedektor_ist.get(k, 0) + v if isinstance(v, (int, float)) else v
        return {
            "id": self.id,
            "rol": self.rol,
            "donem": self.donem,
            "shard_sayisi": len(self.shardlar),
            "lider_shardlar": [sh.no for sh in self.lider_shardlar],
            "bolumleme": {"nesil": self.duzen.nesil, "durum": self.duzen.durum},
            "eski_shardlar": [sh.no for sh in self.eski if sh.rol == AKTIF],
            "redis_bagli": self.redis_bagli,
            "calisma_suresi_s": round(time.time() - self.baslangic, 1),
            "islenen": self.islenen,
            "anomali": self.anomali_sayisi,
            "sahiplenilen": self.sahiplenilen,
            "reddedilen_yazma": self.reddedilen_yazma,
            "atlanan_tekrar": self.atlanan_tekrar,
            "dengeleme": self.dengeleme_sayisi,
            "gecikme_p50_s": self.gecikme.yuzdelik(0.5),
            "gecikme_p95_s": self.gecikme.yuzdelik(0.95),
            **{f"dedektor_{k}": v for k, v in dedektor_ist.items()},
        }

    def metrikler(self) -> str:
        etiket = f'sunucu="{self.id}"'
        satirlar = [
            "# HELP iha_aktif Sunucu en az bir shard'ın lideri ise 1",
            "# TYPE iha_aktif gauge",
            f"iha_aktif{{{etiket}}} {1 if self.rol == AKTIF else 0}",
            "# HELP iha_lider_shard Sunucunun lideri olduğu shard sayısı",
            "# TYPE iha_lider_shard gauge",
            f"iha_lider_shard{{{etiket}}} {len(self.lider_shardlar)}",
            "# HELP iha_shard_sayisi Kümedeki shard sayısı",
            "# TYPE iha_shard_sayisi gauge",
            f"iha_shard_sayisi{{{etiket}}} {len(self.shardlar)}",
            "# HELP iha_shard_lider Sunucu bu shard'ın lideri ise 1",
            "# TYPE iha_shard_lider gauge",
            *(f'iha_shard_lider{{{etiket},shard="{sh.no}"}} {int(sh.rol == AKTIF)}' for sh in self.shardlar),
            "# HELP iha_bolumleme_nesli Kümenin bölümleme nesli",
            "# TYPE iha_bolumleme_nesli gauge",
            f"iha_bolumleme_nesli{{{etiket}}} {self.duzen.nesil}",
            "# HELP iha_bolumleme_gecis Yeniden bölümleme sürüyorsa 1",
            "# TYPE iha_bolumleme_gecis gauge",
            f"iha_bolumleme_gecis{{{etiket}}} {int(self.duzen.gecis)}",
            "# TYPE iha_redis_bagli gauge",
            f"iha_redis_bagli{{{etiket}}} {1 if self.redis_bagli else 0}",
            "# TYPE iha_islenen_paket_toplam counter",
            f"iha_islenen_paket_toplam{{{etiket}}} {self.islenen}",
            "# TYPE iha_anomali_toplam counter",
            f"iha_anomali_toplam{{{etiket}}} {self.anomali_sayisi}",
            "# HELP iha_yakinlik_toplam Bildirilen İHA'lar arası tehlikeli yakınlaşma sayısı",
            "# TYPE iha_yakinlik_toplam counter",
            f"iha_yakinlik_toplam{{{etiket}}} {self.yakinlik_sayisi}",
            "# HELP iha_bulgu_toplam Anomali bulguları, koda ve seviyeye göre",
            "# TYPE iha_bulgu_toplam counter",
            *(
                f'iha_bulgu_toplam{{{etiket},kod="{kod}",seviye="{seviye}"}} {n}'
                for (kod, seviye), n in sorted(self.bulgu_sayaci.items())
            ),
            "# TYPE iha_kayip_paket_toplam counter",
            f"iha_kayip_paket_toplam{{{etiket}}} {self.kayip_paket}",
            "# HELP iha_liderlik_toplam Planlı dengeleme dışında liderlik alma sayısı",
            "# TYPE iha_liderlik_toplam counter",
            f"iha_liderlik_toplam{{{etiket}}} {self.liderlik_sayisi}",
            "# TYPE iha_reddedilen_yazma_toplam counter",
            f"iha_reddedilen_yazma_toplam{{{etiket}}} {self.reddedilen_yazma}",
            "# TYPE iha_atlanan_tekrar_toplam counter",
            f"iha_atlanan_tekrar_toplam{{{etiket}}} {self.atlanan_tekrar}",
            "# TYPE iha_izlenen_iha gauge",
            f"iha_izlenen_iha{{{etiket}}} {sum(len(sh.dedektor.dedektorler) for sh in self.shardlar)}",
            "# TYPE iha_sahiplenilen_paket_toplam counter",
            f"iha_sahiplenilen_paket_toplam{{{etiket}}} {self.sahiplenilen}",
            *self.gecikme.satirlar(
                "iha_uctan_uca_gecikme_saniye",
                etiket,
                "Telemetrinin üretilmesinden işlenip yazılmasına kadar geçen süre",
            ),
            "# TYPE iha_dengeleme_toplam counter",
            f"iha_dengeleme_toplam{{{etiket}}} {self.dengeleme_sayisi}",
            "# TYPE iha_dengeleme_ile_alinan_toplam counter",
            f"iha_dengeleme_ile_alinan_toplam{{{etiket}}} {self.dengeleme_ile_alinan}",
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
    try:
        sunucu = Sunucu(a.id, ayarlar)
    except BolgeHatasi as e:
        log.error("%s", e)
        raise SystemExit(2) from e
    if sunucu.bolgeler:
        log.info("Coğrafi sınır etkin: %d bölge (%s)", len(sunucu.bolgeler), ayarlar.bolge_dosyasi)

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
