"""Çalışan kümede shard sayısını değiştirme (yeniden bölümleme).

Akış:

1. ``python -m iha bolumle --sayi 8`` küme düzenini yeni nesle geçirir ve
   durumu ``GECIS`` yapar. Yeni düzenin anahtarları ayrıdır
   (``iha:telemetri:n<nesil>:<k>``), eski stream'lerle karışmaz.
2. Üreticiler düzeni en geç ``IHA_DUZEN_YENILE_S`` içinde yeniden okur ve yeni
   stream'lere yazmaya başlar.
3. Sunucular eski düzenin shard'larını boşaltır: kalan paketleri işler,
   ``IHA_BOLUMLEME_BEKLE_S`` kadar gecikmeli yazma bekler, stream boşsa
   shard'ı boşaltıldı olarak işaretler. Yeni düzenin shard'ları bu sırada
   lider seçer ama işleme yapmaz; böylece bir İHA'nın eski stream'de kalan
   paketleri yeni stream'dekilerden önce işlenir ve sıra korunur.
4. Son eski shard boşalınca durum ``TAMAM`` olur ve yeni düzen işlemeye başlar.

Veri kaybı ve tekrar olmaz: tekrar ayıklama kümeleri İHA ve oturum bazlıdır,
shard düzeninden bağımsızdır.
"""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

from . import config as cfg
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan_bekle
from .sunucu import olay_yayinla


class BolumlemeHatasi(RuntimeError):
    pass


def yeniden_bolumle(r: Any, yeni_sayi: int, varsayilan_sayi: int = 1) -> cfg.Duzen:
    """Küme düzenini yeni shard sayısına geçirir (geçişi başlatır)."""
    if yeni_sayi < 1:
        raise BolumlemeHatasi("Shard sayısı en az 1 olmalı.")
    with r.pipeline() as pipe:
        pipe.watch(cfg.ANAHTAR_BOLUMLEME)
        d = cfg.duzen_oku(pipe, varsayilan_sayi)
        if d.gecis:
            pipe.unwatch()
            raise BolumlemeHatasi(
                f"Önceki yeniden bölümleme sürüyor ({d.onceki_sayi} -> {d.sayi}); bitmesini bekleyin."
            )
        if d.sayi == yeni_sayi:
            pipe.unwatch()
            raise BolumlemeHatasi(f"Küme zaten {yeni_sayi} shard ile çalışıyor.")
        yeni = cfg.Duzen(nesil=d.nesil + 1, sayi=yeni_sayi, durum=cfg.GECIS, onceki_nesil=d.nesil, onceki_sayi=d.sayi)
        pipe.multi()
        pipe.hset(
            cfg.ANAHTAR_BOLUMLEME,
            mapping={
                "nesil": yeni.nesil,
                "sayi": yeni.sayi,
                "durum": yeni.durum,
                "onceki_nesil": yeni.onceki_nesil,
                "onceki_sayi": yeni.onceki_sayi,
                "zaman": time.time(),
            },
        )
        pipe.hdel(cfg.ANAHTAR_BOLUMLEME, "bitis")
        pipe.delete(cfg.ONEK_BOSALAN + str(yeni.onceki_nesil))
        pipe.execute()
    mesaj = f"Yeniden bölümleme başladı: {yeni.onceki_sayi} -> {yeni.sayi} shard (nesil {yeni.nesil})"
    olay_yayinla(r, "BOLUMLEME", "yonetici", mesaj, nesil=yeni.nesil, sayi=yeni.sayi, onceki_sayi=yeni.onceki_sayi)
    return yeni


def tamamlanmasini_bekle(r: Any, nesil: int, zaman_asimi_s: float) -> bool:
    bitis = time.monotonic() + zaman_asimi_s
    while time.monotonic() < bitis:
        d = cfg.duzen_oku(r)
        if d.nesil != nesil:
            return False
        if not d.gecis:
            return True
        time.sleep(0.2)
    return False


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Çalışan kümede shard sayısını değiştir")
    p.add_argument("--sayi", type=int, help="Yeni shard sayısı")
    p.add_argument("--bekle", type=float, default=0, help="Geçişin bitmesini en fazla bu kadar saniye bekle")
    p.add_argument("--durum", action="store_true", help="Yalnızca mevcut düzeni yazdır")
    a = p.parse_args(argv)
    ayarlar = cfg.Ayarlar()
    loglama_kur(ayarlar.log_seviyesi)
    r = redis_baglan_bekle(ayarlar.redis)
    if a.durum or a.sayi is None:
        d = cfg.duzen_oku(r, ayarlar.shard_sayisi)
        ek = f", geçiş: {d.onceki_sayi} -> {d.sayi}" if d.gecis else ""
        print(f"{d.sayi} shard, nesil {d.nesil}, durum {d.durum}{ek}")
        return
    try:
        yeni = yeniden_bolumle(r, a.sayi, ayarlar.shard_sayisi)
    except BolumlemeHatasi as e:
        print(f"Hata: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"Geçiş başladı: {yeni.onceki_sayi} -> {yeni.sayi} shard (nesil {yeni.nesil}).")
    if a.bekle:
        if tamamlanmasini_bekle(r, yeni.nesil, a.bekle):
            print("Geçiş tamamlandı.")
        else:
            print("Geçiş belirtilen sürede tamamlanmadı (sunucular çalışıyor mu?).", file=sys.stderr)
            sys.exit(3)


if __name__ == "__main__":
    main()
