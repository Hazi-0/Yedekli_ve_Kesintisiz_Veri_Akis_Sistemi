"""Coğrafi sınırlar (geofence).

Bölgeler bir JSON dosyasından okunur (``IHA_BOLGE_DOSYASI``)::

    {"bolgeler": [
        {"ad": "Havalimanı", "tur": "yasak",  "poligon": [[39.95, 32.66], [39.95, 32.72], ...]},
        {"ad": "Görev alanı", "tur": "izinli", "poligon": [[39.0, 32.0], ...]}
    ]}

Noktalar ``[enlem, boylam]`` sırasındadır (telemetride ``x`` enlem, ``y`` boylam).

* **yasak** bölgeye girmek KRITIK ``YASAK_BOLGE`` bulgusu üretir.
* En az bir **izinli** bölge tanımlıysa, hepsinin dışına çıkmak UYARI
  ``IZINLI_ALAN_DISI`` bulgusu üretir.

Bulgular yalnızca geçişte (giriş/çıkış anında) üretilir; İHA bölgede kaldığı
sürece her pakette tekrar edilmez. Lider değişiminde yeni sunucu son işlenen
paketten durumu sessizce yükler, böylece aynı ihlal iki kez bildirilmez.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

YASAK = "yasak"
IZINLI = "izinli"
TURLER = (YASAK, IZINLI)


class BolgeHatasi(ValueError):
    pass


@dataclass(frozen=True)
class Bolge:
    ad: str
    tur: str
    poligon: tuple[tuple[float, float], ...]
    # Hızlı eleme için sınır kutusu: (min_enlem, min_boylam, max_enlem, max_boylam)
    kutu: tuple[float, float, float, float] = field(init=False, compare=False)

    def __post_init__(self) -> None:
        enlemler = [p[0] for p in self.poligon]
        boylamlar = [p[1] for p in self.poligon]
        object.__setattr__(self, "kutu", (min(enlemler), min(boylamlar), max(enlemler), max(boylamlar)))

    def icinde(self, enlem: float, boylam: float) -> bool:
        a, b, c, d = self.kutu
        if not (a <= enlem <= c and b <= boylam <= d):
            return False
        return nokta_poligonda(enlem, boylam, self.poligon)

    def sozluk(self) -> dict[str, Any]:
        return {"ad": self.ad, "tur": self.tur, "poligon": [list(p) for p in self.poligon]}


def nokta_poligonda(enlem: float, boylam: float, poligon: tuple[tuple[float, float], ...]) -> bool:
    """Işın atma (ray casting) ile nokta-poligon testi.

    Bölgeler birkaç km ölçeğinde olduğundan düzlemsel yaklaşım yeterlidir.
    """
    icinde = False
    n = len(poligon)
    j = n - 1
    for i in range(n):
        yi, xi = poligon[i]
        yj, xj = poligon[j]
        if (yi > enlem) != (yj > enlem):
            kesisim = xi + (enlem - yi) * (xj - xi) / (yj - yi)
            if boylam < kesisim:
                icinde = not icinde
        j = i
    return icinde


def _nokta(deger: Any, yer: str) -> tuple[float, float]:
    if not isinstance(deger, (list, tuple)) or len(deger) != 2:
        raise BolgeHatasi(f"{yer}: nokta [enlem, boylam] olmalı")
    try:
        enlem, boylam = float(deger[0]), float(deger[1])
    except (TypeError, ValueError) as e:
        raise BolgeHatasi(f"{yer}: sayısal olmayan koordinat") from e
    if not (math.isfinite(enlem) and math.isfinite(boylam)) or not (-90 <= enlem <= 90 and -180 <= boylam <= 180):
        raise BolgeHatasi(f"{yer}: koordinat aralık dışında ({enlem}, {boylam})")
    return enlem, boylam


def bolgeleri_coz(veri: Any) -> list[Bolge]:
    """JSON içeriğini doğrular ve bölge listesine çevirir."""
    if isinstance(veri, dict):
        veri = veri.get("bolgeler")
    if not isinstance(veri, list):
        raise BolgeHatasi("'bolgeler' bir liste olmalı")
    out: list[Bolge] = []
    adlar: set[str] = set()
    for i, b in enumerate(veri):
        yer = f"bölge #{i + 1}"
        if not isinstance(b, dict):
            raise BolgeHatasi(f"{yer}: nesne olmalı")
        ad = str(b.get("ad") or f"bolge-{i + 1}")
        yer = f"bölge '{ad}'"
        if ad in adlar:
            raise BolgeHatasi(f"{yer}: ad tekrar ediyor")
        tur = b.get("tur")
        if tur not in TURLER:
            raise BolgeHatasi(f"{yer}: tur {TURLER} değerlerinden biri olmalı")
        ham = b.get("poligon")
        if not isinstance(ham, list) or len(ham) < 3:
            raise BolgeHatasi(f"{yer}: poligon en az 3 nokta içermeli")
        noktalar = [_nokta(p, yer) for p in ham]
        if len(noktalar) > 3 and noktalar[0] == noktalar[-1]:
            noktalar.pop()  # kapalı halka biçimi (GeoJSON alışkanlığı)
        adlar.add(ad)
        out.append(Bolge(ad=ad, tur=tur, poligon=tuple(noktalar)))
    return out


def bolgeleri_yukle(yol: str | Path) -> list[Bolge]:
    try:
        metin = Path(yol).read_text(encoding="utf-8")
    except OSError as e:
        raise BolgeHatasi(f"Bölge dosyası okunamadı: {yol}: {e}") from e
    try:
        veri = json.loads(metin)
    except json.JSONDecodeError as e:
        raise BolgeHatasi(f"Bölge dosyası geçerli JSON değil: {yol}: {e}") from e
    return bolgeleri_coz(veri)


@dataclass
class BolgeDurumu:
    """Tek bir İHA'nın bölgelere göre son konumu."""

    yasak_icinde: frozenset[str] = frozenset()
    izinli_disinda: bool = False
    bilinmiyor: bool = True

    def sifirla(self) -> None:
        self.yasak_icinde = frozenset()
        self.izinli_disinda = False
        self.bilinmiyor = True


def konum_degerlendir(bolgeler: list[Bolge], enlem: float, boylam: float) -> tuple[frozenset[str], bool]:
    yasak = frozenset(b.ad for b in bolgeler if b.tur == YASAK and b.icinde(enlem, boylam))
    izinliler = [b for b in bolgeler if b.tur == IZINLI]
    disinda = bool(izinliler) and not any(b.icinde(enlem, boylam) for b in izinliler)
    return yasak, disinda
