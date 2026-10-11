#!/usr/bin/python3
"""Notify on new upstream stable releases; never auto-migrate persistent data."""
import importlib.util
import json
from pathlib import Path
import re
import urllib.request

spec = importlib.util.spec_from_file_location('notifications', Path(__file__).with_name('notify.py'))
notifications = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notifications)
compose = Path('/opt/iot/compose.yml').read_text()
state_path = Path('/var/lib/iot-monitor/updates.json')
state_path.parent.mkdir(parents=True, exist_ok=True)
try:
    state = json.loads(state_path.read_text())
except (ValueError, FileNotFoundError):
    state = {}
for repo, image in [('grafana/grafana','grafana/grafana'), ('prometheus/prometheus','prom/prometheus'),
                    ('prometheus/alertmanager','prom/alertmanager'), ('prometheus/node_exporter','prom/node-exporter')]:
    current = re.search(re.escape(image) + r':([^@\s]+)', compose).group(1).removeprefix('v')
    request = urllib.request.Request('https://api.github.com/repos/' + repo + '/releases/latest', headers={'User-Agent':'iot-security-update-check'})
    with urllib.request.urlopen(request, timeout=15) as response:
        newest = json.load(response)['tag_name'].removeprefix('v')
    print(repo + ': installed=' + current + ', upstream=' + newest)
    if current != newest and state.get(repo) != newest:
        if notifications.notify('IoT update available', repo + ': ' + current + ' -> ' + newest + '. Review security advisories and test before deploying.'):
            state[repo] = newest
# Also detect new Python base builds behind its mutable upstream tag.
base = Path('/opt/iot/Containerfile').read_text()
current_digest = re.search(r'python:3\.13-alpine@(sha256:[a-f0-9]+)', base).group(1)
with urllib.request.urlopen('https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull', timeout=15) as response:
    token = json.load(response)['token']
request = urllib.request.Request('https://registry-1.docker.io/v2/library/python/manifests/3.13-alpine', headers={
    'Authorization': 'Bearer ' + token,
    'Accept': 'application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json'})
with urllib.request.urlopen(request, timeout=15) as response:
    digest = response.headers['Docker-Content-Digest']
    manifest = json.load(response)
# Podman may report the platform manifest rather than the multiarch index digest.
upstream_digests = {digest} | {m['digest'] for m in manifest.get('manifests', [])}
base_matches = current_digest in upstream_digests
print('Python base matches upstream:', base_matches)
if not base_matches and state.get('python-base') != digest:
    if notifications.notify('IoT Python base update', 'A new Python 3.13 Alpine image is available. Review and rebuild the API with an updated digest.'):
        state['python-base'] = digest
state_path.write_text(json.dumps(state))
state_path.chmod(0o600)
