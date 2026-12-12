"""Uçuş sonrası rapor: işlenmiş akıştan (veya CSV kaydından) tek dosyalık HTML.

    python -m iha rapor --cikti rapor.html            # Redis'teki işlenmiş akıştan
    python -m iha rapor --csv ucus.csv --cikti r.html  # dışa aktarılmış kayıttan
    python -m iha rapor --json                         # yalnızca özet (JSON)

Her İHA için: süre, kat edilen mesafe, hız/irtifa/batarya özetleri, kayıp paket,
bulguların koda ve seviyeye göre dağılımı, son bulgular, rota çizimi (coğrafi
bölgelerle birlikte) ve irtifa/batarya grafikleri. Çıktı dış kaynak kullanmaz;
e-postayla gönderilebilir, çevrimdışı açılabilir.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import logging
import math
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from . import config as cfg
from . import telemetri as tm
from .bolge import YASAK, Bolge, BolgeHatasi, bolgeleri_yukle
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan_bekle

log = logging.getLogger("iha.rapor")

SON_BULGU_SAYISI = 50
AZAMI_ROTA_NOKTASI = 2000  # SVG'yi küçük tutmak için seyreltilir


@dataclass
class Kayit:
    iha_id: str
    ts: float
    seq: int
    hiz: float
    irtifa: float
    batarya: float
    x: float
    y: float
    seviye: str = "NORMAL"
    bulgular: list[dict[str, str]] = field(default_factory=list)


@dataclass
class Ozet:
    iha_id: str
    paket: int
    baslangic: float
    bitis: float
    sure_s: float
    mesafe_km: float
    hiz_ort: float
    hiz_max: float
    irtifa_min: float
    irtifa_max: float
    batarya_ilk: float
    batarya_son: float
    kayip_paket: int
    anomalili_paket: int
    kritik_paket: int
    bulgu_kodlari: dict[str, int]


# --- okuma -------------------------------------------------------------------
def _kayit(sonuc: dict[str, Any]) -> Kayit | None:
    veri = sonuc.get("veri", sonuc)
    try:
        v = tm.dogrula(veri)
    except tm.TelemetriHatasi:
        return None
    bulgular = [b for b in sonuc.get("bulgular") or [] if isinstance(b, dict)]
    return Kayit(
        iha_id=v["iha_id"],
        ts=v["ts"],
        seq=v["seq"],
        hiz=v["hiz"],
        irtifa=v["irtifa"],
        batarya=v["batarya"],
        x=v["x"],
        y=v["y"],
        seviye=str(sonuc.get("seviye") or "NORMAL"),
        bulgular=[{k: str(b.get(k, "")) for k in ("kod", "seviye", "mesaj")} for b in bulgular],
    )


def redisten_oku(r: Any, adet: int | None = None) -> list[Kayit]:
    out: list[Kayit] = []
    son = "-"
    while True:
        parca = r.xrange(cfg.STREAM_ISLENMIS, min=son, max="+", count=1000)
        if son != "-" and parca:
            parca = parca[1:]
        if not parca:
            break
        for kid, alanlar in parca:
            son = kid
            try:
                k = _kayit(json.loads(alanlar.get("sonuc") or "{}"))
            except json.JSONDecodeError:
                continue
            if k is not None:
                out.append(k)
            if adet and len(out) >= adet:
                return out
    return out


def csvden_oku(yol: str | Path) -> list[Kayit]:
    out: list[Kayit] = []
    with open(yol, newline="", encoding="utf-8") as f:
        for s in csv.DictReader(f):
            mesajlar = [m.strip() for m in (s.get("bulgular") or "").split(" | ") if m.strip()]
            seviye = s.get("seviye") or "NORMAL"
            # CSV'de bulgu kodu yok; mesajlar satırın seviyesiyle taşınır.
            k = _kayit(
                {
                    "veri": {**s, "iha_id": s.get("iha_id") or tm.VARSAYILAN_IHA},
                    "seviye": seviye,
                    "bulgular": [{"kod": "-", "seviye": seviye, "mesaj": m} for m in mesajlar],
                }
            )
            if k is not None:
                out.append(k)
    return out


# --- özet --------------------------------------------------------------------
def _gecerli_adim(a: Kayit, b: Kayit) -> bool:
    """Konum sıçraması gibi fiziksel olmayan adımları mesafeye katma."""
    dt = b.ts - a.ts
    if dt <= 0:
        return False
    km = tm.mesafe_km(a.x, a.y, b.x, b.y)
    return km / (dt / 3600) <= tm.HIZ_MAX * 1.5


def ozetle(kayitlar: list[Kayit]) -> Ozet:
    k = sorted(kayitlar, key=lambda x: (x.ts, x.seq))
    mesafe = sum(tm.mesafe_km(a.x, a.y, b.x, b.y) for a, b in zip(k, k[1:], strict=False) if _gecerli_adim(a, b))
    kayip = 0
    seqler = sorted({x.seq for x in k})
    for a, b in zip(seqler, seqler[1:], strict=False):
        if b > a + 1:
            kayip += b - a - 1
    kodlar = Counter(b["kod"] if b["kod"] != "-" else b["mesaj"].split(":")[0] for x in k for b in x.bulgular)
    return Ozet(
        iha_id=k[0].iha_id,
        paket=len(k),
        baslangic=k[0].ts,
        bitis=k[-1].ts,
        sure_s=k[-1].ts - k[0].ts,
        mesafe_km=round(mesafe, 3),
        hiz_ort=round(sum(x.hiz for x in k) / len(k), 1),
        hiz_max=max(x.hiz for x in k),
        irtifa_min=min(x.irtifa for x in k),
        irtifa_max=max(x.irtifa for x in k),
        batarya_ilk=k[0].batarya,
        batarya_son=k[-1].batarya,
        kayip_paket=kayip,
        anomalili_paket=sum(1 for x in k if x.bulgular),
        kritik_paket=sum(1 for x in k if x.seviye == "KRITIK"),
        bulgu_kodlari=dict(kodlar.most_common()),
    )


def grupla(kayitlar: list[Kayit]) -> dict[str, list[Kayit]]:
    gruplar: dict[str, list[Kayit]] = {}
    for x in kayitlar:
        gruplar.setdefault(x.iha_id, []).append(x)
    return {i: sorted(g, key=lambda x: (x.ts, x.seq)) for i, g in sorted(gruplar.items())}


# --- çizim -------------------------------------------------------------------
def _seyrelt(k: list[Kayit], azami: int) -> list[Kayit]:
    if len(k) <= azami:
        return k
    adim = math.ceil(len(k) / azami)
    return [x for i, x in enumerate(k) if i % adim == 0 or x.bulgular or i == len(k) - 1]


def rota_svg(k: list[Kayit], bolgeler: list[Bolge], gen: int = 560, yuk: int = 360) -> str:
    noktalar = [(x.x, x.y) for x in k]
    kenar = 16
    enler = [p[0] for p in noktalar]
    boylar = [p[1] for p in noktalar]
    en_min, en_max, boy_min, boy_max = min(enler), max(enler), min(boylar), max(boylar)
    kx = math.cos(math.radians((en_min + en_max) / 2))
    en_a = max(1e-6, en_max - en_min)
    boy_a = max(1e-6, (boy_max - boy_min) * kx)
    olcek = min((gen - 2 * kenar) / boy_a, (yuk - 2 * kenar) / en_a)
    ox = kenar + ((gen - 2 * kenar) - boy_a * olcek) / 2
    oy = kenar + ((yuk - 2 * kenar) - en_a * olcek) / 2

    def p(en: float, boy: float) -> str:
        return f"{ox + (boy - boy_min) * kx * olcek:.1f},{oy + (en_max - en) * olcek:.1f}"

    parcalar = [f'<svg viewBox="0 0 {gen} {yuk}" width="{gen}" height="{yuk}" class="rota" role="img">']
    parcalar.append(f'<rect width="{gen}" height="{yuk}" fill="#16181c"/>')
    for b in bolgeler:
        renk = "#ff453a" if b.tur == YASAK else "#30d158"
        dolgu = f'fill="{renk}" fill-opacity="0.18"' if b.tur == YASAK else 'fill="none" stroke-dasharray="6 4"'
        nokta = " ".join(p(a, c) for a, c in b.poligon)
        parcalar.append(
            f'<polygon points="{nokta}" stroke="{renk}" stroke-width="1.5" {dolgu}>'
            f"<title>{html.escape(b.ad)} ({b.tur})</title></polygon>"
        )
    seyrek = _seyrelt(k, AZAMI_ROTA_NOKTASI)
    parcalar.append(
        '<polyline fill="none" stroke="#4fc3f7" stroke-width="2" points="'
        + " ".join(p(x.x, x.y) for x in seyrek)
        + '"/>'
    )
    for x in seyrek:
        if x.bulgular:
            renk = "#ff453a" if x.seviye == "KRITIK" else "#ffb020"
            ozet = html.escape("; ".join(b["mesaj"] for b in x.bulgular))
            cx, cy = p(x.x, x.y).split(",")
            parcalar.append(
                f'<circle cx="{cx}" cy="{cy}" r="3.5" fill="{renk}"><title>seq {x.seq}: {ozet}</title></circle>'
            )
    for x, renk, ad in ((k[0], "#30d158", "Başlangıç"), (k[-1], "#ffffff", "Son konum")):
        cx, cy = p(x.x, x.y).split(",")
        parcalar.append(
            f'<circle cx="{cx}" cy="{cy}" r="6" fill="{renk}" stroke="#16181c" stroke-width="2">'
            f"<title>{ad}</title></circle>"
        )
    km_100px = 111.0 / olcek * 100 if olcek > 0 else 0
    parcalar.append(
        f'<line x1="{gen - 120}" y1="{yuk - 12}" x2="{gen - 20}" y2="{yuk - 12}" stroke="#ccc" stroke-width="2"/>'
        f'<text x="{gen - 70}" y="{yuk - 18}" fill="#ccc" font-size="11" text-anchor="middle">{km_100px:.2f} km</text>'
    )
    parcalar.append("</svg>")
    return "".join(parcalar)


def grafik_svg(k: list[Kayit], alan: str, renk: str, birim: str, gen: int = 560, yuk: int = 110) -> str:
    seyrek = _seyrelt(k, 600)
    degerler = [float(getattr(x, alan)) for x in seyrek]
    zamanlar = [x.ts for x in seyrek]
    v_min, v_max = min(degerler), max(degerler)
    t0, t1 = zamanlar[0], zamanlar[-1]
    aralik = (v_max - v_min) or 1.0
    sure = (t1 - t0) or 1.0
    noktalar = " ".join(
        f"{8 + (t - t0) / sure * (gen - 16):.1f},{yuk - 8 - (v - v_min) / aralik * (yuk - 24):.1f}"
        for t, v in zip(zamanlar, degerler, strict=True)
    )
    return (
        f'<svg viewBox="0 0 {gen} {yuk}" width="{gen}" height="{yuk}" class="grafik" role="img">'
        f'<rect width="{gen}" height="{yuk}" fill="#16181c"/>'
        f'<polyline fill="none" stroke="{renk}" stroke-width="1.5" points="{noktalar}"/>'
        f'<text x="8" y="12" fill="#aaa" font-size="11">{v_max:.0f} {birim}</text>'
        f'<text x="8" y="{yuk - 2}" fill="#aaa" font-size="11">{v_min:.0f} {birim}</text>'
        "</svg>"
    )


# --- HTML --------------------------------------------------------------------
STIL = """
body{font-family:system-ui,sans-serif;background:#0f1013;color:#e6e6e6;margin:0;padding:24px;max-width:1200px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:18px;margin:32px 0 8px;border-top:1px solid #333;padding-top:20px}
.alt{color:#999;font-size:13px}
.izgara{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;margin:12px 0}
.kutu{background:#1c1e22;border-radius:6px;padding:8px 10px} .kutu b{display:block;font-size:18px}
.kutu span{color:#999;font-size:12px} .yan{display:flex;gap:16px;flex-wrap:wrap}
table{border-collapse:collapse;font-size:13px;width:100%}
td,th{border-bottom:1px solid #2a2c31;padding:4px 6px;text-align:left}
.KRITIK{color:#ff453a} .UYARI{color:#ffb020} svg{border-radius:6px;max-width:100%;height:auto}
@media print{body{background:#fff;color:#000}.kutu{background:#f2f2f2}}
"""


def _sure_metni(s: float) -> str:
    s = int(round(s))
    return (
        f"{s // 3600:d} sa {s % 3600 // 60:02d} dk {s % 60:02d} sn" if s >= 3600 else f"{s // 60:d} dk {s % 60:02d} sn"
    )


def _zaman(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def html_rapor(gruplar: dict[str, list[Kayit]], bolgeler: list[Bolge], kaynak: str) -> str:
    e = html.escape
    govde = [
        "<!DOCTYPE html><html lang='tr'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>Uçuş raporu</title><style>{STIL}</style></head><body>",
        "<h1>Uçuş raporu</h1>",
        f"<div class='alt'>{len(gruplar)} İHA • kaynak: {e(kaynak)} • oluşturulma: {_zaman(time.time())} "
        f"• iha {e(__version__)}</div>",
    ]
    if not gruplar:
        govde.append("<p>Raporlanacak kayıt bulunamadı.</p>")
    for iha, k in gruplar.items():
        o = ozetle(k)
        kutular = [
            ("Süre", _sure_metni(o.sure_s)),
            ("Mesafe", f"{o.mesafe_km:.1f} km"),
            ("Paket", f"{o.paket}"),
            ("Kayıp paket", f"{o.kayip_paket}"),
            ("Hız ort / maks", f"{o.hiz_ort:.0f} / {o.hiz_max:.0f} km/sa"),
            ("İrtifa", f"{o.irtifa_min:.0f}–{o.irtifa_max:.0f} m"),
            ("Batarya", f"%{o.batarya_ilk:.0f} → %{o.batarya_son:.0f}"),
            ("Anomalili / kritik", f"{o.anomalili_paket} / {o.kritik_paket}"),
        ]
        govde.append(f"<h2>{e(iha)}</h2>")
        govde.append(f"<div class='alt'>{_zaman(o.baslangic)} – {_zaman(o.bitis)}</div>")
        govde.append(
            "<div class='izgara'>"
            + "".join(f"<div class='kutu'><span>{e(a)}</span><b>{e(d)}</b></div>" for a, d in kutular)
            + "</div>"
        )
        govde.append("<div class='yan'><div>" + rota_svg(k, bolgeler) + "</div><div>")
        govde.append("<div class='alt'>İrtifa</div>" + grafik_svg(k, "irtifa", "#81c784", "m"))
        govde.append("<div class='alt'>Batarya</div>" + grafik_svg(k, "batarya", "#ffb74d", "%"))
        govde.append("<div class='alt'>Hız</div>" + grafik_svg(k, "hiz", "#4fc3f7", "km/sa") + "</div></div>")
        if o.bulgu_kodlari:
            govde.append("<h3>Bulgular</h3><table><tr><th>Bulgu</th><th>Adet</th></tr>")
            govde += [f"<tr><td>{e(kod)}</td><td>{n}</td></tr>" for kod, n in o.bulgu_kodlari.items()]
            govde.append("</table>")
            son = [x for x in k if x.bulgular][-SON_BULGU_SAYISI:]
            govde.append(
                f"<h3>Son {len(son)} anomalili paket</h3>"
                "<table><tr><th>Zaman</th><th>seq</th><th>Seviye</th><th>Bulgular</th></tr>"
            )
            for x in reversed(son):
                mesaj = e("; ".join(b["mesaj"] for b in x.bulgular))
                govde.append(
                    f"<tr><td>{_zaman(x.ts)}</td><td>{x.seq}</td>"
                    f"<td class='{e(x.seviye)}'>{e(x.seviye)}</td><td>{mesaj}</td></tr>"
                )
            govde.append("</table>")
    govde.append("</body></html>")
    return "\n".join(govde)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Uçuş sonrası rapor (HTML veya JSON özet)")
    p.add_argument("--csv", help="Redis yerine `iha kayit disa-aktar` ile alınmış CSV kaydını kullan")
    p.add_argument("--iha", action="append", help="Yalnızca bu İHA (birden fazla verilebilir)")
    p.add_argument("--adet", type=int, help="Redis'ten en fazla bu kadar kayıt oku")
    p.add_argument("--cikti", default="ucus_raporu.html", help="HTML dosyası (varsayılan ucus_raporu.html)")
    p.add_argument("--json", action="store_true", help="HTML yerine JSON özetini standart çıktıya yaz")
    a = p.parse_args(argv)
    ayarlar = cfg.Ayarlar()
    loglama_kur(ayarlar.log_seviyesi)
    if a.csv:
        kayitlar, kaynak = csvden_oku(a.csv), Path(a.csv).name
    else:
        r = redis_baglan_bekle(ayarlar.redis)
        kayitlar, kaynak = redisten_oku(r, a.adet), f"Redis {ayarlar.redis.host}:{ayarlar.redis.port}"
    gruplar = grupla(kayitlar)
    if a.iha:
        gruplar = {i: k for i, k in gruplar.items() if i in a.iha}
    if a.json:
        json.dump([asdict(ozetle(k)) for k in gruplar.values()], sys.stdout, ensure_ascii=False, indent=2)
        print()
        return
    bolgeler: list[Bolge] = []
    if ayarlar.bolge_dosyasi:
        try:
            bolgeler = bolgeleri_yukle(ayarlar.bolge_dosyasi, ayarlar.bolge_tampon_m)
        except BolgeHatasi as e:
            log.warning("Bölgeler rapora eklenemedi: %s", e)
    Path(a.cikti).write_text(html_rapor(gruplar, bolgeler, kaynak), encoding="utf-8")
    log.info("%d İHA, %d kayıt -> %s", len(gruplar), sum(len(k) for k in gruplar.values()), a.cikti)


if __name__ == "__main__":
    main()
