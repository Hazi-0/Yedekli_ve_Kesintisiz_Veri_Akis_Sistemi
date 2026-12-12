"""Arayüzün GUI'den bağımsız durumu ve Redis dinleyicisi.

Bu modül Tkinter içermez; böylece mantık birim testleriyle doğrulanabilir.
"""

from __future__ import annotations

import collections
import json
import logging
import math
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import config as cfg
from .anomali import KRITIK, UYARI, CokluDedektor
from .redis_baglanti import redis_baglan
from .telemetri import iha_kimligi

log = logging.getLogger("iha.arayuz")

GECMIS_UZUNLUK = 180
ROTA_UZUNLUK = 900
DEGRADE_ESIK_S = 3.0  # bu kadar süre işlenmiş veri gelmezse yerel moda geç

MOD_NORMAL = "NORMAL"
MOD_YEDEKSIZ = "YEDEKSİZ"  # tek sunucu ayakta
MOD_DEGRADE = "DEGRADE"  # sunucu yok, arayüz ham veriyi kendisi işliyor
MOD_BAGLANTI_YOK = "BAĞLANTI YOK"
MOD_DURDURULDU = "DURDURULDU"


def _dogal_sira(ad: str) -> tuple[str, int]:
    """'IHA-10', 'IHA-2'den sonra gelsin."""
    onek, _, sayi = ad.rpartition("-")
    return (onek, int(sayi)) if sayi.isdigit() else (ad, 0)


def _gecmis_olustur() -> dict[str, collections.deque]:
    return {k: collections.deque(maxlen=GECMIS_UZUNLUK) for k in ("hiz", "irtifa", "batarya")}


@dataclass
class IhaDurumu:
    """Tek bir İHA'nın arayüzde gösterilen durumu."""

    iha_id: str
    son_veri: dict[str, Any] = field(default_factory=dict)
    son_seviye: str = "NORMAL"
    son_bulgular: list[dict[str, str]] = field(default_factory=list)
    isleyen: str = ""
    gecikme_s: float | None = None  # son paketin üretimden işlenmeye süresi
    menzil: dict[str, float] | None = None  # kalan_s, donus_s, mesafe_km
    gecmis: dict[str, collections.deque] = field(default_factory=_gecmis_olustur)
    rota: collections.deque = field(default_factory=lambda: collections.deque(maxlen=ROTA_UZUNLUK))
    paket: int = 0
    anomali: int = 0
    son_zaman: float = 0.0


@dataclass
class ArayuzModeli:
    son_islenmis_zaman: float = 0.0
    son_ham_zaman: float = 0.0
    kume: dict[str, Any] = field(default_factory=dict)
    olaylar: collections.deque = field(default_factory=lambda: collections.deque(maxlen=300))
    ihalar: dict[str, IhaDurumu] = field(default_factory=dict)
    secili_iha: str | None = None
    secili_paket: int = 0  # seçili İHA'dan gelen paket sayacı (uyarı tetiklemek için)
    olay_sayaci: int = 0
    paket: int = 0
    anomali: int = 0
    kritik: int = 0
    bagli: bool = False
    baglanti_mesaji: str = "Bağlantı kuruluyor..."
    yerel_dedektor: CokluDedektor = field(default_factory=CokluDedektor)
    kayit_dinleyicileri: list[Callable[[dict[str, Any]], None]] = field(default_factory=list)

    # --- seçili İHA'ya kısayollar --------------------------------------------
    @property
    def secili(self) -> IhaDurumu:
        if self.secili_iha and self.secili_iha in self.ihalar:
            return self.ihalar[self.secili_iha]
        return IhaDurumu(iha_id=self.secili_iha or "-")

    @property
    def son_veri(self) -> dict[str, Any]:
        return self.secili.son_veri

    @property
    def son_bulgular(self) -> list[dict[str, str]]:
        return self.secili.son_bulgular

    @property
    def son_seviye(self) -> str:
        return self.secili.son_seviye

    @property
    def isleyen(self) -> str:
        return self.secili.isleyen

    @property
    def gecikme_s(self) -> float | None:
        return self.secili.gecikme_s

    @property
    def menzil_metni(self) -> str:
        return menzil_metni(self.secili.menzil)

    @property
    def gecmis(self) -> dict[str, collections.deque]:
        return self.secili.gecmis

    def iha_listesi(self) -> list[str]:
        return sorted(self.ihalar, key=_dogal_sira)

    def iha_sec(self, iha_id: str) -> None:
        if iha_id in self.ihalar:
            self.secili_iha = iha_id

    # --- olay işleme ---------------------------------------------------------
    def isle(self, tur: str, veri: Any, simdi: float | None = None) -> None:
        simdi = time.time() if simdi is None else simdi
        if tur == "islenmis":
            self._sonuc_uygula(veri, simdi)
        elif tur == "ham":
            self.son_ham_zaman = simdi
            if simdi - self.son_islenmis_zaman > DEGRADE_ESIK_S:
                bulgular = [b.sozluk() for b in self.yerel_dedektor.kontrol(veri)]
                seviye = KRITIK if any(b["seviye"] == KRITIK for b in bulgular) else (UYARI if bulgular else "NORMAL")
                self._sonuc_uygula(
                    {"veri": veri, "bulgular": bulgular, "seviye": seviye, "sunucu": "ARAYÜZ (yerel)"},
                    simdi,
                    yerel=True,
                )
        elif tur == "olay":
            self.olaylar.append(veri)
            self.olay_sayaci += 1
        elif tur == "kume":
            self.kume = veri
        elif tur == "baglanti":
            self.bagli, self.baglanti_mesaji = veri

    def _sonuc_uygula(self, sonuc: dict[str, Any], simdi: float, yerel: bool = False) -> None:
        veri = sonuc.get("veri") or {}
        if not isinstance(veri, dict):
            return
        if not yerel:
            self.son_islenmis_zaman = simdi
            # Sunucular dönünce yerel dedektör sonraki degrade için sıfırdan başlasın
            self.yerel_dedektor.sifirla()
        iha_id = sonuc.get("iha_id") or iha_kimligi(veri)
        durum = self.ihalar.get(iha_id)
        if durum is None:
            durum = self.ihalar[iha_id] = IhaDurumu(iha_id=iha_id)
        if self.secili_iha is None:
            self.secili_iha = iha_id
        durum.son_veri = veri
        durum.son_bulgular = list(sonuc.get("bulgular") or [])
        durum.son_seviye = sonuc.get("seviye", "NORMAL")
        durum.isleyen = sonuc.get("sunucu", "")
        durum.gecikme_s = sonuc.get("gecikme_s")
        menzil = sonuc.get("menzil")
        durum.menzil = menzil if isinstance(menzil, dict) else None
        durum.son_zaman = simdi
        durum.paket += 1
        self.paket += 1
        if durum.son_bulgular:
            durum.anomali += 1
            self.anomali += 1
        if durum.son_seviye == KRITIK:
            self.kritik += 1
        if iha_id == self.secili_iha:
            self.secili_paket += 1
        for k, d in durum.gecmis.items():
            try:
                d.append(float(veri[k]))
            except (KeyError, TypeError, ValueError):
                pass
        try:
            durum.rota.append((float(veri["x"]), float(veri["y"]), bool(durum.son_bulgular)))
        except (KeyError, TypeError, ValueError):
            pass
        for dinleyici in self.kayit_dinleyicileri:
            try:
                dinleyici(sonuc)
            except Exception as e:  # noqa: BLE001
                log.warning("Kayıt dinleyicisi hata verdi: %s", e)

    # --- türetilmiş durum ----------------------------------------------------
    def mod(self, simdi: float | None = None) -> str:
        simdi = time.time() if simdi is None else simdi
        if not self.bagli:
            return MOD_BAGLANTI_YOK
        if self.kume.get("sistem") == "DURDURULDU":
            return MOD_DURDURULDU
        cevrimici = [s for s in self.kume.get("sunucular", []) if getattr(s, "cevrimici", False)]
        if not self.kume.get("lider") or not cevrimici:
            return MOD_DEGRADE
        if simdi - self.son_islenmis_zaman > DEGRADE_ESIK_S and simdi - self.son_ham_zaman < DEGRADE_ESIK_S:
            return MOD_DEGRADE
        if len(cevrimici) < 2:
            return MOD_YEDEKSIZ
        return MOD_NORMAL

    def veri_yasi(self, simdi: float | None = None) -> float | None:
        simdi = time.time() if simdi is None else simdi
        son = max(self.son_islenmis_zaman, self.son_ham_zaman)
        return None if son == 0 else simdi - son


class RedisDinleyici(threading.Thread):
    """Redis'ten gelen her şeyi tek bir kuyruğa aktarır (GUI thread'i bloklanmaz)."""

    def __init__(
        self,
        kuyruk: queue.Queue,
        ayarlar: cfg.Ayarlar | None = None,
        redis_fabrika: Callable[[], Any] | None = None,
        kume_periyodu_s: float = 1.0,
    ) -> None:
        super().__init__(daemon=True, name="redis-dinleyici")
        self.kuyruk = kuyruk
        self.ayarlar = ayarlar or cfg.Ayarlar()
        self._fabrika = redis_fabrika
        self.kume_periyodu_s = kume_periyodu_s
        self.bitir = threading.Event()

    def run(self) -> None:
        from .izleme import kume_durumu, olay_gecmisi

        while not self.bitir.is_set():
            r = redis_baglan(self.ayarlar.redis, self._fabrika)
            if r is None:
                self.kuyruk.put(("baglanti", (False, "Redis bağlantısı yok, yeniden deneniyor...")))
                self.bitir.wait(2)
                continue
            self.kuyruk.put(("baglanti", (True, "Bağlı")))
            try:
                for o in olay_gecmisi(r, 30):
                    self.kuyruk.put(("olay", o))
                ps = r.pubsub(ignore_subscribe_messages=True)
                ps.subscribe(cfg.KANAL_ISLENMIS, cfg.KANAL_TELEMETRI, cfg.KANAL_OLAYLAR)
                son_kume = 0.0
                while not self.bitir.is_set():
                    m = ps.get_message(timeout=0.2)
                    if m and m.get("type") == "message":
                        self._mesaj(m["channel"], m["data"])
                    if time.monotonic() - son_kume >= self.kume_periyodu_s:
                        son_kume = time.monotonic()
                        self.kuyruk.put(("kume", kume_durumu(r)))
            except Exception as e:  # noqa: BLE001
                self.kuyruk.put(("baglanti", (False, f"Bağlantı koptu: {str(e)[:60]}")))
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    pass
                self.bitir.wait(2)

    def _mesaj(self, kanal: str, data: str) -> None:
        try:
            veri = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(veri, dict):
            return
        tur = {cfg.KANAL_ISLENMIS: "islenmis", cfg.KANAL_TELEMETRI: "ham", cfg.KANAL_OLAYLAR: "olay"}.get(kanal)
        if tur:
            self.kuyruk.put((tur, veri))


def menzil_metni(menzil: dict[str, Any] | None) -> str:
    """Eve dönüş tahmini: "Kalan 12.3 dk • Eve 4.1 dk (13.7 km)"."""
    if not menzil:
        return ""
    try:
        kalan, donus, km = float(menzil["kalan_s"]) / 60, float(menzil["donus_s"]) / 60, float(menzil["mesafe_km"])
    except (KeyError, TypeError, ValueError):
        return ""
    return f"Kalan {kalan:.1f} dk • Eve {donus:.1f} dk ({km:.1f} km)"


def projeksiyon(
    rotalar: dict[str, list[tuple[float, float, bool]]], genislik: float, yukseklik: float, kenar: float = 12.0
) -> tuple[Callable[[float, float], tuple[float, float]], float] | None:
    """Rotaları sığdıran enlem/boylam -> tuval dönüşümünü ve piksel başına km'yi döner.

    Tüm rotalar aynı ölçekle sığdırılır; boylam, enlemin kosinüsüyle
    düzeltilir, böylece şekiller bozulmaz. Kuzey yukarıdadır. Aynı dönüşüm
    rota dışındaki şekiller (ör. coğrafi bölgeler) için de kullanılır.
    """
    noktalar = [(x, y) for r in rotalar.values() for x, y, _ in r]
    if not noktalar:
        return None
    enlemler = [p[0] for p in noktalar]
    boylamlar = [p[1] for p in noktalar]
    en_max, boy_min = max(enlemler), min(boylamlar)
    orta_enlem = (min(enlemler) + en_max) / 2
    kx = math.cos(math.radians(orta_enlem))  # boylam derecesinin enleme oranı
    en_aralik = max(1e-6, en_max - min(enlemler))
    boy_aralik = max(1e-6, (max(boylamlar) - boy_min) * kx)
    olcek = min((genislik - 2 * kenar) / boy_aralik, (yukseklik - 2 * kenar) / en_aralik)
    # ortala
    ox = kenar + ((genislik - 2 * kenar) - boy_aralik * olcek) / 2
    oy = kenar + ((yukseklik - 2 * kenar) - en_aralik * olcek) / 2

    def donustur(enlem: float, boylam: float) -> tuple[float, float]:
        return ox + (boylam - boy_min) * kx * olcek, oy + (en_max - enlem) * olcek

    return donustur, (111.0 / olcek if olcek > 0 else 0.0)


def rota_projeksiyonu(
    rotalar: dict[str, list[tuple[float, float, bool]]], genislik: float, yukseklik: float, kenar: float = 12.0
) -> tuple[dict[str, list[tuple[float, float, bool]]], float]:
    """Enlem/boylam rotalarını tuval koordinatlarına çevirir.

    Dönen ikinci değer, piksel başına kilometredir (ölçek çubuğu için).
    """
    p = projeksiyon(rotalar, genislik, yukseklik, kenar)
    if p is None:
        return {}, 0.0
    donustur, km_per_piksel = p
    cikti = {ad: [(*donustur(x, y), anomali) for x, y, anomali in rota] for ad, rota in rotalar.items()}
    return cikti, km_per_piksel
