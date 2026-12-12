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

## Tamamlananlar (v2.1)

- [x] Tam olarak bir kez işleme: sonuç + onay tek `MULTI/EXEC` içinde
- [x] Fencing: eski liderin yazması `WATCH iha:lider` ile engelleniyor
- [x] Birden fazla İHA: `iha_id`, İHA başına dedektör ve sıra takibi, arayüzde İHA seçimi
- [x] İstatistiksel anomali tespiti (EWMA z-skoru)
- [x] Üreticinin tekrar gönderdiği paketlerin ayıklanması (`iha_id`, `oturum`, `seq` kümesi)
- [x] Ağ kaos aracı ve kaos altında tam-bir-kez testi
- [x] Prometheus + Grafana panosu ve uyarı kuralları
- [x] Arayüzde rota görünümü
- [x] Web arayüzü: SSE ile canlı izleme, anahtarla korunan komutlar

## Tamamlananlar (v2.2)

- [x] Redis ACL: rol başına en az yetkili kullanıcılar, `default` kapalı
- [x] TLS ve karşılıklı sertifika doğrulama, sertifika üretici
- [x] Web arayüzünde harita altlığı (gömülü Leaflet + OSM, çevrimdışı çizime geri dönüş)
- [x] Yatay ölçekleme: İHA'ların shard'lara bölünmesi, shard başına lider, otomatik yük dengeleme

## Tamamlananlar (v2.3)

- [x] Shard sayısını çalışırken değiştirme (`iha bolumle`): kayıpsız, tekrarsız, İHA başına sıra korunarak

## Tamamlananlar (v2.4)

- [x] Tip denetimi (mypy) CI'da
- [x] Uçtan uca gecikme: sonuçta `gecikme_s`, Prometheus histogramı, Grafana paneli, `YuksekGecikme` uyarısı
- [x] Yük testi aracı (`iha yuk`) ve ölçüm raporu
- [x] Aşırı yükte veri kaybı düzeltildi: ham telemetri yalnızca onaylanan kısım kadar kırpılıyor
- [x] Grafana: shard dağılımı ve bölümleme durumu panelleri

## Tamamlananlar (v2.6)

- [x] Coğrafi sınır (geofence): yasak bölge ve izinli uçuş alanı, web haritasında bölgeler
- [x] Webhook bildirimleri (Slack / Discord / Teams)
- [x] Docker imajının GHCR'a çok mimarili yayımlanması

## Tamamlananlar (v2.7)

- [x] Yasak bölgeye yaklaşma (tampon) uyarısı
- [x] Bulgu koduna göre Prometheus sayacı, yasak bölge uyarı kuralı ve Grafana paneli
- [x] Masaüstü rota görünümünde coğrafi bölgeler
- [x] Eve dönüş menzili tahmini ve uyarısı
- [x] İHA bağlantı kopması (telemetri kesilmesi) tespiti
- [x] İHA'lar arası yakınlaşma (çarpışma riski) uyarısı, shard'lar arası
- [x] Uçuş sonrası HTML rapor (`iha rapor`)

## Sıradakiler

- [ ] Masaüstü arayüzde harita altlığı: `tkintermapview` denendi, karo yükleyici iş parçacıkları customtkinter ile birlikte çökmeye (segfault) yol açtığı için eklenmedi; harita web arayüzünde
