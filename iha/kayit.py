"""Uçuş kaydı: CSV'ye kaydetme, dışa aktarma ve tekrar oynatma."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import time
import uuid
from pathlib import Path
from typing import IO, Any

from . import config as cfg
from . import telemetri as tm
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan_bekle

log = logging.getLogger("iha.kayit")

ALANLAR = [
    "iha_id",
    "ts",
    "seq",
    "hiz",
    "irtifa",
    "batarya",
    "x",
    "y",
    "anomali",
    "anomali_nedeni",
    "seviye",
    "bulgular",
    "sunucu",
]


def csv_satiri(sonuc: dict[str, Any]) -> dict[str, Any]:
    """İşlenmiş bir sonucu CSV satırına (``ALANLAR``) çevirir."""
    veri = sonuc.get("veri", sonuc)
    satir = dict(veri) if isinstance(veri, dict) else {}
    satir["seviye"] = sonuc.get("seviye", "")
    satir["sunucu"] = sonuc.get("sunucu", "")
    satir["bulgular"] = " | ".join(b.get("mesaj", "") for b in sonuc.get("bulgular", []) if isinstance(b, dict))
    return satir


class CsvKaydedici:
    """İşlenmiş paketleri satır satır CSV dosyasına yazar."""

    def __init__(self, yol: str | Path) -> None:
        self.yol = Path(yol)
        yeni = not self.yol.exists() or self.yol.stat().st_size == 0
        self._dosya: IO[str] = open(self.yol, "a", newline="", encoding="utf-8")
        self._yazici = csv.DictWriter(self._dosya, fieldnames=ALANLAR, extrasaction="ignore")
        if yeni:
            self._yazici.writeheader()
        self.satir = 0

    def yaz(self, sonuc: dict[str, Any]) -> None:
        self._yazici.writerow(csv_satiri(sonuc))
        self._dosya.flush()
        self.satir += 1

    def kapat(self) -> None:
        self._dosya.close()


def disa_aktar(r: Any, yol: str | Path, adet: int | None = None) -> int:
    """``iha:islenmis`` Stream'indeki kayıtları CSV'ye yazar."""
    kaydedici = CsvKaydedici(yol)
    n = 0
    try:
        son = "-"
        while True:
            kayitlar = r.xrange(cfg.STREAM_ISLENMIS, min=son, max="+", count=500)
            if son != "-" and kayitlar:
                kayitlar = kayitlar[1:]
            if not kayitlar:
                break
            for kid, alanlar in kayitlar:
                sonuc = json.loads(alanlar.get("sonuc") or "{}")
                kaydedici.yaz(sonuc)
                n += 1
                son = kid
                if adet and n >= adet:
                    return n
    finally:
        kaydedici.kapat()
    return n


def tekrar_oynat(
    r: Any,
    yol: str | Path,
    hiz_carpani: float = 1.0,
    simdiki_zaman: bool = True,
    shard_sayisi: int | None = None,
) -> int:
    """Kaydedilmiş bir uçuşu telemetri akışına yeniden gönderir."""
    if shard_sayisi is None:
        shard_sayisi = cfg.Ayarlar().shard_sayisi
    duzen = cfg.duzen_oku(r, shard_sayisi)
    duzen_zamani = time.monotonic()
    with open(yol, newline="", encoding="utf-8") as f:
        satirlar = list(csv.DictReader(f))
    n = 0
    onceki_ts: float | None = None
    oturum = "oynat-" + uuid.uuid4().hex[:8]
    for s in satirlar:
        try:
            paket = tm.dogrula(
                {
                    **{k: s[k] for k in tm.ZORUNLU_ALANLAR},
                    "anomali": s.get("anomali") in ("True", "true", "1"),
                    "anomali_nedeni": s.get("anomali_nedeni", ""),
                    "iha_id": s.get("iha_id") or tm.VARSAYILAN_IHA,
                    "oturum": oturum,
                }
            )
        except (tm.TelemetriHatasi, KeyError) as e:
            log.warning("Satır atlandı: %s", e)
            continue
        if onceki_ts is not None and hiz_carpani > 0:
            time.sleep(max(0.0, (paket["ts"] - onceki_ts) / hiz_carpani))
        onceki_ts = paket["ts"]
        if simdiki_zaman:
            paket["ts"] = time.time()
        govde = tm.kodla(paket)
        if time.monotonic() - duzen_zamani >= 1.0:
            duzen, duzen_zamani = cfg.duzen_oku(r, shard_sayisi), time.monotonic()
        r.xadd(cfg.telemetri_stream(tm.iha_kimligi(paket), duzen.sayi, duzen.nesil), {"veri": govde})
        r.publish(cfg.KANAL_TELEMETRI, govde)
        n += 1
    return n


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Uçuş kaydı araçları")
    alt = p.add_subparsers(dest="komut", required=True)
    d = alt.add_parser("disa-aktar", help="İşlenmiş akışı CSV'ye yaz")
    d.add_argument("dosya")
    d.add_argument("--adet", type=int)
    t = alt.add_parser("oynat", help="CSV kaydını telemetri akışına yeniden gönder")
    t.add_argument("dosya")
    t.add_argument("--hiz", type=float, default=1.0, help="Oynatma hız çarpanı (0=beklemeden)")
    a = p.parse_args(argv)
    ayarlar = cfg.Ayarlar()
    loglama_kur(ayarlar.log_seviyesi)
    r = redis_baglan_bekle(ayarlar.redis)
    if a.komut == "disa-aktar":
        n = disa_aktar(r, a.dosya, a.adet)
        log.info("%d kayıt %s dosyasına yazıldı.", n, a.dosya)
    else:
        n = tekrar_oynat(r, a.dosya, a.hiz)
        log.info("%d paket yeniden oynatıldı.", n)


if __name__ == "__main__":
    main()
