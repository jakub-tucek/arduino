"""Notifications for host maintenance jobs only; Prometheus alerts go directly to ntfy."""
import json
import os
import urllib.request


def notify(title, text):
    print(json.dumps({'event': title, 'message': text}), flush=True)
    url = os.environ.get('NTFY_URL', '')
    if not url:
        print('ntfy delivery is not configured; event recorded in journal', flush=True)
        return False
    if not url.startswith('https://'):
        raise ValueError('NTFY_URL must use HTTPS')
    headers = {'Title': title, 'Priority': 'high', 'Tags': 'warning'}
    if os.environ.get('NTFY_TOKEN'):
        headers['Authorization'] = 'Bearer ' + os.environ['NTFY_TOKEN']
    try:
        request = urllib.request.Request(url, data=text.encode(), headers=headers, method='POST')
        with urllib.request.urlopen(request, timeout=10) as response:
            return 200 <= response.status < 300
    except Exception as error:
        print('ntfy delivery failed: ' + type(error).__name__, flush=True)
        return False
