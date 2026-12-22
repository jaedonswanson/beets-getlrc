"""Beets plugin to fetch synced .lrc lyrics from lrclib.net."""

from beets import config
from beets.plugins import BeetsPlugin
from beets.ui import Subcommand, decargs
from beets.util import displayable_path, bytestring_path, syspath
import requests
import urllib.parse
import os
import logging
import random
import time
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta


class _C:
    """ANSI color codes (colorblind-friendly palette)."""
    GREEN = '\033[92m'   # Green success color
    RED = '\033[95m'     # Magenta-like action/error color
    YELLOW = '\033[93m'  # Warning color
    BLUE = '\033[94m'    # Informational color
    CYAN = '\033[96m'    # Highlight color
    MAGENTA = '\033[95m' # Error/notice color
    GREY = '\033[90m'    # Dim background / unfilled bar
    BOLD = '\033[1m'
    RESET = '\033[0m'


class Stats:
    """Thread-safe fetch result counters."""
    def __init__(self):
        self._lock = threading.Lock()
        self.got = 0
        self.found = 0
        self.plain = 0
        self.skipped = 0
        self.not_found = 0
        self.no_synced = 0
        self.missing_meta = 0
        self.errors = 0
        self.cached = 0

    def add(self, field):
        with self._lock:
            setattr(self, field, getattr(self, field) + 1)
    @property
    def total(self):
        with self._lock:
            return (self.got + self.found + self.plain + self.skipped + self.not_found +
                    self.no_synced + self.missing_meta + self.errors + self.cached)

    def print_summary(self, use_color=False):
        c = _C if use_color else type('_NoColor', (), {k: '' for k in dir(_C) if not k.startswith('_')})()
        lines = [
            '',
            f"{c.BOLD}{'─'*50}{c.RESET}",
            f"  {c.GREEN}{'Created (.lrc):':<20}{c.RESET} {self.got + self.found}",
            f"  {c.GREEN}{'Plain lyrics:':<20}{c.RESET} {self.plain}",
            f"  {'Skipped (exists):':<20} {self.skipped}",
            f"  {'Cached skip:':<20} {self.cached}",
            f"  {c.RED}{'Not found (404):':<20}{c.RESET} {self.not_found}",
            f"  {c.RED}{'No synced lyrics:':<20}{c.RESET} {self.no_synced}",
            f"  {c.YELLOW}{'Missing metadata:':<20}{c.RESET} {self.missing_meta}",
            f"  {c.RED}{'Errors:':<20}{c.RESET} {self.errors}",
            f"{c.BOLD}{'─'*50}{c.RESET}",
            f"  {c.BOLD}{'Total processed:':<20}{c.RESET} {self.total}",
        ]
        print('\n'.join(lines))


class Progress:
    """Thread-safe terminal progress counter."""
    def __init__(self, total, use_color=False, enabled=True):
        self.total = total
        self.current = 0
        self.enabled = enabled
        self.use_color = use_color
        self._lock = threading.Lock()
        self._start_time = time.monotonic()

    def increment(self):
        if not self.enabled:
            return 0
        with self._lock:
            self.current += 1
            return self.current

    def _format_elapsed(self, seconds):
        minutes, seconds = divmod(int(seconds), 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def prefix(self, current=None):
        c = _C if self.use_color else type('_NoColor', (), {k: '' for k in dir(_C) if not k.startswith('_')})()
        with self._lock:
            current = self.current if current is None else current
            total = self.total
        elapsed = time.monotonic() - self._start_time
        bar_len = 10
        filled = int((current / total) * bar_len) if total else bar_len
        percent = int((current / total) * 100) if total else 100
        filled_part = f"{c.GREEN}{'█' * filled}{c.RESET}"
        empty_part = f"{c.GREY}{'-' * (bar_len - filled)}{c.RESET}"
        bar = filled_part + empty_part
        return f"{c.BOLD}[{current:04d}/{total:04d}] [{bar}] {percent:3d}% {self._format_elapsed(elapsed)}{c.RESET} "

    def log(self, message, count=None):
        print(message, flush=True)

    def finish(self):
        if self.enabled:
            sys.stdout.write("\n")
            sys.stdout.flush()


class GetLrcPlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self._log = logging.getLogger('beets.getlrc')
        self._use_color = sys.stderr.isatty() and not os.environ.get('NO_COLOR')

        self.config.add({
            'auto': True,
            'overwrite': False,
            'timeout': 30,
            'retries': 3,
            'delay': 0.2,
            'cache_results': True,
            'recheck_days': 30,
            'stats': True,
            'fallback_to_plain': False,
            'fallback_to_plain_lrc': False,
            'search_fallback': True,
            'workers': 4,
            'progress': True,
            'quiet_import': False,
            'user_agent': '',
            'app_id': '',
            'api_key': '',
            'output_dir': '',
            'sidecar_extensions': ['.lrc', '.txt'],
        })

        # Populate sidecar extensions from config, ensuring all start with '.'
        exts = self.config['sidecar_extensions'].get(list) or ['.lrc', '.txt']
        self._sidecar_exts = [e if e.startswith('.') else f'.{e}' for e in exts]

        if self.config['auto']:
            self.register_listener('item_imported', self.item_imported)
            self.register_listener('album_imported', self.album_imported)
            # Move .lrc sidecar files when items are moved by beets
            self.register_listener('item_moved', self.item_moved)
            # Move .lrc sidecar files when albums (directories) are moved
            self.register_listener('album_moved', self.album_moved)

    def _validate_and_constrain_workers(self, workers):
        """Ensure worker count is reasonable and within system limits."""
        MIN_WORKERS = 1
        MAX_WORKERS = 64
        
        if workers < MIN_WORKERS:
            self._log.warning(f'Workers {workers} is below minimum, using {MIN_WORKERS}')
            return MIN_WORKERS
        
        if workers > MAX_WORKERS:
            self._log.warning(f'Workers {workers} exceeds recommended max of {MAX_WORKERS}, clamping to {MAX_WORKERS}')
            return MAX_WORKERS
        
        return workers

    def _safe_name(self, val):
        """Sanitize a string for use in a filesystem path."""
        val = str(val)
        for ch in '/\\:?*"<>|':
            val = val.replace(ch, '-')
        return val

    def _expand_output_dir(self, template, item):
        """Replace simple template tokens in output_dir."""
        replacements = {
            '{albumartist}': self._safe_name(item.albumartist or item.artist or 'Unknown'),
            '{artist}': self._safe_name(item.artist or 'Unknown'),
            '{album}': self._safe_name(item.album or 'Unknown Album'),
            '{title}': self._safe_name(item.title or 'Unknown'),
            '{year}': self._safe_name(item.year or '0000'),
        }
        path = os.path.expanduser(template)
        for key, val in replacements.items():
            path = path.replace(key, val)
        return path

    def _fmt(self, status, item, color=''):
        """Format a log line: Status + Artist - Album - Title."""
        if item is None:
            return f"{status}: (unknown item)"
        artist = item.albumartist or item.artist or 'Unknown'
        album = item.album or 'Unknown Album'
        title = item.title or 'Unknown'

        if self._use_color and color:
            return (
                f"{color}{status}:{_C.RESET} "
                f"{_C.BLUE}{artist} - {album}{_C.RESET} - {title}"
            )
        return f"{status}: {artist} - {album} - {title}"

    def _print(self, status, item, color='', progress=None, progress_count=None, quiet=False):
        """Print directly to stdout with color (bypasses beets logging)."""
        if quiet:
            return

        artist = item.albumartist or item.artist or 'Unknown'
        album = item.album or 'Unknown Album'
        title = item.title or 'Unknown'
        prefix = progress.prefix(progress_count) if progress else ''
        message = (
            f"{prefix}{color}{status}:{_C.RESET} "
            f"{_C.BLUE}{artist}{_C.RESET} - "
            f"{_C.MAGENTA}{album}{_C.RESET} - "
            f"{_C.CYAN}{title}{_C.RESET}"
        ) if self._use_color and color else f"{prefix}{status}: {artist} - {album} - {title}"

        if progress:
            progress.log(message, progress_count)
        else:
            print(message, flush=True)

    def commands(self):
        cmd = Subcommand('getlrc',
                         help='Fetch synced .lrc lyrics from lrclib.net')
        cmd.parser.add_option('-f', '--force', action='store_true',
                              dest='force', help='Overwrite existing .lrc files')
        cmd.parser.add_option('-a', '--album', action='store_true',
                              dest='album', help='Match albums instead of tracks')
        cmd.parser.add_option('-p', '--pretend', action='store_true',
                              dest='pretend', help='Show what would be fetched without writing')
        cmd.parser.add_option('-q', '--quiet', action='store_true',
                              dest='quiet', help='Suppress per-track output and progress display')
        cmd.parser.add_option('-w', '--workers', type='int',
                              dest='workers', help='Number of concurrent fetch workers')
        cmd.parser.add_option('--delay', type='float',
                              dest='delay', help='Delay in seconds between lookups')
        cmd.parser.add_option('-s', '--stats', action='store_true',
                              dest='stats', help='Print summary stats when done')
        cmd.func = self.command
        return [cmd]

    def _build_headers(self):
        """lrclib client identification headers (https://lrclib.net/docs#implementation-requirements)."""
        ua = str(self.config['user_agent']).strip()
        if not ua:
            try:
                from importlib.metadata import version
                ver = version('beets-getlrc')
            except Exception:
                ver = ''
            ua = f'beets-getlrc {ver}'.strip() + ' (https://github.com/jaedonswanson/beets-getlrc)'
        headers = {'User-Agent': ua}
        app_id = str(self.config['app_id']).strip()
        if app_id:
            headers['Lrclib-App-Id'] = app_id
        api_key = str(self.config['api_key']).strip()
        if api_key:
            headers['Lrclib-Api-Key'] = api_key
        return headers

    def _retry_after(self, response):
        """Retry-After seconds plus up to 30% jitter, per lrclib rate-limit docs."""
        try:
            wait = float(response.headers.get('Retry-After', 1))
        except (TypeError, ValueError):
            wait = 1.0
        return wait + random.uniform(0, 0.3 * wait)

    def _request_with_retry(self, url, timeout, retries):
        if retries < 1:
            retries = 1
        for attempt in range(1, retries + 1):
            try:
                response = requests.get(url, timeout=timeout, headers=self._build_headers())
            except (requests.Timeout, requests.ConnectionError, requests.RequestException) as e:
                if attempt == retries:
                    raise
                wait = 2 ** attempt
                self._log.debug(f'Attempt {attempt} failed ({e}), retrying in {wait}s...')
                time.sleep(wait)
                continue
            if response.status_code in (429, 503) and attempt < retries:
                wait = self._retry_after(response)
                self._log.debug(f'HTTP {response.status_code}, retrying in {wait:.1f}s...')
                time.sleep(wait)
                continue
            return response

    def _pick_best_synced(self, records, artist, title, album, duration):
        """Strict match: exact artist, title, and album, then closest duration.

        Only used to pick among /api/search candidates when /api/get
        returned a plain-only record for the same query.
        """
        MAX_DURATION_DIFF = 3  # seconds

        def norm(s):
            return (s or '').strip().casefold()

        artist_n = norm(artist)
        title_n = norm(title)
        album_n = norm(album)

        candidates = []
        for rec in records:
            synced = rec.get('syncedLyrics')
            if not synced or synced in (None, 'null', 'None') or rec.get('instrumental'):
                continue
            if norm(rec.get('artistName')) != artist_n:
                continue
            if norm(rec.get('trackName')) != title_n:
                continue
            if norm(rec.get('albumName')) != album_n:
                continue
            rec_duration = rec.get('duration')
            if not duration or not rec_duration:
                continue
            diff = abs(rec_duration - duration)
            if diff > MAX_DURATION_DIFF:
                continue
            candidates.append((diff, rec))
        if not candidates:
            return None
        candidates.sort(key=lambda c: c[0])
        return candidates[0][1]

    def _search_synced(self, artist, title, album, duration, timeout, retries):
        """/api/search fallback for when /api/get returns a plain-only record."""
        params = {'artist_name': artist, 'track_name': title}
        url = 'https://lrclib.net/api/search?' + urllib.parse.urlencode(params)
        response = self._request_with_retry(url, timeout, retries)
        response.raise_for_status()
        return self._pick_best_synced(response.json(), artist, title, album, duration)

    def _should_skip_cached(self, item, force):
        if force or not self.config['cache_results'].get(bool):
            return False
        # Support both mapping-style items (item['key']) and attribute-style
        try:
            status = item.get('getlrc_status')
        except Exception:
            status = getattr(item, 'getlrc_status', None)
        try:
            checked_str = item.get('getlrc_checked')
        except Exception:
            checked_str = getattr(item, 'getlrc_checked', None)
        if not status or not checked_str:
            return False
        if status in ("got", "found", "exists"):
            return False
        try:
            checked = datetime.fromisoformat(checked_str)
            recheck = timedelta(days=self.config['recheck_days'].get(int))
            if datetime.now() - checked < recheck:
                self._log.debug(self._fmt(f'Cached skip ({status})', item))
                return True
        except ValueError:
            pass
        return False

    def _update_cache(self, item, status):
        if not self.config['cache_results'].get(bool):
            return
        # Prefer mapping-style assignment, fall back to attributes
        ts = datetime.now().isoformat()
        try:
            item['getlrc_status'] = status
            item['getlrc_checked'] = ts
        except Exception:
            try:
                setattr(item, 'getlrc_status', status)
                setattr(item, 'getlrc_checked', ts)
            except Exception:
                # Can't cache on this item type
                pass
        # Call store() if available
        try:
            if hasattr(item, 'store') and callable(item.store):
                item.store()
        except Exception:
            # Ignore store errors; caching is best-effort
            pass

    def _get_lrc_path(self, item, ext):
        """Determine the .lrc file path, respecting output_dir config."""
        output_template = str(self.config['output_dir']).strip() if self.config['output_dir'] else ''
        if output_template and output_template.lower() != 'none':
            lrc_basename = os.path.splitext(os.path.basename(displayable_path(item.path)))[0] + ext
            dir_path = self._expand_output_dir(output_template, item)
            if not os.path.isabs(dir_path):
                dir_path = os.path.abspath(dir_path)
            os.makedirs(dir_path, exist_ok=True)
            return bytestring_path(os.path.join(dir_path, lrc_basename))

        # Default: trust beets' already-normalized path and just swap the extension.
        # If item.path is relative, resolve it against the library directory.
        item_path = item.path
        if not os.path.isabs(item_path):
            library_dir = bytestring_path(config['directory'].as_filename())
            item_path = os.path.join(library_dir, item_path)
        item_path = os.path.normpath(item_path)
        return os.path.splitext(item_path)[0] + bytestring_path(ext)

    def fetch_lrc(self, item, force=False, pretend=False, stats=None, progress=None, progress_count=None, quiet=False):
        matched_via_search = False
        try:
            lrc_path = self._get_lrc_path(item, '.lrc')
            plain_path = self._get_lrc_path(item, '.txt')

            if not force and (os.path.exists(syspath(lrc_path)) or os.path.exists(syspath(plain_path))):
                self._log.debug(self._fmt('Skip (exists)', item))
                self._update_cache(item, 'exists')
                if stats:
                    stats.add('skipped')
                return False

            if self._should_skip_cached(item, force):
                if stats:
                    stats.add('cached')
                return False

            artist = item.albumartist or item.artist or 'Unknown'
            title = item.title or 'Unknown'
            duration = int(item.length) if item.length else None

            if not item.title or not duration:
                if quiet:
                    self._log.debug(self._fmt('Skip (missing metadata)', item))
                else:
                    self._log.warning(self._fmt('Skip (missing metadata)', item, _C.YELLOW))
                self._update_cache(item, 'missing')
                if stats:
                    stats.add('missing_meta')
                return False

            params = {
                'artist_name': artist,
                'track_name': title,
                'duration': duration,
            }
            url = 'https://lrclib.net/api/get?' + urllib.parse.urlencode(params)

            if pretend:
                self._print('Would fetch', item, _C.CYAN, progress=progress, progress_count=progress_count, quiet=quiet)
                return True

            timeout = self.config['timeout'].get(int)
            retries = self.config['retries'].get(int)
            
            # Store status code separately to ensure we always have it for error reporting
            response_status = None

            try:
                self._log.debug(self._fmt('Querying lrclib', item))
                response = self._request_with_retry(url, timeout, retries)
                response_status = response.status_code  # Capture before raise_for_status()
                response.raise_for_status()
                data = response.json()
            except requests.Timeout:
                self._print('Timeout', item, _C.YELLOW, progress=progress, progress_count=progress_count, quiet=quiet)
                self._update_cache(item, 'timeout')
                if stats:
                    stats.add('errors')
                return False
            except requests.HTTPError as e:
                # Use captured status code, or extract from exception response, or fallback to '?'
                code = response_status or getattr(e.response, 'status_code', None) or '?'
                
                if code == 404:
                    self._print('Not found', item, _C.RED, progress=progress, progress_count=progress_count, quiet=quiet)
                    self._update_cache(item, 'not_found')
                    if stats:
                        stats.add('not_found')
                else:
                    self._print(f'HTTP {code}', item, _C.RED, progress=progress, progress_count=progress_count, quiet=quiet)
                    self._update_cache(item, 'error')
                    if stats:
                        stats.add('errors')
                return False
            except requests.ConnectionError:
                self._print('Connection error', item, _C.RED, progress=progress, progress_count=progress_count, quiet=quiet)
                self._update_cache(item, 'error')
                if stats:
                    stats.add('errors')
                return False
            except requests.RequestException as e:
                self._print(f'Request error: {e}', item, _C.RED, progress=progress, progress_count=progress_count, quiet=quiet)
                self._update_cache(item, 'error')
                if stats:
                    stats.add('errors')
                return False
            except ValueError:
                self._print('Bad response', item, _C.RED, progress=progress, progress_count=progress_count, quiet=quiet)
                self._update_cache(item, 'error')
                if stats:
                    stats.add('errors')
                return False

            synced = data.get('syncedLyrics')
            plain = data.get('plainLyrics')
            # /api/get can return a plain-only record even when synced
            # records exist for the same track; try /api/search.
            if not synced and self.config['search_fallback'].get(bool):
                try:
                    alt = self._search_synced(artist, title, item.album, duration, timeout, retries)
                except (requests.RequestException, ValueError):
                    alt = None
                if alt:
                    self._log.debug(self._fmt('Synced found via search', item))
                    synced = alt.get('syncedLyrics')
                    if not plain:
                        plain = alt.get('plainLyrics')
                    matched_via_search = True

            # 1. Synced .lrc file (primary goal)
            if synced and synced not in (None, 'null', 'None'):
                try:
                    with open(syspath(lrc_path), 'w', encoding='utf-8') as f:
                        f.write(synced)
                    status = "got" if not matched_via_search else "found"
                    self._print(status.capitalize(), item, _C.GREEN, progress=progress, progress_count=progress_count, quiet=quiet)
                    self._update_cache(item, status)
                    if stats:
                        stats.add(status)
                    return True
                except OSError as e:
                    self._log.error(self._fmt('Write failed', item, _C.RED) + f' ({e})')
                    self._update_cache(item, 'error')
                    if stats:
                        stats.add('errors')
                    return False

            # 2. Plain lyrics fallback (write as .lrc file if configured)
            if self.config['fallback_to_plain_lrc'].get(bool) and plain and plain not in (None, 'null', 'None'):
                try:
                    with open(syspath(plain_path), 'w', encoding='utf-8') as f:
                        f.write(plain)
                    self._print('Created (plain lyrics)', item, _C.GREEN, progress=progress, progress_count=progress_count, quiet=quiet)
                    self._update_cache(item, 'plain')
                    if stats:
                        stats.add('plain')
                    return True
                except OSError as e:
                    self._log.error(self._fmt('Write failed (plain)', item, _C.RED) + f' ({e})')
                    self._update_cache(item, 'error')
                    if stats:
                        stats.add('errors')
                    return False

            # 3. Plain lyrics fallback (store in beets db only if not writing as file)
            if self.config['fallback_to_plain'].get(bool) and plain and not item.lyrics:
                item.lyrics = plain
                item.store()
                self._print('Stored plain lyrics', item, _C.GREEN, progress=progress, progress_count=progress_count, quiet=quiet)
                self._update_cache(item, 'plain')
                if stats:
                    stats.add('plain')
                return True

            # 4. Nothing available
            self._print('No synced lyrics', item, _C.RED, progress=progress, progress_count=progress_count, quiet=quiet)
            self._update_cache(item, 'no_synced')
            if stats:
                stats.add('no_synced')
            return False
        finally:
            pass

    def _process_import_items(self, items, force, quiet):
        delay = self.config['delay'].get(float)
        workers = self._validate_and_constrain_workers(self.config['workers'].get(int))

        def run(item):
            try:
                self.fetch_lrc(item, force=force, pretend=False,
                             stats=None, progress=None, progress_count=None,
                             quiet=quiet)
                time.sleep(delay)
            except Exception as e:
                self._log.error(f"Error fetching lyrics for {displayable_path(item.path)}: {e}")

        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                list(executor.map(run, items, timeout=None))
        else:
            for item in items:
                run(item)

    def item_imported(self, lib, item):
        """Fetch LRC for a single imported item."""
        force = self.config['overwrite'].get(bool)
        quiet = self.config['quiet_import'].get(bool)
        self._process_import_items([item], force, quiet)

    def album_imported(self, lib, album):
        """Fetch LRC for all imported items in an album."""
        force = self.config['overwrite'].get(bool)
        quiet = self.config['quiet_import'].get(bool)
        self._process_import_items(list(album.items()), force, quiet)

    def import_defer_start(self, task, **kwargs):
        """Process queued items after import task's choice prompt is done."""
        # The import task will fire this event when it needs user input.
        # We process all queued items in the next idle moment after prompts.
        # However, since this can be called multiple times per import task,
        # we only process if the queue is substantial and likely done growing.
        pass  # Nothing to defer; items are fetched immediately on import events

    def item_moved(self, *args, **kwargs):
        """Move sidecar files when an item file is moved.

        Accepts either (lib, item, source, destination) or (item, source, destination)
        or keyword form from beets: item=..., source=..., destination=... .
        """
        from pathlib import Path
        import shutil

        # Normalize parameters
        if 'item' in kwargs and 'source' in kwargs and 'destination' in kwargs:
            item = kwargs.get('item')
            source = kwargs.get('source')
            destination = kwargs.get('destination')
        else:
            if len(args) == 4:
                _, item, source, destination = args
            elif len(args) == 3:
                item, source, destination = args
            else:
                self._log.error('item_moved: unexpected args')
                return

        # Validate inputs are not None
        if source is None or destination is None:
            self._log.error('item_moved: source or destination is None')
            return

        if item is None:
            self._log.error('item_moved: item is None')
            return

        try:
            # Use syspath() so long paths work correctly on Windows
            source_path = syspath(source) if isinstance(source, bytes) else source
            destination_path = syspath(destination) if isinstance(destination, bytes) else destination

            # Final validation
            if not source_path or not destination_path:
                self._log.error('item_moved: could not normalize paths')
                return

            exts = getattr(self, '_sidecar_exts', None)
            if exts is None:
                exts = ['.lrc', '.txt']

            for ext in exts:
                old = Path(source_path).with_suffix(ext)
                new = Path(destination_path).with_suffix(ext)
                if old.exists():
                    new.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(old), str(new))
                    self._log.info(self._fmt(f'Moved sidecar {ext}', item, _C.GREEN))
        except Exception as e:
            self._log.error(self._fmt(f'Failed moving sidecar: {e}', item, _C.RED))

    def album_moved(self, *args, **kwargs):
        """Move sidecar files under `source` to `destination` when an album dir moves.

        Accepts either (lib, album, source, destination) or (album, source, destination)
        or keyword form: album=..., source=..., destination=... .
        """
        from pathlib import Path
        import shutil

        # Normalize parameters
        if 'album' in kwargs and 'source' in kwargs and 'destination' in kwargs:
            album = kwargs.get('album')
            source = kwargs.get('source')
            destination = kwargs.get('destination')
        else:
            if len(args) == 4:
                _, album, source, destination = args
            elif len(args) == 3:
                album, source, destination = args
            else:
                self._log.error('album_moved: unexpected args')
                return

        # Validate inputs are not None
        if source is None or destination is None:
            self._log.error('album_moved: source or destination is None')
            return

        try:
            # Use syspath() so long paths work correctly on Windows
            src_path = syspath(source) if isinstance(source, bytes) else source
            dst_path = syspath(destination) if isinstance(destination, bytes) else destination

            # Final validation
            if not src_path or not dst_path:
                self._log.error('album_moved: could not normalize paths')
                return

            src_dir = Path(src_path)
            dst_dir = Path(dst_path)

            if not src_dir.exists():
                return

            exts = getattr(self, '_sidecar_exts', None)
            if exts is None:
                exts = ['.lrc', '.txt']

            for ext in exts:
                for p in src_dir.rglob(f'*{ext}'):
                    try:
                        rel = p.relative_to(src_dir)
                    except Exception:
                        rel = p.name
                    target = dst_dir.joinpath(rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(p), str(target))
                    self._log.info(f'Moved album sidecar {ext}: {p.name} -> {target.name}')
        except Exception as e:
            rep = None
            try:
                rep = album.items()[0]
            except Exception:
                rep = None
            self._log.error(self._fmt(f'Failed moving album sidecars: {e}', rep, _C.RED))

    def command(self, lib, opts, args):
        force = opts.force or self.config['overwrite'].get(bool)
        pretend = opts.pretend
        quiet = opts.quiet
        show_stats = opts.stats or self.config['stats'].get(bool)
        workers = opts.workers if getattr(opts, 'workers', None) is not None else self.config['workers'].get(int)
        delay = opts.delay if getattr(opts, 'delay', None) is not None else self.config['delay'].get(float)
        
        # Validate and constrain worker count for safety
        workers = self._validate_and_constrain_workers(workers)
        
        stats = Stats() if show_stats else None

        # Collect all target items first
        items = []
        if opts.album:
            for album in lib.albums(decargs(args)):
                items.extend(album.items())
        else:
            items = list(lib.items(decargs(args)))

        if not items:
            return

        progress_enabled = self.config['progress'].get(bool) and not quiet
        progress = Progress(len(items), self._use_color, progress_enabled) if progress_enabled else None

        # Threaded execution
        if workers > 1:
            def run(item):
                try:
                    count = progress.increment() if progress else None
                    self.fetch_lrc(item, force=force, pretend=pretend,
                                 stats=stats, progress=progress,
                                 progress_count=count, quiet=quiet)
                    time.sleep(delay)
                except Exception as e:
                    self._log.error(f"Error processing {displayable_path(item.path)}: {e}")
                    # If stats tracking, increment error count
                    if stats:
                        stats.add('errors')

            with ThreadPoolExecutor(max_workers=workers) as executor:
                # Use list() to consume all results and let exceptions propagate if critical
                try:
                    list(executor.map(run, items, timeout=None))
                except Exception as e:
                    self._log.error(f"Critical error in worker thread: {e}")

        # Sequential execution
        else:
            for item in items:
                try:
                    count = progress.increment() if progress else None
                    self.fetch_lrc(item, force=force, pretend=pretend,
                                 stats=stats, progress=progress,
                                 progress_count=count, quiet=quiet)
                    time.sleep(delay)
                except Exception as e:
                    self._log.error(f"Error processing {displayable_path(item.path)}: {e}")
                    # If stats tracking, increment error count
                    if stats:
                        stats.add('errors')

        if progress:
            progress.finish()
        if show_stats and stats:
            stats.print_summary(use_color=self._use_color)
