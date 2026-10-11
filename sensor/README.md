# Sensor system

| Project | Role | Status |
|---------|------|--------|
| [firmware](firmware/) | ESP32 + BMP280/BME280 readings over Wi-Fi | Authenticated device profiles and calibration |
| [gateway](gateway/) | Caddy HTTPS homepage and protected monitoring routes | Deployed |
| [server](server/) | API, SQLite, Grafana, Prometheus, Alertmanager, host exporter | One Compose deployment |
| [nas](nas/) | Previous NAS storage proposal | Superseded by local server stack |

```text
BMP280 → ESP32 → HTTPS /api/readings → Caddy → local ingestion → SQLite
                                                   ↓ /metrics
                                              Prometheus → Grafana
                                                   ↓ alerts
                                              Alertmanager → ntfy
```

The ESP32 POSTs to the gateway's public HTTPS URL, such as
`https://iot.example.com/api/readings`. Set the real endpoint in the ignored
`firmware/config.h`.

The public server hosts the complete stack. No NAS dependency or sensor-LAN
gateway is needed. Backend ports bind only to localhost. Caddy exposes the
homepage, `/grafana/`, `/prometheus/`, `/alertmanager/`, and the authenticated API.
Grafana uses its own login; the other pages use gateway basic auth. Alert rules
live in one Prometheus configuration, not separate host polling scripts.
Real deployment configuration and secrets stay outside Git.

Firmware setup: [firmware/README.md](firmware/README.md).
Server deployment and limits: [server/README.md](server/README.md).

The API currently uses a shared bearer key. Firmware must send it; per-device
keys remain future work. Failed uploads are dropped rather than queued.
