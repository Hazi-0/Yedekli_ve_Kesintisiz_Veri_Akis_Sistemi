"""Tek giriş noktası: ``python -m iha <komut>``."""

from __future__ import annotations

import sys

KOMUTLAR = {
    "simulator": ("iha.simulator", "Telemetri simülatörünü başlat"),
    "sunucu": ("iha.sunucu", "Aktif/yedek işleme sunucusunu başlat"),
    "arayuz": ("iha.arayuz", "Komuta-kontrol arayüzünü aç"),
    "web": ("iha.web", "Tarayıcı tabanlı izleme arayüzünü başlat"),
    "izle": ("iha.izleme", "Küme durumunu terminalde izle"),
    "kayit": ("iha.kayit", "Uçuş kaydını dışa aktar / yeniden oynat"),
    "komut": ("iha.komut", "Sisteme komut gönder (stop, devam, devret)"),
    "guvenlik": ("iha.guvenlik", "Redis ACL kullanıcıları ve TLS sertifikaları üret"),
    "bolumle": ("iha.bolumle", "Çalışan kümede shard sayısını değiştir (yeniden bölümleme)"),
    "yuk": ("iha.yuk", "Yük testi: işlenme hızını ve uçtan uca gecikmeyi ölç"),
    "bildirim": ("iha.bildirim", "Kritik anomali ve küme olaylarını Slack/Discord/Teams'e bildir"),
    "rapor": ("iha.rapor", "Uçuş sonrası HTML rapor (rota, özet, anomaliler)"),
    "kaos": ("iha.kaos", "Redis önünde gecikme/kopma/bölünme enjekte eden vekil"),
}


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] in ("--version", "-V", "surum"):
        from . import __version__

        print(f"iha {__version__}")
        return
    if len(sys.argv) < 2 or sys.argv[1] not in KOMUTLAR:
        print("Kullanım: python -m iha <komut> [seçenekler]\n\nKomutlar:")
        for ad, (_, aciklama) in KOMUTLAR.items():
            print(f"  {ad:<10} {aciklama}")
        sys.exit(0 if len(sys.argv) < 2 else 2)
    import importlib

    modul = importlib.import_module(KOMUTLAR[sys.argv[1]][0])
    modul.main(sys.argv[2:])


if __name__ == "__main__":
    main()
