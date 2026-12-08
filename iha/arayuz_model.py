"""Arayüzün GUI'den bağımsız durumu ve Redis dinleyicisi.

Bu modül Tkinter içermez; böylece mantık birim testleriyle doğrulanabilir.
"""

from __future__ import annotations

import collections
import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import config as cfg
from .anomali import KRITIK, UYARI, AnomaliDedektoru
from .redis_baglanti import redis_baglan

log = logging.getLogger("iha.arayuz")

GECMIS_UZUNLUK = 180
DEGRADE_ESIK_S = 3.0  # bu kadar süre işlenmiş veri gelmezse yerel moda geç

MOD_NORMAL = "NORMAL"
MOD_YEDEKSIZ = "YEDEKSİZ"  # tek sunucu ayakta
MOD_DEGRADE = "DEGRADE"  # sunucu yok, arayüz ham veriyi kendisi işliyor
MOD_BAGLANTI_YOK = "BAĞLANTI YOK"
MOD_DURDURULDU = "DURDURULDU"


@dataclass
class ArayuzModeli:
    son_veri: dict[str, Any] = field(default_factory=dict)
    son_seviye: str = "NORMAL"
    son_bulgular: list[dict[str, str]] = field(default_factory=list)
    isleyen: str = ""
    son_islenmis_zaman: float = 0.0
    son_ham_zaman: float = 0.0
    kume: dict[str, Any] = field(default_factory=dict)
    olaylar: collections.deque = field(default_factory=lambda: collections.deque(maxlen=300))
    gecmis: dict[str, collections.deque] = field(
        default_factory=lambda: {k: collections.deque(maxlen=GECMIS_UZUNLUK) for k in ("hiz", "irtifa", "batarya")}
    )
    olay_sayaci: int = 0
    paket: int = 0
    anomali: int = 0
    kritik: int = 0
    bagli: bool = False
    baglanti_mesaji: str = "Bağlantı kuruluyor..."
    yerel_dedektor: AnomaliDedektoru = field(default_factory=AnomaliDedektoru)
    kayit_dinleyicileri: list[Callable[[dict[str, Any]], None]] = field(default_factory=list)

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
        self.son_veri = veri
        self.son_bulgular = list(sonuc.get("bulgular") or [])
        self.son_seviye = sonuc.get("seviye", "NORMAL")
        self.isleyen = sonuc.get("sunucu", "")
        self.paket += 1
        if self.son_bulgular:
            self.anomali += 1
        if self.son_seviye == KRITIK:
            self.kritik += 1
        for k, d in self.gecmis.items():
            try:
                d.append(float(veri[k]))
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
