"""Tüm bileşenlerin paylaştığı yapılandırma.

Değerler ortam değişkenlerinden okunur, böylece aynı kod yerelde, Docker'da
ve CI'da değişiklik yapmadan çalışır. Örnek: ``IHA_REDIS_HOST=redis``.
"""

from __future__ import annotations

import os
import zlib
from dataclasses import dataclass, field
from typing import Any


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
ANAHTAR_SESSIZ = "iha:sessiz"  # şu an veri gelmeyen İHA'lar (set)
ANAHTAR_KONUM = "iha:konum"  # İHA'ların son konumu (GEO), yakınlık tespiti için
ANAHTAR_KONUM_BILGI = "iha:konum_bilgi"  # İHA -> {"irtifa", "ts"} (hash)
ONEK_YAKINLIK = "iha:yakinlik:"  # aynı çift için tekrar bildirmeyi önleyen anahtarlar
ANAHTAR_YAKIN_CIFTLER = "iha:yakin_ciftler"  # şu an yakın çiftler (zset "a|b" -> son görülme, unix sn)
ANAHTAR_LIDER_BILGI = "iha:lider_bilgi"
# Eski sürümlerin yazdığı shard sayısı (yalnızca ilk geçişte okunur).
ANAHTAR_SHARD_SAYISI = "iha:shard_sayisi"
# Kümenin bölümleme düzeni (hash): nesil, sayi, durum (TAMAM | GECIS),
# onceki_nesil, onceki_sayi, zaman. Üretici ve sunucular buradan okur.
ANAHTAR_BOLUMLEME = "iha:bolumleme"
# Geçiş sırasında boşaltılmış eski shard'lar (set): iha:bolumleme:bosalan:<eski nesil>
ONEK_BOSALAN = "iha:bolumleme:bosalan:"
TAMAM = "TAMAM"
GECIS = "GECIS"


# --- Bölümleme (sharding) ---------------------------------------------------
# İHA'lar ``crc32(iha_id) % N`` ile N shard'a bölünür. Her shard'ın kendi
# telemetri stream'i ve kendi lider kilidi vardır; böylece farklı İHA'ların
# verisi farklı sunucularda paralel işlenir. N=1 iken anahtar adları eskisiyle
# aynıdır (geriye dönük uyumlu).
def shard_no(iha_id: str, shard_sayisi: int) -> int:
    if shard_sayisi <= 1:
        return 0
    return zlib.crc32(iha_id.encode("utf-8")) % shard_sayisi


@dataclass(frozen=True)
class ShardAnahtarlari:
    no: int
    stream: str
    lider: str
    donem: str
    bilgi: str


def shard_anahtarlari(no: int, shard_sayisi: int, nesil: int = 0) -> ShardAnahtarlari:
    """Shard anahtar adları.

    Nesil 0 (hiç yeniden bölümleme yapılmamış küme) önceki sürümlerle aynı
    adları kullanır. Her yeniden bölümleme nesli bir artırır ve yeni düzen
    ``iha:telemetri:n<nesil>:<k>`` gibi ayrı anahtarlara yazılır; böylece eski
    düzenin stream'leri karışmadan boşaltılabilir.
    """
    if nesil > 0:
        ek = f":n{nesil}:{no}"
    elif shard_sayisi <= 1:
        ek = ""
    else:
        ek = f":{no}"
    return ShardAnahtarlari(
        no,
        STREAM_TELEMETRI + ek,
        ANAHTAR_LIDER + ek,
        ANAHTAR_LIDER_DONEMI + ek,
        ANAHTAR_LIDER_BILGI + ek,
    )


def telemetri_stream(iha_id: str, shard_sayisi: int, nesil: int = 0) -> str:
    return shard_anahtarlari(shard_no(iha_id, shard_sayisi), shard_sayisi, nesil).stream


@dataclass(frozen=True)
class Duzen:
    """Kümenin bölümleme düzeni."""

    nesil: int = 0
    sayi: int = 1
    durum: str = TAMAM
    onceki_nesil: int = 0
    onceki_sayi: int = 1

    @property
    def gecis(self) -> bool:
        return self.durum == GECIS


def _tamsayi(deger: Any, varsayilan: int) -> int:
    try:
        return int(deger)
    except (TypeError, ValueError):
        return varsayilan


def duzen_oku(r: Any, varsayilan_sayi: int = 1) -> Duzen:
    """Kümenin düzenini okur. Kayıt yoksa eski ``iha:shard_sayisi`` veya varsayılan."""
    h = r.hgetall(ANAHTAR_BOLUMLEME) or {}
    if not h or "sayi" not in h:
        eski = _tamsayi(r.get(ANAHTAR_SHARD_SAYISI), 0)
        return Duzen(sayi=max(1, eski or varsayilan_sayi))
    sayi = max(1, _tamsayi(h.get("sayi"), varsayilan_sayi))
    return Duzen(
        nesil=_tamsayi(h.get("nesil"), 0),
        sayi=sayi,
        durum=h.get("durum") or TAMAM,
        onceki_nesil=_tamsayi(h.get("onceki_nesil"), 0),
        onceki_sayi=max(1, _tamsayi(h.get("onceki_sayi"), sayi)),
    )


def duzen_kaydet_yoksa(r: Any, duzen: Duzen) -> None:
    """Küme düzeni hiç yazılmamışsa yazar (ilk sunucu)."""
    for alan, deger in (("nesil", duzen.nesil), ("sayi", duzen.sayi), ("durum", duzen.durum)):
        r.hsetnx(ANAHTAR_BOLUMLEME, alan, deger)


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
    # İşlenmiş sonuç akışının (iha:islenmis) yaklaşık uzunluk sınırı.
    stream_maxlen: int = field(default_factory=lambda: _env_int("IHA_STREAM_MAXLEN", 10000))
    # Ham telemetri akışları için acil durum üst sınırı. Normalde akış, sunucular
    # işleyip onayladıkça kırpılır (XTRIM MINID); bu sınır yalnızca hiç sunucu
    # çalışmazken Redis belleğini korur. Aşılırsa en eski işlenmemiş paketler düşer.
    telemetri_ust_sinir: int = field(default_factory=lambda: _env_int("IHA_TELEMETRI_UST_SINIR", 1_000_000))
    # Bölümlemede iki yük dengeleme adımı arasındaki en kısa süre.
    dengeleme_s: float = field(default_factory=lambda: _env_float("IHA_DENGELEME_S", 3.0))
    # Üreticiler küme düzenini bu aralıkla yeniden okur.
    duzen_yenile_s: float = field(default_factory=lambda: _env_float("IHA_DUZEN_YENILE_S", 1.0))
    # Yeniden bölümlemede eski düzenin shard'ı, ancak geçişi gördükten bu kadar
    # sonra boş sayılabilir (gecikmeli üreticiler için; duzen_yenile_s'in 2 katından büyük olmalı).
    bolumleme_bekle_s: float = field(default_factory=lambda: _env_float("IHA_BOLUMLEME_BEKLE_S", 3.0))


@dataclass
class Ayarlar:
    redis: RedisAyarlari = field(default_factory=RedisAyarlari)
    failover: FailoverAyarlari = field(default_factory=FailoverAyarlari)
    publish_periyodu_s: float = field(default_factory=lambda: _env_float("IHA_PUBLISH_PERIOD_S", 1.0))
    anomali_periyodu: int = field(default_factory=lambda: _env_int("IHA_ANOMALI_PERIYODU", 30))
    saglik_portu: int = field(default_factory=lambda: _env_int("IHA_SAGLIK_PORTU", 0))
    log_seviyesi: str = field(default_factory=lambda: _env_str("IHA_LOG", "INFO"))
    # İHA'ların kaç bölüme ayrılacağı. Üreticiler ve sunucular aynı değeri kullanmalı.
    shard_sayisi: int = field(default_factory=lambda: max(1, _env_int("IHA_SHARD_SAYISI", 1)))
    # Coğrafi sınırların (yasak/izinli bölgeler) JSON dosyası; boşsa geofence kapalı.
    # Bir İHA'dan bu kadar saniye paket gelmezse IHA_SESSIZ olayı (0 = kapalı).
    iha_sessiz_s: float = field(default_factory=lambda: _env_float("IHA_SESSIZ_S", 5.0))
    # İki İHA yatayda bu kadar metreden ve dikeyde yakinlik_irtifa_m'den yakınsa YAKINLIK olayı (0 = kapalı).
    yakinlik_m: float = field(default_factory=lambda: _env_float("IHA_YAKINLIK_M", 300.0))
    yakinlik_irtifa_m: float = field(default_factory=lambda: _env_float("IHA_YAKINLIK_IRTIFA_M", 100.0))
    bolge_dosyasi: str = field(default_factory=lambda: _env_str("IHA_BOLGE_DOSYASI", ""))
    # Yasak bölgelere bu kadar metre yaklaşınca uyarı (bölgede "tampon_m" yoksa); 0 kapatır.
    bolge_tampon_m: float = field(default_factory=lambda: _env_float("IHA_BOLGE_TAMPON_M", 500.0))
