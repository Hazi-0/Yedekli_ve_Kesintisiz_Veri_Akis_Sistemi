# Değişiklik günlüğü

Sürüm numaraları [anlamsal sürümlemeye](https://semver.org/lang/tr/) uyar.

## Yayımlanmadı

- **İHA yakınlaşma uyarısı:** Redis GEO ile shard'lar arası çarpışma riski tespiti (`IHA_YAKINLIK_M`, `IHA_YAKINLIK_IRTIFA_M`), `YAKINLIK` olayı, `iha_yakinlik_toplam` metriği, `IhaYakinlasmasi` alarm kuralı, bildirim servisinde varsayılan olay. Şu an yakın çiftler küme durumunda (`yakin_ciftler`), arayüzlerde "⚠ Yakınlaşma" uyarısı ve web haritasında kesik kırmızı çizgiyle gösterilir.

## 2.7.0

- **Uçuş raporu** `python -m iha rapor`: işlenmiş akıştan veya CSV kaydından tek dosyalık, çevrimdışı açılan HTML rapor (rota ve bölgeler, özet kutuları, irtifa/batarya/hız grafikleri, bulgu dağılımı, son anomaliler); `--json` ile özet. Web arayüzünde "Uçuş raporu" ve "CSV kaydı" indirme düğmeleri (`/api/rapor.html`, `/api/kayit.csv`).
- **Bağlantı kopması tespiti:** `IHA_SESSIZ_S` (5 sn) boyunca telemetrisi gelmeyen İHA için `IHA_SESSIZ`, veri dönünce `IHA_DONDU` olayı. Failover'da tekrarlanmaz, STOP ve yeniden bölümlemede bekletilir. Küme durumunda `sessiz_ihalar`, arayüzlerde uyarı, bildirim servisinde varsayılan olaylara eklendi.
- **Eve dönüş menzili:** batarya tüketim hızından kalan uçuş süresi tahmin ediliyor; kalkış noktasına dönüş süresine (güvenlik payıyla) yaklaşınca KRİTİK `EVE_DONUS_SINIRI`. Sonuçlarda `menzil` alanı, web ve masaüstü arayüzde "Kalan / Eve" gösterimi. Simülatör kalkış noktasını `ev_x`/`ev_y` olarak gönderiyor.
- Coğrafi sınır: yasak bölgeye girmeden **erken uyarı** (`YASAK_BOLGEYE_YAKLASMA`, UYARI). Tampon mesafesi `IHA_BOLGE_TAMPON_M` (varsayılan 500 m) veya bölge başına `tampon_m`.
- Prometheus: bulgu koduna ve seviyesine göre `iha_bulgu_toplam{kod,seviye}` sayacı, `YasakBolgeIhlali` uyarı kuralı, Grafana'da "Bulgular" paneli.
- Masaüstü arayüzünün rota sekmesinde coğrafi bölgeler çiziliyor.
- Yayın iş akışı: sürüm GitHub arayüzünden notsuz yayımlanırsa notlar CHANGELOG'dan dolduruluyor.
- CI: `actions/checkout` v7, `actions/setup-python` v7, CodeQL v4; Docker imajı Python 3.13.

## 2.6.0

- **Coğrafi sınır (geofence):** `IHA_BOLGE_DOSYASI` ile yasak bölgeler ve izinli uçuş alanı. Yasak bölgeye giriş KRİTİK `YASAK_BOLGE`, izinli alanın dışına çıkış UYARI `IZINLI_ALAN_DISI` bulgusu üretir; yalnızca geçişte bildirilir, failover'da tekrarlanmaz. Bölgeler web haritasında ve çevrimdışı çizimde gösterilir. Örnek: [deploy/bolgeler.ornek.json](deploy/bolgeler.ornek.json).
- **Bildirim servisi** `python -m iha bildirim`: kritik anomaliler ve FAILOVER/STOP/BOLUMLEME olayları Slack, Discord, Teams veya genel webhook'lara. Redis üzerinden paylaşılan sıklık sınırı, geçici hatalarda yeniden deneme, loglarda webhook sırrı gizlenir. Docker Compose `bildirim` profili, ACL'de yalnızca dinleyebilen `bildirim` rolü.
- **Docker imajı GHCR'da:** her GitHub sürümünde `ghcr.io/hazi-0/iha-yedekli-veri-akisi` (amd64 + arm64) yayımlanır.
- Docker Compose `deploy/` klasörünü konteynerlere salt okunur bağlar.

## 2.5.0

- Web arayüzü güvenliği: CSRF koruması (komutlarda JSON zorunlu, farklı `Origin` reddedilir), DNS rebinding koruması (anahtarsız modda yalnızca yerel `Host`), `Content-Security-Policy`, `X-Frame-Options: DENY` (STOP düğmesine tıklatma saldırısına karşı), eşzamanlı akış bağlantısı sınırı (`IHA_WEB_AZAMI_ISTEMCI`), hatalı isteklerde çökmeme, komut sonrası Redis bağlantısının kapatılması.
- **Düzeltme:** Sunucu, Redis'e bağlandıktan hemen sonraki hazırlık adımlarında (tüketici grubu oluşturma, düzen okuma) ağ hatası alırsa süreç çöküyordu. Artık bağlantıyı sıfırlayıp yeniden deniyor.
- **Düzeltme:** Ağ arızası altında yeniden bölümleme bazen bitmiyordu: son eski shard'ı boşaltan sunucunun bağlantısı `TAMAM` yazmadan koparsa geçiş takılı kalıyordu; artık herhangi bir sunucu tamamlıyor. Boşaltılıp silinmiş eski stream'ler yeniden oluşturulmuyor.
- Yeni kaos testi: bölümlemeli kümede ağ arızası sürerken yeniden bölümleme, her paket tam olarak bir kez.
- `python -m iha --version`.
- İngilizce README ([README.en.md](README.en.md)).
- Masaüstü arayüzü sanal ekranda (Xvfb) test ediliyor: canlı veri, sunucu kartları, shard liderleri, onaylı STOP, CSV kaydı, olay günlüğü. Masaüstü arayüzü bölümlemeli kümede shard liderlerini ve yeniden bölümlemeyi gösteriyor.
- CI: kapsam raporu (en az %75), CodeQL güvenlik taraması, Dependabot. `pre-commit` yapılandırması.

## 2.4.0

- **Düzeltme:** Aşırı yükte işlenmemiş telemetri kayboluyordu. Ham telemetri stream'i artık yalnızca işlenip onaylanan kısım kadar kırpılıyor (`XTRIM MINID`).
- Yük testi aracı `python -m iha yuk` ve ölçüm raporu ([docs/YUK_TESTI.md](docs/YUK_TESTI.md)).
- Uçtan uca gecikme: sonuçta `gecikme_s`, Prometheus histogramı, arayüzlerde gösterim, `YuksekGecikme` uyarısı.
- Grafana: gecikme, shard dağılımı ve bölümleme panelleri.
- Tip denetimi (mypy) CI'da.

## 2.3.0

- Shard sayısını çalışırken değiştirme: `python -m iha bolumle --sayi N`. Kayıpsız, tekrarsız, İHA başına sıra korunarak.

## 2.2.0

- Redis ACL (rol başına kullanıcı) ve karşılıklı TLS, `python -m iha guvenlik`.
- Web arayüzünde harita altlığı (gömülü Leaflet + OpenStreetMap).
- Yatay ölçekleme: İHA'ların shard'lara bölünmesi, shard başına lider, otomatik yük dengeleme.

## 2.1.0

- Tam olarak bir kez işleme (MULTI/EXEC + fencing), üretici tekrarlarının ayıklanması.
- Birden fazla İHA, EWMA z-skoru ile istatistiksel anomali tespiti.
- Ağ kaos aracı, Prometheus + Grafana, rota görünümü, web arayüzü.

## 2.0.0

- `iha/` paketi, aktif/yedek sunucular ve kira tabanlı lider seçimi, Redis Streams ile kayıpsız işleme, otomatik failover, çok katmanlı anomali tespiti, yeni arayüz, testler, CI ve Docker.
