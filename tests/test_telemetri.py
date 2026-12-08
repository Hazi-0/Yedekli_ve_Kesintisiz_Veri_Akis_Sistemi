import math

import pytest

from iha import telemetri as tm

ORNEK = {"ts": 1.0, "seq": 1, "hiz": 200, "irtifa": 3000, "batarya": 80, "x": 39.5, "y": 32.5}


def test_dogrula_normalize_eder():
    v = tm.dogrula({**ORNEK, "seq": "7", "hiz": "201.5"})
    assert v["seq"] == 7 and v["hiz"] == 201.5
    assert v["anomali"] is False and v["anomali_nedeni"] == ""


@pytest.mark.parametrize(
    "bozuk",
    [
        None,
        [],
        {k: v for k, v in ORNEK.items() if k != "hiz"},
        {**ORNEK, "irtifa": "abc"},
        {**ORNEK, "batarya": math.nan},
        {**ORNEK, "seq": "1.5x"},
    ],
)
def test_dogrula_hatali(bozuk):
    with pytest.raises(tm.TelemetriHatasi):
        tm.dogrula(bozuk)


def test_kodla_coz_tur():
    assert tm.coz(tm.kodla(ORNEK))["seq"] == 1
    with pytest.raises(tm.TelemetriHatasi):
        tm.coz("{bozuk")


def test_mesafe():
    assert tm.mesafe_km(39.0, 32.0, 39.0, 32.0) == 0
    # 1 derece enlem ~111 km
    assert 110 < tm.mesafe_km(39.0, 32.0, 40.0, 32.0) < 112
