# Redundant, Uninterrupted Data Flow for UAV Telemetry

[![CI](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/ci.yml/badge.svg)](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/ci.yml)
[![CodeQL](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/codeql.yml/badge.svg)](https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi/actions/workflows/codeql.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)

[Türkçe](README.md) · **English**

A Python system that simulates UAV (İHA) telemetry sent to a ground station, carries it over **Redis Streams** to **active/standby processing servers**, **fails over automatically** when the active server dies, and runs **multi-layer anomaly detection** on the data.

The goal is to show how data should keep flowing in command-and-control systems: no packet is lost or processed twice when a server dies, the network misbehaves, or load exceeds capacity.

> Code identifiers, commands, log messages and the UI are in Turkish. A short glossary is at the end.

## Highlights

- **Leader election with fencing:** Servers compete for a lease in Redis (`SET NX PX`). The holder is ACTIVE (`AKTIF`) and renews it; if it dies the lease expires and a standby (`YEDEK`) takes over within seconds. A paused old leader that wakes up cannot write: every write is a `MULTI/EXEC` guarded by `WATCH` on the leader key.
- **Exactly-once processing:** Telemetry is read with a consumer group. Results and the `XACK` are written in one atomic transaction. A dying server's unacknowledged packets are claimed by the new leader (`XAUTOCLAIM`). Producer retries are deduplicated by `(uav_id, session, seq)`.
- **Horizontal scaling (sharding):** UAVs are split into N shards (`crc32(uav_id) % N`), each with its own stream and leader. Servers share shards by quota, rebalance when a server joins, and take over a dead server's shards.
- **Live resharding:** `python -m iha bolumle --sayi 8` changes the shard count without stopping the system. Old-layout streams are drained before new ones start processing, so per-UAV order is preserved with no loss and no duplicates.
- **No data loss under overload:** Raw telemetry streams are trimmed only up to what servers have acknowledged (`XTRIM MINID`), so a backlog grows and drains instead of being dropped.
- **Measured performance:** `python -m iha yuk` load test. On one 4-vCPU machine a single shard processes ~8k packets/s; 4 shards / 4 servers handle 15k packets/s at 45 ms p95 end-to-end latency. See [docs/YUK_TESTI.md](docs/YUK_TESTI.md).
- **Chaos-tested:** `python -m iha kaos` puts a proxy in front of Redis that adds latency, drops connections and partitions the network. Automated tests verify exactly-once delivery under chaos, under `kill -9`, and during live resharding.
- **Anomaly detection:** range checks, rate-of-change, position jumps (haversine), battery behaviour, lost/duplicate/out-of-order packets, and an EWMA z-score statistical layer.
- **Geofencing:** forbidden zones (entry is CRITICAL, approaching within a buffer, 500 m by default, is a WARNING) and an allowed flight area (leaving it is a WARNING) from a JSON file (`IHA_BOLGE_DOSYASI`, [example](deploy/bolgeler.ornek.json)); alerts fire on transitions only and survive failover without duplicates. Zones are drawn on the web map.
- **Return-to-home range:** battery drain is estimated from the telemetry and compared with the time needed to fly back to the take-off point (`ev_x`/`ev_y`, or the first position); a CRITICAL `EVE_DONUS_SINIRI` fires once when the battery will only just suffice. The estimate is shown in both UIs.
- **Link-loss detection:** if a UAV sends no telemetry for `IHA_SESSIZ_S` seconds (5 by default) an `IHA_SESSIZ` event is raised, and `IHA_DONDU` when data resumes; the state lives in Redis so failover does not repeat it, and it is paused during emergency STOP and resharding.
- **UAV proximity warning:** every UAV's latest position goes into a Redis GEO set; when two UAVs come within `IHA_YAKINLIK_M` (300 m) horizontally and `IHA_YAKINLIK_IRTIFA_M` (100 m) vertically a `YAKINLIK` event is raised, also across shards, at most once per pair every 30 s. Requires Redis 6.2+ (GEOSEARCH).
- **Notifications:** `python -m iha bildirim` forwards critical anomalies and failover/STOP/resharding events to Slack, Discord, Microsoft Teams or any webhook (`IHA_WEBHOOK`), rate-limited per UAV and finding, deduplicated across instances via Redis.
- **Security:** per-role Redis ACL users (least privilege), mutual TLS, a web UI with token-protected commands plus CSRF / DNS-rebinding protection and a strict CSP.
- **Observability:** Prometheus metrics (`/metrikler`), health endpoint (`/saglik`), Grafana dashboard with latency percentiles and shard layout, alert rules (no leader, split brain, no standby, packet loss, frequent failover, high latency, stuck resharding).
- **UIs:** a CustomTkinter desktop app and a dependency-free web UI (Server-Sent Events) with live charts, event log, emergency STOP, failover drill and a route map (embedded Leaflet + OpenStreetMap). Without servers, the UIs validate raw data themselves (degraded mode).

## Quick start

Requires Redis 6.2+ on `localhost:6379`.

```bash
pip install -r requirements.txt

# in separate terminals
python -m iha sunucu --id sunucu-1 --saglik-portu 8081
python -m iha sunucu --id sunucu-2 --saglik-portu 8082
python -m iha simulator --iha-sayisi 3
python -m iha web          # http://127.0.0.1:8080
python -m iha arayuz       # desktop UI
```

Kill one server and watch the other take over (`FAILOVER` in the event log).

### Docker

```bash
docker compose up --build                     # redis + 2 servers + simulator + web (:8080)
docker compose kill sunucu-1                  # watch the failover
docker compose --profile izleme up --build    # + Prometheus (:9090) and Grafana (:3000)
docker compose -f docker-compose.yml -f docker-compose.kaos.yml up     # run under network chaos
python -m iha guvenlik --cikti guvenlik --tls --docker
docker compose -f docker-compose.yml -f docker-compose.guvenli.yml up  # ACL + mTLS
IHA_BOLGE_DOSYASI=deploy/bolgeler.ornek.json docker compose up         # with example geofences
IHA_WEBHOOK=https://hooks.slack.com/services/... docker compose --profile bildirim up -d
```

Prebuilt multi-arch images (amd64, arm64) are published to GHCR on every release:
`docker run --rm ghcr.io/hazi-0/iha-yedekli-veri-akisi:latest --version`

## Commands

All run as `python -m iha <command>`:

| Command | What it does |
|---|---|
| `simulator` | Generates telemetry for one or more UAVs, buffers locally when Redis is down |
| `sunucu` | Processing server (leader election, failover, sharding) |
| `arayuz` / `web` | Desktop / browser UI |
| `izle` | Live cluster status in the terminal |
| `komut stop` / `devam` / `devret` | Emergency stop, resume, manual failover |
| `bolumle --sayi N` | Change the shard count of a running cluster |
| `yuk` | Load test: throughput, loss/duplicates, end-to-end latency |
| `rapor` | Post-flight self-contained HTML report (route with zones, summary, charts, anomalies) |
| `bildirim` | Webhook notifications (Slack/Discord/Teams) for critical anomalies and cluster events |
| `kaos` | Network-fault-injecting proxy in front of Redis |
| `guvenlik` | Generate ACL users, passwords and TLS certificates |
| `kayit` | Export processed data to CSV / replay a recorded flight |

Configuration is via environment variables, see [.env.example](.env.example).

## Design

Architecture and the reasoning behind each guarantee (in Turkish): [docs/MIMARI.md](docs/MIMARI.md). Changes: [CHANGELOG.md](CHANGELOG.md).

## Tests

```bash
pip install -r requirements-dev.txt
pytest --cov      # unit tests + (if redis-server is installed) real-process chaos tests
ruff check . && mypy
```

CI runs tests on Python 3.10, 3.12 and 3.13 with a coverage gate, lint, type checks and CodeQL.

## Glossary

| Turkish | English |
|---|---|
| İHA | UAV |
| sunucu / lider / yedek | server / leader / standby |
| kira / dönem | lease / epoch (term) |
| devralma / devret | takeover / hand over |
| bölümleme / shard / dengeleme | partitioning / shard / rebalancing |
| işlenmiş / bekleyen / okunmamış | processed / pending / unread |
| gecikme | latency |
| olay / komut | event / command |
