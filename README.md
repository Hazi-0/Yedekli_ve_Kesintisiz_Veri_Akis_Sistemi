# İHA Telemetrisi için Yedekli ve Kesintisiz Veri Akışı

[![CI](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/ci.yml/badge.svg)](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/ci.yml)
[![CodeQL](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/codeql.yml/badge.svg)](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/codeql.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.12%20%7C%203.13-blue)
![Lisans](https://img.shields.io/badge/lisans-MIT-green)

**Türkçe** · [English](README.en.md)

Bir İHA'nın yer istasyonuna gönderdiği telemetri verisini simüle eden, bu veriyi **Redis Streams** üzerinden **aktif/yedek iki sunucuya** taşıyan, aktif sunucu çöktüğünde **otomatik failover** yapan ve gelen veride **çok katmanlı anomali tespiti** yapan bir Python projesi.

Amaç, komuta-kontrol sistemlerinde verinin nasıl kesintisiz akması gerektiğini, bir sunucu öldüğünde hiçbir paketin kaybolmamasını ve bozuk verinin nasıl yakalanabileceğini göstermek.

## Öne çıkanlar

- **Gerçek aktif/yedek mimari:** Sunucular Redis'te süreli bir kilit (kira) için yarışır. Kilidi tutan AKTİF olur. Aktif sunucu ölürse kira dolar ve yedek birkaç saniye içinde devralır.
- **Sıfır veri kaybı, tam olarak bir kez işleme:** Telemetri Redis Stream'e yazılır ve tüketici grubu ile okunur. Sonuç ve onay (`XACK`) tek bir atomik işlemle yazılır. Ölen sunucunun yarım kalan paketleri yeni lider tarafından `XAUTOCLAIM` ile devralınır. Donmuş eski bir lider uyansa bile yazamaz (fencing). `kill -9` ile yapılan kaos testi bunu doğrular.
- **Yatay ölçekleme (bölümleme):** `IHA_SHARD_SAYISI=4` ile İHA'lar 4 shard'a ayrılır; her shard'ın kendi stream'i ve lideri vardır. Sunucular shard'ları kendi aralarında paylaşır, yeni katılan sunucuya yük otomatik devredilir, ölen sunucunun shard'ları kalanlara dağılır. Ayrıntı aşağıda.
- **Birden fazla İHA:** `--iha-sayisi 3` ile filo simülasyonu; her İHA ayrı izlenir, arayüzde menüden seçilir.
- **Simülatör tarafında tampon:** Redis'e ulaşılamazsa paketler yerelde biriktirilir ve bağlantı dönünce sırasıyla gönderilir.
- **Çok katmanlı anomali tespiti:** sınır kontrolü, değişim hızı, konum sıçraması (haversine), batarya davranışı, kayıp/tekrar/sırası bozuk paket, düşük batarya ve EWMA z-skoru ile istatistiksel tespit.
- **Coğrafi sınır (geofence):** `IHA_BOLGE_DOSYASI` ile verilen yasak bölgelere girişte KRİTİK, izinli uçuş alanının dışına çıkışta UYARI üretilir; bölgeler web haritasında çizilir. Ayrıntı aşağıda.
- **Bağlantı kopması tespiti:** Bir İHA'dan `IHA_SESSIZ_S` (varsayılan 5 sn) boyunca telemetri gelmezse `IHA_SESSIZ` olayı üretilir, veri dönünce `IHA_DONDU`. Durum Redis'te tutulduğundan failover'da tekrar bildirilmez; acil STOP ve yeniden bölümleme sırasında bekletilir. Arayüzlerde "⚠ Veri gelmiyor: IHA-2" olarak görünür.
- **İHA yakınlaşma uyarısı:** Her İHA'nın son konumu Redis GEO kümesine yazılır; iki İHA `IHA_YAKINLIK_M` (300 m) yatay ve `IHA_YAKINLIK_IRTIFA_M` (100 m) dikey mesafeden yakına gelirse `YAKINLIK` olayı üretilir. Farklı shard'lardaki İHA'lar arasında da çalışır, aynı çift için 30 sn içinde bir kez bildirilir. Redis 6.2+ (GEOSEARCH) gerekir.
- **Uçuş raporu:** `python -m iha rapor` işlenmiş akıştan ya da CSV kaydından her İHA için süre, mesafe, hız/irtifa/batarya özeti, kayıp paket, bulgu dağılımı, rota (bölgelerle) ve grafikler içeren, dış kaynak kullanmayan tek bir HTML üretir. Aynı rapor ve CSV kaydı web arayüzünden tek tıkla indirilebilir.
- **Bildirimler:** `python -m iha bildirim` kritik anomalileri ve failover/STOP/bölümleme olaylarını Slack, Discord, Microsoft Teams veya herhangi bir webhook'a iletir. Aynı bildirim belirli aralıkta bir kez gider; birden fazla bildirim süreci çalışsa da tekrar olmaz.
- **Arayüz:** sunucuların gerçek rolleri, sistem modu (NORMAL / YEDEKSİZ / DEGRADE / DURDURULDU), canlı grafikler, olay günlüğü, onaylı acil STOP, failover tatbikatı, CSV uçuş kaydı. Hiç sunucu kalmasa bile arayüz ham veriyi kendisi doğrulamaya devam eder.
- **Web arayüzü:** `python -m iha web` ile tarayıcıdan canlı izleme (Server-Sent Events): sunucu kartları, grafikler, olay günlüğü, anahtarla korunan komut butonları (CSRF ve DNS rebinding korumalı) ve **harita üzerinde rota** (OpenStreetMap altlığı, Leaflet gömülü). İnternet yoksa ya da `IHA_HARITA_KATMANI=kapali` verilirse çevrimdışı çizime geçer; kendi karo sunucunuz `IHA_HARITA_KATMANI=https://.../{z}/{x}/{y}.png` ile verilebilir. Ek Python bağımlılığı gerektirmez.
- **Ağ kaosu testi:** `python -m iha kaos` Redis önüne gecikme ekleyen, bağlantıları rastgele koparan ve ağı periyodik olarak bölen bir vekil koyar. Otomatik test bu koşullar altında her paketin tam olarak bir kez işlendiğini doğrular.
- **Ölçülmüş performans:** `python -m iha yuk` ile yük testi. 4 vCPU'luk tek makinede tek shard saniyede ~8 bin paket işliyor; 4 shard / 4 sunucu 15 bin paket/s'yi 45 ms p95 gecikmeyle karşılıyor. Aşırı yükte paket kaybolmuyor, yalnızca gecikme artıyor. Ayrıntı: [docs/YUK_TESTI.md](docs/YUK_TESTI.md)
- **İzleme:** Prometheus + Grafana panosu ve uyarı kuralları (lider yok, iki lider, yedek yok, paket kaybı, sık failover, yasak bölge ihlali) `docker compose --profile izleme up` ile gelir. Arayüzde İHA rotaları harita benzeri bir sekmede çizilir.
- **Operasyon:** `/saglik` ve `/metrikler` (Prometheus) uç noktaları, Docker Compose, terminal izleme aracı, uçuş kaydını dışa aktarma ve yeniden oynatma, Redis Sentinel desteği.

## Mimari

```mermaid
flowchart LR
    SIM[iha_simulator.py<br/>+ yerel tampon] -- XADD --> ST[(Redis Stream<br/>iha:telemetri)]
    SIM -- PUBLISH --> CH1((ihasinyal))
    ST -- XREADGROUP --> S1[sunucu-1<br/>AKTİF]
    ST -. devralma .-> S2[sunucu-2<br/>YEDEK]
    S1 <-- kira + heartbeat --> L[(iha:lider)]
    S2 <-- kira + heartbeat --> L
    S1 -- sonuç --> CH2((ihasinyal_islenmis))
    S1 -- olay --> CH3((iha_olaylar))
    CH2 --> UI[arayuz.py]
    CH3 --> UI
    CH1 -. degrade mod .-> UI
    UI -- STOP / DEVAM --> ACIL((acil_durum))
    UI -- DEVRET --> KOM((iha_komut))
    ACIL --> SIM
    KOM --> S1
```

Ayrıntılar: [docs/MIMARI.md](docs/MIMARI.md) · Yol haritası: [ROADMAP.md](ROADMAP.md)

## Hızlı başlangıç

Redis 6.2+ gerekir (yerelde `6379` portunda).

```bash
pip install -r requirements.txt

# ayrı terminallerde:
python server.py --id sunucu-1 --saglik-portu 8081
python server.py --id sunucu-2 --saglik-portu 8082
python iha_simulator.py
python arayuz.py
```

Bir sunucuyu `Ctrl+C` ile kapatın ya da süreci öldürün: diğeri devralır ve arayüzde olay günlüğüne `FAILOVER` düşer.

### Docker ile

```bash
docker compose up --build            # redis + 2 sunucu + simülatör
docker compose kill sunucu-1         # failover'ı izleyin
docker compose run --rm izle         # terminalde canlı küme durumu
python arayuz.py                     # arayüz yerelde, Redis 6379'a bağlanır

docker compose --profile izleme up --build                          # + Prometheus (9090) ve Grafana (3000)
docker compose -f docker-compose.yml -f docker-compose.kaos.yml up  # ağ kaosu altında çalıştır
IHA_BOLGE_DOSYASI=deploy/bolgeler.ornek.json docker compose up      # örnek yasak/izinli bölgelerle
IHA_WEBHOOK=https://hooks.slack.com/services/... docker compose --profile bildirim up -d
```

Hazır imaj her sürümde GitHub Container Registry'ye gönderilir (amd64 ve arm64):

```bash
docker run --rm ghcr.io/hazi-0/iha-yedekli-veri-akisi:latest --version
docker run -e IHA_REDIS_HOST=redis-adresi ghcr.io/hazi-0/iha-yedekli-veri-akisi:2.6 sunucu --id sunucu-1
```

Docker Compose web arayüzünü de başlatır: http://localhost:8080

| Web arayüzü | Grafana |
|---|---|
| ![Web arayüzü](docs/web.png) | ![Grafana panosu](docs/grafana.png) |

## Komutlar

Hepsi `python -m iha <komut>` ile de çalışır:

| Komut | Ne yapar |
|---|---|
| `simulator [--iha-sayisi 3] [--periyot 0.5] [--anomali-periyodu 30] [--adet N] [--seed S] [--stop-cikis]` | Telemetri üretir |
| `sunucu --id sunucu-1 [--saglik-portu 8081] [--kira-ms 3000]` | Aktif/yedek işleme sunucusu |
| `arayuz` | Komuta-kontrol arayüzü |
| `web [--host 127.0.0.1] [--port 8080]` | Tarayıcı arayüzü (komutlar dışarıdan `IHA_WEB_TOKEN` ile) |
| `izle [--json] [--olaylar 20]` | Küme durumunu terminalde izler |
| `komut stop` / `komut devam` / `komut devret [--hedef sunucu-1]` | Acil durdurma, devam, manuel failover |
| `guvenlik --cikti guvenlik [--tls] [--docker]` | Rol başına ACL kullanıcıları, parolalar ve TLS sertifikaları üretir |
| `kaos --hedef 127.0.0.1:6379 --dinle 127.0.0.1:6380 [--gecikme-ms 20] [--kopar-olasilik 0.05] [--bolunme 30:5]` | Redis önünde ağ arızası enjekte eden vekil |
| `kayit disa-aktar ucus.csv` / `kayit oynat ucus.csv [--hiz 5]` | İşlenmiş akışı CSV'ye yaz / kaydı yeniden oynat |
| `bolumle --sayi 8 [--bekle 60]` / `bolumle --durum` | Çalışan kümede shard sayısını değiştirir |
| `rapor [--csv ucus.csv] [--iha IHA-1] [--cikti rapor.html] [--json]` | Uçuş sonrası tek dosyalık HTML rapor: rota ve bölgeler, özet, grafikler, anomaliler ([örnek](docs/rapor.png)) |
| `bildirim [--webhook URL] [--seviye KRITIK\|UYARI\|KAPALI] [--aralik 60] [--dene]` | Kritik anomali ve küme olaylarını webhook'lara bildirir |
| `yuk --iha 40 --hiz 6000 --sure 10 [--json]` | Yük testi: işlenme hızı, kayıp/tekrar ve uçtan uca gecikme ([sonuçlar](docs/YUK_TESTI.md)) |

## Güvenlik (Redis ACL + TLS)

```bash
python -m iha guvenlik --cikti guvenlik --tls --docker
docker compose -f docker-compose.yml -f docker-compose.guvenli.yml up --build
```

- Her bileşen kendi kullanıcısıyla bağlanır ve yalnızca işi için gerekeni yapabilir. **simulator** yalnızca telemetri akışına yazar. **sunucu** `iha:*` anahtarlarında çalışır; FLUSHALL, CONFIG, KEYS gibi komutlar yasaktır. **izleyici** (arayüz, web, komut aracı) durumu okur ve komut gönderebilir ama telemetri yazamaz.
- `default` kullanıcı kapalıdır. Parolalar ACL dosyasında yalnızca SHA-256 özetiyle durur.
- TLS karşılıklı doğrulamalıdır: istemci sertifikası olmayan bağlanamaz, düz TCP kapalıdır.
- Testler gerçek `redis-server` ile her rolün işini yapabildiğini ve yetkisiz komutların reddedildiğini doğrular.

Ortam değişkenleri: `IHA_REDIS_USERNAME`, `IHA_REDIS_PASSWORD`, `IHA_REDIS_TLS=1`, `IHA_REDIS_TLS_CA`, `IHA_REDIS_TLS_CERT`, `IHA_REDIS_TLS_KEY`.

## Yatay ölçekleme (bölümleme)

Varsayılan kurulumda tek lider tüm İHA'ları işler, diğer sunucular yedekte bekler. Filo büyüdüğünde İHA'lar shard'lara bölünebilir:

```bash
export IHA_SHARD_SAYISI=4          # yalnızca kümenin ilk kurulumunda kullanılır
python -m iha sunucu --id sunucu-1 &
python -m iha sunucu --id sunucu-2 &
python -m iha sunucu --id sunucu-3 &
python -m iha simulator --iha-sayisi 12
python -m iha izle                  # shard liderlerini gösterir
```

- Her İHA `crc32(iha_id) % N` ile bir shard'a düşer ve telemetrisi `iha:telemetri:<k>` stream'ine yazılır. Her shard'ın ayrı lider kilidi (`iha:lider:<k>`), dönem sayacı ve dedektörü vardır. Aynı İHA'nın paketleri hep aynı shard'da, sırasıyla işlenir.
- Her sunucu en fazla `ceil(N / canlı sunucu)` shard alır. Bir sunucu diğerinden 2 veya daha fazla shard tutuyorsa fazlasını bırakır; yeni katılan sunucu bunları alır. `IHA_DENGELEME_S` iki dengeleme adımı arasındaki süredir.
- Bir sunucu ölünce kirası dolan shard'lar diğerlerine geçer. Kota dolu olsa bile uzun süre lidersiz kalan shard'ı herhangi bir sunucu alır: erişilebilirlik dengeden önce gelir.
- Tam olarak bir kez işleme, fencing ve devralma her shard'da ayrı ayrı geçerlidir. Gerçek `redis-server` ile yapılan test 3 sunucu ve 4 shard'lı kümede bir sunucuyu `kill -9` ile öldürür ve her paketin bir kez işlendiğini doğrular.
- `DEVRET:<sunucu>` komutu o sunucunun tüm shard'larını bırakmasını sağlar; sunucu kısa bir süre yeni shard almaz (boşaltma).
- `N=1` iken anahtar adları ve davranış önceki sürümle aynıdır.

### Shard sayısını çalışırken değiştirme

```bash
python -m iha bolumle --sayi 8 --bekle 60   # 4 -> 8 shard, sistemi durdurmadan
python -m iha bolumle --durum               # mevcut düzen
```

Shard sayısı Redis'te (`iha:bolumleme`) tutulur ve üreticiler bunu her saniye yeniden okur. Komut verildiğinde:

1. Üreticiler yeni düzenin stream'lerine yazmaya başlar. Yeni düzenin anahtarları ayrıdır (`iha:telemetri:n<nesil>:<k>`).
2. Sunucular eski düzende kalan paketleri işler, gecikmeli yazmalar için `IHA_BOLUMLEME_BEKLE_S` bekler ve boşalan eski stream'leri siler.
3. Yeni düzenin shard'ları lider seçer ama eski düzen tamamen boşalana kadar işleme başlamaz. Böylece bir İHA'nın paketleri yine sırasıyla işlenir.
4. Son eski shard boşalınca durum `TAMAM` olur ve arayüzde `BOLUMLEME` olayı görünür.

Geçiş boyunca paket kaybolmaz ve iki kez işlenmez. Yeni paketler geçiş süresince (birkaç saniye) stream'lerde bekler. Gerçek Redis'le yapılan test, simülatör veri basarken 2'den 3 shard'a geçer ve her İHA'nın her paketinin bir kez ve sırasıyla işlendiğini doğrular. Güvenli kurulumda bu komut `yonetici` kullanıcısıyla çalıştırılır.

## Yapılandırma

Tüm ayarlar ortam değişkenleriyle değiştirilebilir. Tam liste ve açıklamalar: [.env.example](.env.example). En önemlileri:

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `IHA_REDIS_HOST` / `IHA_REDIS_PORT` | `127.0.0.1` / `6379` | Redis adresi |
| `IHA_REDIS_SENTINEL` | boş | `host:26379,host2:26379` verilirse Redis de Sentinel ile yedekli olur |
| `IHA_LIDER_KIRA_MS` | `3000` | Aktif sunucu bu süre sessiz kalırsa yedek devralır |
| `IHA_HEARTBEAT_S` | `1.0` | Heartbeat / kira yenileme aralığı |
| `IHA_SHARD_SAYISI` | `1` | Kümenin ilk kurulumundaki shard sayısı; sonra `python -m iha bolumle` ile değişir |
| `IHA_BOLGE_DOSYASI` | boş | Coğrafi sınırlar (yasak/izinli bölgeler) JSON dosyası |
| `IHA_SESSIZ_S` | `5` | Bu kadar saniye telemetri gelmeyen İHA için `IHA_SESSIZ` olayı (0 = kapalı) |
| `IHA_YAKINLIK_M` | `300` | İki İHA arası yatay yakınlaşma eşiği, metre (0 = kapalı) |
| `IHA_YAKINLIK_IRTIFA_M` | `100` | Yakınlaşma için azami irtifa farkı, metre |
| `IHA_BOLGE_TAMPON_M` | `500` | Yasak bölgeye bu kadar metre yaklaşınca erken uyarı |
| `IHA_WEBHOOK` | boş | Bildirim servisi için webhook adresleri (virgülle ayrılmış) |
| `IHA_LOG_JSON` | `0` | `1` ise loglar JSON satırları olarak basılır |

## Anomali tespiti

| Katman | Örnek bulgu | Seviye |
|---|---|---|
| Format | Eksik alan, sayısal olmayan değer, bozuk JSON | KRİTİK |
| Sınırlar | Hız 120–280 km/sa, irtifa 500–5200 m, batarya 0–100 % dışında | KRİTİK |
| Değişim hızı | Hız > 25 (km/sa)/s, irtifa > 40 m/s | UYARI |
| Konum | Kat edilen mesafe azami hızla gidilebilecekten fazla | UYARI |
| Batarya | Şarj olmadan artış, saniyede %5'ten hızlı düşüş, %20 / %10 altı | UYARI / KRİTİK |
| Sıra numarası | Kayıp paket (boşluk) | KRİTİK |
| Sıra numarası | Tekrar eden veya sırası bozuk paket | UYARI |
| İstatistiksel | Hız/irtifa değişiminin EWMA'ya göre z-skoru > 7 | UYARI |
| Coğrafi sınır | Yasak bölgeye giriş | KRİTİK |
| Coğrafi sınır | Yasak bölgenin tampon mesafesine (varsayılan 500 m) yaklaşma | UYARI |
| Eve dönüş menzili | Kalan batarya, kalkış noktasına dönüşe (%25 pay, %10 rezerv) ancak yetiyor | KRİTİK |

**Eve dönüş menzili:** Batarya tüketim hızı 20 saniyelik pencerelerle ölçülür (anomali sıçramaları hesaba katılmaz). Kalan uçuş süresi, kalkış noktasına mevcut hızla dönüş süresine yaklaşınca bir kez uyarılır. Kalkış noktası paketteki isteğe bağlı `ev_x`/`ev_y` alanlarından (simülatör gönderir), yoksa oturumun ilk konumundan alınır. Tahmin her sonuçta `menzil` alanıyla gelir ve arayüzlerde "Kalan 12.3 dk • Eve 4.1 dk (13.7 km)" olarak gösterilir.
| Coğrafi sınır | İzinli uçuş alanının dışına çıkış | UYARI |

Simülatör 30 pakette bir bilerek anomali enjekte eder. Testler, normal uçuşta hiç yanlış alarm üretilmediğini, enjekte edilen anomalilerin yakalandığını ve istatistiksel katmanın sabit eşiklerin altında kalan ani değişimleri yakaladığını doğrular.

### Coğrafi sınırlar

Bölgeler bir JSON dosyasında tanımlanır, noktalar `[enlem, boylam]` sırasındadır ([örnek](deploy/bolgeler.ornek.json)):

```json
{"bolgeler": [
  {"ad": "Görev alanı", "tur": "izinli", "poligon": [[38.9, 31.7], [38.9, 33.3], [40.1, 33.3], [40.1, 31.7]]},
  {"ad": "Havalimanı", "tur": "yasak", "poligon": [[40.02, 32.90], [40.02, 33.08], [40.20, 33.08], [40.20, 32.90]]}
]}
```

Yasak bölgeye girmeden önce, bölgeye `tampon_m` metreden (varsayılan `IHA_BOLGE_TAMPON_M`, 500 m; 0 kapatır) fazla yaklaşıldığında erken uyarı verilir. Bölge başına `"tampon_m": 2000` gibi farklı bir değer yazılabilir.

Sunucular, web arayüzü ve masaüstü arayüzü aynı dosyayı `IHA_BOLGE_DOSYASI` ile okur; bölgeler web haritasında ve her iki arayüzün rota çiziminde gösterilir. Bulgu yalnızca geçiş anında üretilir: İHA yasak bölgede kaldıkça her pakette tekrar edilmez, çıkıp yeniden girerse yeniden bildirilir. Lider değişiminde yeni sunucu son işlenen konumu sessizce yükler, böylece aynı ihlal iki kez bildirilmez. Hatalı bir dosyada sunucu açıklayıcı bir hatayla başlamayı reddeder.

## Bildirimler

```bash
export IHA_WEBHOOK=https://hooks.slack.com/services/...,https://discord.com/api/webhooks/...
python -m iha bildirim --dene     # deneme mesajı gönder
python -m iha bildirim            # dinlemeye başla
```

Gövde biçimi adrese göre seçilir (Slack/Teams `text`, Discord `content`, diğerleri ham ayrıntılı JSON). `IHA_BILDIRIM_SEVIYE` (varsayılan `KRITIK`) hangi bulguların, `IHA_BILDIRIM_OLAYLAR` (varsayılan `FAILOVER,STOP,BOLUMLEME,IHA_SESSIZ,IHA_DONDU`) hangi küme olaylarının bildirileceğini belirler. Aynı İHA'nın aynı bulgusu `IHA_BILDIRIM_ARALIK_S` (varsayılan 60 s) içinde bir kez gönderilir. Geçici hatalarda üç kez yeniden denenir. Güvenli kurulumda servis yalnızca dinleme yetkisi olan `bildirim` rolüyle bağlanır.

## Testler

```bash
pip install -r requirements-dev.txt
pytest            # birim testleri + (redis-server kuruluysa) kill -9 kaos testi
ruff check .
mypy              # tip denetimi
pytest --cov      # kapsam raporu
pre-commit install  # (isteğe bağlı) her commit'te ruff
xvfb-run -a pytest tests/test_arayuz_gui.py   # masaüstü arayüzü, sanal ekranda
```

CI, her push ve PR'da Python 3.10, 3.12 ve 3.13 üzerinde testleri (en az %75 kapsam), lint'i ve tip denetimini çalıştırır. CodeQL kodu güvenlik açıklarına karşı tarar, Dependabot bağımlılıkları güncel tutar. Değişiklikler: [CHANGELOG.md](CHANGELOG.md).

## Proje yapısı

```
iha/
  config.py          ortam değişkeniyle yapılandırma, kanal/anahtar adları
  telemetri.py       paket şeması, doğrulama, haversine
  anomali.py         çok katmanlı anomali dedektörü
  bolge.py           coğrafi sınırlar (nokta-poligon, bölge dosyası)
  bildirim.py        Slack/Discord/Teams webhook bildirimleri
  rapor.py           uçuş sonrası HTML rapor
  simulator.py       uçuş modeli, yayıncı + tampon, STOP dinleyici
  sunucu.py          lider seçimi, heartbeat, stream işleme, failover, sağlık/metrik
  izleme.py          küme durumu + terminal izleyici
  komut.py           stop / devam / devret
  kayit.py           CSV kayıt, dışa aktarma, tekrar oynatma
  arayuz.py          CustomTkinter arayüzü
  arayuz_model.py    arayüzün GUI'den bağımsız mantığı
  web.py, web_static/  tarayıcı arayüzü (SSE)
  kaos.py            ağ arızası enjekte eden vekil
  bolumle.py         çalışan kümede shard sayısını değiştirme
  yuk.py             yük testi
  metrik.py          Prometheus histogramı
deploy/              Prometheus, uyarı kuralları, Grafana panosu, örnek bölge dosyası
arayuz.py, iha_simulator.py, server.py   geriye dönük uyumlu giriş noktaları
tests/               pytest testleri
```

## Kullanılanlar

Python · Redis Streams & Pub/Sub · CustomTkinter · threading / queue · pytest · fakeredis · Docker
