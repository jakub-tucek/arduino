# Sensor ingestion API

## Endpoint

`POST https://<iot-hostname>/api/readings`

HTTPS is required. Send one reading per sensor per request. Batch ingestion is
not implemented; latest readings can be retrieved using `/api/latest`.

## Authentication

Required header:

```http
Authorization: Bearer <API_KEY>
Content-Type: application/json
```

The initial deployment uses a shared key, not separate per-device keys. Obtain
it from the server's private `/opt/iot/.env`; keep device copies in ignored
`config.h` files. Never commit keys or put them in URLs. Changing the server key
requires recreating the API container and updating all devices.

## Payload

```json
{
  "device_id": "AA:BB:CC:DD:EE:FF",
  "device_name": "living-room",
  "sensor_id": "room",
  "sensor_type": "bmp280",
  "temperature": 22.4,
  "pressure_hpa": 1013.25,
  "timestamp": 30123
}
```

| Required field | Meaning and validation |
|----------------|------------------------|
| `device_id` | Stable device identifier, 1–64 characters |
| `sensor_id` | Stable identifier within the device, 1–64 characters |
| `temperature` | Finite numeric value in °C, between -80 and 150 inclusive |
| `pressure_hpa` | Finite numeric value in hPa, between 100 and 1200 inclusive |
| `timestamp` | Device uptime in milliseconds, between 0 and 4294967295 inclusive |

Identifiers allow ASCII letters, digits, spaces, and `-_: .`. Temperature and
pressure must be JSON numbers and timestamp an integer. Booleans and numeric
strings are rejected. Optional `device_name` and `sensor_type` fields, as well as
other additional fields, are currently ignored and not stored. BMP280 does not
measure humidity.

The server records its own receipt time for history. Device uptime is not a
wall-clock timestamp and resets on reboot. Request body limit: 4096 bytes. Send
`Content-Length`; chunked request bodies are not supported by the ingestion app.

## Responses

| Status | Body / meaning |
|--------|----------------|
| `201` | `{"status":"stored"}` — SQLite insert committed |
| `400` | `{"error":"invalid payload"}` — missing or invalid reading fields |
| `401` | `{"error":"unauthorized"}` — missing or incorrect bearer key |
| `404` | `{}` — unknown API path |
| `413` | `{}` — empty body or body over 4096 bytes |
| `409` | `{"error":"sensor capacity reached"}` — maximum 256 registered sensor pairs |
| `429` | Request or per-sensor rate limit; `Retry-After: 5` |
| `503` | Backend overloaded or database unavailable |
| `502` | Proxy cannot reach the ingestion service |

Only POST is supported for ingestion. A GET to `/api/readings` returns 404.
Unsupported HTTP methods may return 501 from the underlying HTTP server.
Malformed `Content-Length` returns 400. There is no idempotency key or
deduplication: retrying a successful upload after the rate-limit window stores
another row. Failures/timeouts
may leave the client uncertain whether a reading was committed.

## Example

Use a private environment variable rather than embedding a key in this document:

```sh
curl --fail-with-body "https://<iot-hostname>/api/readings" \
  -H "Authorization: Bearer ${API_KEY}" \
  -H 'Content-Type: application/json' \
  --data '{"device_id":"example-device","sensor_id":"room","temperature":22.4,"pressure_hpa":1013.25,"timestamp":30123}'
```

ESP32 firmware must add the bearer header to its HTTP client and validate the
server certificate using a trusted root CA. Never disable TLS verification.

## Health check

`GET https://<iot-hostname>/api/health` requires the same bearer API key as
uploads and checks that the SQLite database can be opened and queried.
Missing/incorrect credentials return `401`. This replaces the formerly public
health check.

- Healthy: `200 {"status":"ok"}`.
- Database unavailable: `503 {"status":"unavailable"}`.

```sh
curl --fail https://<iot-hostname>/api/health \
  -H "Authorization: Bearer ${API_KEY}"
```

This is a lightweight database-read check, not a guarantee of disk space or
write availability. Responses expose no credentials or device data.

## Latest readings

`GET https://<iot-hostname>/api/latest` requires the bearer API key. Returns one
latest stored reading per `(device_id, sensor_id)`, sorted by those identifiers:

```json
{
  "readings": [
    {
      "device_id": "example-device",
      "sensor_id": "room",
      "temperature": 22.4,
      "pressure_hpa": 1013.25,
      "timestamp": 30123,
      "received_at": 1791483000.0,
      "age_seconds": 12.5
    }
  ]
}
```

`received_at` is Unix time in seconds; `timestamp` is device uptime in milliseconds.
`age_seconds` lets clients identify stale readings. Offline sensors remain in the
response; no stale filtering is applied. An empty database returns
`200 {"readings":[]}`. Location/group metadata and query filters are not yet
implemented.

```sh
curl --fail https://<iot-hostname>/api/latest \
  -H "Authorization: Bearer ${API_KEY}"
```

## Internal endpoints

Not routed publicly through Caddy:

- `GET /health` — same database check as `/api/health`, without authentication
  for internal container monitoring.
- `GET /metrics` → Prometheus text exposition of the latest reading per
  `(device_id, sensor_id)`:
  - `sensor_temperature_celsius`
  - `sensor_pressure_hpa`
  - `sensor_last_received_seconds` (Unix server receipt time)

These internal endpoints have no application authentication: rely on localhost
port binding and the private container network. Prometheus scrapes every 30
seconds. SQLite stores each accepted reading, while Prometheus samples latest
values, so it does not necessarily retain every individual uploaded reading.

## Resource controls

- Token buckets for public API requests: 120/min global (burst 30), 60/min per
  client IP (burst 10), including failed authentication attempts.
- Caddy overwrites `X-IoT-Client-IP`; do not expose the backend port publicly.
- One accepted upload per sensor pair per five seconds; maximum 256 sensor pairs.
- Maximum 16 concurrent backend requests, 10-second socket timeout, 4-KiB body cap.
- Caddy read-header/read-body timeouts are 10/15 seconds.
- Latest/metrics queries use a bounded latest-state table instead of scanning history.
- Authenticated responses use `Cache-Control: no-store`.

Limits reset across API restarts except persisted sensor identities/receipt times.
There is no per-device credential isolation or fairness guarantee; someone with the
shared key can consume the global allowance. Historical SQLite data still has no
automatic pruning; disk monitoring alerts rather than silently deleting data.
Firmware still has no persistent upload queue.
