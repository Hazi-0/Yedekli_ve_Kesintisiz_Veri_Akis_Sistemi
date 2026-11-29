# İHA Telemetrisi için Yedekli Veri Akışı Simülasyonu

Bir İHA'nın yer istasyonuna gönderdiği telemetri verisini simüle eden, bu veriyi **Redis Pub/Sub** üzerinden bir kontrol arayüzüne taşıyan ve gelen veride **anomali tespiti** yapan küçük bir Python projesi.

Projeyi, komuta-kontrol sistemlerinde verinin nasıl kesintisiz akması gerektiğini ve bozuk verinin nasıl yakalanabileceğini denemek için yaptım.

## Nasıl çalışıyor?

```
iha_simulator.py ──publish──▶ Redis [ihasinyal] ──subscribe──▶ arayuz.py
arayuz.py        ──publish──▶ Redis [acil_durum]  (STOP mesajı)
```

- **`iha_simulator.py`**: Saniyede bir telemetri paketi üretir (hız, irtifa, batarya, konum) ve `ihasinyal` kanalına yayınlar. Değerler rastgele değil: hız ve irtifa, ivme ve tırmanış limitleriyle sınırlandırılmış birinci dereceden bir modelle değişiyor. Her 30 pakette bir bilerek anomali enjekte ediliyor (ani hız/irtifa sıçraması, konum sıçraması, batarya düşüşü). Redis bağlantısı koparsa çökmeden yeniden bağlanmayı bekliyor.
- **`arayuz.py`**: CustomTkinter ile yazılmış kontrol arayüzü. Redis'i ayrı bir thread'de dinliyor, veriyi bir kuyruk üzerinden arayüze aktarıyor, böylece arayüz donmuyor. Veriyi aktif ve yedek sunucuyu temsil eden iki panelde gösteriyor.
- **Anomali tespiti** iki katmanlı:
  1. Sabit sınırlar: hız, irtifa ve batarya izin verilen aralıkta mı?
  2. Değişim hızı: hız ve irtifadaki değişim, iki paket arasındaki zamana göre fiziksel olarak mümkün mü?
- **Acil durum butonu**: `acil_durum` kanalına `STOP` mesajı yayınlıyor.

## Çalıştırma

Redis'in yerelde `6379` portunda çalışıyor olması gerekiyor.

```bash
pip install -r requirements.txt

# ayrı terminallerde:
python iha_simulator.py
python arayuz.py
```

## Bilinen eksikler / sıradaki adımlar

- İki panel şimdilik aynı veri akışını gösteriyor. Gerçek bir aktif/yedek sunucu ayrımı ve otomatik geçiş (failover) henüz yok, `server.py` bunun için ayrıldı.
- Simülatör `STOP` mesajını henüz dinlemiyor.
- Hız birimi kodda yanlışlıkla `km/s` olarak geçiyor, doğrusu `km/sa`.

## Kullanılanlar

Python · Redis Pub/Sub · CustomTkinter · threading / queue
