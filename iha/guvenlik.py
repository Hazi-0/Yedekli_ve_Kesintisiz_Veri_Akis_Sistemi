"""Redis güvenliği: rol başına en az yetkili ACL kullanıcıları ve TLS sertifikaları.

    python -m iha guvenlik --cikti guvenlik/          # ACL + parolalar
    python -m iha guvenlik --cikti guvenlik/ --tls    # + kendinden imzalı CA ve sertifikalar

Üretilenler:

* ``users.acl``: Redis ACL dosyası (parolalar yalnızca SHA-256 özetleriyle).
  ``redis-server --aclfile users.acl`` ile kullanılır. ``default`` kullanıcı kapalıdır.
* ``<rol>.env``: her bileşenin kullanacağı ``IHA_REDIS_USERNAME`` / ``IHA_REDIS_PASSWORD``.
  Bu dosyalar parola içerir; depoya eklenmez (``.gitignore``).
* ``--tls`` ile: ``ca.crt``, ``redis.crt/key`` (sunucu) ve ``istemci.crt/key`` (mTLS).

Roller ve yetkileri:

* ``simulator``: yalnızca telemetri akışına yazar, acil durum kanalını dinler.
* ``sunucu``: ``iha:*`` anahtarlarında okuma/yazma, akış ve işlem komutları;
  yönetim ve tehlikeli komutlar (FLUSHALL, CONFIG, KEYS...) yasak.
* ``izleyici``: arayüz, web ve komut aracı. Durumu okur, kanalları dinler ve
  STOP/DEVAM/DEVRET komutu gönderebilir; telemetri akışına yazamaz.
* ``yonetici``: bakım için tam yetki.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import shutil
import subprocess
from pathlib import Path

from . import config as cfg

KANALLAR_HEPSI = [cfg.KANAL_TELEMETRI, cfg.KANAL_ACIL, cfg.KANAL_ISLENMIS, cfg.KANAL_OLAYLAR, cfg.KANAL_KOMUT]

BAGLANTI = "+ping +hello +auth +client|setname +client|id +select +echo"

ROLLER: dict[str, str] = {
    "simulator": (
        f"~{cfg.STREAM_TELEMETRI} ~{cfg.STREAM_TELEMETRI}:* "
        f"%R~{cfg.ANAHTAR_BOLUMLEME} %R~{cfg.ANAHTAR_SHARD_SAYISI} %R~{cfg.ANAHTAR_SISTEM_DURUMU} "
        f"&{cfg.KANAL_TELEMETRI} &{cfg.KANAL_ACIL} "
        f"{BAGLANTI} +xadd +publish +subscribe +unsubscribe +get +hgetall"
    ),
    "sunucu": (
        "~iha:* " + " ".join(f"&{k}" for k in KANALLAR_HEPSI) + f" {BAGLANTI} "
        "+@read +@write +@stream +@pubsub +@transaction +@keyspace +@string +@hash +@list +@set +@sortedset "
        "-@admin -@dangerous"
    ),
    "izleyici": (
        "%R~iha:* "
        f"%W~{cfg.ANAHTAR_SISTEM_DURUMU} %RW~iha:olay_gecmisi "
        + " ".join(f"&{k}" for k in KANALLAR_HEPSI)
        + f" {BAGLANTI} +@read +@pubsub +set +lpush +ltrim -@admin -@dangerous +xinfo|groups"
    ),
    # Webhook bildirim servisi: yalnızca dinler ve sıklık sınırı anahtarlarını yazar.
    "bildirim": (f"~iha:bildirim:* &{cfg.KANAL_ISLENMIS} &{cfg.KANAL_OLAYLAR} {BAGLANTI} +subscribe +unsubscribe +set"),
    "yonetici": "~* &* +@all",
}


def acl_satiri(rol: str, parola: str) -> str:
    ozet = hashlib.sha256(parola.encode()).hexdigest()
    return f"user {rol} on #{ozet} resetchannels {ROLLER[rol]}"


def acl_dosyasi(parolalar: dict[str, str]) -> str:
    satirlar = ["user default off nopass resetchannels -@all"]
    satirlar += [acl_satiri(rol, parolalar[rol]) for rol in ROLLER]
    return "\n".join(satirlar) + "\n"


def env_metni(rol: str, parola: str, tls: bool) -> str:
    satirlar = [f"IHA_REDIS_USERNAME={rol}", f"IHA_REDIS_PASSWORD={parola}"]
    if tls:
        satirlar += [
            "IHA_REDIS_TLS=1",
            "IHA_REDIS_TLS_CA=/guvenlik/ca.crt",
            "IHA_REDIS_TLS_CERT=/guvenlik/istemci.crt",
            "IHA_REDIS_TLS_KEY=/guvenlik/istemci.key",
        ]
    return "\n".join(satirlar) + "\n"


def _openssl(*arg: str) -> None:
    subprocess.run(["openssl", *arg], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def tls_uret(klasor: Path, gun: int = 365, alt_adlar: tuple[str, ...] = ("localhost", "redis")) -> None:
    """Kendinden imzalı bir CA ve bu CA'nın imzaladığı sunucu/istemci sertifikaları üretir."""
    if shutil.which("openssl") is None:
        raise RuntimeError("openssl bulunamadı")
    ca_key, ca_crt = klasor / "ca.key", klasor / "ca.crt"
    _openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(ca_key),
        "-out",
        str(ca_crt),
        "-days",
        str(gun),
        "-subj",
        "/CN=IHA Yerel CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-addext",
        "subjectKeyIdentifier=hash",
    )
    san = ",".join([f"DNS:{a}" for a in alt_adlar] + ["IP:127.0.0.1"])
    for ad, cn in (("redis", "redis"), ("istemci", "iha-istemci")):
        key, csr, crt, ext = (klasor / f"{ad}.{u}" for u in ("key", "csr", "crt", "ext"))
        _openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={cn}")
        # Python 3.13+ katı X.509 doğrulaması için gereken uzantılar
        ortak = (
            "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
        )
        if ad == "redis":
            ext.write_text(ortak + f"extendedKeyUsage=serverAuth\nsubjectAltName={san}\n")
        else:
            ext.write_text(ortak + "extendedKeyUsage=clientAuth\n")
        _openssl(
            "x509",
            "-req",
            "-in",
            str(csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(crt),
            "-days",
            str(gun),
            "-extfile",
            str(ext),
        )
        csr.unlink()
        ext.unlink()
    for f in klasor.glob("*.key"):
        os.chmod(f, 0o600)


def uret(klasor: str | Path, tls: bool = False, docker: bool = False) -> dict[str, str]:
    klasor = Path(klasor)
    klasor.mkdir(parents=True, exist_ok=True)
    parolalar = {rol: secrets.token_urlsafe(24) for rol in ROLLER}
    (klasor / "users.acl").write_text(acl_dosyasi(parolalar))
    for rol, parola in parolalar.items():
        yol = klasor / f"{rol}.env"
        yol.write_text(env_metni(rol, parola, tls))
        os.chmod(yol, 0o600)
    if tls:
        tls_uret(klasor)
    if docker:
        # Konteynerlerdeki farklı kullanıcılar (redis, iha) okuyabilsin.
        # Klasörü yalnızca bu makinede tutun; paylaşmayın.
        for f in klasor.iterdir():
            os.chmod(f, 0o644)
    return parolalar


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Redis ACL kullanıcıları ve TLS sertifikaları üret")
    p.add_argument("--cikti", default="guvenlik", help="Dosyaların yazılacağı klasör")
    p.add_argument("--tls", action="store_true", help="Kendinden imzalı CA ve sertifikaları da üret")
    p.add_argument("--docker", action="store_true", help="docker-compose.guvenli.yml için dosya izinlerini ayarla")
    a = p.parse_args(argv)
    uret(a.cikti, a.tls, a.docker)
    print(f"Üretildi: {a.cikti}/users.acl ve rol başına .env dosyaları" + (" + TLS sertifikaları" if a.tls else ""))
    print("Redis:  redis-server --aclfile users.acl" + (" --tls-port 6379 --port 0 ..." if a.tls else ""))
    print("Bileşen: set -a; . guvenlik/sunucu.env; set +a; python -m iha sunucu --id sunucu-1")


if __name__ == "__main__":
    main()
