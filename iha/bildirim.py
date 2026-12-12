"""Webhook bildirimleri: kritik anomalileri ve küme olaylarını sohbet kanallarına iletir.

    IHA_WEBHOOK=https://hooks.slack.com/services/... python -m iha bildirim

Redis'teki işlenmiş paket ve olay kanallarını dinler; seçilen olayları ve
belirlenen seviyedeki anomalileri ``IHA_WEBHOOK`` içindeki (virgülle ayrılmış)
adreslere gönderir. Gövde biçimi adrese göre seçilir:

* Slack (``hooks.slack.com``) ve Microsoft Teams/Power Automate: ``{"text": ...}``
* Discord (``discord.com/api/webhooks``): ``{"content": ...}``
* Diğer adresler: ``{"text": ..., "bildirim": {...}}`` (ham ayrıntılarla)

Aynı İHA'nın aynı bulgusu ``IHA_BILDIRIM_ARALIK_S`` saniyede bir kez bildirilir
(her sayıda paket gelse de kanal boğulmaz). Bu sınır Redis'te tutulduğundan
birden fazla bildirim süreci çalışsa da her bildirim bir kez gider.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import queue
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import config as cfg
from .config import _env_float, _env_str
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan_bekle

log = logging.getLogger("iha.bildirim")

ONEK_SINIR = "iha:bildirim:"
VARSAYILAN_OLAYLAR = "FAILOVER,STOP,BOLUMLEME,IHA_SESSIZ,IHA_DONDU,YAKINLIK"
SEVIYE_SIRASI = {"NORMAL": 0, "UYARI": 1, "KRITIK": 2}
KUYRUK_UZUNLUK = 1000


def _liste(deger: str) -> list[str]:
    return [p.strip() for p in deger.split(",") if p.strip()]


@dataclass
class BildirimAyarlari:
    webhooklar: list[str] = field(default_factory=lambda: _liste(_env_str("IHA_WEBHOOK", "")))
    olaylar: set[str] = field(
        default_factory=lambda: {o.upper() for o in _liste(_env_str("IHA_BILDIRIM_OLAYLAR", VARSAYILAN_OLAYLAR))}
    )
    # Bu seviye ve üstündeki paket bulguları bildirilir; "KAPALI" ile kapatılır.
    seviye: str = field(default_factory=lambda: _env_str("IHA_BILDIRIM_SEVIYE", "KRITIK").upper())
    aralik_s: float = field(default_factory=lambda: _env_float("IHA_BILDIRIM_ARALIK_S", 60.0))
    zaman_asimi_s: float = field(default_factory=lambda: _env_float("IHA_BILDIRIM_ZAMAN_ASIMI_S", 5.0))
    deneme: int = 3


@dataclass(frozen=True)
class Bildirim:
    anahtar: str  # sıklık sınırı için (ör. "anomali:IHA-1:YASAK_BOLGE")
    baslik: str
    metin: str
    seviye: str
    ayrinti: dict[str, Any]

    def duz_metin(self) -> str:
        isaret = {"KRITIK": "🔴", "UYARI": "🟠"}.get(self.seviye, "🔵")
        return f"{isaret} *{self.baslik}*\n{self.metin}"


def olaydan(olay: dict[str, Any], izinli: set[str]) -> Bildirim | None:
    tur = str(olay.get("tur", "")).upper()
    if tur not in izinli:
        return None
    if tur in ("FAILOVER", "STOP", "IHA_SESSIZ", "YAKINLIK"):
        seviye = "KRITIK"
    else:
        seviye = "BILGI" if tur == "IHA_DONDU" else "UYARI"
    sunucu = olay.get("sunucu", "?")
    mesaj = str(olay.get("mesaj", ""))
    # Olaylar zaten seyrek; yine de aynı sunucunun aynı türdeki olay fırtınasını sınırlamak için.
    ek = olay.get("shard", "")
    return Bildirim(
        anahtar=f"olay:{tur}:{sunucu}:{ek}:{mesaj}",
        baslik=f"Küme olayı: {tur}",
        metin=f"{mesaj} (sunucu: {sunucu})",
        seviye=seviye,
        ayrinti=olay,
    )


def paketten(sonuc: dict[str, Any], esik: str) -> list[Bildirim]:
    if esik not in SEVIYE_SIRASI:
        return []
    alt = SEVIYE_SIRASI[esik]
    iha = sonuc.get("iha_id", "?")
    veri = sonuc.get("veri") if isinstance(sonuc.get("veri"), dict) else {}
    out = []
    for b in sonuc.get("bulgular") or []:
        if not isinstance(b, dict) or SEVIYE_SIRASI.get(b.get("seviye", ""), 0) < alt:
            continue
        konum = ""
        if isinstance(veri, dict) and "x" in veri and "y" in veri:
            konum = f" · konum {float(veri['x']):.5f}, {float(veri['y']):.5f}"
        out.append(
            Bildirim(
                anahtar=f"anomali:{iha}:{b.get('kod')}",
                baslik=f"{iha}: {b.get('kod')}",
                metin=f"{b.get('mesaj')} (seq {veri.get('seq', '?') if isinstance(veri, dict) else '?'}{konum})",
                seviye=str(b.get("seviye")),
                ayrinti={"iha_id": iha, "bulgu": b, "veri": veri, "sunucu": sonuc.get("sunucu")},
            )
        )
    return out


def _alan_adi(host: str, *adlar: str) -> bool:
    """``host`` verilen alan adlarından biri ya da onların alt alanı mı?"""
    return any(host == a or host.endswith("." + a) for a in adlar)


def govde(url: str, b: Bildirim) -> dict[str, Any]:
    metin = b.duz_metin()
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    if _alan_adi(host, "discord.com", "discordapp.com") and u.path.startswith("/api/webhooks"):
        return {"content": metin[:2000]}
    if _alan_adi(host, "hooks.slack.com", "office.com", "logic.azure.com"):
        return {"text": metin}
    return {"text": metin, "bildirim": {"baslik": b.baslik, "seviye": b.seviye, "ayrinti": b.ayrinti}}


def http_gonder(url: str, veri: dict[str, Any], zaman_asimi_s: float) -> None:
    istek = urllib.request.Request(
        url,
        data=json.dumps(veri, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "iha-bildirim"},
        method="POST",
    )
    with urllib.request.urlopen(istek, timeout=zaman_asimi_s) as y:  # noqa: S310 (adresler yönetici ayarı)
        y.read()


def _gizle(url: str) -> str:
    """Webhook adresindeki gizli kısmı (yol ve sorgu) loglara yazmamak için."""
    u = urllib.parse.urlsplit(url)
    return f"{u.scheme}://{u.hostname}/…"


class Bildirici:
    """Bildirimleri sıklık sınırıyla süzüp arka planda gönderir."""

    def __init__(
        self,
        ayarlar: BildirimAyarlari,
        r: Any = None,
        gonderici: Callable[[str, dict[str, Any], float], None] = http_gonder,
    ) -> None:
        self.ayarlar = ayarlar
        self.r = r
        self.gonderici = gonderici
        self.kuyruk: queue.Queue[Bildirim | None] = queue.Queue(maxsize=KUYRUK_UZUNLUK)
        self.gonderilen = 0
        self.basarisiz = 0
        self.sinirlanan = 0
        self.dusurulen = 0
        self._yerel_sinir: dict[str, float] = {}
        self._thread: threading.Thread | None = None

    def izin_var(self, anahtar: str) -> bool:
        if self.ayarlar.aralik_s <= 0:
            return True
        ozet = hashlib.sha1(anahtar.encode()).hexdigest()[:20]  # noqa: S324 (yalnızca anahtar kısaltma)
        if self.r is not None:
            try:
                return bool(self.r.set(ONEK_SINIR + ozet, "1", nx=True, px=int(self.ayarlar.aralik_s * 1000)))
            except Exception as e:  # noqa: BLE001
                log.debug("Sıklık sınırı Redis'te tutulamadı, yerel sınır kullanılıyor: %s", e)
        simdi = time.monotonic()
        if simdi < self._yerel_sinir.get(ozet, 0.0):
            return False
        self._yerel_sinir[ozet] = simdi + self.ayarlar.aralik_s
        if len(self._yerel_sinir) > 10000:
            self._yerel_sinir = {k: v for k, v in self._yerel_sinir.items() if v > simdi}
        return True

    def bildir(self, b: Bildirim) -> bool:
        if not self.izin_var(b.anahtar):
            self.sinirlanan += 1
            return False
        try:
            self.kuyruk.put_nowait(b)
        except queue.Full:
            self.dusurulen += 1
            log.warning("Bildirim kuyruğu dolu, bildirim düşürüldü: %s", b.baslik)
            return False
        return True

    def isle(self, kanal: str, govde_metni: str) -> int:
        """Redis'ten gelen tek bir mesajı değerlendirir; kuyruğa eklenen bildirim sayısını döner."""
        try:
            veri = json.loads(govde_metni)
        except (TypeError, ValueError):
            return 0
        if not isinstance(veri, dict):
            return 0
        if kanal == cfg.KANAL_OLAYLAR:
            b = olaydan(veri, self.ayarlar.olaylar)
            return int(b is not None and self.bildir(b))
        if kanal == cfg.KANAL_ISLENMIS:
            return sum(self.bildir(b) for b in paketten(veri, self.ayarlar.seviye))
        return 0

    def gonder(self, b: Bildirim) -> None:
        for url in self.ayarlar.webhooklar:
            for deneme in range(self.ayarlar.deneme):
                try:
                    self.gonderici(url, govde(url, b), self.ayarlar.zaman_asimi_s)
                    self.gonderilen += 1
                    break
                except Exception as e:  # noqa: BLE001
                    kalici = isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code != 429
                    if kalici or deneme == self.ayarlar.deneme - 1:
                        self.basarisiz += 1
                        log.warning("Bildirim gönderilemedi (%s): %s", _gizle(url), e)
                        break
                    time.sleep(min(8.0, 0.5 * 2**deneme))

    def baslat(self) -> None:
        self._thread = threading.Thread(target=self._calis, daemon=True, name="bildirim-gonderici")
        self._thread.start()

    def durdur(self, bekle_s: float = 5.0) -> None:
        self.kuyruk.put(None)
        if self._thread is not None:
            self._thread.join(bekle_s)

    def _calis(self) -> None:
        while True:
            b = self.kuyruk.get()
            if b is None:
                return
            self.gonder(b)


def dinle(
    bildirici: Bildirici, ayarlar: cfg.Ayarlar, bitir: threading.Event, redis_fabrika: Callable[[], Any] | None = None
) -> None:
    """Redis kanallarını dinler; bağlantı koparsa yeniden bağlanır."""
    bekle = 0.5
    while not bitir.is_set():
        try:
            r = redis_baglan_bekle(ayarlar.redis, durdur=bitir, fabrika=redis_fabrika)
            if r is None:
                return
            bildirici.r = r
            ps = r.pubsub(ignore_subscribe_messages=True)
            ps.subscribe(cfg.KANAL_ISLENMIS, cfg.KANAL_OLAYLAR)
            log.info("Bildirim servisi dinliyor (%d webhook)", len(bildirici.ayarlar.webhooklar))
            bekle = 0.5
            while not bitir.is_set():
                m = ps.get_message(timeout=1.0)
                if m and m.get("type") == "message":
                    bildirici.isle(m["channel"], m["data"])
        except Exception as e:  # noqa: BLE001
            log.warning("Redis bağlantısı koptu, yeniden denenecek: %s", e)
            bitir.wait(bekle)
            bekle = min(10.0, bekle * 2)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Kritik anomali ve küme olaylarını webhook'lara bildir")
    p.add_argument("--webhook", action="append", help="Webhook adresi (birden fazla verilebilir; IHA_WEBHOOK)")
    p.add_argument("--seviye", choices=["KRITIK", "UYARI", "KAPALI"], help="Bildirilecek en düşük bulgu seviyesi")
    p.add_argument("--aralik", type=float, help="Aynı bildirimin tekrarlanma aralığı (s)")
    p.add_argument("--dene", action="store_true", help="Deneme bildirimi gönder ve çık")
    a = p.parse_args(argv)
    ayarlar = cfg.Ayarlar()
    loglama_kur(ayarlar.log_seviyesi)
    b_ayar = BildirimAyarlari()
    if a.webhook:
        b_ayar.webhooklar = a.webhook
    if a.seviye:
        b_ayar.seviye = a.seviye
    if a.aralik is not None:
        b_ayar.aralik_s = a.aralik
    if not b_ayar.webhooklar:
        p.error("En az bir webhook gerekli (--webhook veya IHA_WEBHOOK)")
    bildirici = Bildirici(b_ayar)
    if a.dene:
        bildirici.gonder(Bildirim("dene", "Deneme bildirimi", "İHA bildirim servisi çalışıyor.", "UYARI", {}))
        print(f"gönderilen={bildirici.gonderilen} başarısız={bildirici.basarisiz}")
        raise SystemExit(0 if bildirici.basarisiz == 0 else 1)
    bitir = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: bitir.set())
    bildirici.baslat()
    try:
        dinle(bildirici, ayarlar, bitir)
    except KeyboardInterrupt:
        pass
    finally:
        bitir.set()
        bildirici.durdur()


if __name__ == "__main__":
    main()
