# Yük testi ve ölçekleme ölçümleri

`python -m iha yuk` kümeye belirli bir hızda telemetri basar ve her paketin işlenip işlenmediğini, kaç kez işlendiğini ve uçtan uca gecikmesini (paketin üretilmesinden sonucun Redis'e yazılmasına kadar) ölçer.

```bash
python -m iha yuk --iha 40 --hiz 6000 --sure 10        # okunur rapor
python -m iha yuk --iha 40 --hiz 6000 --sure 10 --json # JSON
```

Paketler ayrı bir oturumla (`yuk-...`) ve `YUK-<n>` İHA kimlikleriyle gönderilir, bu yüzden gerçek uçuş verisine karışmaz.

## Ölçümler

Ortam: tek makine, 4 vCPU, Redis 7.0 (yerel, kalıcılık kapalı), Python 3.13. Yük üreticisi de aynı makinede çalışıyor. 40 sanal İHA, 10 saniye gönderim. Her satır ayrı bir küme.

| Shard | Sunucu | Hedef (paket/s) | İşlenen (paket/s) | Eksik | Tekrar | p50 | p95 | p99 |
|---|---|---|---|---|---|---|---|---|
| 1 | 2 | 1 000 | 1 000 | 0 | 0 | 2 ms | 4 ms | 6 ms |
| 1 | 2 | 6 000 | 5 991 | 0 | 0 | 12 ms | 20 ms | 25 ms |
| 2 | 2 | 6 000 | 5 997 | 0 | 0 | 5 ms | 8 ms | 10 ms |
| 1 | 2 | 15 000 | 8 393 | 0 | 0 | 3,4 s | 7,3 s | 7,7 s |
| 2 | 2 | 15 000 | 14 739 | 0 | 0 | 59 ms | 194 ms | 252 ms |
| 4 | 4 | 15 000 | 14 960 | 0 | 0 | 19 ms | 45 ms | 68 ms |

Okuma:

- Tek shard'da (klasik aktif/yedek) yalnızca bir sunucu çalışır ve bu ortamda sınır saniyede yaklaşık 8–9 bin pakettir. Hız bunu aşınca paketler stream'de birikir, gecikme saniyelere çıkar ama **hiçbir paket kaybolmaz**: birikim eritildiğinde hepsi bir kez işlenir.
- Shard sayısı ve sunucu artınca iş sunuculara bölünür. Aynı 15 bin paket/s yükü 2 shard ile 194 ms, 4 shard ve 4 sunucu ile 45 ms p95 gecikmeyle karşılanır.
- Bu makinede yük üreticisi, Redis ve tüm sunucular aynı 4 çekirdeği paylaşıyor. Ayrı makinelerde sunucu başına kapasite daha yüksek olur.

## Testin bulduğu hata

İlk ölçümde 1 shard / 15 bin paket/s satırında 150 bin paketin 47 bini kayboldu. Neden: üretici ham telemetri stream'ine `MAXLEN ~10000` ile yazıyordu. İşleme geride kalınca okunmamış paketler bu sınırda siliniyordu.

Düzeltme: ham telemetri stream'i artık sabit uzunlukla değil, sunucunun işleyip onayladığı kısım kadar kırpılıyor (`XTRIM MINID`, sınır: tüketici grubunun son teslim ettiği kimlik ile en eski onay bekleyen kimliğin küçüğü). Okunmamış veya onay bekleyen paket silinmez. Üreticinin `MAXLEN` değeri artık yalnızca hiç sunucu çalışmazken belleği korumak için çok yüksek bir acil durum sınırı (`IHA_TELEMETRI_UST_SINIR`, varsayılan 1 milyon). Düzeltmeden sonra aynı ölçümde eksik paket 0.

## Gecikme izleme

- Her sonuçta `gecikme_s` alanı vardır; web ve masaüstü arayüzü seçili İHA için gösterir.
- Sunucular `iha_uctan_uca_gecikme_saniye` histogramını yayınlar. Grafana panosunda p50/p95/p99 grafiği vardır. p95 iki dakika boyunca 1 saniyeyi aşarsa `YuksekGecikme` uyarısı gelir.
- `/saglik` uç noktası `gecikme_p50_s` ve `gecikme_p95_s` değerlerini (kova sınırlarına yuvarlanmış) döner.
- Gecikme, üreticinin saatine göre ölçülür. Saatler arasında fark varsa sonuç o kadar kayar. Negatif değerler 0 sayılır, bir saatten eski paketler (ör. tekrar oynatılan kayıt) ölçüme katılmaz.
