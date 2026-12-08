import csv
import json

from iha import config as cfg
from iha.kayit import CsvKaydedici, disa_aktar, tekrar_oynat


def sonuc(seq):
    return {
        "veri": {
            "ts": float(seq),
            "seq": seq,
            "hiz": 200.0,
            "irtifa": 3000.0,
            "batarya": 80.0,
            "x": 39.5,
            "y": 32.5,
            "anomali": False,
            "anomali_nedeni": "",
        },
        "bulgular": [{"kod": "X", "seviye": "UYARI", "mesaj": "deneme"}] if seq == 2 else [],
        "seviye": "UYARI" if seq == 2 else "NORMAL",
        "sunucu": "sunucu-1",
    }


def test_kaydedici(tmp_path):
    yol = tmp_path / "k.csv"
    k = CsvKaydedici(yol)
    for i in (1, 2):
        k.yaz(sonuc(i))
    k.kapat()
    satirlar = list(csv.DictReader(open(yol, encoding="utf-8")))
    assert [s["seq"] for s in satirlar] == ["1", "2"]
    assert satirlar[1]["bulgular"] == "deneme"


def test_disa_aktar_ve_tekrar_oynat(tmp_path, r):
    for i in range(1, 1201):
        s = sonuc(i)
        r.xadd(cfg.STREAM_ISLENMIS, {"veri": json.dumps(s["veri"]), "sonuc": json.dumps(s)})
    yol = tmp_path / "ucus.csv"
    assert disa_aktar(r, yol) == 1200
    assert tekrar_oynat(r, yol, hiz_carpani=0) == 1200
    seqler = [json.loads(v["veri"])["seq"] for _, v in r.xrange(cfg.STREAM_TELEMETRI)]
    assert seqler == list(range(1, 1201))
