"""Redis bağlantı yardımcıları: tek seferlik bağlantı, geri çekilmeli bekleme, Sentinel."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from .config import RedisAyarlari

log = logging.getLogger(__name__)


def redis_olustur(ayar: RedisAyarlari | None = None) -> Any:
    """Ayarlara göre bir Redis istemcisi oluşturur (bağlantıyı test etmez).

    ``IHA_REDIS_SENTINEL`` tanımlıysa Sentinel üzerinden ana düğüm bulunur;
    böylece Redis'in kendisi çökse bile Sentinel yeni ana düğüme yönlendirir.
    """
    import redis
    from redis.backoff import ExponentialBackoff
    from redis.retry import Retry

    ayar = ayar or RedisAyarlari()
    ortak: dict[str, Any] = dict(
        # Kısa, sınırlı yeniden deneme: kalıcı hatalarda (yanlış parola, ACL)
        # redis-py'nin uzun varsayılan denemeleri yerine hemen hata dönülür;
        # yeniden bağlanmayı bileşenlerin kendi döngüleri yönetir.
        retry=Retry(ExponentialBackoff(cap=0.5, base=0.05), 2),
        db=ayar.db,
        username=ayar.username,
        password=ayar.password,
        decode_responses=True,
        socket_connect_timeout=ayar.connect_timeout_s,
        socket_timeout=ayar.socket_timeout_s,
        health_check_interval=10,
    )
    if ayar.tls:
        import ssl

        ortak.update(
            ssl=True,
            ssl_ca_certs=ayar.tls_ca,
            ssl_certfile=ayar.tls_sertifika,
            ssl_keyfile=ayar.tls_anahtar,
            ssl_cert_reqs=ssl.CERT_REQUIRED if ayar.tls_dogrulama else ssl.CERT_NONE,
            ssl_check_hostname=ayar.tls_dogrulama,
        )
    if ayar.sentinel:
        from redis.sentinel import Sentinel

        dugumler = []
        for parca in ayar.sentinel.split(","):
            host, _, port = parca.strip().partition(":")
            dugumler.append((host, int(port or 26379)))
        sentinel = Sentinel(dugumler, socket_timeout=ayar.socket_timeout_s)
        return sentinel.master_for(ayar.sentinel_master, **ortak)
    return redis.Redis(host=ayar.host, port=ayar.port, **ortak)


def redis_baglan(ayar: RedisAyarlari | None = None, fabrika: Callable[[], Any] | None = None) -> Any | None:
    """Bağlanıp PING atar; başarısızsa ``None`` döner."""
    try:
        r = fabrika() if fabrika else redis_olustur(ayar)
        r.ping()
        return r
    except Exception as e:  # noqa: BLE001 - bağlantı hataları çeşitli olabilir
        log.debug("Redis bağlantısı kurulamadı: %s", e)
        return None


def redis_baglan_bekle(
    ayar: RedisAyarlari | None = None,
    durdur: threading.Event | None = None,
    fabrika: Callable[[], Any] | None = None,
    baslangic_s: float = 0.5,
    tavan_s: float = 8.0,
) -> Any | None:
    """Redis erişilebilir olana kadar üstel geri çekilmeyle bekler.

    ``durdur`` olayı set edilirse ``None`` döner.
    """
    bekle = baslangic_s
    ilk = True
    while durdur is None or not durdur.is_set():
        r = redis_baglan(ayar, fabrika)
        if r is not None:
            if not ilk:
                log.info("Redis bağlantısı yeniden kuruldu.")
            return r
        if ilk:
            log.warning("Redis bağlantısı yok, yeniden denenecek...")
            ilk = False
        if durdur is not None:
            if durdur.wait(bekle):
                return None
        else:
            time.sleep(bekle)
        bekle = min(tavan_s, bekle * 2)
    return None
