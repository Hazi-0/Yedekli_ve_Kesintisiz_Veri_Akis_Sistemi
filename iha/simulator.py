"""İHA telemetri simülatörü.

Her periyotta bir telemetri paketi üretir ve iki yere yazar:

* ``iha:telemetri`` Redis Stream'i (kalıcı; sunucular tüketici grubu ile okur,
  böylece aktif sunucu çökse bile hiçbir paket kaybolmaz),
* ``ihasinyal`` Pub/Sub kanalı (geriye dönük uyumluluk ve doğrudan izleme).

Redis erişilemezse paketler yerel bir tamponda biriktirilir ve bağlantı geri
geldiğinde sırasıyla gönderilir. ``acil_durum`` kanalındaki ``STOP`` mesajı
yayını durdurur, ``DEVAM`` yeniden başlatır.
"""

from __future__ import annotations

import argparse
import collections
import logging
import math
import random
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import config as cfg
from . import telemetri as tm
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan_bekle

log = logging.getLogger("iha.simulator")

MAX_IVME = 15.0  # (km/sa)/s
MAX_TIRMANIS = 25.0  # m/s
KM_PER_DERECE = 111.0
ANOMALI_TURLERI = ("asiri_ivme", "asiri_tirmanis", "sensor_sicrama", "batarya_sicrama")


def clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


@dataclass
class UcusDurumu:
    t0: float
    hiz: float
    irtifa: float
    batarya: float
    x: float  # enlem
    y: float  # boylam
    heading_deg: float
    ev_x: float | None = None  # kalkış noktası
    ev_y: float | None = None

    def __post_init__(self) -> None:
        if self.ev_x is None:
            self.ev_x = self.x
        if self.ev_y is None:
            self.ev_y = self.y


def baslangic_durumu(rng: random.Random, t0: float | None = None) -> UcusDurumu:
    return UcusDurumu(
        t0=time.time() if t0 is None else t0,
        hiz=rng.uniform(160.0, 210.0),
        irtifa=rng.uniform(2200.0, 3200.0),
        batarya=rng.uniform(70.0, 100.0),
        x=rng.uniform(39.2, 39.8),
        y=rng.uniform(32.2, 32.8),
        heading_deg=rng.uniform(0.0, 360.0),
    )


def telemetri_uret(
    st: UcusDurumu,
    dt: float,
    seq: int,
    rng: random.Random | None = None,
    anomali_periyodu: int = 30,
    t: float | None = None,
    iha_id: str = tm.VARSAYILAN_IHA,
    anomali_kaydirma: int = 0,
    oturum: str = "",
) -> dict[str, Any]:
    """Bir adım telemetri üretir; ``anomali_periyodu`` pakette bir anomali enjekte eder."""
    kaynak: Any = rng if rng is not None else random
    t = time.time() if t is None else t

    # Hız: referansa 1. dereceden yaklaş + ivme limiti
    hedef_hiz = 200.0 + 25.0 * math.sin((t - st.t0) / 40.0) + kaynak.uniform(-5.0, 5.0)
    hiz_delta = clamp((hedef_hiz - st.hiz) * 0.35, -MAX_IVME * dt, MAX_IVME * dt)
    st.hiz = clamp(st.hiz + hiz_delta, tm.HIZ_MIN, tm.HIZ_MAX)

    # İrtifa: referansa yaklaş + tırmanış limiti
    hedef_irtifa = 3000.0 + 700.0 * math.sin((t - st.t0) / 55.0) + kaynak.uniform(-30.0, 30.0)
    irtifa_hizi = clamp((hedef_irtifa - st.irtifa) * 0.12, -MAX_TIRMANIS, MAX_TIRMANIS)
    st.irtifa = clamp(st.irtifa + irtifa_hizi * dt, tm.IRTIFA_MIN, tm.IRTIFA_MAX)

    # Yön + konum: km/sa -> km -> derece
    st.heading_deg = (st.heading_deg + kaynak.uniform(-3.0, 3.0)) % 360.0
    adim_derece = (st.hiz / 3600.0 * dt) / KM_PER_DERECE
    st.x += adim_derece * math.cos(math.radians(st.heading_deg))
    st.y += adim_derece * math.sin(math.radians(st.heading_deg)) / max(0.2, math.cos(math.radians(st.x)))

    # Batarya (sezgisel tüketim)
    tuketim = (0.04 + (st.hiz / tm.HIZ_MAX) * 0.06 + abs(hiz_delta) * 0.002) * dt
    st.batarya = max(0.0, st.batarya - tuketim)

    anomali = False
    anomali_nedeni = ""
    if anomali_periyodu > 0 and (seq + anomali_kaydirma) % anomali_periyodu == 0:
        anomali = True
        secim = kaynak.choice(ANOMALI_TURLERI)
        if secim == "asiri_ivme":
            st.hiz = min(tm.HIZ_MAX + 120.0, st.hiz + kaynak.uniform(60.0, 120.0))
            anomali_nedeni = "Aşırı ivme/hız sıçraması"
        elif secim == "asiri_tirmanis":
            st.irtifa = min(tm.IRTIFA_MAX + 2000.0, st.irtifa + kaynak.uniform(800.0, 2000.0))
            anomali_nedeni = "Aşırı tırmanış/irtifa sıçraması"
        elif secim == "sensor_sicrama":
            st.x += kaynak.uniform(0.2, 0.6)
            st.y += kaynak.uniform(0.2, 0.6)
            anomali_nedeni = "Konum sensörü sıçraması"
        else:
            st.batarya = max(0.0, st.batarya - kaynak.uniform(10.0, 35.0))
            anomali_nedeni = "Batarya değeri beklenmedik düşüş"

    paket = {
        "iha_id": iha_id,
        "ts": t,
        "seq": seq,
        "hiz": round(st.hiz, 2),
        "irtifa": round(st.irtifa, 1),
        "batarya": round(st.batarya, 1),
        "x": round(st.x, 6),
        "y": round(st.y, 6),
        "ev_x": round(st.ev_x if st.ev_x is not None else st.x, 6),
        "ev_y": round(st.ev_y if st.ev_y is not None else st.y, 6),
        "anomali": anomali,
        "anomali_nedeni": anomali_nedeni,
    }
    if oturum:
        paket["oturum"] = oturum
    return paket


class Yayinci:
    """Paketleri Redis'e yazar; Redis yoksa yerel tamponda bekletir."""

    def __init__(
        self,
        ayarlar: cfg.Ayarlar,
        redis_fabrika: Callable[[], Any] | None = None,
        tampon_boyutu: int = 3600,
    ) -> None:
        self.ayarlar = ayarlar
        self._fabrika = redis_fabrika
        self.r: Any | None = None
        self.tampon: collections.deque[dict[str, Any]] = collections.deque(maxlen=tampon_boyutu)
        self.gonderilen = 0
        self.tampondan_dusen = 0
        # Kümenin bölümleme düzeni (Redis'ten periyodik okunur; yeniden
        # bölümlemede üretici yeni stream'lere kendiliğinden geçer).
        self.duzen = cfg.Duzen(sayi=ayarlar.shard_sayisi)
        self._duzen_zamani = float("-inf")

    def _baglan(self) -> bool:
        if self.r is not None:
            return True
        from .redis_baglanti import redis_baglan

        self.r = redis_baglan(self.ayarlar.redis, self._fabrika)
        self._duzen_zamani = float("-inf")  # yeni bağlantıda düzeni hemen yeniden oku
        if self.r is not None and self.tampon:
            log.info("Redis geri geldi, tampondaki %d paket gönderiliyor.", len(self.tampon))
        return self.r is not None

    def _duzen_guncelle(self) -> cfg.Duzen:
        assert self.r is not None
        simdi = time.monotonic()
        if simdi - self._duzen_zamani >= self.ayarlar.failover.duzen_yenile_s:
            yeni = cfg.duzen_oku(self.r, self.ayarlar.shard_sayisi)
            if (yeni.nesil, yeni.sayi) != (self.duzen.nesil, self.duzen.sayi) and self._duzen_zamani > float("-inf"):
                log.info("Bölümleme düzeni değişti: %d shard (nesil %d).", yeni.sayi, yeni.nesil)
            self.duzen = yeni
            self._duzen_zamani = simdi
        return self.duzen

    def _yaz(self, paket: dict[str, Any]) -> None:
        assert self.r is not None
        govde = tm.kodla(paket)
        d = self._duzen_guncelle()
        pipe = self.r.pipeline(transaction=False)
        pipe.xadd(
            cfg.telemetri_stream(tm.iha_kimligi(paket), d.sayi, d.nesil),
            {"veri": govde},
            maxlen=self.ayarlar.failover.telemetri_ust_sinir,
            approximate=True,
        )
        pipe.publish(cfg.KANAL_TELEMETRI, govde)
        pipe.execute()
        self.gonderilen += 1

    def bosalt(self, zaman_asimi_s: float = 30.0, bitir: threading.Event | None = None) -> bool:
        """Tamponda kalan paketleri göndermeyi zaman aşımına kadar dener."""
        bitis = time.monotonic() + zaman_asimi_s
        bekle = 0.2
        while self.tampon and time.monotonic() < bitis:
            if self._baglan():
                try:
                    while self.tampon:
                        self._yaz(self.tampon[0])
                        self.tampon.popleft()
                    break
                except Exception as e:  # noqa: BLE001
                    log.debug("Boşaltma denemesi başarısız: %s", e)
                    self.r = None
            time.sleep(bekle)
            bekle = min(2.0, bekle * 2)
        if self.tampon:
            log.error("%d paket gönderilemeden kaldı.", len(self.tampon))
            return False
        return True

    def gonder(self, paket: dict[str, Any]) -> bool:
        """Paketi (ve varsa tampondakileri) gönderir. Gönderilemediyse False."""
        if len(self.tampon) == self.tampon.maxlen:
            self.tampondan_dusen += 1
        self.tampon.append(paket)
        if not self._baglan():
            return False
        try:
            while self.tampon:
                self._yaz(self.tampon[0])
                self.tampon.popleft()
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("Yayın başarısız (%s). %d paket tamponda.", e, len(self.tampon))
            try:
                if self.r is not None:
                    self.r.close()
            except Exception:  # noqa: BLE001
                pass
            self.r = None
            return False


class AcilDurumDinleyici(threading.Thread):
    """``acil_durum`` kanalını dinler; STOP/DEVAM komutlarını olaylara çevirir."""

    def __init__(self, ayarlar: cfg.Ayarlar, durduruldu: threading.Event, bitir: threading.Event) -> None:
        super().__init__(daemon=True, name="acil-durum")
        self.ayarlar = ayarlar
        self.durduruldu = durduruldu
        self.bitir = bitir

    def run(self) -> None:
        while not self.bitir.is_set():
            r = redis_baglan_bekle(self.ayarlar.redis, durdur=self.bitir)
            if r is None:
                return
            try:
                if r.get(cfg.ANAHTAR_SISTEM_DURUMU) == "DURDURULDU":
                    self.durduruldu.set()
                ps = r.pubsub(ignore_subscribe_messages=True)
                ps.subscribe(cfg.KANAL_ACIL)
                while not self.bitir.is_set():
                    m = ps.get_message(timeout=0.5)
                    if not m or m.get("type") != "message":
                        continue
                    komut = str(m.get("data", "")).strip().upper()
                    if komut == "STOP":
                        if not self.durduruldu.is_set():
                            log.warning("ACİL DURUM: STOP alındı, yayın durduruluyor.")
                        self.durduruldu.set()
                    elif komut in ("DEVAM", "START", "RESUME"):
                        if self.durduruldu.is_set():
                            log.info("DEVAM alındı, yayın sürdürülüyor.")
                        self.durduruldu.clear()
            except Exception as e:  # noqa: BLE001
                log.debug("Acil durum dinleyicisi koptu: %s", e)
                self.bitir.wait(1.0)


@dataclass
class Ucak:
    iha_id: str
    durum: UcusDurumu
    seq: int = 0
    kaydirma: int = 0


def filo_olustur(sayi: int, rng: random.Random, onek: str = "IHA") -> list[Ucak]:
    sayi = max(1, sayi)
    return [Ucak(iha_id=f"{onek}-{i + 1}", durum=baslangic_durumu(rng), kaydirma=(i * 7) % 30) for i in range(sayi)]


def calistir(
    ayarlar: cfg.Ayarlar,
    adet: int = 0,
    seed: int | None = None,
    stop_cikis: bool = False,
    bitir: threading.Event | None = None,
    iha_sayisi: int = 1,
) -> Yayinci:
    """Simülasyonu çalıştırır. ``adet`` her İHA için gönderilecek paket sayısıdır."""
    rng = random.Random(seed)
    bitir = bitir or threading.Event()
    durduruldu = threading.Event()
    AcilDurumDinleyici(ayarlar, durduruldu, bitir).start()

    yayinci = Yayinci(ayarlar)
    filo = filo_olustur(iha_sayisi, rng)
    # Her çalıştırma ayrı bir oturumdur: sunucu tekrar gönderilen paketleri
    # (iha_id, oturum, seq) üçlüsüyle ayıklar, yeniden başlatmayı ise tanır.
    oturum = uuid.uuid4().hex[:12]
    dt = ayarlar.publish_periyodu_s
    log.info(
        "Simülatör başladı: %d İHA, stream=%s kanal=%s periyot=%.2fs",
        len(filo),
        cfg.STREAM_TELEMETRI,
        cfg.KANAL_TELEMETRI,
        dt,
    )
    sonraki = time.monotonic()
    while not bitir.is_set():
        if durduruldu.is_set():
            if stop_cikis:
                log.warning("STOP nedeniyle çıkılıyor.")
                break
            bitir.wait(0.2)
            sonraki = time.monotonic()
            continue

        for ucak in filo:
            ucak.seq += 1
            paket = telemetri_uret(
                ucak.durum,
                dt,
                ucak.seq,
                rng,
                ayarlar.anomali_periyodu,
                iha_id=ucak.iha_id,
                anomali_kaydirma=ucak.kaydirma,
                oturum=oturum,
            )
            ok = yayinci.gonder(paket)
            flag = f" [ANOMALİ: {paket['anomali_nedeni']}]" if paket["anomali"] else ""
            durum = "" if ok else f" (tamponda {len(yayinci.tampon)})"
            log.info(
                "%s seq=%d hız=%.1f km/sa irtifa=%.0f m batarya=%%%.1f%s%s",
                ucak.iha_id,
                ucak.seq,
                paket["hiz"],
                paket["irtifa"],
                paket["batarya"],
                flag,
                durum,
            )
        if adet and filo[0].seq >= adet:
            break
        sonraki += dt
        bitir.wait(max(0.0, sonraki - time.monotonic()))
    if yayinci.tampon:
        log.info("Çıkmadan önce tampondaki %d paket gönderiliyor...", len(yayinci.tampon))
        yayinci.bosalt()
    bitir.set()
    return yayinci


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="İHA telemetri simülatörü")
    p.add_argument("--periyot", type=float, help="Yayın periyodu (s)")
    p.add_argument("--anomali-periyodu", type=int, help="Kaç pakette bir anomali (0=kapalı)")
    p.add_argument("--adet", type=int, default=0, help="Bu kadar paket gönderip çık (0=sonsuz)")
    p.add_argument("--seed", type=int, help="Tekrarlanabilir rastgelelik için tohum")
    p.add_argument("--iha-sayisi", type=int, default=1, help="Aynı anda simüle edilecek İHA sayısı")
    p.add_argument("--stop-cikis", action="store_true", help="STOP alınca süreçten çık")
    a = p.parse_args(argv)

    ayarlar = cfg.Ayarlar()
    if a.periyot:
        ayarlar.publish_periyodu_s = a.periyot
    if a.anomali_periyodu is not None:
        ayarlar.anomali_periyodu = a.anomali_periyodu
    loglama_kur(ayarlar.log_seviyesi)
    try:
        calistir(ayarlar, adet=a.adet, seed=a.seed, stop_cikis=a.stop_cikis, iha_sayisi=a.iha_sayisi)
    except KeyboardInterrupt:
        log.info("Simülatör kapatıldı.")


if __name__ == "__main__":
    main()
