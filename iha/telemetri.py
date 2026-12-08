"""Telemetri paket şeması, doğrulama ve (de)serileştirme."""

from __future__ import annotations

import json
import math
from typing import Any

# Normal uçuş zarfı (simülatör ve anomali dedektörü aynı değerleri kullanır).
HIZ_MIN, HIZ_MAX = 120.0, 280.0  # km/sa
IRTIFA_MIN, IRTIFA_MAX = 500.0, 5200.0  # m
BATARYA_MIN, BATARYA_MAX = 0.0, 100.0  # %

ZORUNLU_ALANLAR = ("ts", "seq", "hiz", "irtifa", "batarya", "x", "y")
SAYISAL_ALANLAR = ("ts", "hiz", "irtifa", "batarya", "x", "y")

VARSAYILAN_IHA = "IHA-1"

BIRIMLER = {
    "hiz": "km/sa",
    "irtifa": "m",
    "batarya": "%",
    "x": "°",
    "y": "°",
}


class TelemetriHatasi(ValueError):
    """Paket şemaya uymuyor."""


def dogrula(veri: Any) -> dict[str, Any]:
    """Paketi doğrular ve sayısal alanları ``float``/``int`` olarak normalize eder.

    Hatalıysa :class:`TelemetriHatasi` fırlatır.
    """
    if not isinstance(veri, dict):
        raise TelemetriHatasi("Paket bir sözlük değil")
    eksik = [a for a in ZORUNLU_ALANLAR if a not in veri]
    if eksik:
        raise TelemetriHatasi(f"Eksik alan(lar): {', '.join(eksik)}")
    temiz = dict(veri)
    for alan in SAYISAL_ALANLAR:
        try:
            deger = float(veri[alan])
        except (TypeError, ValueError):
            raise TelemetriHatasi(f"'{alan}' sayısal değil: {veri[alan]!r}") from None
        if math.isnan(deger) or math.isinf(deger):
            raise TelemetriHatasi(f"'{alan}' geçersiz: {deger}")
        temiz[alan] = deger
    try:
        temiz["seq"] = int(veri["seq"])
    except (TypeError, ValueError):
        raise TelemetriHatasi(f"'seq' tam sayı değil: {veri['seq']!r}") from None
    iha_id = str(veri.get("iha_id") or VARSAYILAN_IHA).strip()
    if not iha_id or len(iha_id) > 64:
        raise TelemetriHatasi(f"'iha_id' geçersiz: {veri.get('iha_id')!r}")
    temiz["iha_id"] = iha_id
    temiz["anomali"] = bool(veri.get("anomali", False))
    temiz["anomali_nedeni"] = str(veri.get("anomali_nedeni", "") or "")
    return temiz


def iha_kimligi(veri: Any) -> str:
    """Ham (doğrulanmamış) paketten İHA kimliğini çıkarır; bulunamazsa varsayılanı döner."""
    if isinstance(veri, dict) and veri.get("iha_id"):
        return str(veri["iha_id"]).strip()[:64] or VARSAYILAN_IHA
    return VARSAYILAN_IHA


def kodla(veri: dict[str, Any]) -> str:
    return json.dumps(veri, ensure_ascii=False, separators=(",", ":"))


def coz(ham: str | bytes) -> dict[str, Any]:
    try:
        veri = json.loads(ham)
    except (json.JSONDecodeError, TypeError) as e:
        raise TelemetriHatasi(f"JSON çözülemedi: {e}") from None
    return dogrula(veri)


def mesafe_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """İki koordinat arasındaki büyük çember mesafesi (haversine), km."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, a)))
