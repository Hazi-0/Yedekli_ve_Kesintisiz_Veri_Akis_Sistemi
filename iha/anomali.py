"""Çok katmanlı anomali tespiti.

Katmanlar:
1. Sabit sınırlar (hız, irtifa, batarya).
2. Değişim hızı: iki paket arasındaki zamana göre fiziksel olarak mümkün mü?
3. Konum sıçraması: kat edilen mesafe, maksimum hızla gidilebilecekten fazla mı?
4. Batarya davranışı: şarj olmadan artış ya da ani düşüş.
5. Sıra numarası: kayıp paket (boşluk), tekrar eden veya sırası bozuk paket.
6. Düşük batarya uyarıları.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from . import telemetri as tm

UYARI = "UYARI"
KRITIK = "KRITIK"


@dataclass
class AnomaliProfili:
    hiz_min: float = tm.HIZ_MIN
    hiz_max: float = tm.HIZ_MAX
    irtifa_min: float = tm.IRTIFA_MIN
    irtifa_max: float = tm.IRTIFA_MAX
    max_hiz_degisim: float = 25.0  # (km/sa)/s
    max_irtifa_degisim: float = 40.0  # m/s
    max_batarya_dusus: float = 5.0  # %/s
    max_batarya_artis: float = 0.5  # %/s (şarj yok; ölçüm gürültüsü payı)
    max_yer_hizi_kmsa: float = tm.HIZ_MAX * 1.5
    dusuk_batarya: float = 20.0
    kritik_batarya: float = 10.0
    min_dt: float = 0.2
    max_dt: float = 5.0


@dataclass
class Bulgu:
    kod: str
    seviye: str
    mesaj: str

    def sozluk(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class AnomaliDedektoru:
    """Durumlu dedektör: önceki paketi hatırlar, her yeni pakette bulguları döner."""

    profil: AnomaliProfili = field(default_factory=AnomaliProfili)
    onceki: dict[str, Any] | None = None
    son_seq: int | None = None
    kayip_paket: int = 0
    tekrar_paket: int = 0
    toplam: int = 0
    anomalili: int = 0

    def sifirla(self) -> None:
        self.onceki = None
        self.son_seq = None

    def kontrol(self, ham: Any) -> list[Bulgu]:
        try:
            veri = tm.dogrula(ham)
        except tm.TelemetriHatasi as e:
            self.toplam += 1
            self.anomalili += 1
            return [Bulgu("FORMAT", KRITIK, f"Telemetri formatı hatalı: {e}")]

        bulgular: list[Bulgu] = []
        bulgular += self._sira_kontrol(veri["seq"])
        # Tekrar eden / eski paket: durumu bozmamak için başka kontrol yapılmaz.
        if bulgular and bulgular[-1].kod in ("TEKRAR", "SIRA_DISI"):
            self.toplam += 1
            self.anomalili += 1
            return bulgular

        bulgular += self._sinir_kontrol(veri)
        if self.onceki is not None:
            bulgular += self._degisim_kontrol(veri, self.onceki)
        if veri.get("anomali"):
            neden = veri.get("anomali_nedeni") or "Kaynak anomali bildirdi"
            bulgular.append(Bulgu("KAYNAK", UYARI, f"Kaynak bildirimi: {neden}"))

        self.onceki = veri
        self.toplam += 1
        if bulgular:
            self.anomalili += 1
        return bulgular

    # --- katmanlar -----------------------------------------------------------
    def _sira_kontrol(self, seq: int) -> list[Bulgu]:
        out: list[Bulgu] = []
        if self.son_seq is not None:
            if seq == self.son_seq:
                self.tekrar_paket += 1
                return [Bulgu("TEKRAR", UYARI, f"Tekrar eden paket: seq={seq}")]
            if seq < self.son_seq:
                # Simülatör yeniden başlatıldıysa seq 1'e döner: bunu yeni oturum say.
                if seq <= 1:
                    self.sifirla()
                    self.son_seq = seq
                    return [Bulgu("YENI_OTURUM", UYARI, "Kaynak yeniden başladı (seq sıfırlandı)")]
                return [Bulgu("SIRA_DISI", UYARI, f"Sırası bozuk paket: seq={seq} < {self.son_seq}")]
            if seq > self.son_seq + 1:
                kayip = seq - self.son_seq - 1
                self.kayip_paket += kayip
                out.append(Bulgu("KAYIP", KRITIK, f"{kayip} paket kayıp (seq {self.son_seq + 1}..{seq - 1})"))
        self.son_seq = seq
        return out

    def _sinir_kontrol(self, v: dict[str, Any]) -> list[Bulgu]:
        p = self.profil
        out: list[Bulgu] = []
        if not (p.hiz_min <= v["hiz"] <= p.hiz_max):
            out.append(Bulgu("HIZ_SINIR", KRITIK, f"Hız sınır dışı: {v['hiz']} km/sa"))
        if not (p.irtifa_min <= v["irtifa"] <= p.irtifa_max):
            out.append(Bulgu("IRTIFA_SINIR", KRITIK, f"İrtifa sınır dışı: {v['irtifa']} m"))
        if not (tm.BATARYA_MIN <= v["batarya"] <= tm.BATARYA_MAX):
            out.append(Bulgu("BATARYA_SINIR", KRITIK, f"Batarya sınır dışı: %{v['batarya']}"))
        elif v["batarya"] < p.kritik_batarya:
            out.append(Bulgu("BATARYA_KRITIK", KRITIK, f"Batarya kritik: %{v['batarya']}"))
        elif v["batarya"] < p.dusuk_batarya:
            out.append(Bulgu("BATARYA_DUSUK", UYARI, f"Batarya düşük: %{v['batarya']}"))
        return out

    def _degisim_kontrol(self, v: dict[str, Any], o: dict[str, Any]) -> list[Bulgu]:
        p = self.profil
        out: list[Bulgu] = []
        dt = max(p.min_dt, min(p.max_dt, v["ts"] - o["ts"]))

        dh = v["hiz"] - o["hiz"]
        if abs(dh) / dt > p.max_hiz_degisim:
            out.append(Bulgu("HIZ_SICRAMA", UYARI, f"Hız sıçraması: Δ={dh:+.1f} km/sa / {dt:.1f}s"))
        di = v["irtifa"] - o["irtifa"]
        if abs(di) / dt > p.max_irtifa_degisim:
            out.append(Bulgu("IRTIFA_SICRAMA", UYARI, f"İrtifa sıçraması: Δ={di:+.1f} m / {dt:.1f}s"))

        db = v["batarya"] - o["batarya"]
        if db / dt > p.max_batarya_artis:
            out.append(Bulgu("BATARYA_ARTIS", UYARI, f"Batarya beklenmedik artış: Δ=%{db:+.1f}"))
        elif -db / dt > p.max_batarya_dusus:
            out.append(Bulgu("BATARYA_DUSUS", UYARI, f"Batarya ani düşüş: Δ=%{db:+.1f}"))

        km = tm.mesafe_km(o["x"], o["y"], v["x"], v["y"])
        izin = p.max_yer_hizi_kmsa / 3600.0 * dt
        if km > izin:
            out.append(Bulgu("KONUM_SICRAMA", UYARI, f"Konum sıçraması: {km:.2f} km / {dt:.1f}s"))
        return out

    def istatistik(self) -> dict[str, int]:
        return {
            "toplam": self.toplam,
            "anomalili": self.anomalili,
            "kayip_paket": self.kayip_paket,
            "tekrar_paket": self.tekrar_paket,
        }


def anomali_kontrol(veri: dict, onceki: dict | None) -> tuple[bool, str]:
    """Eski arayüzle uyumlu tek seferlik kontrol: (anomali_var_mi, neden)."""
    d = AnomaliDedektoru()
    if onceki is not None:
        try:
            d.onceki = tm.dogrula(onceki)
        except tm.TelemetriHatasi:
            d.onceki = None
    bulgular = d.kontrol(veri)
    bulgular = [b for b in bulgular if b.kod != "KAYNAK"]
    if not bulgular:
        return False, ""
    return True, bulgular[0].mesaj
