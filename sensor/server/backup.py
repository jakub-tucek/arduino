#!/usr/bin/python3
"""Consistent daily SQLite backups; retains seven days on this host."""
import datetime
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess

root = Path('/root/iot/daily-backups')
root.mkdir(parents=True, exist_ok=True, mode=0o700)
today = root / datetime.date.today().isoformat()
today.mkdir(exist_ok=True, mode=0o700)
for volume, filename in [('readings', 'readings.sqlite'), ('dashboards', 'grafana.db')]:
    path = subprocess.check_output(['podman', 'volume', 'inspect', 'iot_' + volume,
                                    '--format', '{{.Mountpoint}}'], text=True).strip()
    target = today / filename
    with sqlite3.connect(f'file:{path}/{filename}?mode=ro', uri=True) as source, sqlite3.connect(target) as dest:
        source.backup(dest, pages=256, sleep=0.1)
        if dest.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('Backup verification failed')
    target.chmod(0o600)
cutoff = datetime.date.today() - datetime.timedelta(days=6)
for path in root.iterdir():
    if path.is_dir() and not path.is_symlink() and re.fullmatch(r'\d{4}-\d{2}-\d{2}', path.name):
        if datetime.date.fromisoformat(path.name) < cutoff:
            shutil.rmtree(path)
print('SQLite and Grafana database backups verified. Local backups are not disaster recovery.')
