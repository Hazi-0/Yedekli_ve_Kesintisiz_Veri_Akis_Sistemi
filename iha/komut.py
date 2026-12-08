"""Sisteme komut gönderme: acil durdurma, devam, manuel failover."""

from __future__ import annotations

import argparse
import time
from typing import Any

from . import config as cfg
from .redis_baglanti import redis_baglan_bekle
from .sunucu import olay_yayinla


def acil_stop(r: Any, kaynak: str = "operator") -> None:
    r.set(cfg.ANAHTAR_SISTEM_DURUMU, "DURDURULDU")
    r.publish(cfg.KANAL_ACIL, "STOP")
    olay_yayinla(r, "STOP", kaynak, "ACİL DURUM: STOP gönderildi")


def devam(r: Any, kaynak: str = "operator") -> None:
    r.set(cfg.ANAHTAR_SISTEM_DURUMU, "CALISIYOR")
    r.publish(cfg.KANAL_ACIL, "DEVAM")
    olay_yayinla(r, "DEVAM", kaynak, "Sistem yeniden başlatıldı (DEVAM)")


def devret(r: Any, hedef: str = "", kaynak: str = "operator") -> None:
    r.publish(cfg.KANAL_KOMUT, f"DEVRET:{hedef}" if hedef else "DEVRET")
    olay_yayinla(r, "DEVRET_ISTEGI", kaynak, "Manuel failover istendi" + (f" ({hedef})" if hedef else ""))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Sisteme komut gönder")
    p.add_argument("komut", choices=["stop", "devam", "devret"])
    p.add_argument("--hedef", default="", help="devret için: liderliği bırakacak sunucu id'si")
    a = p.parse_args(argv)
    r = redis_baglan_bekle(cfg.Ayarlar().redis)
    {"stop": lambda: acil_stop(r), "devam": lambda: devam(r), "devret": lambda: devret(r, a.hedef)}[a.komut]()
    time.sleep(0.1)
    print(f"'{a.komut}' gönderildi.")


if __name__ == "__main__":
    main()
