# Mimari ve tasarım kararları

## Veri yolu

1. **Simülatör** her periyotta bir paket üretir. Paket hem `iha:telemetri` Stream'ine (`XADD`, `MAXLEN ~10000`) hem de `ihasinyal` Pub/Sub kanalına yazılır. Stream kalıcıdır; Pub/Sub ise anlık izleme ve geriye dönük uyumluluk içindir.
2. **Sunucular** `isleyiciler` tüketici grubunun üyesidir. Yalnızca AKTİF sunucu `XREADGROUP` ile okur. Her paket anomali dedektöründen geçer, sonuç `iha:islenmis` Stream'ine ve `ihasinyal_islenmis` kanalına yazılır, son işlenen sıra numarası `iha:son_seq` anahtarına kaydedilir ve paket `XACK` ile onaylanır.
3. **Arayüz** işlenmiş kanalı, olay kanalını ve ham kanalı dinler; her saniye küme durumunu (heartbeat'ler, lider, bekleyen paketler) okur.

## Lider seçimi

- `SET iha:lider <id> NX PX <kira>`: anahtarı alabilen sunucu AKTİF olur.
- AKTİF sunucu her turda `WATCH/MULTI` ile anahtarın hâlâ kendisinde olduğunu kontrol edip `PEXPIRE` ile kirayı yeniler. Anahtar başkasına geçtiyse kendini YEDEK'e düşürür.
- Her liderlik değişiminde `iha:lider_donemi` artırılır (dönem/epoch numarası). İşlenmiş her paket hangi dönemde, hangi sunucu tarafından işlendiğini taşır; böylece denetim kaydı tutulur.
- Kira süresi Redis tarafında sayıldığı için sunucular arasında saat farkı sorun olmaz.

## Failover'da neden veri kaybolmuyor?

- Bir paket ancak işlendikten sonra onaylanır. Aktif sunucu okuduğu ama onaylamadığı paketlerle ölürse, bu paketler tüketici grubunun bekleyen (PEL) listesinde kalır.
- Yeni lider göreve başlar başlamaz `XAUTOCLAIM` ile belirli süredir boşta olan bekleyen paketleri sahiplenir ve işler, ardından kaldığı yerden yeni paketleri okur. Ayrıca liderken her 5 saniyede bir sahipsiz paket kontrolü yapar.
- Yeni lider dedektörünü `iha:islenmis` Stream'indeki son kayıtla başlatır. Bu sayede devralmadan sonra sahte "kayıp paket" alarmı oluşmaz, gerçek boşluklar ise yakalanır.
- Simülatör Redis'e ulaşamazsa paketleri yerelde (varsayılan 3600 paket) tamponlar ve bağlantı dönünce aynı sırayla gönderir.

`tests/test_entegrasyon.py`, gerçek `redis-server` ile iki sunucu ve simülatör başlatır, aktif sunucuyu `SIGKILL` ile öldürür ve üretilen her sıra numarasının işlendiğini, bekleyen paket kalmadığını doğrular.

## Teslim garantisi

Sistem **en az bir kez** (at-least-once) teslim sağlar. Çok nadir bir durumda (sonuç yazıldıktan sonra ama `XACK`'ten önce çöküş) bir paket iki kez işlenebilir; dedektör bunu `TEKRAR` olarak işaretler. Tam olarak bir kez işleme gerekirse `iha:son_seq` üzerinden idempotent yazma eklenebilir (bkz. ROADMAP).

## Redis'in kendisi

Tek Redis düğümü tek hata noktasıdır. `IHA_REDIS_SENTINEL` ayarlanırsa tüm bileşenler Sentinel üzerinden ana düğümü bulur ve Redis failover'ını izler. Docker Compose örneği Redis'i AOF kalıcılığıyla çalıştırır.

## Sistem modları (arayüz)

| Mod | Koşul |
|---|---|
| NORMAL | Lider var, en az iki sunucu çevrimiçi |
| YEDEKSİZ | Lider var ama yedek yok (tek hata noktası uyarısı) |
| DEGRADE | Lider yok veya 3 sn'dir işlenmiş veri gelmiyor; arayüz ham veriyi kendisi doğruluyor |
| DURDURULDU | Acil STOP gönderildi |
| BAĞLANTI YOK | Arayüz Redis'e ulaşamıyor |

## Kanal ve anahtarlar

| Ad | Tür | İçerik |
|---|---|---|
| `iha:telemetri` | Stream | Ham telemetri (`veri` alanı JSON) |
| `iha:islenmis` | Stream | İşlenmiş sonuç (`veri`, `sonuc`) |
| `ihasinyal` | Pub/Sub | Ham telemetri |
| `ihasinyal_islenmis` | Pub/Sub | İşlenmiş sonuç |
| `iha_olaylar` | Pub/Sub | LIDER, FAILOVER, DEVRALMA, YEDEK, STOP, DEVAM, KAPANDI olayları |
| `iha:olay_gecmisi` | List | Son 200 olay |
| `acil_durum` | Pub/Sub | `STOP` / `DEVAM` |
| `iha_komut` | Pub/Sub | `DEVRET` veya `DEVRET:<id>` |
| `iha:lider` | String (TTL) | Aktif sunucu id'si |
| `iha:sunucu:<id>` | Hash (TTL) | Heartbeat ve sayaçlar |
| `iha:sistem_durumu` | String | `CALISIYOR` / `DURDURULDU` |
