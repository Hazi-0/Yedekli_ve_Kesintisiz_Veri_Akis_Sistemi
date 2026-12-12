"""Küme durumu okuma ve terminal tabanlı izleme aracı."""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass, field
from typing import Any

from . import config as cfg
from .redis_baglanti import redis_baglan_bekle
from .sunucu import OLAY_GECMISI

CEVRIMDISI = "CEVRIMDISI"
# Bu kadar saniyedir yeniden görülmeyen yakın çift artık yakın sayılmaz.
YAKIN_CIFT_SURE_S = 5.0


@dataclass
class SunucuDurumu:
    id: str
    rol: str
    islenen: int = 0
    anomali: int = 0
    kayip: int = 0
    son_seq: int = -1
    gecikme_s: float = 0.0
    host: str = ""
    shardlar: list[int] = field(default_factory=list)

    @property
    def cevrimici(self) -> bool:
        return self.rol != CEVRIMDISI


def kume_durumu(r: Any) -> dict[str, Any]:
    """Lider, sunucuların durumu ve akış istatistiklerini tek sözlükte döner.

    Bölümlemeli (N>1) kümede ``shard_liderleri`` her shard'ın liderini verir;
    ``lider`` ise tüm shard'ların lideri varsa liderlerin virgüllü listesi,
    lidersiz shard varsa None'dır (arayüz bunu DEGRADE sayar).
    """
    simdi = time.time()
    duzen = cfg.duzen_oku(r)
    n = duzen.sayi
    anahtarlar = [cfg.shard_anahtarlari(k, n, duzen.nesil) for k in range(n)]
    # Geçiş sürerken önceki düzenin stream'leri de bekleyen/okunmamış sayılır.
    eski_anahtarlar = (
        [cfg.shard_anahtarlari(k, duzen.onceki_sayi, duzen.onceki_nesil) for k in range(duzen.onceki_sayi)]
        if duzen.gecis
        else []
    )
    idler = sorted(r.smembers(cfg.ANAHTAR_SUNUCU_KUMESI) or [])
    pipe = r.pipeline(transaction=False)
    for sid in idler:
        pipe.hgetall(cfg.ANAHTAR_SUNUCU_ONEK + sid)
    for a in anahtarlar:
        pipe.get(a.lider)
        pipe.pttl(a.lider)
    pipe.get(cfg.ANAHTAR_SON_SEQ)
    pipe.get(cfg.ANAHTAR_SISTEM_DURUMU)
    pipe.hgetall(cfg.ANAHTAR_SON_SEQ_IHA)
    pipe.smembers(cfg.ANAHTAR_SESSIZ)
    pipe.zrangebyscore(cfg.ANAHTAR_YAKIN_CIFTLER, simdi - YAKIN_CIFT_SURE_S, "+inf")
    sonuc = pipe.execute()
    hb_listesi = sonuc[: len(idler)]
    shard_cevap = sonuc[len(idler) : len(idler) + 2 * n]
    son_seq, sistem, iha_seq, sessiz, yakin = sonuc[len(idler) + 2 * n :]
    shard_liderleri = {k: shard_cevap[2 * k] for k in range(n)}
    kiralar = [shard_cevap[2 * k + 1] for k in range(n)]
    lidersiz = sum(1 for v in shard_liderleri.values() if not v)
    if n == 1:
        lider = shard_liderleri[0]
    else:
        lider = None if lidersiz else ", ".join(sorted(set(shard_liderleri.values())))
    kira_ms = min((k for k in kiralar if k and k > 0), default=0)

    sunucular = []
    for sid, hb in zip(idler, hb_listesi, strict=True):
        if not hb:
            sunucular.append(SunucuDurumu(id=sid, rol=CEVRIMDISI))
            continue
        sunucular.append(
            SunucuDurumu(
                id=sid,
                rol=hb.get("rol", "?"),
                islenen=int(float(hb.get("islenen", 0))),
                anomali=int(float(hb.get("anomali", 0))),
                kayip=int(float(hb.get("kayip", 0))),
                son_seq=int(float(hb.get("son_seq", -1))),
                gecikme_s=round(simdi - float(hb.get("zaman", simdi)), 2),
                host=hb.get("host", ""),
                shardlar=[int(x) for x in (hb.get("shardlar") or "").split(",") if x.strip().isdigit()],
            )
        )

    bekleyen = 0
    gecikme: int | None = None
    for a in anahtarlar + eski_anahtarlar:
        try:
            bekleyen += int(r.xpending(a.stream, cfg.TUKETICI_GRUBU).get("pending", 0))
        except Exception:  # noqa: BLE001
            pass
        try:
            for g in r.xinfo_groups(a.stream):
                if g.get("name") == cfg.TUKETICI_GRUBU and g.get("lag") is not None:
                    gecikme = (gecikme or 0) + int(g["lag"])
        except Exception:  # noqa: BLE001
            pass

    return {
        "lider": lider,
        "kira_kalan_ms": kira_ms,
        "shard_sayisi": n,
        "shard_liderleri": shard_liderleri,
        "lidersiz_shard": lidersiz,
        "bolumleme": {
            "nesil": duzen.nesil,
            "durum": duzen.durum,
            "onceki_sayi": duzen.onceki_sayi if duzen.gecis else None,
        },
        "son_seq": int(son_seq) if son_seq is not None else None,
        "sistem": sistem or "CALISIYOR",
        "ihalar": {k: int(v) for k, v in (iha_seq or {}).items()},
        # Telemetrisi kesilmiş (bağlantısı kopmuş olabilecek) İHA'lar
        "sessiz_ihalar": sorted(sessiz or []),
        # Son birkaç saniyede birbirine tehlikeli yaklaşmış İHA çiftleri
        "yakin_ciftler": sorted(c.split("|", 1) for c in (yakin or []) if "|" in c),
        "sunucular": sunucular,
        "bekleyen": bekleyen,
        "okunmamis": gecikme,
    }


def olay_gecmisi(r: Any, adet: int = 50) -> list[dict[str, Any]]:
    out = []
    for ham in r.lrange(OLAY_GECMISI, 0, adet - 1) or []:
        try:
            out.append(json.loads(ham))
        except (json.JSONDecodeError, TypeError):
            continue
    return list(reversed(out))


def _yazdir(d: dict[str, Any]) -> None:
    print("\033[2J\033[H", end="")
    print(f"İHA Yedekli Veri Akışı — {time.strftime('%H:%M:%S')}   sistem: {d['sistem']}")
    print(f"Lider: {d['lider'] or 'YOK!'}  (kira {d['kira_kalan_ms']} ms)   son seq: {d['son_seq']}")
    if d.get("shard_sayisi", 1) > 1:
        print(
            "Shard'lar: "
            + "  ".join(f"{k}:{v or 'YOK!'}" for k, v in sorted(d["shard_liderleri"].items()))
            + f"   (lidersiz {d['lidersiz_shard']})"
        )
    b = d.get("bolumleme") or {}
    if b.get("durum") == cfg.GECIS:
        print(f"YENİDEN BÖLÜMLEME SÜRÜYOR: {b['onceki_sayi']} -> {d['shard_sayisi']} shard (nesil {b['nesil']})")
    print(f"Onay bekleyen: {d['bekleyen']}   okunmamış: {d['okunmamis']}")
    if d.get("ihalar"):
        print("İHA'lar: " + ", ".join(f"{k} (seq {v})" for k, v in sorted(d["ihalar"].items())))
    print()
    print(f"{'SUNUCU':<22}{'ROL':<12}{'İŞLENEN':>9}{'ANOMALİ':>9}{'KAYIP':>7}{'SON SEQ':>9}{'HB(s)':>7}  SHARD'LAR")
    for s in d["sunucular"]:
        print(
            f"{s.id:<22}{s.rol:<12}{s.islenen:>9}{s.anomali:>9}{s.kayip:>7}{s.son_seq:>9}{s.gecikme_s:>7}"
            f"  {','.join(map(str, s.shardlar))}"
        )


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Küme durumunu terminalde izle")
    p.add_argument("--json", action="store_true", help="Bir kez JSON yazdır ve çık")
    p.add_argument("--olaylar", type=int, default=0, help="Son N olayı yazdır ve çık")
    a = p.parse_args(argv)
    ayarlar = cfg.Ayarlar()
    r = redis_baglan_bekle(ayarlar.redis)
    if a.olaylar:
        for o in olay_gecmisi(r, a.olaylar):
            print(time.strftime("%H:%M:%S", time.localtime(o["zaman"])), o["tur"], o["mesaj"])
        return
    if a.json:
        d = kume_durumu(r)
        d["sunucular"] = [s.__dict__ for s in d["sunucular"]]
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return
    try:
        while True:
            _yazdir(kume_durumu(r))
            time.sleep(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
