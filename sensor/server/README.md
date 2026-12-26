# IoT stack

One Podman Compose deployment:

```text
ESP32 → Caddy → API → SQLite
                 ↓ metrics
     Prometheus ← Grafana / host exporter
          ↓ alert rules
     Alertmanager → Telegram and ntfy (native, no bridge)
```

Grafana queries Prometheus for dashboards. Only backups and release checks use
host timers. API contract: [API.md](API.md).

## Why not local Uptime Kuma?

Kuma is useful for endpoint checks, but running it here would duplicate uptime
checks while adding another database/UI/configuration system. Temperature,
freshness, and storage alerts already use Prometheus metrics. An **external Kuma
instance** is a good optional complement: same-host Prometheus/Alertmanager cannot
notify you if the entire server or its network goes down.

## Single source of deployment configuration

Edit this repo, then deploy:

```sh
sudo python3 sensor/server/deploy.py
```

The command snapshots current configuration, takes verified database backups,
copies the declared release into `/opt/iot`, renders private notification files,
starts Compose, validates health/configuration, and regenerates only the IoT
Caddy site. Other sites are preserved. It also installs the declared host units,
Caddy hardening and auth-failure protection. Do not edit the copied runtime files:
future deployments overwrite them. Application/dashboard edits may be uncommitted;
review and commit your source separately before treating a deployment as a release.

Boot uses the same deployment entrypoint with `--start` (Compose start only);
`--stop` stops containers. Compose stdout is captured/redacted because it can
contain environment secrets. There are no separate PID-limit post-start scripts.

### Host prerequisites

- Debian with Podman, `aardvark-dns`, Caddy, UFW, Fail2ban, Python, PyYAML/dotenv.
- **Podman Compose >=1.6**: older 1.3 silently ignores PID limits. This host uses
  1.6.0 in `/opt/podman-compose` with distro Python dependencies:
  ```sh
  sudo apt-get install python3-venv podman podman-compose aardvark-dns caddy ufw fail2ban
  sudo python3 -m venv --system-site-packages /opt/podman-compose
  sudo /opt/podman-compose/bin/pip install --no-deps podman-compose==1.6.0
  ```
- Existing IoT hostname block in `/etc/caddy/Caddyfile`; merge the public gateway
  template for initial setup. Existing Caddy global HTTPS/read-timeout settings
  are preserved, so install the template's global settings on a fresh host.
- Root-owned `/opt/iot/.env` (0600), populated from `.env.example`.
- Root-owned `/root/iot/notifications.env` (0600), populated from
  `notifications.env.example`. Real ntfy topic/token never enters Git.
- Existing gateway bcrypt hash; deployment captures it once into
  `/root/iot/gateway-auth.hash` (0600), or configure that file explicitly.

The installer creates a private Grafana metrics password automatically. Its
initial admin password is not forcibly reset if the Grafana database already
exists. Never put any credentials in the public homepage.

Configure public HTTP/HTTPS and private administration firewall policy yourself.
Deployment reconciles only its own UFW DNS/intra-bridge rules for the Compose
subnet. Alertmanager has static private IP `10.89.0.50`; deployment allows
**only that source** to forward HTTPS through the host's public interface. No
blanket Internet egress is enabled for the other containers. The network/subnet
must be free on a fresh host; review `10.89.0.0/24` before deploying elsewhere.

## Access

- `/` — static landing page, gateway basic auth.
- `/grafana/` — Grafana's own login only; no second browser auth prompt.
- `/prometheus/`, `/alertmanager/` — gateway basic auth.
- `/api/readings`, `/api/health`, `/api/latest` — shared bearer key.

Backends bind published ports only to localhost. Node exporter publishes no host
port. Internal Grafana metrics use a separate generated credential; the public
metrics route is blocked. Caddy strips monitoring prefixes and sets HSTS for the
IoT hostname only. Authenticated API responses use no-store.

## Alerts: one place to edit

Edit `alerts.yml`; routing/grouping lives in `alertmanager.yml.example`.

- Inside sensor `chalupa-router-box-inside-temp1`: high **>=35 °C**, low **<=-10 °C**.
- Only receipt times less than two minutes old participate in temperature thresholds.
- High resets at <=33 °C, low at >=-8 °C; firing state supplies hysteresis.
- Thresholds must persist one minute; clearing uses a two-minute anti-flap delay.
- Stale/missing inside sensor, failed scrapes/collectors, missing root-disk metrics.
- SQLite DB/journals >=512 MiB, root capacity >=80%, available memory <10%.

Alertmanager groups messages, retries delivery, and supports temporary silences.
Temperature/stale alerts repeat hourly; infrastructure alerts every six hours.
Resolved notifications are enabled. Stale/backend-down alerts inhibit temperature
notifications. The last valid value and firing hysteresis survive a data gap;
only a fresh recovery reading clears the temperature alert. Missing data is not
presented as recovery or as a newly measured temperature.
There is no obsolete combined-volume 4-GiB rule: root-capacity and SQLite alerts
replace the directory-walking monitor. No raw history is deleted automatically.

Telegram uses the bot token and topic IDs in root-only `/etc/jt-notify/`, which
`deploy.py` requires. ntfy receives the webhook via its `?template=alertmanager` support, producing readable
notifications without a custom relay. Generated `alertmanager.yml` contains secret
file paths, not topic URLs or tokens. Secret files live in root-only `private/`,
readable in the permitted container via bind mounts. Configure token auth if your
ntfy service requires it; a secret public ntfy topic alone is not authenticated privacy.

## Limits

| Service | Memory cap | CPU cap | PID/thread cap |
|---------|------------|---------|----------------|
| API | 128 MiB | 0.5 | 64 |
| Prometheus | 384 MiB | 0.5 | 128 |
| Grafana | 384 MiB | 0.5 | 128 |
| Alertmanager | 64 MiB | 0.25 | 64 |
| Host exporter | 64 MiB | 0.1 | 32 |

Combined container ceiling **1 GiB**, plus engine/host/Caddy overhead. All processes
are non-root, with capabilities dropped, seccomp/no-new-privileges and 10-MB log
caps. API and exporter root filesystems are read-only. Exporter UID 10002 reads
only selected CPU/memory/mount metadata files; it does not mount host process
environments or host files. An empty read-only directory on the root filesystem
provides statfs capacity for `/`, without writable recursive host mounts.

Named volumes preserve raw readings, metrics, Grafana state, and Alertmanager
silences/notification state. Prometheus retains 15 days / 1 GB. Unhealthy container
status is observable but does not automatically restart it. Shared API credentials,
rootful Podman, and no SQLite retention remain explicit limitations.

## Maintenance and verification

- `iot-backup.timer`: daily verified SQLite/Grafana backups, seven days local
  retention under `/root/iot/daily-backups`; not off-host disaster recovery.
- `iot-updates.timer`: daily supported-release/base-image checks, journal/ntfy
  notification; no unattended image/database migration or full CVE scanner.
- The old monitor/temperature timers, scripts, config and PID workaround are removed.
- Images are digest-pinned; review advisories, back up data, update pins and redeploy.
  A Grafana downgrade needs its matching pre-migration DB backup.

```sh
python3 sensor/server/test_app.py
sudo podman cp sensor/server/alerts.yml iot_prometheus_1:/tmp/alerts.yml
sudo podman cp sensor/server/alerts.test.yml iot_prometheus_1:/tmp/alerts.test.yml
sudo podman exec -w /tmp iot_prometheus_1 promtool test rules /tmp/alerts.test.yml
sudo podman ps
sudo podman stats --no-stream
```

Check `/prometheus/targets`, `/prometheus/alerts`, and `/alertmanager/`. A scrape
being up does not prove every application function works. External Kuma can check
`/api/health` with bearer auth, `/grafana/api/health`, and the basic-auth-protected
`/alertmanager/-/ready` and `/prometheus/-/ready` endpoints. A clearly
labeled synthetic Alertmanager alert was verified end-to-end in ntfy during
migration without changing sensor readings. Keep an external availability check
for whole-host/network failures.
