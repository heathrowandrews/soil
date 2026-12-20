#!/usr/bin/env python3
"""Stdio-to-HTTP bridge for MCP clients connecting to a local Soil server."""
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_URL = 'http://127.0.0.1:18932/mcp'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Redirects are not allowed.')


def load_token():
    raw = os.environ.get('SOIL_TOKEN', '').strip()
    if raw:
        return raw
    token_file = os.environ.get('SOIL_TOKEN_FILE', '').strip()
    if token_file:
        path = Path(token_file).expanduser()
        raw = path.read_text(encoding='utf-8').strip()
        if raw and '\n' not in raw and '\r' not in raw:
            return raw
    raise ValueError('Set SOIL_TOKEN or SOIL_TOKEN_FILE before starting the bridge.')


def validate_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError('SOIL_URL must use http or https.')
    if parsed.hostname not in ('127.0.0.1', 'localhost', '::1') and os.environ.get('SOIL_ALLOW_REMOTE') != '1':
        raise ValueError('SOIL_URL must point to loopback unless SOIL_ALLOW_REMOTE=1 is set.')
    return url


def main():
    url = validate_url(os.environ.get('SOIL_URL', DEFAULT_URL))
    token = load_token()
    opener = urllib.request.build_opener(NoRedirect())
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        req = urllib.request.Request(
            url,
            data=text.encode('utf-8'),
            headers={
                'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + token,
            },
            method='POST',
        )
        try:
            with opener.open(req, timeout=15) as resp:
                body = resp.read()
                if body:
                    sys.stdout.write(body.decode('utf-8') + '\n')
                    sys.stdout.flush()
        except urllib.error.HTTPError as err:
            payload = err.read().decode('utf-8', errors='replace')
            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'error': {'code': -32000, 'message': payload or f'HTTP {err.code}'}}) + '\n')
            sys.stdout.flush()
        except Exception as err:
            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'error': {'code': -32000, 'message': str(err)}}) + '\n')
            sys.stdout.flush()


if __name__ == '__main__':
    main()
