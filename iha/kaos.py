"""Ağ kaos aracı: Redis önüne konan, arızalar enjekte eden bir TCP vekili.

Bileşenler Redis yerine bu vekile bağlanır (ör. ``IHA_REDIS_PORT=6380``).
Vekil trafiği gerçek Redis'e aktarırken şunları yapabilir:

* ``--gecikme-ms``: her veri parçasına sabit gecikme (+ ``--sapma-ms`` rastgele sapma),
* ``--kopar-olasilik``: her saniye, açık bağlantıların her birini bu olasılıkla koparır,
* ``--bolunme "10:5"``: 10 saniye normal, 5 saniye tam ağ bölünmesi (yeni bağlantı
  reddedilir, var olanlar koparılır) döngüsü.

Böylece simülatör tamponunun, yeniden bağlanmanın ve failover'ın gerçekçi ağ
sorunları altında veri kaybetmediği denenebilir.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import random
import time
from dataclasses import dataclass, field

from .loglama import loglama_kur

log = logging.getLogger("iha.kaos")


@dataclass
class KaosAyarlari:
    hedef_host: str = "127.0.0.1"
    hedef_port: int = 6379
    dinle_host: str = "127.0.0.1"
    dinle_port: int = 6380
    gecikme_ms: float = 0.0
    sapma_ms: float = 0.0
    kopar_olasilik: float = 0.0
    bolunme_normal_s: float = 0.0
    bolunme_kesik_s: float = 0.0
    tohum: int | None = None


@dataclass
class KaosIstatistik:
    baglanti: int = 0
    koparilan: int = 0
    reddedilen: int = 0
    aktarilan_bayt: int = 0
    bolunme_sayisi: int = 0


@dataclass
class KaosVekili:
    ayar: KaosAyarlari
    istatistik: KaosIstatistik = field(default_factory=KaosIstatistik)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.ayar.tohum)
        self._baglantilar: set[tuple[asyncio.StreamWriter, asyncio.StreamWriter]] = set()
        self._bolunmus = False
        self._sunucu: asyncio.base_events.Server | None = None
        self.port: int = self.ayar.dinle_port

    @property
    def bolunmus(self) -> bool:
        return self._bolunmus

    async def baslat(self) -> None:
        self._sunucu = await asyncio.start_server(self._istemci, self.ayar.dinle_host, self.ayar.dinle_port)
        self.port = self._sunucu.sockets[0].getsockname()[1]
        log.info(
            "Kaos vekili %s:%d -> %s:%d (gecikme=%.0f±%.0fms, kopma=%.2f/s, bölünme=%s)",
            self.ayar.dinle_host,
            self.port,
            self.ayar.hedef_host,
            self.ayar.hedef_port,
            self.ayar.gecikme_ms,
            self.ayar.sapma_ms,
            self.ayar.kopar_olasilik,
            f"{self.ayar.bolunme_normal_s:.0f}s/{self.ayar.bolunme_kesik_s:.0f}s"
            if self.ayar.bolunme_kesik_s
            else "yok",
        )
        self._gorevler = [asyncio.create_task(self._kaos_dongusu())]

    async def durdur(self) -> None:
        for g in getattr(self, "_gorevler", []):
            g.cancel()
        if self._sunucu is not None:
            self._sunucu.close()
            await self._sunucu.wait_closed()
        self.hepsini_kopar()

    def hepsini_kopar(self) -> int:
        n = 0
        for a, b in list(self._baglantilar):
            for w in (a, b):
                try:
                    w.transport.abort()
                except Exception:  # noqa: BLE001
                    pass
            n += 1
        self._baglantilar.clear()
        self.istatistik.koparilan += n
        return n

    def bolunme_ayarla(self, bolunmus: bool) -> None:
        if bolunmus and not self._bolunmus:
            self.istatistik.bolunme_sayisi += 1
            n = self.hepsini_kopar()
            log.warning("AĞ BÖLÜNMESİ başladı (%d bağlantı koparıldı)", n)
        elif not bolunmus and self._bolunmus:
            log.warning("Ağ bölünmesi bitti")
        self._bolunmus = bolunmus

    async def _kaos_dongusu(self) -> None:
        a = self.ayar
        donem_bas = time.monotonic()
        while True:
            await asyncio.sleep(1.0)
            if a.bolunme_kesik_s > 0:
                gecen = (time.monotonic() - donem_bas) % (a.bolunme_normal_s + a.bolunme_kesik_s)
                self.bolunme_ayarla(gecen >= a.bolunme_normal_s)
            if a.kopar_olasilik > 0:
                for cift in list(self._baglantilar):
                    if self._rng.random() < a.kopar_olasilik:
                        for w in cift:
                            w.transport.abort()
                        self._baglantilar.discard(cift)
                        self.istatistik.koparilan += 1

    async def _istemci(self, okuyucu: asyncio.StreamReader, yazici: asyncio.StreamWriter) -> None:
        if self._bolunmus:
            self.istatistik.reddedilen += 1
            yazici.transport.abort()
            return
        try:
            h_okuyucu, h_yazici = await asyncio.open_connection(self.ayar.hedef_host, self.ayar.hedef_port)
        except OSError as e:
            log.warning("Hedefe bağlanılamadı: %s", e)
            yazici.transport.abort()
            return
        self.istatistik.baglanti += 1
        cift = (yazici, h_yazici)
        self._baglantilar.add(cift)
        try:
            await asyncio.gather(self._aktar(okuyucu, h_yazici), self._aktar(h_okuyucu, yazici))
        finally:
            self._baglantilar.discard(cift)
            for w in cift:
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass

    async def _aktar(self, okuyucu: asyncio.StreamReader, yazici: asyncio.StreamWriter) -> None:
        try:
            while True:
                veri = await okuyucu.read(65536)
                if not veri:
                    break
                gecikme = self.ayar.gecikme_ms + self._rng.uniform(-self.ayar.sapma_ms, self.ayar.sapma_ms)
                if gecikme > 0:
                    await asyncio.sleep(gecikme / 1000.0)
                yazici.write(veri)
                await yazici.drain()
                self.istatistik.aktarilan_bayt += len(veri)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                yazici.transport.abort()
            except Exception:  # noqa: BLE001
                pass


def _bolunme_coz(deger: str) -> tuple[float, float]:
    if not deger:
        return 0.0, 0.0
    normal, _, kesik = deger.partition(":")
    return float(normal), float(kesik)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Redis önünde arıza enjekte eden TCP vekili")
    p.add_argument("--hedef", default="127.0.0.1:6379", help="Gerçek Redis adresi")
    p.add_argument("--dinle", default="127.0.0.1:6380", help="Vekilin dinleyeceği adres")
    p.add_argument("--gecikme-ms", type=float, default=0.0)
    p.add_argument("--sapma-ms", type=float, default=0.0)
    p.add_argument("--kopar-olasilik", type=float, default=0.0, help="Saniye başına bağlantı koparma olasılığı")
    p.add_argument("--bolunme", default="", help="'normal_s:kesik_s' döngüsü, ör. 10:5")
    p.add_argument("--tohum", type=int)
    a = p.parse_args(argv)
    hh, _, hp = a.hedef.rpartition(":")
    dh, _, dp = a.dinle.rpartition(":")
    normal, kesik = _bolunme_coz(a.bolunme)
    ayar = KaosAyarlari(
        hedef_host=hh or "127.0.0.1",
        hedef_port=int(hp),
        dinle_host=dh or "127.0.0.1",
        dinle_port=int(dp),
        gecikme_ms=a.gecikme_ms,
        sapma_ms=a.sapma_ms,
        kopar_olasilik=a.kopar_olasilik,
        bolunme_normal_s=normal,
        bolunme_kesik_s=kesik,
        tohum=a.tohum,
    )
    loglama_kur("INFO")

    async def calis() -> None:
        v = KaosVekili(ayar)
        await v.baslat()
        try:
            while True:
                await asyncio.sleep(10)
                i = v.istatistik
                log.info(
                    "bağlantı=%d koparılan=%d reddedilen=%d aktarılan=%.1f KB",
                    i.baglanti,
                    i.koparilan,
                    i.reddedilen,
                    i.aktarilan_bayt / 1024,
                )
        finally:
            await v.durdur()

    try:
        asyncio.run(calis())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
