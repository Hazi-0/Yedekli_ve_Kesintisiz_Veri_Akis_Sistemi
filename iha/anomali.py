"""Çok katmanlı anomali tespiti.

Katmanlar:
1. Sabit sınırlar (hız, irtifa, batarya).
2. Değişim hızı: iki paket arasındaki zamana göre fiziksel olarak mümkün mü?
3. Konum sıçraması: kat edilen mesafe, maksimum hızla gidilebilecekten fazla mı?
4. Batarya davranışı: şarj olmadan artış ya da ani düşüş.
5. Sıra numarası: kayıp paket (boşluk), tekrar eden veya sırası bozuk paket.
6. Düşük batarya uyarıları.
7. İstatistiksel: hız ve irtifa değişim hızının EWMA ortalama/varyansına göre
   z-skoru. Sabit eşiklerin altında kalan ama uçuşun kendi davranışına göre
   olağandışı olan değişimleri yakalar.
8. Coğrafi sınır (geofence): yasak bölgeye giriş ve izinli alan dışına çıkış
   (bkz. :mod:`iha.bolge`). Yalnızca geçiş anında bildirilir.
9. Eve dönüş menzili: batarya tüketim hızından kalan uçuş süresi tahmin edilir;
   kalkış noktasına dönüş süresi (güvenlik payıyla) buna yaklaşınca
   ``EVE_DONUS_SINIRI`` bildirilir. Kalkış noktası paketteki ``ev_x``/``ev_y``
   alanlarından, yoksa oturumun ilk konumundan alınır.

Birden fazla İHA için :class:`CokluDedektor`, her ``iha_id`` için ayrı bir
:class:`AnomaliDedektoru` tutar.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

from . import telemetri as tm
from .bolge import Bolge, BolgeDurumu, konum_degerlendir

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
    # İstatistiksel katman
    ewma_alfa: float = 0.05
    ewma_isinma: int = 30  # bu kadar örnekten önce z-skoru hesaplanmaz
    z_esik: float = 7.0
    # Varyans tabanı: çok sakin uçuşta küçük oynamaların alarm vermemesi için
    min_std_hiz: float = 1.5  # (km/sa)/s
    min_std_irtifa: float = 2.0  # m/s
    # Eve dönüş katmanı
    donus_pencere_s: float = 20.0  # tüketim hızı bu aralıklarla ölçülür
    donus_guvenlik: float = 1.25  # dönüş süresine eklenen pay (x1.25)
    donus_rezerv: float = 10.0  # dönüşte varışta kalması istenen batarya (%)


@dataclass
class Bulgu:
    kod: str
    seviye: str
    mesaj: str

    def sozluk(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class Ewma:
    """Üstel ağırlıklı hareketli ortalama ve varyans (çevrimiçi)."""

    alfa: float
    ortalama: float = 0.0
    varyans: float = 0.0
    n: int = 0

    def z(self, x: float, min_std: float) -> float:
        std = max(min_std, math.sqrt(self.varyans))
        return (x - self.ortalama) / std

    def guncelle(self, x: float) -> None:
        if self.n == 0:
            self.ortalama = x
        else:
            fark = x - self.ortalama
            self.ortalama += self.alfa * fark
            self.varyans = (1 - self.alfa) * (self.varyans + self.alfa * fark * fark)
        self.n += 1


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
    istatistik_hiz: Ewma | None = None
    istatistik_irtifa: Ewma | None = None
    bolgeler: list[Bolge] = field(default_factory=list)
    bolge_durumu: BolgeDurumu = field(default_factory=BolgeDurumu)
    # Eve dönüş: kalkış noktası, ölçüm penceresi başı (ts, batarya), tüketim (%/s)
    ev: tuple[float, float] | None = None
    batarya_ref: tuple[float, float] | None = None
    tuketim_hizi: float | None = None
    donus_uyarildi: bool = False
    son_donus: dict[str, float] | None = None

    def __post_init__(self) -> None:
        self._ewma_sifirla()

    def _ewma_sifirla(self) -> None:
        self.istatistik_hiz = Ewma(self.profil.ewma_alfa)
        self.istatistik_irtifa = Ewma(self.profil.ewma_alfa)

    def sifirla(self) -> None:
        self.onceki = None
        self.son_seq = None
        self.bolge_durumu.sifirla()
        self.ev = self.batarya_ref = self.tuketim_hizi = self.son_donus = None
        self.donus_uyarildi = False
        self._ewma_sifirla()

    def durum_yukle(self, veri: dict[str, Any]) -> None:
        """Başka bir sunucunun son işlediği paketten devam etmek için."""
        self.onceki = tm.dogrula(veri)
        self.son_seq = self.onceki["seq"]
        # Önceki liderin zaten bildirdiği bölge ihlalini yeniden bildirmemek için
        # konumu sessizce değerlendir.
        self._bolge_kontrol(self.onceki)
        self._donus_kontrol(self.onceki, guvenilir=True)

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
        bulgular += self._bolge_kontrol(veri)
        degisim: list[Bulgu] = []
        if self.onceki is not None:
            degisim = self._degisim_kontrol(veri, self.onceki)
            bulgular += degisim
            bulgular += self._istatistik_kontrol(veri, self.onceki, guncelle=not (degisim or bulgular))
        batarya_sorunlu = any(b.kod.startswith("BATARYA_") and b.kod != "BATARYA_DUSUK" for b in bulgular)
        konum_sorunlu = any(b.kod == "KONUM_SICRAMA" for b in bulgular)
        bulgular += self._donus_kontrol(veri, guvenilir=not batarya_sorunlu, konum_guvenilir=not konum_sorunlu)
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

    def _bolge_kontrol(self, v: dict[str, Any]) -> list[Bulgu]:
        if not self.bolgeler:
            return []
        d = self.bolge_durumu
        k = konum_degerlendir(self.bolgeler, v["x"], v["y"])
        out: list[Bulgu] = []
        for ad in sorted(k.yasak_icinde - d.yasak_icinde):
            out.append(Bulgu("YASAK_BOLGE", KRITIK, f"Yasak bölgeye girildi: {ad}"))
        # Bölgeden çıkıp tampona düşmek "yaklaşma" sayılmaz.
        for ad in sorted(k.yasak_yakininda - d.yasak_yakininda - d.yasak_icinde):
            b = next(b for b in self.bolgeler if b.ad == ad)
            out.append(
                Bulgu(
                    "YASAK_BOLGEYE_YAKLASMA",
                    UYARI,
                    f"Yasak bölgeye yaklaşıldı: {ad} (~{b.mesafe_m(v['x'], v['y']):.0f} m)",
                )
            )
        if k.izinli_disinda and (d.bilinmiyor or not d.izinli_disinda):
            out.append(Bulgu("IZINLI_ALAN_DISI", UYARI, "İzinli uçuş alanının dışına çıkıldı"))
        d.yasak_icinde, d.yasak_yakininda, d.izinli_disinda = k.yasak_icinde, k.yasak_yakininda, k.izinli_disinda
        d.bilinmiyor = False
        return out

    def _donus_kontrol(self, v: dict[str, Any], guvenilir: bool, konum_guvenilir: bool = True) -> list[Bulgu]:
        p = self.profil
        ev = _ev_konumu(v)
        if ev is not None:
            self.ev = ev
        elif self.ev is None:
            self.ev = (v["x"], v["y"])
        ts, bat = v["ts"], v["batarya"]
        ref = self.batarya_ref
        if not guvenilir or ref is None or bat > ref[1] or ts < ref[0]:
            # Sıçrama, şarj ya da saat geri gitti: ölçümü baştan başlat.
            self.batarya_ref = (ts, bat)
        elif ts - ref[0] >= p.donus_pencere_s:
            hiz = (ref[1] - bat) / (ts - ref[0])
            self.tuketim_hizi = hiz if self.tuketim_hizi is None else 0.7 * self.tuketim_hizi + 0.3 * hiz
            self.batarya_ref = (ts, bat)
        if not konum_guvenilir or not self.tuketim_hizi or self.tuketim_hizi <= 0:
            return []
        mesafe = tm.mesafe_km(v["x"], v["y"], self.ev[0], self.ev[1])
        kalan_s = max(0.0, (bat - p.donus_rezerv) / self.tuketim_hizi)
        donus_s = mesafe / max(v["hiz"], p.hiz_min) * 3600 * p.donus_guvenlik
        self.son_donus = {"kalan_s": kalan_s, "donus_s": donus_s, "mesafe_km": mesafe}
        if kalan_s <= donus_s:
            if not self.donus_uyarildi:
                self.donus_uyarildi = True
                return [
                    Bulgu(
                        "EVE_DONUS_SINIRI",
                        KRITIK,
                        f"Batarya eve dönüşe ancak yetiyor: kalan ~{kalan_s / 60:.1f} dk, "
                        f"dönüş ~{donus_s / 60:.1f} dk ({mesafe:.1f} km)",
                    )
                ]
        elif kalan_s > donus_s * 1.1:  # histerezis: sınırda gidip gelince tekrar uyarma
            self.donus_uyarildi = False
        return []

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

    def _istatistik_kontrol(self, v: dict[str, Any], o: dict[str, Any], guncelle: bool) -> list[Bulgu]:
        p = self.profil
        dt = max(p.min_dt, min(p.max_dt, v["ts"] - o["ts"]))
        out: list[Bulgu] = []
        olcumler = (
            ("hiz", self.istatistik_hiz, p.min_std_hiz, "Hız değişimi", "km/sa/s"),
            ("irtifa", self.istatistik_irtifa, p.min_std_irtifa, "İrtifa değişimi", "m/s"),
        )
        for alan, ewma, min_std, ad, birim in olcumler:
            assert ewma is not None
            oran = (v[alan] - o[alan]) / dt
            if ewma.n >= p.ewma_isinma:
                z = ewma.z(oran, min_std)
                if abs(z) > p.z_esik:
                    out.append(
                        Bulgu(
                            f"{alan.upper()}_ISTATISTIK",
                            UYARI,
                            f"{ad} olağandışı: {oran:+.1f} {birim} (z={z:+.1f}, ort={ewma.ortalama:+.1f})",
                        )
                    )
            # Anomalili örnekler istatistiği kirletmesin
            if guncelle and not out:
                ewma.guncelle(oran)
        return out

    def istatistik(self) -> dict[str, int]:
        return {
            "toplam": self.toplam,
            "anomalili": self.anomalili,
            "kayip_paket": self.kayip_paket,
            "tekrar_paket": self.tekrar_paket,
        }


@dataclass
class CokluDedektor:
    """Her İHA için ayrı dedektör tutar; arayüzü tek dedektörle uyumludur."""

    profil: AnomaliProfili = field(default_factory=AnomaliProfili)
    bolgeler: list[Bolge] = field(default_factory=list)
    dedektorler: dict[str, AnomaliDedektoru] = field(default_factory=dict)
    son_iha: str | None = None

    def dedektor(self, iha_id: str) -> AnomaliDedektoru:
        if iha_id not in self.dedektorler:
            self.dedektorler[iha_id] = AnomaliDedektoru(profil=self.profil, bolgeler=self.bolgeler)
        return self.dedektorler[iha_id]

    def kontrol(self, ham: Any) -> list[Bulgu]:
        iha_id = tm.iha_kimligi(ham)
        self.son_iha = iha_id
        return self.dedektor(iha_id).kontrol(ham)

    def sifirla(self) -> None:
        self.dedektorler.clear()
        self.son_iha = None

    def durum_yukle(self, veri: dict[str, Any]) -> None:
        self.dedektor(tm.iha_kimligi(veri)).durum_yukle(veri)

    @property
    def kayip_paket(self) -> int:
        return sum(d.kayip_paket for d in self.dedektorler.values())

    @property
    def son_seq(self) -> int | None:
        if self.son_iha is None or self.son_iha not in self.dedektorler:
            return None
        return self.dedektorler[self.son_iha].son_seq

    def istatistik(self) -> dict[str, int]:
        toplam = {"toplam": 0, "anomalili": 0, "kayip_paket": 0, "tekrar_paket": 0}
        for d in self.dedektorler.values():
            for k, v in d.istatistik().items():
                toplam[k] += v
        toplam["iha_sayisi"] = len(self.dedektorler)
        return toplam


def _ev_konumu(v: dict[str, Any]) -> tuple[float, float] | None:
    try:
        x, y = float(v["ev_x"]), float(v["ev_y"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y) and -90 <= x <= 90 and -180 <= y <= 180):
        return None
    return x, y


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
