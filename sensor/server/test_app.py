import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request


class APITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        os.environ['API_KEY'] = 'test-only-key-' * 4
        os.environ['DATABASE'] = cls.temp.name + '/test.sqlite'
        spec = importlib.util.spec_from_file_location('api', Path(__file__).with_name('app.py'))
        cls.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.app)
        cls.server = cls.app.Server(('127.0.0.1', 0), cls.app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:' + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.temp.cleanup()

    def setUp(self):
        self.app.buckets.clear()

    def request(self, path, body=None, auth=True):
        headers = {'Authorization': 'Bearer ' + self.app.KEY} if auth else {}
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            response = urllib.request.urlopen(r)
        except urllib.error.HTTPError as e:
            response = e
        with response:
            return response.status, response.headers, response.read()

    def test_health_auth(self):
        self.assertEqual(self.request('/api/health', auth=False)[0], 401)
        status, headers, _ = self.request('/api/health')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')

    def test_invalid_roots_and_types(self):
        for data in [[], True, {'device_id':'test','sensor_id':'s','temperature':True,'pressure_hpa':1000,'timestamp':0}]:
            self.assertEqual(self.request('/api/readings', data)[0], 400)

    def test_ingest_and_latest(self):
        data = {'device_id':'test','sensor_id':'s','temperature':20.5,'pressure_hpa':1000,'timestamp':123}
        self.assertEqual(self.request('/api/readings', data)[0], 201)
        self.assertEqual(self.request('/api/readings', data)[0], 429)
        status, _, raw = self.request('/api/latest')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['readings'][0]['temperature'], 20.5)

    def test_database_metric(self):
        status, _, body = self.request('/metrics', auth=False)
        self.assertEqual(status, 200)
        self.assertIn(b'# TYPE iot_sqlite_size_bytes gauge', body)
        self.assertNotIn(self.app.KEY.encode(), body)

    def test_rate_limit(self):
        for _ in range(10):
            self.assertTrue(self.app.allow_request('192.0.2.1'))
        self.assertFalse(self.app.allow_request('192.0.2.1'))

    def test_worker_cap(self):
        acquired = [self.server.slots.acquire(timeout=1) for _ in range(16)]
        self.assertTrue(all(acquired))
        try:
            self.assertEqual(self.request('/health')[0], 503)
        finally:
            for _ in acquired:
                self.server.slots.release()


if __name__ == '__main__':
    unittest.main()
