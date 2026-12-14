from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from beets.util import bytestring_path
from beetsplug.getlrc.plugin import GetLrcPlugin


class DummyItem:
    def __init__(self, path, title='Song', artist='Artist', album='Album', length=180):
        self.path = bytestring_path(path)
        self.title = title
        self.artist = artist
        self.album = album
        self.albumartist = None
        self.year = 2024
        self.length = length
        self.lyrics = None
        self._data = {}

    def get(self, key, default=None):
        return self._data.get(key, default)

    def __setitem__(self, key, value):
        self._data[key] = value

    def __getitem__(self, key):
        return self._data[key]

    def store(self):
        pass


class MockResponse:
    def __init__(self, status_code=200, json_data=None, raise_exc=None):
        self.status_code = status_code
        self._json = json_data or {}
        self._raise = raise_exc

    def raise_for_status(self):
        if self._raise:
            raise self._raise

    def json(self):
        return self._json


def _make_plugin(quiet_import=True):
    plugin = GetLrcPlugin()
    plugin.config['quiet_import'] = quiet_import
    plugin.config['delay'] = 0.0
    plugin.config['workers'] = 1
    plugin.config['search_fallback'] = False
    plugin.config['output_dir'] = ''
    plugin.config['fallback_to_plain'] = False
    plugin.config['fallback_to_plain_lrc'] = False
    return plugin


def test_item_imported_quiet_import_suppresses_output(tmp_path, capsys):
    plugin = _make_plugin(quiet_import=True)
    item = DummyItem(tmp_path / 'track.flac')
    plugin._request_with_retry = lambda url, timeout, retries: MockResponse(
        200, {'syncedLyrics': '[00:01.00] Hello', 'plainLyrics': 'Hello'}
    )

    plugin.item_imported(None, item)

    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == ''
    assert (tmp_path / 'track.lrc').read_text(encoding='utf-8') == '[00:01.00] Hello'


def test_album_imported_quiet_import_suppresses_all_outcomes(tmp_path, capsys, caplog):
    plugin = _make_plugin(quiet_import=True)
    plugin.config['fallback_to_plain_lrc'] = True

    got_item = DummyItem(tmp_path / '01.flac', title='Synced')
    plain_item = DummyItem(tmp_path / '02.flac', title='Plain')
    not_found_item = DummyItem(tmp_path / '03.flac', title='Missing404')
    no_synced_item = DummyItem(tmp_path / '04.flac', title='Instrumental')
    missing_meta_item = DummyItem(tmp_path / '05.flac', title='', length=0)

    def fake_request(url, timeout, retries):
        if 'Synced' in url:
            return MockResponse(200, {'syncedLyrics': '[00:01.00] Line', 'plainLyrics': 'Line'})
        if 'Plain' in url:
            return MockResponse(200, {'syncedLyrics': None, 'plainLyrics': 'Plain text'})
        if 'Missing404' in url:
            resp = MockResponse(404)
            resp.raise_for_status = lambda: (_ for _ in ()).throw(requests.HTTPError(response=resp))
            return resp
        return MockResponse(200, {'syncedLyrics': None, 'plainLyrics': None})

    plugin._request_with_retry = fake_request
    album = Mock()
    album.items.return_value = [
        got_item, plain_item, not_found_item, no_synced_item, missing_meta_item
    ]

    with caplog.at_level('INFO', logger='beets.getlrc'):
        plugin.album_imported(None, album)

    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == ''
    assert [r for r in caplog.records if r.levelno >= 20] == []
    assert (tmp_path / '01.lrc').exists()
    assert (tmp_path / '02.txt').exists()


def test_item_imported_non_quiet_prints_output(tmp_path, capsys):
    plugin = _make_plugin(quiet_import=False)
    item = DummyItem(tmp_path / 'track.flac')
    plugin._request_with_retry = lambda url, timeout, retries: MockResponse(
        200, {'syncedLyrics': '[00:01.00] Hello', 'plainLyrics': 'Hello'}
    )

    plugin.item_imported(None, item)

    captured = capsys.readouterr()
    assert 'Got:' in captured.out


@pytest.mark.parametrize('scenario', [
    'pretend',
    'timeout',
    'http_500',
    'connection_error',
    'request_exception',
    'bad_json',
    'plain_db',
])
def test_fetch_lrc_quiet_suppresses_every_print_branch(tmp_path, capsys, scenario):
    plugin = _make_plugin(quiet_import=True)
    plugin.config['fallback_to_plain'] = True
    item = DummyItem(tmp_path / f'{scenario}.flac')

    def fake_request(url, timeout, retries):
        if scenario == 'timeout':
            raise requests.Timeout('timed out')
        if scenario == 'http_500':
            resp = MockResponse(500)
            resp.raise_for_status = lambda: (_ for _ in ()).throw(requests.HTTPError(response=resp))
            return resp
        if scenario == 'connection_error':
            raise requests.ConnectionError('offline')
        if scenario == 'request_exception':
            raise requests.RequestException('boom')
        if scenario == 'bad_json':
            resp = MockResponse(200)
            resp.json = lambda: (_ for _ in ()).throw(ValueError('invalid json'))
            return resp
        return MockResponse(200, {'syncedLyrics': None, 'plainLyrics': 'Only plain'})

    plugin._request_with_retry = fake_request
    plugin.fetch_lrc(item, pretend=(scenario == 'pretend'), quiet=True)

    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == ''


def test_command_quiet_suppresses_per_track_and_progress_output(tmp_path, capsys):
    plugin = _make_plugin(quiet_import=False)
    plugin.config['stats'] = False
    plugin.config['progress'] = True
    item = DummyItem(tmp_path / 'track.flac')
    plugin._request_with_retry = lambda url, timeout, retries: MockResponse(
        200, {'syncedLyrics': '[00:01.00] Hello', 'plainLyrics': 'Hello'}
    )

    lib = Mock()
    lib.items.return_value = [item]
    opts = SimpleNamespace(
        force=False,
        pretend=False,
        quiet=True,
        stats=False,
        workers=1,
        delay=0.0,
        album=False,
    )

    plugin.command(lib, opts, [])

    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == ''
