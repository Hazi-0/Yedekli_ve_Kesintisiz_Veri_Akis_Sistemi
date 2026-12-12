"""Bağımlılıksız, Prometheus metin biçiminde basit metrik yardımcıları."""

from __future__ import annotations

import bisect
import threading

# Uçtan uca gecikme için kova sınırları (saniye)
GECIKME_KOVALARI = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)


class Histogram:
    """Prometheus histogramı (kümülatif kovalar, toplam ve sayı)."""

    def __init__(self, sinirlar: tuple[float, ...] = GECIKME_KOVALARI) -> None:
        self.sinirlar = tuple(sorted(sinirlar))
        self._kova = [0] * (len(self.sinirlar) + 1)  # son eleman: +Inf
        self.toplam = 0.0
        self.sayi = 0
        self._kilit = threading.Lock()

    def gozlem(self, deger: float) -> None:
        with self._kilit:
            self._kova[bisect.bisect_left(self.sinirlar, deger)] += 1
            self.toplam += deger
            self.sayi += 1

    def yuzdelik(self, oran: float) -> float | None:
        """Kova sınırlarından yaklaşık yüzdelik (ör. 0.95). Gözlem yoksa None."""
        with self._kilit:
            if self.sayi == 0:
                return None
            hedef = oran * self.sayi
            birikim = 0
            for i, adet in enumerate(self._kova):
                birikim += adet
                if birikim >= hedef:
                    return self.sinirlar[i] if i < len(self.sinirlar) else float("inf")
        return float("inf")

    def satirlar(self, ad: str, etiket: str, aciklama: str = "") -> list[str]:
        with self._kilit:
            out = []
            if aciklama:
                out.append(f"# HELP {ad} {aciklama}")
            out.append(f"# TYPE {ad} histogram")
            birikim = 0
            for sinir, adet in zip(self.sinirlar, self._kova, strict=False):
                birikim += adet
                out.append(f'{ad}_bucket{{{etiket},le="{sinir:g}"}} {birikim}')
            birikim += self._kova[-1]
            out.append(f'{ad}_bucket{{{etiket},le="+Inf"}} {birikim}')
            out.append(f"{ad}_sum{{{etiket}}} {self.toplam:.6f}")
            out.append(f"{ad}_count{{{etiket}}} {self.sayi}")
            return out
