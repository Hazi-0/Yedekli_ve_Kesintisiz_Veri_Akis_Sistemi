import asyncio
import time

from iha.kaos import KaosAyarlari, KaosVekili


async def _yankı_sunucusu():
    async def isle(r, w):
        while data := await r.read(1024):
            w.write(data)
            await w.drain()
        w.close()

    s = await asyncio.start_server(isle, "127.0.0.1", 0)
    return s, s.sockets[0].getsockname()[1]


def calistir(coro):
    return asyncio.run(coro)


def test_gecikme_ve_aktarim():
    async def senaryo():
        s, port = await _yankı_sunucusu()
        v = KaosVekili(KaosAyarlari(hedef_port=port, dinle_port=0, gecikme_ms=50))
        await v.baslat()
        r, w = await asyncio.open_connection("127.0.0.1", v.port)
        t0 = time.monotonic()
        w.write(b"merhaba")
        await w.drain()
        assert await r.readexactly(7) == b"merhaba"
        sure = time.monotonic() - t0
        w.close()
        await v.durdur()
        s.close()
        return sure, v.istatistik

    sure, ist = calistir(senaryo())
    assert sure >= 0.09  # gidiş + dönüş, her biri 50 ms
    assert ist.baglanti == 1 and ist.aktarilan_bayt == 14


def test_bolunme_baglantilari_koparir_ve_yenilerini_reddeder():
    async def senaryo():
        s, port = await _yankı_sunucusu()
        v = KaosVekili(KaosAyarlari(hedef_port=port, dinle_port=0))
        await v.baslat()
        r, w = await asyncio.open_connection("127.0.0.1", v.port)
        w.write(b"a")
        await w.drain()
        assert await r.readexactly(1) == b"a"
        v.bolunme_ayarla(True)
        assert await r.read(10) == b""  # koparıldı
        r2, w2 = await asyncio.open_connection("127.0.0.1", v.port)
        assert await r2.read(10) == b""  # reddedildi
        v.bolunme_ayarla(False)
        r3, w3 = await asyncio.open_connection("127.0.0.1", v.port)
        w3.write(b"b")
        await w3.drain()
        assert await r3.readexactly(1) == b"b"
        w3.close()
        await v.durdur()
        s.close()
        return v.istatistik

    ist = calistir(senaryo())
    assert ist.koparilan >= 1 and ist.reddedilen == 1 and ist.bolunme_sayisi == 1
