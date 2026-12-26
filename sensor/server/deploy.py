#!/usr/bin/python3
"""One rootful Compose deployment entrypoint; secrets stay outside the repository."""
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
import urllib.parse

from dotenv import dotenv_values
import yaml

SOURCE = Path(__file__).resolve().parent
TARGET = Path('/opt/iot')
OPS = Path('/root/iot')
TELEGRAM = Path('/etc/jt-notify')
COMPOSE = '/opt/podman-compose/bin/podman-compose'
FILES = ['app.py', 'healthcheck.py', 'Containerfile', '.dockerignore', 'compose.yml', 'prometheus.yml',
         'alerts.yml', 'alertmanager.yml.example', 'deploy.py', 'backup.py',
         'check-updates.py', 'notify.py', 'homepage.html']
OLD_UNITS = ['iot-monitor.timer', 'iot-monitor.service', 'iot-temperature.timer', 'iot-temperature.service']
OLD_FILES = ['monitor.py', 'temperature-alerts.py', 'apply-limits.sh']


def environment(path):
    return {key: value for key, value in dotenv_values(path, interpolate=False).items() if value is not None}


def run(*args, cwd=None):
    # Compose prints full environment arguments; never emit them to journal/terminal.
    result = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        output = result.stdout
        for path in [TARGET / '.env', OPS / 'notifications.env', OPS / 'monitor.env']:
            if path.exists():
                for value in environment(path).values():
                    if len(value) > 4:
                        output = output.replace(value, '[REDACTED]')
        print(output[-4000:], flush=True)
        raise RuntimeError('Command failed: ' + args[0])
    return result.stdout


def secret(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    content = value + '\n'
    if not path.exists() or path.read_text() != content:
        path.write_text(content)
    path.chmod(0o640)
    os.chown(path, 0, 65534)  # Mounted only into explicitly permitted containers.


def render_secrets():
    config_path = TARGET / '.env'
    config = environment(config_path)
    for name in ['PUBLIC_URL', 'API_KEY', 'GRAFANA_PASSWORD']:
        if not config.get(name):
            raise RuntimeError('Missing private setting: ' + name)
    if not config.get('GRAFANA_METRICS_PASSWORD'):
        with config_path.open('a') as handle:
            handle.write('\nGRAFANA_METRICS_PASSWORD=' + secrets.token_urlsafe(32) + '\n')
        config_path.chmod(0o600)
        config = environment(config_path)
    notifications_path = OPS / 'notifications.env'
    if not notifications_path.exists() and (OPS / 'monitor.env').exists():
        old = environment(OPS / 'monitor.env')
        notifications_path.write_text('NTFY_URL=' + old.get('NTFY_URL', '') + '\nNTFY_TOKEN=' + old.get('NTFY_TOKEN', '') + '\n')
        notifications_path.chmod(0o600)
    settings = environment(notifications_path)
    url = urllib.parse.urlsplit(settings.get('NTFY_URL', ''))
    if url.scheme != 'https' or not url.hostname or url.username or url.password:
        raise RuntimeError('Configure a private HTTPS NTFY_URL in /root/iot/notifications.env')
    query = dict(urllib.parse.parse_qsl(url.query))
    query['template'] = 'alertmanager'
    endpoint = urllib.parse.urlunsplit(url._replace(query=urllib.parse.urlencode(query)))
    secret(TARGET / 'private/ntfy-url', endpoint)
    secret(TARGET / 'private/ntfy-token', settings.get('NTFY_TOKEN', ''))
    secret(TARGET / 'private/grafana-metrics-password', config['GRAFANA_METRICS_PASSWORD'])
    secret(TARGET / 'private/telegram-token', (TELEGRAM / 'token').read_text().strip())
    telegram = json.loads((TELEGRAM / 'config.json').read_text())
    am = (TARGET / 'alertmanager.yml.example').read_text()
    am = am.replace('TELEGRAM_CHAT_ID', str(telegram['chat_id']))
    am = am.replace('TELEGRAM_THREAD_ID', str(telegram['topics']['alerts']))
    if settings.get('NTFY_TOKEN'):
        am = am.replace('        # NTFY_AUTH_CONFIG', '        http_config:\n          authorization:\n            type: Bearer\n            credentials_file: /run/secrets/ntfy-token')
    (TARGET / 'alertmanager.yml').write_text(am)
    return config


def iot_block(text, host):
    match = re.search(r'^' + re.escape(host) + r'\s*\{', text, flags=re.MULTILINE)
    if not match:
        raise RuntimeError('IoT site block not found; merge the public example into Caddy first')
    level = 1
    pos = match.end()
    while level and pos < len(text):
        if text[pos] == '{':
            level += 1
        elif text[pos] == '}':
            level -= 1
        pos += 1
    if level:
        raise RuntimeError('Unbalanced Caddy site block')
    return match.start(), pos


def configure_caddy(config):
    url = urllib.parse.urlsplit(config['PUBLIC_URL'])
    host = url.hostname or ''
    if url.scheme != 'https' or not re.fullmatch(r'[A-Za-z0-9.-]+', host):
        raise RuntimeError('PUBLIC_URL must be a plain HTTPS hostname')
    path = Path('/etc/caddy/Caddyfile')
    text = path.read_text()
    start, end = iot_block(text, host)
    hash_path = OPS / 'gateway-auth.hash'
    if not hash_path.exists():
        match = re.search(r'admin\s+(\$2[aby]\$\S+)', text[start:end])
        if not match:
            raise RuntimeError('Gateway auth hash missing; configure /root/iot/gateway-auth.hash')
        hash_path.write_text(match.group(1) + '\n')
        hash_path.chmod(0o600)
    auth_hash = hash_path.read_text().strip()
    if not re.fullmatch(r'\$2[aby]\$\d\d\$[./A-Za-z0-9]{53}', auth_hash):
        raise RuntimeError('Invalid gateway bcrypt hash')
    template = (TARGET / 'Caddyfile.template').read_text()
    first, last = iot_block(template, 'iot.example.com')
    site = template[first:last].replace('iot.example.com', host).replace('<caddy-hashed-password>', auth_hash)
    previous = text
    path.write_text(text[:start] + site + text[end:])
    try:
        run('caddy', 'validate', '--config', str(path))
    except Exception:
        path.write_text(previous)
        raise
    page = Path('/var/www/iot/index.html')
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text((TARGET / 'homepage.html').read_text().replace('__IOT_HOST__', host))
    page.chmod(0o644)


def wait_healthy():
    names = ['iot_api_1', 'iot_prometheus_1', 'iot_grafana_1', 'iot_alertmanager_1', 'iot_node-exporter_1']
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        if all(run('podman', 'inspect', name, '--format', '{{.State.Health.Status}}').strip() == 'healthy' for name in names):
            print('All five backends healthy.', flush=True)
            return
        time.sleep(3)
    raise RuntimeError('Backend health checks did not all pass; inspect container logs')


def deploy():
    version = run(COMPOSE, 'version')
    match = re.search(r'podman-compose version (\d+)\.(\d+)', version)
    if not match or tuple(map(int, match.groups())) < (1, 6):
        raise RuntimeError('Podman Compose >=1.6 is required for native PID limits')
    backup = OPS / 'deploy-backups' / datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')
    backup.mkdir(parents=True, mode=0o700)
    for name in FILES + OLD_FILES + ['alertmanager.yml']:
        if (TARGET / name).exists():
            shutil.copy2(TARGET / name, backup / name)
    shutil.copy2('/etc/caddy/Caddyfile', backup / 'Caddyfile')
    run('/usr/bin/python3', str(SOURCE / 'backup.py'))
    for name in FILES:
        if SOURCE / name != TARGET / name:
            shutil.copy2(SOURCE / name, TARGET / name)
    if SOURCE != TARGET:
        shutil.copytree(SOURCE / 'grafana', TARGET / 'grafana', dirs_exist_ok=True)
        shutil.copy2(SOURCE.parent / 'gateway/Caddyfile.example', TARGET / 'Caddyfile.template')
    config = render_secrets()
    if (OPS / 'monitor.env').exists():
        shutil.copy2(OPS / 'monitor.env', backup / 'monitor.env')
        (OPS / 'monitor.env').unlink()
    # Stop legacy alert jobs before activating the replacement to avoid duplicate messages.
    for unit in OLD_UNITS:
        path = Path('/etc/systemd/system') / unit
        if path.exists():
            run('systemctl', 'disable', '--now', unit)
            shutil.copy2(path, backup / unit)
            path.unlink()
    for name in OLD_FILES:
        (TARGET / name).unlink(missing_ok=True)
    for name in ['state.json', 'temperature.json']:
        path = Path('/var/lib/iot-monitor') / name
        if path.exists():
            shutil.copy2(path, backup / name)
            path.unlink()
    for path in [Path('/etc/systemd/system/iot-stack.service.d/limits.conf'),
                 Path('/etc/containers/containers.conf.d/90-iot-limits.conf')]:
        if path.exists():
            shutil.copy2(path, backup / path.name)
            path.unlink()
    for name in ['iot-stack.service', 'iot-backup.service', 'iot-backup.timer', 'iot-updates.service', 'iot-updates.timer']:
        shutil.copy2(SOURCE / 'systemd' / name, Path('/etc/systemd/system') / name)
    logdir = Path('/var/log/caddy')
    logdir.mkdir(exist_ok=True)
    shutil.chown(logdir, user='caddy', group='caddy')
    logdir.chmod(0o750)
    hardening = Path('/etc/systemd/system/caddy.service.d/hardening.conf')
    hardening.parent.mkdir(parents=True, exist_ok=True)
    desired_hardening = (SOURCE / 'caddy-hardening.conf.example').read_bytes()
    restart_caddy = not hardening.exists() or hardening.read_bytes() != desired_hardening
    hardening.write_bytes(desired_hardening)
    shutil.copy2(SOURCE / 'caddy-auth.conf.example', '/etc/fail2ban/filter.d/iot-caddy-auth.conf')
    shutil.copy2(SOURCE / 'caddy-auth.local.example', '/etc/fail2ban/jail.d/iot-caddy-auth.local')
    run('fail2ban-client', '-t')
    run('fail2ban-client', 'reload')
    run('systemctl', 'daemon-reload')
    Path('/var/lib/iot-host-root').mkdir(exist_ok=True, mode=0o755)
    run(COMPOSE, 'up', '-d', '--build', cwd=TARGET)
    network = json.loads(run('podman', 'network', 'inspect', 'iot_default'))[0]
    interface = network['network_interface']
    route = run('ip', 'route', 'get', '1.1.1.1')
    outward = re.search(r'\bdev\s+(\S+)', route).group(1)
    am_ip = yaml.safe_load((TARGET / 'compose.yml').read_text())['services']['alertmanager']['networks']['default']['ipv4_address']
    # Reconcile only project-owned rules; do not accumulate stale interface/IP rules.
    owned = ['IoT container DNS', 'IoT internal services', 'IoT Alertmanager ntfy HTTPS']
    numbered = run('ufw', 'status', 'numbered')
    remove = []
    for line in numbered.splitlines():
        if any(line.rstrip().endswith('# ' + comment) for comment in owned):
            match = re.match(r'^\[\s*(\d+)\]', line)
            if match:
                remove.append(int(match.group(1)))
    for number in sorted(remove, reverse=True):
        run('ufw', '--force', 'delete', str(number))
    for protocol in ['udp', 'tcp']:
        run('ufw', 'allow', 'in', 'on', interface, 'from', network['subnets'][0]['subnet'],
            'to', network['subnets'][0]['gateway'], 'port', '53', 'proto', protocol,
            'comment', 'IoT container DNS')
    subnet = network['subnets'][0]['subnet']
    run('ufw', 'route', 'allow', 'in', 'on', interface, 'out', 'on', interface,
        'from', subnet, 'to', subnet, 'comment', 'IoT internal services')
    run('ufw', 'route', 'allow', 'in', 'on', interface, 'out', 'on', outward,
        'proto', 'tcp', 'from', am_ip, 'to', 'any', 'port', '443',
        'comment', 'IoT Alertmanager ntfy HTTPS')
    # Changes to bind-mounted config contents do not always recreate containers.
    run('podman', 'kill', '--signal', 'HUP', 'iot_prometheus_1', 'iot_alertmanager_1')
    wait_healthy()
    run('podman', 'exec', 'iot_prometheus_1', 'promtool', 'check', 'config', '/etc/prometheus/prometheus.yml')
    run('podman', 'exec', 'iot_alertmanager_1', 'amtool', 'check-config', '/etc/alertmanager/alertmanager.yml')
    configure_caddy(config)
    run('systemctl', 'restart' if restart_caddy else 'reload', 'caddy')
    dropins = Path('/etc/systemd/system/iot-stack.service.d')
    if dropins.exists() and not any(dropins.iterdir()):
        dropins.rmdir()
    run('systemctl', 'enable', 'iot-stack.service', 'iot-backup.timer', 'iot-updates.timer')
    run('systemctl', 'start', 'iot-backup.timer', 'iot-updates.timer')
    print('Deployment complete. Config rollback snapshot: ' + str(backup), flush=True)


def main():
    if os.geteuid() != 0:
        raise SystemExit('Run using sudo; rootful Podman and host service configuration require it')
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--start', action='store_true')
    mode.add_argument('--stop', action='store_true')
    args = parser.parse_args()
    if args.start:
        render_secrets()
        Path('/var/lib/iot-host-root').mkdir(exist_ok=True, mode=0o755)
        run(COMPOSE, 'up', '-d', cwd=TARGET)
    elif args.stop:
        run(COMPOSE, 'stop', cwd=TARGET)
    else:
        if SOURCE == TARGET:
            raise SystemExit('Run the full deployment from the repository, not the runtime copy')
        deploy()


if __name__ == '__main__':
    main()
