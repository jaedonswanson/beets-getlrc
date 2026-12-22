#!/usr/bin/env python3
"""Tests for lrclib client identification headers and 429/503 Retry-After handling."""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from beetsplug.getlrc.plugin import GetLrcPlugin


class FakeCfg:
    """Minimal stand-in for beets config when testing header building."""

    def __init__(self, values):
        self.values = values

    def __getitem__(self, key):
        return self.values[key]


def test_default_headers():
    """Default UA identifies beets-getlrc; no app/key headers unless configured."""
    plugin = GetLrcPlugin()
    headers = plugin._build_headers()
    ua = headers.get('User-Agent', '')
    assert ua.startswith('beets-getlrc'), ua
    assert 'github.com/jaedonswanson/beets-getlrc' in ua, ua
    assert 'Lrclib-App-Id' not in headers, headers
    assert 'Lrclib-Api-Key' not in headers, headers
    print('  PASS default headers')


def test_custom_headers():
    """Configured user_agent/app_id/api_key map to the right headers."""
    plugin = GetLrcPlugin()
    plugin.config = FakeCfg({
        'user_agent': 'MyApp 1.0 (https://example.com)',
        'app_id': 'app123',
        'api_key': 'secret456',
    })
    assert plugin._build_headers() == {
        'User-Agent': 'MyApp 1.0 (https://example.com)',
        'Lrclib-App-Id': 'app123',
        'Lrclib-Api-Key': 'secret456',
    }
    print('  PASS custom headers')


def test_headers_sent_on_request():
    """_request_with_retry attaches the headers to requests.get."""
    plugin = GetLrcPlugin()
    with patch('beetsplug.getlrc.plugin.requests.get',
               return_value=Mock(status_code=200)) as mock_get:
        plugin._request_with_retry('https://example.com/api/get', 30, 3)
    headers = mock_get.call_args[1]['headers']
    assert headers['User-Agent'].startswith('beets-getlrc'), headers
    print('  PASS headers sent on request')


def test_retry_after_honored():
    """429 sleeps Retry-After seconds plus up to 30% jitter, then retries."""
    plugin = GetLrcPlugin()
    throttled = Mock(status_code=429)
    throttled.headers = {'Retry-After': '2'}
    ok = Mock(status_code=200)
    with patch('beetsplug.getlrc.plugin.requests.get', side_effect=[throttled, ok]):
        with patch('beetsplug.getlrc.plugin.time.sleep') as mock_sleep:
            resp = plugin._request_with_retry('https://example.com/x', 30, 3)
    assert resp is ok
    assert mock_sleep.call_count == 1, mock_sleep.call_args_list
    waited = mock_sleep.call_args[0][0]
    assert 2 <= waited <= 2.6, waited  # Retry-After 2 + up to 30% jitter
    print('  PASS Retry-After honored with jitter')


def test_no_retry_on_401():
    """401 (bad app id/key) is returned, not retried."""
    plugin = GetLrcPlugin()
    resp = Mock(status_code=401)
    with patch('beetsplug.getlrc.plugin.requests.get', return_value=resp) as mock_get:
        out = plugin._request_with_retry('https://example.com/x', 30, 3)
    assert out is resp
    assert mock_get.call_count == 1
    print('  PASS 401 not retried')


def main():
    print('=' * 60)
    print('TEST: Client identification + Retry-After')
    print('=' * 60)
    failures = 0
    for test in (test_default_headers, test_custom_headers,
                 test_headers_sent_on_request, test_retry_after_honored,
                 test_no_retry_on_401):
        try:
            test()
        except AssertionError as e:
            failures += 1
            print(f'  FAIL {test.__name__}: {e}')
    if failures:
        print(f'{failures} failure(s)')
        sys.exit(1)
    print('All client identification tests passed')


if __name__ == '__main__':
    main()