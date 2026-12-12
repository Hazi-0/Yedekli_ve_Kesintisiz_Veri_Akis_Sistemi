import json
import random

import pytest

from iha import config as cfg
from iha.bolge import bolgeleri_coz
from iha.kayit import CsvKaydedici
from iha.rapor import csvden_oku, grupla, html_rapor, main, ozetle, redisten_oku
from iha.simulator import baslangic_durumu, telemetri_uret


def sonuc(seq, iha="IHA-1", x=39.0, y=32.0, bulgular=(), **kw):
    v = {"iha_id": iha, "ts": 1000.0 + seq, "seq": seq, "hiz": 180.0, "irtifa": 3000.0, "batarya": 90.0 - seq * 0.1}
    v.update(x=x, y=y, **kw)
    bul = [{"kod": k, "seviye": s, "mesaj": f"{k} mesajı <b>"} for k, s in bulgular]
    seviye = "KRITIK" if any(s == "KRITIK" for _, s in bulgular) else ("UYARI" if bulgular else "NORMAL")
    return {"veri": v, "iha_id": iha, "bulgular": bul, "seviye": seviye}


def yaz(r, sonuclar):
    for s in sonuclar:
        r.xadd(cfg.STREAM_ISLENMIS, {"veri": json.dumps(s["veri"]), "sonuc": json.dumps(s)})


def test_ozet_mesafe_kayip_ve_bulgular(r):
    # 0.001° kuzeye / sn ≈ 111 m/s = 400 km/sa: makul sınır (1.5×280) içinde.
    s = [sonuc(i, x=39.0 + 0.001 * i) for i in range(1, 11)]
    s[4] = sonuc(5, x=39.005, bulgular=[("YASAK_BOLGE", "KRITIK")])
    s[6] = sonuc(7, x=45.0, bulgular=[("KONUM_SICRAMA", "UYARI")])  # sıçrama: mesafeye katılmaz
    del s[2]  # seq 3 kayıp
    yaz(r, s + [sonuc(1, iha="IHA-2"), {"veri": {"bozuk": 1}}])
    gruplar = grupla(redisten_oku(r))
    assert list(gruplar) == ["IHA-1", "IHA-2"]
    o = ozetle(gruplar["IHA-1"])
    assert o.paket == 9 and o.kayip_paket == 1 and o.sure_s == 9
    assert o.anomalili_paket == 2 and o.kritik_paket == 1
    assert o.bulgu_kodlari == {"YASAK_BOLGE": 1, "KONUM_SICRAMA": 1}
    # 1→2, 4→5, 5→6, 8→9, 9→10 geçerli (her biri ~0.111 km); 2→4 de geçerli (0.222 km / 2 sn)
    assert o.mesafe_km == pytest.approx(0.111 * 5 + 0.222, rel=0.02)
    assert o.batarya_ilk == pytest.approx(89.9) and o.batarya_son == pytest.approx(89.0)


def test_html_kaçışlı_ve_bolgeli(r):
    yaz(r, [sonuc(1, iha="<script>x</script>"), sonuc(2, iha="<script>x</script>", bulgular=[("HIZ", "UYARI")])])
    bolgeler = bolgeleri_coz([{"ad": "<img>", "tur": "yasak", "poligon": [[39, 32], [39, 32.1], [39.1, 32.1]]}])
    sayfa = html_rapor(grupla(redisten_oku(r)), bolgeler, "test")
    assert "<script>x" not in sayfa and "&lt;script&gt;x&lt;/script&gt;" in sayfa
    assert "<img>" not in sayfa and "&lt;img&gt;" in sayfa
    assert "HIZ mesajı &lt;b&gt;" in sayfa and "<polygon" in sayfa and "<polyline" in sayfa
    assert "http" not in sayfa.replace("http-equiv", "")  # dış kaynak yok


def test_bos_rapor():
    assert "Raporlanacak kayıt bulunamadı" in html_rapor({}, [], "boş")


def test_csv_ve_komut_satiri(tmp_path, r, monkeypatch, capsys):
    rng = random.Random(5)
    st = baslangic_durumu(rng, t0=0.0)
    yol = tmp_path / "ucus.csv"
    k = CsvKaydedici(yol)
    for seq in range(1, 121):
        p = telemetri_uret(st, 1.0, seq, rng, anomali_periyodu=30, t=float(seq))
        k.yaz({"veri": p, "seviye": "UYARI" if p["anomali"] else "NORMAL", "bulgular": []})
    k.kapat()
    kayitlar = csvden_oku(yol)
    assert len(kayitlar) == 120
    main(["--csv", str(yol), "--json"])
    ozet = json.loads(capsys.readouterr().out)
    assert ozet[0]["paket"] == 120 and ozet[0]["sure_s"] == 119
    cikti = tmp_path / "r.html"
    main(["--csv", str(yol), "--cikti", str(cikti), "--iha", "IHA-1"])
    sayfa = cikti.read_text(encoding="utf-8")
    assert "<h2>IHA-1</h2>" in sayfa and sayfa.count("<svg") == 4
    main(["--csv", str(yol), "--cikti", str(cikti), "--iha", "YOK"])
    assert "Raporlanacak kayıt bulunamadı" in cikti.read_text(encoding="utf-8")


def test_buyuk_ucus_seyreltilir(r):
    yaz(r, [sonuc(i, x=39.0 + 0.0005 * i) for i in range(1, 6001)])
    sayfa = html_rapor(grupla(redisten_oku(r)), [], "test")
    rota = sayfa[sayfa.index("<polyline") :]
    rota = rota[: rota.index("/>")]
    assert rota.count(",") <= 2100
