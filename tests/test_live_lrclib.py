#!/usr/bin/env python3
"""Live smoke test against lrclib.net. Skipped unless GETLRC_LIVE=1.

Sends two real requests (one /api/get, one /api/search) with the plugin's
identification headers and asserts the API accepts them (no 401).
"""

import os
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from beetsplug.getlrc.plugin import GetLrcPlugin


def test_live_lrclib():
    if not os.environ.get('GETLRC_LIVE'):
        print('SKIP live lrclib test (set GETLRC_LIVE=1 to run)')
        return
    plugin = GetLrcPlugin()
    headers = plugin._build_headers()

    params = urllib.parse.urlencode({
        'artist_name': 'Borislav Slavov',
        'track_name': 'I Want to Live',
        'duration': 233,
    })
    import requests
    r = requests.get('https://lrclib.net/api/get?' + params,
                     headers=headers, timeout=30)
    assert r.status_code in (200, 404), f'unexpected {r.status_code}: {r.text[:200]}'
    print(f'  PASS /api/get -> {r.status_code}')

    params = urllib.parse.urlencode({'q': 'still alive'})
    r = requests.get('https://lrclib.net/api/search?' + params,
                     headers=headers, timeout=30)
    assert r.status_code == 200, f'unexpected {r.status_code}: {r.text[:200]}'
    print(f'  PASS /api/search -> {r.status_code}')
    print('Live lrclib tests passed')


if __name__ == '__main__':
    test_live_lrclib()