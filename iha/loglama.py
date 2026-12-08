"""Ortak loglama kurulumu (düz metin veya JSON)."""

from __future__ import annotations

import json
import logging
import os
import sys
import time


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        veri = {
            "zaman": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created)),
            "seviye": record.levelname,
            "bilesen": record.name,
            "mesaj": record.getMessage(),
        }
        if record.exc_info:
            veri["hata"] = self.formatException(record.exc_info)
        return json.dumps(veri, ensure_ascii=False)


def loglama_kur(seviye: str = "INFO", ad: str = "iha") -> logging.Logger:
    kok = logging.getLogger()
    if not kok.handlers:
        h = logging.StreamHandler(sys.stdout)
        if os.environ.get("IHA_LOG_JSON") == "1":
            h.setFormatter(_JsonFormatter())
        else:
            h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S"))
        kok.addHandler(h)
    kok.setLevel(getattr(logging, seviye.upper(), logging.INFO))
    return logging.getLogger(ad)
