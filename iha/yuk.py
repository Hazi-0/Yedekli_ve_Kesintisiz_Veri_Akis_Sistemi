"""Yük testi: kümeye yüksek hızda telemetri basar, işlenme hızını ve gecikmeyi ölçer.

Örnek::

    python -m iha yuk --iha 40 --hiz 2000 --sure 15

Paketler ayrı bir oturumla (``yuk-...``) ve ``YUK-<n>`` İHA kimlikleriyle
gönderilir, sonuçlar ``iha:islenmis`` akışından okunur. Rapor: gönderilen,
işlenen, eksik ve tekrar sayıları, saniyede işlenen paket, uçtan uca gecikme
yüzdelikleri ve sunucu/shard dağılımı.
"""

from __future__ import annotations

import argparse
import json
import random
import time
import uuid
from collections import Counter
from collections.abc import Callable
from typing import Any

from . import config as cfg
from . import telemetri as tm
from .loglama import loglama_kur
from .redis_baglanti import redis_baglan_bekle
from .simulator import filo_olustur, telemetri_uret


def _yuzdelik(sirali: list[float], oran: float) -> float | None:
    if not sirali:
        return None
    i = min(len(sirali) - 1, max(0, int(round(oran * (len(sirali) - 1)))))
    return sirali[i]


class _Toplayici:
    """``iha:islenmis`` akışını artımlı okuyup bu oturumun sonuçlarını toplar."""

    def __init__(self, r: Any, oturum: str) -> None:
        self.r = r
        self.oturum = oturum
        son = r.xrevrange(cfg.STREAM_ISLENMIS, count=1)
        self.son_id = son[0][0] if son else "0-0"
        self.gorulen: Counter[tuple[str, int]] = Counter()
        self.gecikmeler: list[float] = []
        self.sunucular: Counter[str] = Counter()
        self.shardlar: Counter[int] = Counter()
        self.son_islenme = 0.0

    def oku(self) -> None:
        while True:
            cevap = self.r.xread({cfg.STREAM_ISLENMIS: self.son_id}, count=5000)
            if not cevap:
                return
            for _, kayitlar in cevap:
                for kid, alanlar in kayitlar:
                    self.son_id = kid
                    try:
                        sonuc = json.loads(alanlar["sonuc"])
                    except (KeyError, json.JSONDecodeError, TypeError):
                        continue
                    veri = sonuc.get("veri") or {}
                    if veri.get("oturum") != self.oturum:
                        continue
                    self.gorulen[(sonuc.get("iha_id", ""), int(veri.get("seq", -1)))] += 1
                    if sonuc.get("gecikme_s") is not None:
                        self.gecikmeler.append(float(sonuc["gecikme_s"]))
                    self.sunucular[sonuc.get("sunucu", "?")] += 1
                    self.shardlar[int(sonuc.get("shard", 0))] += 1
                    self.son_islenme = max(self.son_islenme, float(sonuc.get("islenme_zamani", 0.0)))


def yuk_testi(
    r: Any,
    iha_sayisi: int = 20,
    hiz: float = 1000.0,
    sure_s: float = 10.0,
    bekle_s: float = 30.0,
    tohum: int = 1,
    her_tur: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Yük testini çalıştırır ve raporu sözlük olarak döner.

    ``her_tur`` her gönderim turunda çağrılır (testlerde sunucuyu aynı iş
    parçacığında ilerletmek için).
    """
    rng = random.Random(tohum)
    oturum = "yuk-" + uuid.uuid4().hex[:8]
    filo = filo_olustur(iha_sayisi, rng, onek="YUK")
    toplayici = _Toplayici(r, oturum)
    duzen = cfg.duzen_oku(r)
    duzen_zamani = time.monotonic()
    maxlen = cfg.FailoverAyarlari().telemetri_ust_sinir

    gonderilen = 0
    baslangic = time.time()
    t0 = time.monotonic()
    bitis = t0 + sure_s
    sira = 0
    while True:
        simdi = time.monotonic()
        if simdi >= bitis:
            break
        hedef = int(hiz * (simdi - t0))
        if hedef > gonderilen:
            if simdi - duzen_zamani >= 1.0:
                duzen, duzen_zamani = cfg.duzen_oku(r), simdi
            pipe = r.pipeline(transaction=False)
            for _ in range(min(hedef - gonderilen, 2000)):
                ucak = filo[sira % len(filo)]
                sira += 1
                ucak.seq += 1
                paket = telemetri_uret(
                    ucak.durum, 0.1, ucak.seq, rng, anomali_periyodu=0, iha_id=ucak.iha_id, oturum=oturum
                )
                pipe.xadd(
                    cfg.telemetri_stream(ucak.iha_id, duzen.sayi, duzen.nesil),
                    {"veri": tm.kodla(paket)},
                    maxlen=maxlen,
                    approximate=True,
                )
                gonderilen += 1
            pipe.execute()
        if her_tur is not None:
            her_tur()
        toplayici.oku()
        if her_tur is None:
            time.sleep(0.005)
    gonderim_bitti = time.time()

    son_bekleme = time.monotonic() + bekle_s
    while sum(1 for _ in toplayici.gorulen) < gonderilen and time.monotonic() < son_bekleme:
        if her_tur is not None:
            her_tur()
        else:
            time.sleep(0.05)
        toplayici.oku()

    islenen = len(toplayici.gorulen)
    tekrar = sum(adet - 1 for adet in toplayici.gorulen.values())
    gecikmeler = sorted(toplayici.gecikmeler)
    sure = max(1e-6, (toplayici.son_islenme or time.time()) - baslangic)
    return {
        "oturum": oturum,
        "iha": iha_sayisi,
        "hedef_hiz": hiz,
        "gonderilen": gonderilen,
        "gonderim_hizi": round(gonderilen / max(1e-6, gonderim_bitti - baslangic), 1),
        "islenen": islenen,
        "eksik": gonderilen - islenen,
        "tekrar": tekrar,
        "islenme_hizi": round(islenen / sure, 1),
        "gecikme_ms": {
            ad: None if (v := _yuzdelik(gecikmeler, oran)) is None else round(v * 1000, 1)
            for ad, oran in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99), ("max", 1.0))
        },
        "sunucular": dict(toplayici.sunucular),
        "shardlar": {str(k): v for k, v in sorted(toplayici.shardlar.items())},
        "shard_sayisi": duzen.sayi,
    }


def _yazdir(rapor: dict[str, Any]) -> None:
    g = rapor["gecikme_ms"]
    print(f"Yük testi ({rapor['iha']} İHA, {rapor['shard_sayisi']} shard, oturum {rapor['oturum']})")
    print(f"  Gönderilen : {rapor['gonderilen']}  ({rapor['gonderim_hizi']} paket/s)")
    print(f"  İşlenen    : {rapor['islenen']}  ({rapor['islenme_hizi']} paket/s)")
    print(f"  Eksik      : {rapor['eksik']}   Tekrar: {rapor['tekrar']}")
    print(f"  Gecikme ms : p50 {g['p50']}  p95 {g['p95']}  p99 {g['p99']}  max {g['max']}")
    print("  Sunucular  : " + ", ".join(f"{k}={v}" for k, v in sorted(rapor["sunucular"].items())))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Kümeye yük bas, işlenme hızını ve gecikmeyi ölç")
    p.add_argument("--iha", type=int, default=20, help="Sanal İHA sayısı")
    p.add_argument("--hiz", type=float, default=1000.0, help="Toplam hedef hız (paket/s)")
    p.add_argument("--sure", type=float, default=10.0, help="Gönderim süresi (s)")
    p.add_argument("--bekle", type=float, default=30.0, help="Gönderim bitince işlenmeyi bekleme süresi (s)")
    p.add_argument("--json", action="store_true", help="Raporu JSON olarak yazdır")
    a = p.parse_args(argv)
    ayarlar = cfg.Ayarlar()
    loglama_kur(ayarlar.log_seviyesi)
    r = redis_baglan_bekle(ayarlar.redis)
    rapor = yuk_testi(r, a.iha, a.hiz, a.sure, a.bekle)
    if a.json:
        print(json.dumps(rapor, ensure_ascii=False, indent=2))
    else:
        _yazdir(rapor)


if __name__ == "__main__":
    main()
