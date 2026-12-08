"""Tüm bileşenlerin paylaştığı yapılandırma.

Değerler ortam değişkenlerinden okunur, böylece aynı kod yerelde, Docker'da
ve CI'da değişiklik yapmadan çalışır. Örnek: ``IHA_REDIS_HOST=redis``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_str(ad: str, varsayilan: str) -> str:
    return os.environ.get(ad, varsayilan)


def _env_int(ad: str, varsayilan: int) -> int:
    try:
        return int(os.environ.get(ad, varsayilan))
    except ValueError:
        return varsayilan


def _env_float(ad: str, varsayilan: float) -> float:
    try:
        return float(os.environ.get(ad, varsayilan))
    except ValueError:
        return varsayilan


# --- Kanal / anahtar adları -------------------------------------------------
# Geriye dönük uyumluluk: eski arayüz ve araçlar bu Pub/Sub kanalını dinler.
KANAL_TELEMETRI = "ihasinyal"
KANAL_ACIL = "acil_durum"
# Lider sunucunun doğruladığı ve anomali sonucu eklediği veri.
KANAL_ISLENMIS = "ihasinyal_islenmis"
# Failover, lider değişimi, STOP gibi sistem olayları.
KANAL_OLAYLAR = "iha_olaylar"
# Sunuculara yönelik komutlar (ör. DEVRET).
KANAL_KOMUT = "iha_komut"

# Kalıcı (kayıpsız) telemetri akışı: Redis Stream.
STREAM_TELEMETRI = "iha:telemetri"
STREAM_ISLENMIS = "iha:islenmis"
TUKETICI_GRUBU = "isleyiciler"

ANAHTAR_LIDER = "iha:lider"
ANAHTAR_LIDER_DONEMI = "iha:lider_donemi"
ANAHTAR_SON_SEQ = "iha:son_seq"
ANAHTAR_SON_SEQ_IHA = "iha:son_seq_iha"  # hash: iha_id -> son işlenen seq
ONEK_ISLENEN = "iha:islenen:"  # sorted set: <iha_id>:<oturum> -> işlenmiş seq'ler (tekrar ayıklama)
ANAHTAR_SUNUCU_ONEK = "iha:sunucu:"
ANAHTAR_SUNUCU_KUMESI = "iha:sunucular"
ANAHTAR_SISTEM_DURUMU = "iha:sistem_durumu"  # "CALISIYOR" | "DURDURULDU"


@dataclass
class RedisAyarlari:
    host: str = field(default_factory=lambda: _env_str("IHA_REDIS_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("IHA_REDIS_PORT", 6379))
    db: int = field(default_factory=lambda: _env_int("IHA_REDIS_DB", 0))
    password: str | None = field(default_factory=lambda: os.environ.get("IHA_REDIS_PASSWORD") or None)
    # Redis 6+ ACL kullanıcısı (bkz. python -m iha guvenlik). Boşsa "default" kullanıcı.
    username: str | None = field(default_factory=lambda: os.environ.get("IHA_REDIS_USERNAME") or None)
    # TLS: IHA_REDIS_TLS=1. CA verilirse sunucu sertifikası doğrulanır;
    # istemci sertifikası/anahtarı karşılıklı TLS (mTLS) için.
    tls: bool = field(default_factory=lambda: _env_str("IHA_REDIS_TLS", "0").lower() in ("1", "true", "evet"))
    tls_ca: str | None = field(default_factory=lambda: os.environ.get("IHA_REDIS_TLS_CA") or None)
    tls_sertifika: str | None = field(default_factory=lambda: os.environ.get("IHA_REDIS_TLS_CERT") or None)
    tls_anahtar: str | None = field(default_factory=lambda: os.environ.get("IHA_REDIS_TLS_KEY") or None)
    # Yalnızca test için: sertifika doğrulamasını kapatır (önerilmez).
    tls_dogrulama: bool = field(
        default_factory=lambda: _env_str("IHA_REDIS_TLS_DOGRULA", "1").lower() not in ("0", "false", "hayir")
    )
    connect_timeout_s: float = field(default_factory=lambda: _env_float("IHA_REDIS_CONNECT_TIMEOUT", 2.0))
    socket_timeout_s: float = field(default_factory=lambda: _env_float("IHA_REDIS_SOCKET_TIMEOUT", 5.0))
    # Redis'in kendisi de yedekli olsun istenirse: "host1:26379,host2:26379"
    sentinel: str = field(default_factory=lambda: _env_str("IHA_REDIS_SENTINEL", ""))
    sentinel_master: str = field(default_factory=lambda: _env_str("IHA_REDIS_SENTINEL_MASTER", "mymaster"))


@dataclass
class FailoverAyarlari:
    # Lider kilidinin süresi. Lider bu süre içinde yenilemezse yedek devralır.
    lider_kira_ms: int = field(default_factory=lambda: _env_int("IHA_LIDER_KIRA_MS", 3000))
    # Kira yenileme / heartbeat aralığı (kira süresinin üçte biri civarı olmalı).
    heartbeat_s: float = field(default_factory=lambda: _env_float("IHA_HEARTBEAT_S", 1.0))
    # Heartbeat anahtarının ömrü; bu süre geçerse sunucu "çevrimdışı" sayılır.
    heartbeat_ttl_s: int = field(default_factory=lambda: _env_int("IHA_HEARTBEAT_TTL_S", 4))
    # Ölen tüketicinin onaylanmamış mesajları bu kadar boşta kaldıysa devralınır.
    sahiplen_min_bosta_ms: int = field(default_factory=lambda: _env_int("IHA_SAHIPLEN_MS", 2000))
    stream_maxlen: int = field(default_factory=lambda: _env_int("IHA_STREAM_MAXLEN", 10000))


@dataclass
class Ayarlar:
    redis: RedisAyarlari = field(default_factory=RedisAyarlari)
    failover: FailoverAyarlari = field(default_factory=FailoverAyarlari)
    publish_periyodu_s: float = field(default_factory=lambda: _env_float("IHA_PUBLISH_PERIOD_S", 1.0))
    anomali_periyodu: int = field(default_factory=lambda: _env_int("IHA_ANOMALI_PERIYODU", 30))
    saglik_portu: int = field(default_factory=lambda: _env_int("IHA_SAGLIK_PORTU", 0))
    log_seviyesi: str = field(default_factory=lambda: _env_str("IHA_LOG", "INFO"))
