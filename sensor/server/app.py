import collections
import hmac
import ipaddress
import json
import math
import os
import signal
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = os.environ['API_KEY']
if len(KEY) < 32:
    raise RuntimeError('API_KEY must contain at least 32 characters')
DB = os.environ.get('DATABASE', '/data/readings.sqlite')
MAX_SENSORS = 256
lock = threading.Lock()
rate_lock = threading.Lock()
buckets = collections.OrderedDict()


def allow_request(client):
    """Bounded token buckets: 120/min global, 60/min per client."""
    now = time.monotonic()
    with rate_lock:
        for name, per_second, burst in [('global', 2, 30), ('ip:' + client, 1, 10)]:
            tokens, previous = buckets.get(name, (burst, now))
            tokens = min(burst, tokens + (now - previous) * per_second)
            buckets[name] = (max(0, tokens - 1), now)
            buckets.move_to_end(name)
            if tokens < 1:
                return False
        while len(buckets) > 1025:
            victim = next(k for k in buckets if k != 'global')
            del buckets[victim]
    return True


with sqlite3.connect(DB) as db:
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE IF NOT EXISTS readings (received_at REAL, device_id TEXT, sensor_id TEXT, temperature REAL, pressure_hpa REAL, uptime INTEGER)')
    db.execute('CREATE INDEX IF NOT EXISTS history ON readings(device_id,sensor_id,received_at)')
    db.execute('CREATE TABLE IF NOT EXISTS latest (device_id TEXT, sensor_id TEXT, temperature REAL, pressure_hpa REAL, uptime INTEGER, received_at REAL, PRIMARY KEY(device_id,sensor_id))')
    db.execute('INSERT OR IGNORE INTO latest SELECT device_id,sensor_id,temperature,pressure_hpa,uptime,received_at FROM readings WHERE rowid IN (SELECT MAX(rowid) FROM readings GROUP BY device_id,sensor_id)')


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body, content_type='application/json'):
        data = body.encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if status == 429:
            self.send_header('Retry-After', '5')
        self.end_headers()
        self.wfile.write(data)

    def client_ip(self):
        # Caddy overwrites this header, never trusting a supplied client value.
        value = self.headers.get('X-IoT-Client-IP', self.client_address[0])
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return self.client_address[0]

    def authorized(self):
        if not allow_request(self.client_ip()):
            self.reply(429, '{"error":"rate limited"}')
            return False
        auth = self.headers.get('Authorization', '')
        if hmac.compare_digest(auth.encode(), ('Bearer ' + KEY).encode()):
            return True
        self.reply(401, '{"error":"unauthorized"}')
        return False

    def do_GET(self):
        if self.path.startswith('/api/') and not self.authorized():
            return
        try:
            self.get_data()
        except sqlite3.Error:
            self.reply(503, '{"status":"unavailable"}')

    def get_data(self):
        if self.path == '/api/latest':
            with lock, sqlite3.connect(DB, timeout=2) as db:
                rows = db.execute('SELECT device_id,sensor_id,temperature,pressure_hpa,uptime,received_at FROM latest ORDER BY device_id,sensor_id').fetchall()
            fields = ('device_id', 'sensor_id', 'temperature', 'pressure_hpa', 'timestamp', 'received_at')
            now = time.time()
            readings = [dict(zip(fields, row), age_seconds=max(0, now-row[5])) for row in rows]
            return self.reply(200, json.dumps({'readings': readings}))
        if self.path in ('/health', '/api/health'):
            with sqlite3.connect(f'file:{DB}?mode=rw', uri=True, timeout=2) as db:
                db.execute('SELECT received_at FROM latest LIMIT 1').fetchone()
            return self.reply(200, '{"status":"ok"}')
        if self.path != '/metrics':
            return self.reply(404, '{}')
        with lock, sqlite3.connect(DB, timeout=2) as db:
            rows = db.execute('SELECT device_id,sensor_id,temperature,pressure_hpa,received_at FROM latest').fetchall()
        database_bytes = sum(os.path.getsize(path) for path in (DB, DB + '-wal', DB + '-shm') if os.path.exists(path))
        lines = ['# HELP iot_sqlite_size_bytes SQLite database and journal size.',
                 '# TYPE iot_sqlite_size_bytes gauge',
                 f'iot_sqlite_size_bytes {database_bytes}']
        for device, sensor, temp, pressure, received in rows:
            labels = 'device_id=' + json.dumps(device) + ',sensor_id=' + json.dumps(sensor)
            for name, value in [('temperature_celsius', temp), ('pressure_hpa', pressure), ('last_received_seconds', received)]:
                lines.append(f'sensor_{name}{{{labels}}} {value}')
        self.reply(200, '\n'.join(lines) + '\n', 'text/plain; version=0.0.4')

    def do_POST(self):
        if self.path != '/api/readings':
            return self.reply(404, '{}')
        if not self.authorized():
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 4096:
                return self.reply(413, '{}')
            if self.headers.get('Transfer-Encoding'):
                raise ValueError('chunked body unsupported')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('object required')
            device, sensor = data['device_id'], data['sensor_id']
            for value in (device, sensor):
                if not isinstance(value, str) or not 1 <= len(value) <= 64 or not all(c.isascii() and (c.isalnum() or c in '-_: .') for c in value):
                    raise ValueError('invalid identifier')
            temp, pressure, uptime = data['temperature'], data['pressure_hpa'], data['timestamp']
            if type(temp) not in (int, float) or type(pressure) not in (int, float) or type(uptime) is not int:
                raise ValueError('numeric types required')
            if not math.isfinite(temp) or not -80 <= temp <= 150 or not math.isfinite(pressure) or not 100 <= pressure <= 1200 or not 0 <= uptime <= 4294967295:
                raise ValueError('invalid measurement')
        except (ValueError, KeyError, TypeError, UnicodeDecodeError, OverflowError):
            return self.reply(400, '{"error":"invalid payload"}')
        try:
            with lock, sqlite3.connect(DB, timeout=2) as db:
                previous = db.execute('SELECT received_at FROM latest WHERE device_id=? AND sensor_id=?', (device, sensor)).fetchone()
                now = time.time()
                if previous and now - previous[0] < 5:
                    return self.reply(429, '{"error":"sensor rate limited"}')
                if not previous and db.execute('SELECT COUNT(*) FROM latest').fetchone()[0] >= MAX_SENSORS:
                    return self.reply(409, '{"error":"sensor capacity reached"}')
                db.execute('INSERT INTO readings VALUES (?,?,?,?,?,?)', (now, device, sensor, temp, pressure, uptime))
                db.execute('INSERT INTO latest VALUES (?,?,?,?,?,?) ON CONFLICT(device_id,sensor_id) DO UPDATE SET temperature=excluded.temperature,pressure_hpa=excluded.pressure_hpa,uptime=excluded.uptime,received_at=excluded.received_at', (device, sensor, temp, pressure, uptime, now))
        except sqlite3.Error:
            return self.reply(503, '{"status":"unavailable"}')
        self.reply(201, '{"status":"stored"}')

    def log_request(self, code='-', size='-'):
        # Do not log arbitrary paths, headers, payloads, or credentials.
        print(json.dumps({'event': 'request', 'client': self.client_ip(),
                          'method': self.command, 'status': code}), flush=True)

    def log_message(self, format, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16
    slots = threading.BoundedSemaphore(16)

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(10)
        return sock, address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


if __name__ == '__main__':
    server = Server(('0.0.0.0', 8095), Handler)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    server.serve_forever()
    server.server_close()
