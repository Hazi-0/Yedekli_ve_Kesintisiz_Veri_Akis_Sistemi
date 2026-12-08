# Yol haritası

## Tamamlananlar (v2.0)

- [x] Ortak `iha/` paketi, ortam değişkeniyle yapılandırma, ortak loglama
- [x] Telemetri şeması ve doğrulama; hız birimi `km/sa` olarak düzeltildi
- [x] Konum kinematiği düzeltildi (önceki hesap gerçek hızın ~3 katı yol veriyordu)
- [x] Çok katmanlı anomali dedektörü (sınır, değişim, konum, batarya, sıra numarası)
- [x] `server.py`: aktif/yedek sunucu, kira tabanlı lider seçimi, heartbeat, dönem numarası
- [x] Redis Streams + tüketici grubu ile kayıpsız işleme, `XAUTOCLAIM` ile devralma
- [x] Simülatörde Redis kesintisine karşı yerel tampon
- [x] Simülatör `STOP` / `DEVAM` komutlarını dinliyor
- [x] Manuel failover (tatbikat) ve düzgün kapanışta anında devir
- [x] Arayüz: gerçek sunucu rolleri, sistem modu, grafikler, olay günlüğü, CSV kaydı, onaylı STOP
- [x] Arayüzde degrade mod: sunucu yokken ham veriyi kendisi doğrular
- [x] `/saglik`, `/metrikler` (Prometheus) uç noktaları
- [x] Terminal izleme aracı, CSV dışa aktarma ve uçuş tekrar oynatma
- [x] Redis Sentinel desteği
- [x] pytest + fakeredis birim testleri, gerçek Redis ile `kill -9` kaos testi
- [x] GitHub Actions CI (Python 3.9 / 3.11 / 3.13, ruff)
- [x] Dockerfile ve Docker Compose (Redis + 2 sunucu + simülatör)

## Sıradakiler

- [ ] Tam olarak bir kez işleme: `iha:son_seq` ile idempotent sonuç yazımı (Lua betiği)
- [ ] Birden fazla İHA: paketlere `iha_id`, sunucu başına bölümleme
- [ ] Harita görünümü (tkintermapview) ve uçuş rotası
- [ ] Grafana panosu ve Prometheus yapılandırma örneği
- [ ] TLS ve ACL ile Redis kimlik doğrulaması
- [ ] İstatistiksel anomali tespiti (kayan pencere z-skoru / EWMA)
- [ ] Web tabanlı arayüz (FastAPI + WebSocket) ile uzaktan izleme
- [ ] Ağ gecikmesi ve paket kaybı enjekte eden kaos aracı
