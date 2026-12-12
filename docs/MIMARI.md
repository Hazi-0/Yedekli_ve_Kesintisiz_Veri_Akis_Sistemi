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
- Ham telemetri stream'i yalnızca işlenip onaylanan kısım kadar kırpılır (`XTRIM MINID`). İşleme geride kalsa bile okunmamış paket silinmez; stream bir tampon gibi büyür ve sunucular yetişince erir. Üreticinin `MAXLEN` sınırı (`IHA_TELEMETRI_UST_SINIR`) yalnızca hiç sunucu yokken belleği korumak içindir.
- Yeni lider dedektörünü `iha:islenmis` Stream'indeki son kayıtla başlatır. Bu sayede devralmadan sonra sahte "kayıp paket" alarmı oluşmaz, gerçek boşluklar ise yakalanır.
- Simülatör Redis'e ulaşamazsa paketleri yerelde (varsayılan 3600 paket) tamponlar ve bağlantı dönünce aynı sırayla gönderir.

`tests/test_entegrasyon.py`, gerçek `redis-server` ile iki sunucu ve simülatör başlatır, aktif sunucuyu `SIGKILL` ile öldürür ve üretilen her sıra numarasının işlendiğini, bekleyen paket kalmadığını doğrular.

## Teslim garantisi: tam olarak bir kez

Bir grup paketin sonuçları, `iha:son_seq` güncellemesi ve `XACK` tek bir `MULTI/EXEC` işlemi içinde yazılır ve bu işlem `iha:lider` anahtarını `WATCH` eder:

- Sunucu `EXEC`'ten önce ölürse hiçbir şey uygulanmaz. Paketler bekleyen listede kalır ve yeni lider onları bir kez işler. Sonuç yazılıp onay verilmemiş bir ara durum oluşamaz, dolayısıyla aynı paket iki kez işlenmez.
- **Fencing (split-brain koruması):** Donmuş bir eski lider uyandığında kirası çoktan başkasına geçmiş olabilir. Yazmadan önce anahtarın hâlâ kendisinde olduğunu kontrol eder; bu arada anahtar değişirse `EXEC` iptal olur. Reddedilen yazmalar `iha_reddedilen_yazma_toplam` metriğinde görünür.

- **Üretici tekrarları:** Simülatör bir `XADD`'in yanıtını alamadan bağlantıyı kaybederse paketi yeniden gönderir. Bu durumda Stream'de aynı paketten iki tane olur. Her çalıştırma bir `oturum` kimliği taşır; sunucu işlediği `seq`'leri `iha:islenen:<iha>:<oturum>` kümesinde tutar (son 20.000, 24 saat) ve aynı paketi ikinci kez yazmaz. Bu bir "en son seq" eşiği değil gerçek bir kümedir: failover sonrası geç devralınan eski paketler yanlışlıkla tekrar sayılmaz. (Bu iki hata da kaos testi sayesinde bulundu.)

Kaos testleri bunu doğrular: iki İHA'nın paketleri işlenirken aktif sunucu `kill -9` ile öldürülür; ayrıca tüm bileşenler gecikme ekleyen, bağlantıları koparan ve ağı periyodik olarak bölen `iha kaos` vekili üzerinden çalıştırılır. Her iki durumda da her `(iha_id, seq)` çifti tam olarak bir kez işlenmiş olmalıdır.

## Birden fazla İHA

Her pakette `iha_id` alanı bulunur (yoksa `IHA-1` varsayılır, eski paketlerle uyumlu). Sunucu her İHA için ayrı bir anomali dedektörü tutar; sıra numarası boşlukları ve değişim hızları İHA bazında hesaplanır. Son işlenen sıra numaraları `iha:son_seq_iha` hash'inde tutulur. Yeni lider, `iha:islenmis` Stream'inin son kayıtlarından her İHA'nın kaldığı yeri geri yükler.

Simülatör: `python -m iha simulator --iha-sayisi 3`. Arayüzde sağ üstteki menüden izlenecek İHA seçilir.

## Bölümleme (sharding)

Tek lider tüm İHA'ları işlediğinde diğer sunucular boşta bekler ve kapasite tek sunucuyla sınırlıdır. `IHA_SHARD_SAYISI=N` (N>1) verilirse:

- **Yönlendirme:** Üretici her paketi `iha:telemetri:<crc32(iha_id) % N>` stream'ine yazar. Aynı İHA'nın paketleri hep aynı stream'e düştüğü için sıra ve dedektör durumu bozulmaz. Tekrar ayıklama kümeleri İHA ve oturum bazlı olduğundan shard'dan bağımsız çalışır.
- **Shard başına lider:** Her shard'ın `iha:lider:<k>` kirası, `iha:lider_donemi:<k>` sayacı ve `iha:lider_bilgi:<k>` kaydı vardır. Fencing, `XAUTOCLAIM` ile devralma ve `MULTI/EXEC` ile tam-bir-kez yazma shard bazında aynen geçerlidir. Bir sunucu birden çok shard'ın lideri olabilir; tek `XREADGROUP` çağrısıyla tüm shard stream'lerini okur.
- **Dağıtım:** Sunucular heartbeat'lerinde tuttukları shard'ları (`shardlar`) yayınlar. Her sunucu `ceil(N / canlı sunucu)` kotasına kadar lidersiz shard alır. Sunucular aynı shard için yarışmasın diye tarama sırası sunucu kimliğine göre kaydırılır.
- **Dengeleme:** Bir sunucu en az yüklü canlı sunucudan 2 veya daha fazla shard tutuyorsa `IHA_DENGELEME_S` aralıklarla birini bırakır ve bir süre geri almaz; kotası boş olan sunucu onu alır. Bırakma düzgün yapıldığından (`DEL` + bekleme) devir kira süresini beklemez.
- **Erişilebilirlik önce:** Kira süresi + 2 heartbeat boyunca lidersiz kalan bir shard'ı kotası dolu olan sunucu da alır. Böylece dengeleme kararları hatalı olsa bile hiçbir shard sahipsiz kalmaz.
- **Boşaltma:** `DEVRET:<id>` alan sunucu tüm shard'larını bırakır ve kısa bir süre (dengeleme aralığının 10 katı) yeni shard almaz; heartbeat'inde `bosaltma=1` yayınlar ve dengelemede hedef sayılmaz.
- **Uyumluluk:** `N=1` iken anahtarlar (`iha:telemetri`, `iha:lider` ...) ve davranış eskisiyle aynıdır.

### Küme düzeni ve yeniden bölümleme

Düzen Redis'te `iha:bolumleme` hash'inde tutulur: `nesil`, `sayi`, `durum` (`TAMAM` / `GECIS`), `onceki_nesil`, `onceki_sayi`. İlk sunucu düzeni `IHA_SHARD_SAYISI`'ndan (eski sürümlerin `iha:shard_sayisi` anahtarı varsa ondan) oluşturur; sonra ortam değişkeni yok sayılır ve tüm bileşenler Redis'teki değeri kullanır.

`python -m iha bolumle --sayi M` düzeni `WATCH/MULTI` ile tek adımda `nesil+1, sayi=M, durum=GECIS` yapar. Geçiş sürerken ikinci bir yeniden bölümleme reddedilir.

- **Ayrı anahtarlar:** Nesil 0 eski adları kullanır; nesil k>0 ise `iha:telemetri:n<k>:<shard>`, `iha:lider:n<k>:<shard>` gibi. Eski ve yeni düzenin stream'leri hiç karışmaz.
- **Üretici:** Düzeni `IHA_DUZEN_YENILE_S` aralıkla (ve her yeniden bağlanmada) okur, paketi o anki düzenin stream'ine yazar. Tampondaki paketler de gönderildikleri andaki düzene gider.
- **Boşaltma:** Sunucular geçişi görünce önceki düzenin shard'larını "eski" olarak tutar ve kotasız lider seçer. Eski shard'ın lideri kalan paketleri işler; geçişi gördükten en az `IHA_BOLUMLEME_BEKLE_S` sonra stream'de okunmamış ve onaylanmamış paket kalmadıysa shard'ı `iha:bolumleme:bosalan:<eski nesil>` kümesine ekler, liderliği bırakır ve stream'i siler.
- **Sıra koruması:** Yeni düzenin shard'ları geçiş sürerken lider seçer ama okumaz. Son eski shard boşalınca durum `TAMAM` yapılır (`WATCH` ile, bir kez), yeni liderler dedektör durumunu `iha:islenmis`'ten yeniden yükler ve işlemeye başlar. Bir İHA'nın eski stream'deki paketleri böylece hep yeni stream'dekilerden önce işlenir.
- **Kayıp ve tekrar yok:** Tekrar ayıklama kümeleri İHA ve oturum bazlıdır, düzenden bağımsızdır. Fencing her shard'ın kendi lider anahtarıyla çalışır.
- **Geç katılan sunucu:** Geçiş sırasında başlayan sunucu eski düzenin henüz boşalmamış shard'larını da kurar ve boşaltmaya katılır. Hiç sunucu yokken başlatılan geçiş, ilk sunucu gelince tamamlanır.

Kısıt: `IHA_BOLUMLEME_BEKLE_S`, `IHA_DUZEN_YENILE_S`'in en az iki katı olmalıdır. Düzeni bu süreden daha uzun süre okuyamayan bir üretici (ör. ağı bölünmüş ama Redis'e yazabilen) eski stream'e geç yazarsa o paket işlenmez; üretici yeniden bağlanırken düzeni hemen okuduğu için bu ancak çok uzun süren tek bir yazmada olabilir.

## İstatistiksel anomali katmanı

Sabit eşiklerin yanında, hız ve irtifa değişim hızı için üstel ağırlıklı hareketli ortalama ve varyans (EWMA, α=0.05) tutulur. 30 örneklik ısınmadan sonra z-skoru 7'yi aşan değişim `HIZ_ISTATISTIK` / `IRTIFA_ISTATISTIK` uyarısı üretir. Anomalili örnekler istatistiğe katılmaz.

Ölçümler (simülatör, 40 farklı tohum × 1000 paket): normal uçuşta sıfır yanlış alarm. 25 (km/sa)/s sabit eşiğinin altında kalan +20 km/sa'lik ani hız değişimini 40 denemenin 40'ında yakaladı. İrtifada tırmanış hızı uçuş boyunca doğal olarak çok değiştiği için bu katman irtifada daha az duyarlıdır; orada sabit eşikler esas korumadır.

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
| `iha:telemetri` | Stream | Ham telemetri (`veri` alanı JSON); N>1 iken `iha:telemetri:<k>` |
| `iha:islenmis` | Stream | İşlenmiş sonuç (`veri`, `sonuc`) |
| `ihasinyal` | Pub/Sub | Ham telemetri |
| `ihasinyal_islenmis` | Pub/Sub | İşlenmiş sonuç |
| `iha_olaylar` | Pub/Sub | LIDER, FAILOVER, DENGELEME, BOLUMLEME, DEVRALMA, YEDEK, STOP, DEVAM, KAPANDI olayları |
| `iha:olay_gecmisi` | List | Son 200 olay |
| `acil_durum` | Pub/Sub | `STOP` / `DEVAM` |
| `iha_komut` | Pub/Sub | `DEVRET` veya `DEVRET:<id>` |
| `iha:lider` | String (TTL) | Aktif sunucu id'si; N>1 iken shard başına `iha:lider:<k>` |
| `iha:bolumleme` | Hash | Küme düzeni: nesil, sayi, durum, onceki_nesil, onceki_sayi |
| `iha:bolumleme:bosalan:<nesil>` | Set | Geçişte boşaltılmış eski shard'lar |
| `iha:son_seq_iha` | Hash | İHA başına son işlenen seq |
| `iha:sunucu:<id>` | Hash (TTL) | Heartbeat ve sayaçlar |
| `iha:sistem_durumu` | String | `CALISIYOR` / `DURDURULDU` |
