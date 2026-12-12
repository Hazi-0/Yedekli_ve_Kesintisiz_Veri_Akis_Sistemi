"""CustomTkinter komuta-kontrol arayüzü.

* Sunucu kartları: her sunucunun gerçek rolü (AKTİF / YEDEK / ÇEVRİMDIŞI),
  işlediği paket sayısı ve heartbeat gecikmesi.
* Sistem modu: NORMAL, YEDEKSİZ (tek sunucu), DEGRADE (sunucu yok; arayüz ham
  veriyi kendisi doğrular), DURDURULDU, BAĞLANTI YOK.
* Canlı telemetri, hız/irtifa/batarya grafikleri, anomali uyarıları.
* Olay günlüğü (failover, devralma, STOP...).
* Acil STOP (onaylı), DEVAM, manuel DEVRET (failover tatbikatı), CSV kaydı.
"""

from __future__ import annotations

import logging
import os
import queue
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

os.environ.setdefault("CUSTOMTKINTER_DISABLE_DARKDETECT", "1")

import customtkinter as ctk  # noqa: E402

from . import config as cfg  # noqa: E402
from . import komut  # noqa: E402
from .anomali import KRITIK, UYARI  # noqa: E402
from .arayuz_model import (  # noqa: E402
    MOD_BAGLANTI_YOK,
    MOD_DEGRADE,
    MOD_DURDURULDU,
    MOD_NORMAL,
    MOD_YEDEKSIZ,
    ArayuzModeli,
    RedisDinleyici,
    projeksiyon,
    rota_projeksiyonu,
)
from .bolge import IZINLI, YASAK, Bolge, BolgeHatasi, bolgeleri_yukle  # noqa: E402
from .izleme import CEVRIMDISI  # noqa: E402
from .kayit import CsvKaydedici  # noqa: E402
from .redis_baglanti import redis_baglan  # noqa: E402
from .telemetri import BIRIMLER  # noqa: E402

UI_POLL_MS = 200
UYARI_TUT_S = 8.0

RENK_ROL = {"AKTIF": "#1E8E3E", "YEDEK": "#1A73E8", CEVRIMDISI: "#6B6B6B"}
RENK_MOD = {
    MOD_NORMAL: "#1E8E3E",
    MOD_YEDEKSIZ: "#E37400",
    MOD_DEGRADE: "#C5221F",
    MOD_DURDURULDU: "#8B0000",
    MOD_BAGLANTI_YOK: "#6B6B6B",
}
RENK_SEVIYE = {KRITIK: "#FF453A", UYARI: "#FFB020"}
OLAY_RENK = {
    "FAILOVER": "#FF9F0A",
    "DEVRALMA": "#FF9F0A",
    "STOP": "#FF453A",
    "YEDEK": "#64B5F6",
    "LIDER": "#34C759",
    "DENGELEME": "#64B5F6",
    "BOLUMLEME": "#BF5AF2",
    "IHA_SESSIZ": "#FF453A",
    "IHA_DONDU": "#34C759",
    "YAKINLIK": "#FF453A",
}


class Grafik(ctk.CTkFrame):
    """Hafif çizgi grafik (Canvas); ek bağımlılık gerektirmez."""

    def __init__(self, parent: Any, baslik: str, renk: str, birim: str) -> None:
        super().__init__(parent, fg_color=("gray22", "gray17"), corner_radius=8)
        self.baslik = baslik
        self.renk = renk
        self.birim = birim
        self.etiket = ctk.CTkLabel(self, text=baslik, font=ctk.CTkFont(size=12, weight="bold"), anchor="w")
        self.etiket.pack(fill="x", padx=8, pady=(6, 0))
        self.canvas = ctk.CTkCanvas(self, height=90, bg="#1c1c1c", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=6, pady=6)

    def ciz(self, degerler: list[float]) -> None:
        c = self.canvas
        c.delete("all")
        w = max(10, c.winfo_width())
        h = max(10, c.winfo_height())
        if len(degerler) < 2:
            c.create_text(w / 2, h / 2, text="veri bekleniyor", fill="#777")
            return
        lo, hi = min(degerler), max(degerler)
        if hi - lo < 1e-9:
            hi, lo = hi + 1, lo - 1
        pad = 6
        n = len(degerler)
        noktalar: list[float] = []
        for i, v in enumerate(degerler):
            noktalar.append(pad + (w - 2 * pad) * i / (n - 1))
            noktalar.append(h - pad - (h - 2 * pad) * (v - lo) / (hi - lo))
        c.create_line(*noktalar, fill=self.renk, width=2, smooth=True)
        c.create_text(4, 4, anchor="nw", text=f"{hi:.0f}", fill="#888", font=("TkDefaultFont", 8))
        c.create_text(4, h - 4, anchor="sw", text=f"{lo:.0f}", fill="#888", font=("TkDefaultFont", 8))
        self.etiket.configure(text=f"{self.baslik}: {degerler[-1]:.1f} {self.birim}")


class RotaGorunumu(ctk.CTkFrame):
    """Tüm İHA'ların uçuş rotası; seçili İHA vurgulu, anomaliler kırmızı."""

    RENKLER = ("#4FC3F7", "#81C784", "#FFB74D", "#BA68C8", "#F06292", "#4DB6AC", "#FFD54F", "#90A4AE")

    BOLGE_RENK = {YASAK: "#FF453A", IZINLI: "#30D158"}

    def __init__(self, parent: Any, bolgeler: list[Bolge] | None = None) -> None:
        super().__init__(parent, fg_color="transparent")
        self.bolgeler = bolgeler or []
        self.canvas = ctk.CTkCanvas(self, bg="#16181c", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

    def _bolgeleri_ciz(self, donustur: Callable[[float, float], tuple[float, float]]) -> None:
        for b in self.bolgeler:
            duz = [v for n in b.poligon for v in donustur(n[0], n[1])]
            renk = self.BOLGE_RENK[b.tur]
            if b.tur == YASAK:
                # Tk'de saydam dolgu yok; seyrek tarama deseni benzer görünür.
                self.canvas.create_polygon(*duz, outline=renk, fill=renk, stipple="gray25", width=2, tags="bolge")
            else:
                self.canvas.create_polygon(*duz, outline=renk, fill="", dash=(6, 4), width=2, tags="bolge")

    def ciz(self, rotalar: dict[str, list[tuple[float, float, bool]]], secili: str | None) -> None:
        c = self.canvas
        if not c.winfo_ismapped():
            return
        c.delete("all")
        w, h = max(50, c.winfo_width()), max(50, c.winfo_height())
        if not rotalar:
            c.create_text(w / 2, h / 2, text="rota verisi bekleniyor", fill="#777")
            return
        donusum = projeksiyon(rotalar, w, h, kenar=24)
        if donusum is not None:
            self._bolgeleri_ciz(donusum[0])
        proj, km_px = rota_projeksiyonu(rotalar, w, h, kenar=24)
        sira = sorted(proj, key=lambda ad: ad == secili)  # seçili en üste
        for i, ad in enumerate(sorted(proj)):
            renk = self.RENKLER[i % len(self.RENKLER)]
            c.create_text(10, 10 + i * 16, anchor="nw", text=f"● {ad}", fill=renk, font=("TkDefaultFont", 9))
        for ad in sira:
            noktalar = proj[ad]
            renk = self.RENKLER[sorted(proj).index(ad) % len(self.RENKLER)]
            kalinlik = 3 if ad == secili else 1
            if len(noktalar) >= 2:
                duz = [v for x, y, _ in noktalar for v in (x, y)]
                c.create_line(*duz, fill=renk, width=kalinlik)
            for x, y, anomali in noktalar:
                if anomali:
                    c.create_oval(x - 3, y - 3, x + 3, y + 3, fill="#FF453A", outline="")
            if noktalar:
                x, y, _ = noktalar[-1]
                r = 7 if ad == secili else 5
                c.create_oval(x - r, y - r, x + r, y + r, outline="white", width=2, fill=renk)
        if km_px > 0:
            # 100 piksellik ölçek çubuğu
            km = km_px * 100
            c.create_line(w - 120, h - 16, w - 20, h - 16, fill="#ccc", width=2)
            c.create_text(w - 70, h - 28, text=f"{km:.2f} km", fill="#ccc", font=("TkDefaultFont", 9))
        c.create_text(w - 14, 14, text="K ↑", fill="#888", font=("TkDefaultFont", 9))


class SunucuKarti(ctk.CTkFrame):
    def __init__(self, parent: Any, sid: str) -> None:
        super().__init__(parent, fg_color=("gray20", "gray15"), corner_radius=8)
        self.ad = ctk.CTkLabel(self, text=sid.upper(), font=ctk.CTkFont(size=15, weight="bold"))
        self.ad.pack(pady=(10, 4), padx=10)
        self.rol = ctk.CTkLabel(self, text="?", corner_radius=6, width=120, font=ctk.CTkFont(size=13, weight="bold"))
        self.rol.pack(pady=4)
        self.detay = ctk.CTkLabel(self, text="", font=ctk.CTkFont(size=11), justify="left")
        self.detay.pack(pady=(4, 10), padx=10)

    def guncelle(self, s: Any, lider: str | None) -> None:
        rol = s.rol
        metin = {"AKTIF": "AKTİF", "YEDEK": "YEDEK", CEVRIMDISI: "ÇEVRİMDIŞI"}.get(rol, rol)
        if rol == "AKTIF" and s.id in (lider or "").split(", "):
            metin += " ★"
        self.rol.configure(text=metin, fg_color=RENK_ROL.get(rol, "#444"))
        if s.cevrimici:
            satirlar = [
                f"İşlenen: {s.islenen}",
                f"Anomali: {s.anomali}",
                f"Kayıp: {s.kayip}",
                f"Heartbeat: {s.gecikme_s:.1f} s önce",
            ]
            if getattr(s, "shardlar", None) and lider and "," in lider:
                satirlar.append("Shard: " + ",".join(map(str, s.shardlar)))
            self.detay.configure(text="\n".join(satirlar))
        else:
            self.detay.configure(text="Heartbeat yok")


def lider_metni(kume: dict[str, Any]) -> str:
    """Üst çubuktaki lider bilgisi; bölümlemeli kümede shard liderleri."""
    if (kume.get("shard_sayisi") or 1) > 1:
        liderler = "  ".join(f"{k}:{v or 'YOK'}" for k, v in sorted((kume.get("shard_liderleri") or {}).items()))
        metin = f"Shard liderleri: {liderler}"
    else:
        metin = f"Lider: {kume.get('lider') or 'YOK'}"
    b = kume.get("bolumleme") or {}
    if b.get("durum") == "GECIS":
        metin += f"  (yeniden bölümleme: {b.get('onceki_sayi')} → {kume.get('shard_sayisi')})"
    if kume.get("sessiz_ihalar"):
        metin += f"  ⚠ Veri gelmiyor: {', '.join(kume['sessiz_ihalar'])}"
    if kume.get("yakin_ciftler"):
        metin += f"  ⚠ Yakınlaşma: {', '.join(f'{a}↔{b}' for a, b in kume['yakin_ciftler'])}"
    return metin


class Uygulama(ctk.CTk):
    def __init__(
        self,
        ayarlar: cfg.Ayarlar | None = None,
        redis_fabrika: Any = None,
        dinleyici_baslat: bool = True,
    ) -> None:
        super().__init__()
        self.title("İHA Komuta Kontrol ve Haberleşme Sistemi")
        self.geometry("1180x760")
        self.minsize(1000, 640)
        self.ayarlar = ayarlar or cfg.Ayarlar()
        self._fabrika = redis_fabrika
        self.model = ArayuzModeli()
        self.kuyruk: queue.Queue = queue.Queue()
        self.kaydedici: CsvKaydedici | None = None
        self.uyari_until = 0.0
        self.kartlar: dict[str, SunucuKarti] = {}
        self._gosterilen_olay = 0
        self._arayuzu_kur()
        self.dinleyici = RedisDinleyici(self.kuyruk, self.ayarlar, redis_fabrika)
        if dinleyici_baslat:
            self.dinleyici.start()
        self.after(UI_POLL_MS, self._dongu)
        self.protocol("WM_DELETE_WINDOW", self._kapat)

    def _bolgeleri_oku(self) -> list[Bolge]:
        if not self.ayarlar.bolge_dosyasi:
            return []
        try:
            return bolgeleri_yukle(self.ayarlar.bolge_dosyasi, self.ayarlar.bolge_tampon_m)
        except BolgeHatasi as e:
            logging.getLogger("iha.arayuz").warning("Bölgeler rotaya eklenemedi: %s", e)
            return []

    # --- düzen ---------------------------------------------------------------
    def _arayuzu_kur(self) -> None:
        ust = ctk.CTkFrame(self, fg_color="transparent")
        ust.pack(fill="x", padx=10, pady=(10, 0))
        ctk.CTkLabel(ust, text="Yedekli Kesintisiz Veri Akışı", font=ctk.CTkFont(size=18, weight="bold")).pack(
            side="left"
        )
        self.lbl_mod = ctk.CTkLabel(
            ust, text="...", corner_radius=6, width=150, font=ctk.CTkFont(size=13, weight="bold")
        )
        self.lbl_mod.pack(side="right", padx=4)
        self.lbl_lider = ctk.CTkLabel(ust, text="Lider: -", font=ctk.CTkFont(size=12))
        self.lbl_lider.pack(side="right", padx=12)
        self.iha_secici = ctk.CTkOptionMenu(ust, values=["İHA bekleniyor"], width=150, command=self._iha_sec)
        self.iha_secici.pack(side="right", padx=8)
        ctk.CTkLabel(ust, text="İHA:", font=ctk.CTkFont(size=12)).pack(side="right")
        self._iha_listesi: list[str] = []

        govde = ctk.CTkFrame(self, fg_color="transparent")
        govde.pack(fill="both", expand=True, padx=10, pady=10)
        govde.columnconfigure(0, weight=0, minsize=200)
        govde.columnconfigure(1, weight=3)
        govde.columnconfigure(2, weight=2)
        govde.rowconfigure(0, weight=1)

        # Sol: sunucu kartları
        self.kart_alani = ctk.CTkScrollableFrame(govde, label_text="Sunucular", width=200)
        self.kart_alani.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        # Orta: telemetri + grafikler
        orta = ctk.CTkFrame(govde, fg_color="transparent")
        orta.grid(row=0, column=1, sticky="nsew")
        tel = ctk.CTkFrame(orta, fg_color=("gray20", "gray15"), corner_radius=8)
        tel.pack(fill="x")
        self.lbl_uyari = ctk.CTkLabel(tel, text="", font=ctk.CTkFont(size=13, weight="bold"), wraplength=520)
        self.lbl_uyari.pack(pady=(8, 2))
        izgara = ctk.CTkFrame(tel, fg_color="transparent")
        izgara.pack(fill="x", padx=12, pady=4)
        self.degerler: dict[str, ctk.CTkLabel] = {}
        alanlar = [
            ("hiz", f"Hız ({BIRIMLER['hiz']})"),
            ("irtifa", f"İrtifa ({BIRIMLER['irtifa']})"),
            ("batarya", "Batarya (%)"),
            ("x", "Enlem"),
            ("y", "Boylam"),
            ("seq", "Paket no"),
        ]
        for i, (key, etiket) in enumerate(alanlar):
            r, c = divmod(i, 3)
            kutu = ctk.CTkFrame(izgara, fg_color="transparent")
            kutu.grid(row=r, column=c, sticky="w", padx=8, pady=4)
            izgara.columnconfigure(c, weight=1)
            ctk.CTkLabel(kutu, text=etiket, font=ctk.CTkFont(size=11), text_color="gray65").pack(anchor="w")
            val = ctk.CTkLabel(kutu, text="--", font=ctk.CTkFont(size=20, weight="bold"))
            val.pack(anchor="w")
            self.degerler[key] = val
        self.bat_bar = ctk.CTkProgressBar(tel)
        self.bat_bar.set(0)
        self.bat_bar.pack(fill="x", padx=20, pady=(2, 6))
        self.lbl_kaynak = ctk.CTkLabel(tel, text="İşleyen: -", font=ctk.CTkFont(size=11), text_color="gray65")
        self.lbl_kaynak.pack(pady=(0, 8))

        self.sekmeler = sekmeler = ctk.CTkTabview(orta, height=320)
        sekmeler.pack(fill="both", expand=True, pady=(8, 0))
        sekme_grafik = sekmeler.add("Grafikler")
        sekme_rota = sekmeler.add("Rota")
        self.grafikler = {
            "hiz": Grafik(sekme_grafik, "Hız", "#4FC3F7", "km/sa"),
            "irtifa": Grafik(sekme_grafik, "İrtifa", "#81C784", "m"),
            "batarya": Grafik(sekme_grafik, "Batarya", "#FFB74D", "%"),
        }
        for g in self.grafikler.values():
            g.pack(fill="both", expand=True, pady=(4, 0))
        self.rota = RotaGorunumu(sekme_rota, self._bolgeleri_oku())
        self.rota.pack(fill="both", expand=True)

        # Sağ: istatistik + olay günlüğü
        sag = ctk.CTkFrame(govde, fg_color=("gray20", "gray15"), corner_radius=8)
        sag.grid(row=0, column=2, sticky="nsew", padx=(8, 0))
        self.lbl_istat = ctk.CTkLabel(sag, text="", justify="left", font=ctk.CTkFont(size=12))
        self.lbl_istat.pack(anchor="w", padx=12, pady=(10, 6))
        ctk.CTkLabel(sag, text="Olay günlüğü", font=ctk.CTkFont(size=13, weight="bold")).pack(anchor="w", padx=12)
        self.gunluk = ctk.CTkTextbox(sag, font=ctk.CTkFont(family="Consolas", size=11), wrap="word")
        self.gunluk.pack(fill="both", expand=True, padx=8, pady=8)
        for etiket, renk in OLAY_RENK.items():
            self.gunluk.tag_config(etiket, foreground=renk)
        self.gunluk.configure(state="disabled")

        # Alt: butonlar + durum çubuğu
        alt = ctk.CTkFrame(self, fg_color="transparent")
        alt.pack(fill="x", padx=10, pady=(0, 6), side="bottom")
        self.btn_kayit = ctk.CTkButton(alt, text="● Kaydı başlat", width=140, command=self._kayit_degistir)
        self.btn_kayit.pack(side="left", padx=4)
        ctk.CTkButton(alt, text="⇄ Failover tatbikatı", width=160, command=self._devret).pack(side="left", padx=4)
        ctk.CTkButton(
            alt, text="▶ DEVAM", width=110, fg_color="#1E8E3E", hover_color="#167031", command=self._devam
        ).pack(side="left", padx=4)
        ctk.CTkButton(
            alt,
            text="ACİL DURUM — SİSTEMİ DURDUR",
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color="#8B0000",
            hover_color="#A52A2A",
            height=44,
            command=self._acil_stop,
        ).pack(side="left", fill="x", expand=True, padx=4)
        self.lbl_durum = ctk.CTkLabel(self, text="Redis: bağlantı kuruluyor...", font=ctk.CTkFont(size=11), anchor="w")
        self.lbl_durum.pack(fill="x", padx=14, side="bottom")

    # --- döngü ---------------------------------------------------------------
    def _dongu(self) -> None:
        simdi = time.time()
        try:
            for _ in range(500):
                tur, veri = self.kuyruk.get_nowait()
                onceki = self.model.secili_paket
                self.model.isle(tur, veri, simdi)
                if self.model.secili_paket != onceki and self.model.son_bulgular:
                    self.uyari_until = simdi + UYARI_TUT_S
                    self._uyari_goster()
        except queue.Empty:
            pass
        self._ciz(simdi)
        self.after(UI_POLL_MS, self._dongu)

    def _uyari_goster(self) -> None:
        b = self.model.son_bulgular
        metin = "UYARI: " + " • ".join(x.get("mesaj", "") for x in b[:3])
        self.lbl_uyari.configure(text=metin, text_color=RENK_SEVIYE.get(self.model.son_seviye, "#FFB020"))

    def _ciz(self, simdi: float) -> None:
        m = self.model
        mod = m.mod(simdi)
        self.lbl_mod.configure(text=mod, fg_color=RENK_MOD.get(mod, "#444"))
        self.lbl_lider.configure(text=lider_metni(m.kume))
        ihalar = m.iha_listesi()
        if ihalar != self._iha_listesi:
            self._iha_listesi = ihalar
            self.iha_secici.configure(values=ihalar)
            if m.secili_iha:
                self.iha_secici.set(m.secili_iha)

        for key, lbl in self.degerler.items():
            if key in m.son_veri:
                v = m.son_veri[key]
                lbl.configure(text=f"{v:.5f}" if key in ("x", "y") else str(v))
        if "batarya" in m.son_veri:
            try:
                self.bat_bar.set(max(0.0, min(1.0, float(m.son_veri["batarya"]) / 100)))
            except (TypeError, ValueError):
                pass
        yas = m.veri_yasi(simdi)
        yas_metin = "veri bekleniyor" if yas is None else f"{yas:.1f} s önce"
        gecikme = "" if m.gecikme_s is None else f"   •   Gecikme: {m.gecikme_s * 1000:.0f} ms"
        menzil = f"   •   {m.menzil_metni}" if m.menzil_metni else ""
        self.lbl_kaynak.configure(text=f"İşleyen: {m.isleyen or '-'}   •   Son veri: {yas_metin}{gecikme}{menzil}")
        if self.uyari_until < simdi:
            self.lbl_uyari.configure(text="")

        for k, g in self.grafikler.items():
            g.ciz(list(m.gecmis[k]))
        self.rota.ciz({ad: list(d.rota) for ad, d in m.ihalar.items()}, m.secili_iha)

        self._kartlari_guncelle()
        self._gunlugu_guncelle()

        kume = m.kume
        kayit = f"\nKayıt: {self.kaydedici.satir} satır" if self.kaydedici else ""
        self.lbl_istat.configure(
            text=(
                f"İzlenen İHA: {len(m.ihalar)}   Seçili: {m.secili_iha or '-'}\n"
                f"Alınan paket: {m.paket}\nAnomalili: {m.anomali}  (kritik {m.kritik})\n"
                f"Son seq (sunucu): {kume.get('son_seq')}\nOnay bekleyen: {kume.get('bekleyen', 0)}"
                f"   Okunmamış: {kume.get('okunmamis')}{kayit}"
            )
        )
        self.lbl_durum.configure(text=f"Redis: {m.baglanti_mesaji}")

    def _iha_sec(self, iha_id: str) -> None:
        self.model.iha_sec(iha_id)
        self.lbl_uyari.configure(text="")
        self.uyari_until = 0.0
        for lbl in self.degerler.values():
            lbl.configure(text="--")

    def _kartlari_guncelle(self) -> None:
        sunucular = self.model.kume.get("sunucular", [])
        for s in sunucular:
            if s.id not in self.kartlar:
                kart = SunucuKarti(self.kart_alani, s.id)
                kart.pack(fill="x", pady=4, padx=2)
                self.kartlar[s.id] = kart
            self.kartlar[s.id].guncelle(s, self.model.kume.get("lider"))

    def _gunlugu_guncelle(self) -> None:
        fark = self.model.olay_sayaci - self._gosterilen_olay
        if fark <= 0:
            return
        yeni = list(self.model.olaylar)[-fark:]
        self._gosterilen_olay = self.model.olay_sayaci
        self.gunluk.configure(state="normal")
        for o in yeni:
            z = datetime.fromtimestamp(o.get("zaman", time.time())).strftime("%H:%M:%S")
            self.gunluk.insert("end", f"{z} {o.get('mesaj', '')}\n", o.get("tur", ""))
        self.gunluk.see("end")
        self.gunluk.configure(state="disabled")

    # --- komutlar -------------------------------------------------------------
    def _redis(self) -> Any:
        r = redis_baglan(self.ayarlar.redis, self._fabrika)
        if r is None:
            self.lbl_durum.configure(text="Redis bağlı değil; komut gönderilemedi.")
        return r

    def _acil_stop(self) -> None:
        onay = ctk.CTkInputDialog(text="Sistemi durdurmak için ONAY yazın:", title="Acil durum")
        if (onay.get_input() or "").strip().upper() != "ONAY":
            self.lbl_durum.configure(text="STOP iptal edildi.")
            return
        r = self._redis()
        if r:
            komut.acil_stop(r, "arayuz")
            self.lbl_durum.configure(text="ACİL DURUM (STOP) gönderildi.")

    def _devam(self) -> None:
        r = self._redis()
        if r:
            komut.devam(r, "arayuz")

    def _devret(self) -> None:
        r = self._redis()
        if r:
            komut.devret(r, kaynak="arayuz")

    def _kayit_degistir(self) -> None:
        if self.kaydedici is None:
            os.makedirs("kayitlar", exist_ok=True)
            yol = os.path.join("kayitlar", datetime.now().strftime("ucus_%Y%m%d_%H%M%S.csv"))
            self.kaydedici = CsvKaydedici(yol)
            self.model.kayit_dinleyicileri.append(self.kaydedici.yaz)
            self.btn_kayit.configure(text="■ Kaydı durdur", fg_color="#C5221F")
            self.lbl_durum.configure(text=f"Kayıt başladı: {yol}")
        else:
            self.model.kayit_dinleyicileri.remove(self.kaydedici.yaz)
            self.kaydedici.kapat()
            self.lbl_durum.configure(text=f"Kayıt kaydedildi: {self.kaydedici.yol} ({self.kaydedici.satir} satır)")
            self.kaydedici = None
            self.btn_kayit.configure(text="● Kaydı başlat", fg_color=["#3B8ED0", "#1F6AA5"])

    def _kapat(self) -> None:
        self.dinleyici.bitir.set()
        if self.kaydedici:
            self.kaydedici.kapat()
        self.destroy()


def main(argv: list[str] | None = None) -> None:
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    Uygulama().mainloop()


if __name__ == "__main__":
    main()
