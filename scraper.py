"""Discover RoxieStreams HLS sources and export currently reachable live feeds."""
import concurrent.futures
import datetime as dt
import html
from functools import lru_cache
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from epg import EPG_URL, write_xmltv
from metadata import (
    clean_title,
    decorate,
    extract_referrer,
    is_blocked_referrer,
    ppv_catalog,
    roxie_group,
)

BASE = os.getenv('SOURCE_URL', 'https://roxiestreams.info/').rstrip('/') + '/'
BACKUPS = tuple(
    x.rstrip('/') + '/'
    for x in os.getenv('ROXIE_BACKUP_URLS', 'https://roxiestreams.biz/,https://roxiestreams.su/').split(',')
    if x.strip()
)
ROXIE_HOSTS = {'roxiestreams.info', 'roxiestreams.biz', 'roxiestreams.su'}
DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/131.0.0.0 Safari/537.36'
)
TIMEOUT = 12


def env_bool(name, default):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def env_int(name, default, minimum=None):
    raw = os.getenv(name)
    if raw is None:
        value = default
    else:
        try:
            value = int(raw.strip())
        except (TypeError, ValueError):
            value = default
    if minimum is not None:
        return max(minimum, value)
    return value


FAIL_ON_EMPTY = env_bool('FAIL_ON_EMPTY_PLAYABLE', True)
PUBLISH_UNVERIFIED_ON_EMPTY = env_bool('PUBLISH_UNVERIFIED_ON_EMPTY', False)
WRITE_BLANK_ON_EMPTY = env_bool('WRITE_BLANK_ON_EMPTY', False)
SCRAPE_ALL_BASES = env_bool('SCRAPE_ALL_BASES', False)
SCRAPE_MERGE_BASES = env_bool('SCRAPE_MERGE_BASES', False)
PROBE_ALL_UAS = env_bool('PROBE_ALL_UAS', True)
MAX_UA_PROBES = env_int('MAX_UA_PROBES', 14, minimum=1)
DEFAULT_EVENT_TZ = os.getenv('EVENT_DEFAULT_TZ', 'Asia/Manila').strip() or 'Asia/Manila'
DEFAULT_EVENT_HOURS = env_int('EVENT_DEFAULT_DURATION_HOURS', 3, minimum=1)

TZ_ALIASES = {
    'UTC': ZoneInfo('UTC'),
    'GMT': ZoneInfo('UTC'),
    'EST': ZoneInfo('America/New_York'),
    'EDT': ZoneInfo('America/New_York'),
    'CST': ZoneInfo('America/Chicago'),
    'CDT': ZoneInfo('America/Chicago'),
    'MST': ZoneInfo('America/Denver'),
    'MDT': ZoneInfo('America/Denver'),
    'PST': ZoneInfo('America/Los_Angeles'),
    'PDT': ZoneInfo('America/Los_Angeles'),
    'PHT': ZoneInfo('Asia/Manila'),
    'BST': ZoneInfo('Europe/London'),
    'CET': ZoneInfo('Europe/Berlin'),
    'CEST': ZoneInfo('Europe/Berlin'),
}


def clean_opt(value):
    return re.sub(r'[\r\n\x00]+', ' ', str(value or '')).strip()


UA = clean_opt(os.getenv('HTTP_USER_AGENT', DEFAULT_UA)) or DEFAULT_UA

UA_CANDIDATES = (
    UA,
    DEFAULT_UA,
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.8154.109 Mobile Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.4402.55',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:145.0) Gecko/20100101 Firefox/145.0',
    'Mozilla/5.0 (X11; Linux x86_64; rv:145.0) Gecko/20100101 Firefox/145.0',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/160.0.8195.43 Mobile/15E148 Safari/604.1',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.7 Mobile/15E148 Safari/604.1',
    'VLC/3.0.21 LibVLC/3.0.21',
    'Lavf/61.1.100',
    'ExoPlayerLib/2.19.1 (Linux; Android 14) ExoPlayerLib/2.19.1',
    'curl/8.10.1',
    'Mozilla/5.0 (compatible; LivePlaylist/1.0)',
)

_HOST_UA_CACHE = {}
_HOST_UA_LOCK = threading.Lock()
_LAST_ACTIVE_BASE = BASE


def _resolve_tz(name):
    cleaned = (name or '').strip()
    upper = cleaned.upper()
    if upper in TZ_ALIASES:
        return TZ_ALIASES[upper]
    try:
        return ZoneInfo(cleaned)
    except Exception:
        return ZoneInfo('UTC')


def _norm_url(url, base_url=None):
    resolved = urljoin(base_url or BASE, url).split('#')[0]
    parts = urlsplit(resolved)
    if parts.scheme not in ('http', 'https'):
        return ''
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    if base_url and host in ROXIE_HOSTS:
        target = urlsplit(base_url)
        scheme = target.scheme.lower()
        host = (target.hostname or host).lower()
    netloc = host if parts.port is None else f'{host}:{parts.port}'
    path = parts.path.rstrip('/') or '/'
    return urlunsplit((scheme, netloc, path, parts.query, ''))


def _is_countdown_text(text):
    return bool(re.search(r'\b\d+\s*d\s+\d+\s*h\s+\d+\s*m', text, flags=re.IGNORECASE))


def parse_event_datetime(raw, default_tz=DEFAULT_EVENT_TZ):
    text = ' '.join(clean_opt(raw).split())
    if not text or _is_countdown_text(text):
        return None

    default_zone = _resolve_tz(default_tz)

    # ISO-8601 (handles Z and +/-HH:MM offsets)
    iso_candidate = re.sub(r'Z$', '+00:00', text, flags=re.IGNORECASE)
    try:
        parsed = dt.datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=default_zone)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        pass

    # Trailing timezone abbreviation/zone, e.g. "Dec 21, 2026 8:00 PM EST"
    zone = default_zone
    body = text
    parts = text.rsplit(' ', 1)
    if len(parts) == 2 and re.fullmatch(r'[A-Za-z/_+-]{2,20}', parts[1]):
        candidate_zone = _resolve_tz(parts[1])
        if candidate_zone != ZoneInfo('UTC') or parts[1].upper() in ('UTC', 'GMT'):
            body, zone = parts[0], candidate_zone

    for fmt in (
        '%b %d, %Y, %I:%M %p',
        '%B %d, %Y, %I:%M %p',
        '%b %d, %Y %I:%M %p',
        '%B %d, %Y %I:%M %p',
        '%b %d %Y %I:%M %p',
        '%B %d %Y %I:%M %p',
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d %H:%M',
        '%Y-%m-%d %I:%M %p',
        '%m/%d/%Y %I:%M %p',
        '%m/%d/%Y %H:%M',
    ):
        try:
            naive = dt.datetime.strptime(body, fmt)
            return naive.replace(tzinfo=zone).astimezone(dt.timezone.utc)
        except ValueError:
            continue
    return None


def _extract_jsonld_schedule(text):
    for match in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        text,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        raw_json = html.unescape(match.group(1)).strip()
        if not raw_json:
            continue
        try:
            payload = json.loads(raw_json)
        except Exception:
            continue

        stack = payload if isinstance(payload, list) else [payload]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
                continue
            if not isinstance(item, dict):
                continue
            if '@graph' in item and isinstance(item['@graph'], list):
                stack.extend(item['@graph'])
            kind = str(item.get('@type') or '').lower()
            if 'event' in kind or 'broadcast' in kind:
                start = parse_event_datetime(item.get('startDate'))
                if start:
                    end = parse_event_datetime(item.get('endDate'))
                    return start, end, 'jsonld'
    return None, None, 'none'


class _TableScheduleParser(HTMLParser):
    """Map event page URLs from table rows to their Start Time cell."""

    def __init__(self, page_url, base_url):
        super().__init__()
        self.page_url = page_url
        self.base_url = base_url
        self.headers = []
        self.in_row = False
        self.in_cell = False
        self.cell_is_th = False
        self.cell_index = -1
        self.cells = []
        self.row_links = []
        self.current_href = None
        self.schedules = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'table':
            self.headers = []
        elif tag == 'tr':
            self.in_row = True
            self.cells = []
            self.row_links = []
            self.cell_index = -1
        elif self.in_row and tag in ('td', 'th'):
            self.in_cell = True
            self.cell_is_th = (tag == 'th')
            self.cell_index += 1
            self.cells.append('')
        elif self.in_row and tag == 'a' and attrs.get('href'):
            self.current_href = attrs['href']

    def handle_data(self, data):
        if self.in_row and self.in_cell:
            self.cells[-1] += data

    def handle_endtag(self, tag):
        if self.in_row and tag == 'a' and self.current_href:
            resolved = _norm_url(self.current_href, self.base_url or self.page_url)
            if resolved:
                self.row_links.append(resolved)
            self.current_href = None
        elif self.in_row and tag in ('td', 'th'):
            if self.cell_is_th:
                cleaned_hdr = ' '.join(html.unescape(self.cells[-1]).split()).lower()
                if len(self.headers) <= self.cell_index:
                    self.headers.extend([''] * (self.cell_index + 1 - len(self.headers)))
                self.headers[self.cell_index] = cleaned_hdr
            self.in_cell = False
            self.cell_is_th = False
        elif self.in_row and tag == 'tr':
            if self.cells and not any(h for h in self.headers) and all(c.strip() for c in self.cells):
                # Header row rendered with <td>
                candidate_headers = [' '.join(html.unescape(c).split()).lower() for c in self.cells]
                if any('start' in h or 'countdown' in h or 'event' in h for h in candidate_headers):
                    self.headers = candidate_headers
                    self.in_row = False
                    return

            start_col = next(
                (i for i, h in enumerate(self.headers) if 'start' in h or ('time' in h and 'countdown' not in h)),
                None,
            )
            countdown_cols = {i for i, h in enumerate(self.headers) if 'countdown' in h}

            start_dt = None
            if start_col is not None and start_col < len(self.cells):
                cleaned = ' '.join(html.unescape(self.cells[start_col]).split())
                start_dt = parse_event_datetime(cleaned)
            else:
                for i, cell in enumerate(self.cells):
                    if i in countdown_cols:
                        continue
                    cleaned = ' '.join(html.unescape(cell).split())
                    if _is_countdown_text(cleaned):
                        continue
                    parsed = parse_event_datetime(cleaned)
                    if parsed is not None:
                        start_dt = parsed
                        break

            if start_dt is not None:
                end_dt = start_dt + dt.timedelta(hours=DEFAULT_EVENT_HOURS)
                for link in self.row_links:
                    self.schedules.setdefault(link, (start_dt.isoformat(), end_dt.isoformat(), 'table'))
                    self.schedules.setdefault(link + '/', (start_dt.isoformat(), end_dt.isoformat(), 'table'))
            self.in_row = False
            self.in_cell = False
            self.cell_index = -1


def extract_table_schedules(pages, base_url=None):
    """Build a {page_url: (start_utc_iso, end_utc_iso, 'table')} map from listing tables."""
    effective_base = base_url or BASE
    schedules = {}
    for page, text in sorted(pages.items()):
        if not text or '<tr' not in text.lower():
            continue
        parser = _TableScheduleParser(page, effective_base)
        try:
            parser.feed(text)
        except Exception:
            continue
        for url, sched in parser.schedules.items():
            schedules.setdefault(url, sched)
    return schedules


def extract_event_schedule(text):
    """Extract (start_utc, end_utc, source) from HTML page content."""
    if not text:
        return None, None, 'none'

    start, end, source = _extract_jsonld_schedule(text)
    if start:
        return start, end or (start + dt.timedelta(hours=DEFAULT_EVENT_HOURS)), source

    # HTML <time datetime="..."> or data-* attributes
    for match in re.finditer(
        r'<(?:time|span|div|p)[^>]*(?:datetime|data-start|data-event-time|data-time)=["\']([^"\']+)["\'][^>]*>',
        text,
        flags=re.IGNORECASE,
    ):
        start = parse_event_datetime(match.group(1))
        if start:
            return start, start + dt.timedelta(hours=DEFAULT_EVENT_HOURS), 'html_attr'

    # Visible text fallback (including comma-after-year table format)
    plain = re.sub(r'<[^>]+>', ' ', html.unescape(text))
    plain = ' '.join(plain.split())
    text_patterns = (
        r'\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4},?\s+\d{1,2}:\d{2}\s*(?:AM|PM)(?:\s+[A-Z]{2,5})?\b',
        r'\b\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\s*(?:Z|[+-]\d{2}:?\d{2}|[A-Z]{2,5}))?\b',
    )
    for pattern in text_patterns:
        for match in re.finditer(pattern, plain, flags=re.IGNORECASE):
            start = parse_event_datetime(match.group(0))
            if start:
                return start, start + dt.timedelta(hours=DEFAULT_EVENT_HOURS), 'text'

    return None, None, 'none'


def _ua_pool_for_host(host):
    extra = [
        clean_opt(x)
        for x in os.getenv('EXTRA_USER_AGENTS', '').split('||')
        if clean_opt(x)
    ]
    ordered = []
    seen = set()

    with _HOST_UA_LOCK:
        cached = _HOST_UA_CACHE.get(host)
    if cached:
        ordered.append(cached)
        seen.add(cached)

    for candidate in (UA, *extra, *UA_CANDIDATES):
        cleaned = clean_opt(candidate)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)

    if not PROBE_ALL_UAS:
        return ordered[:1]
    return ordered[:MAX_UA_PROBES]


def _remember_host_ua(host, ua):
    if host and ua:
        with _HOST_UA_LOCK:
            _HOST_UA_CACHE[host] = ua


def _origin_from_referer(referer):
    parts = urlsplit(referer or '')
    if parts.scheme in ('http', 'https') and parts.netloc:
        return f'{parts.scheme}://{parts.netloc}'
    return ''


def fetch(url, referer=None):
    default_ref = clean_opt(referer) or BASE
    for attempt in range(2):
        try:
            with urlopen(Request(url, headers={'User-Agent': UA, 'Referer': default_ref}), timeout=TIMEOUT) as response:
                return response.read(2_000_000).decode('utf-8', errors='replace')
        except Exception:
            if attempt:
                raise
            time.sleep(0.5)


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.current = None
        self.heading = False
        self.title = ''

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and attrs.get('href'):
            self.current = [attrs['href'], '']
        if tag in ('h1', 'h2') and not self.title:
            self.heading = True

    def handle_data(self, data):
        if self.current is not None:
            self.current[1] += data
        if self.heading:
            self.title += data

    def handle_endtag(self, tag):
        if tag == 'a' and self.current is not None:
            self.links.append(tuple(self.current))
            self.current = None
        if tag in ('h1', 'h2'):
            self.heading = False


def internal_links(text, page, base=None):
    base = base or BASE
    parser = Links()
    parser.feed(text)
    for href, label in parser.links:
        url = urljoin(page, href).split('#')[0]
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https'):
            continue
        if parts.hostname in ROXIE_HOSTS:
            target = urlsplit(base)
            url = urlunsplit((target.scheme, target.netloc, parts.path, parts.query, ''))
            parts = urlsplit(url)
        if parts.netloc != urlsplit(base).netloc:
            continue
        if parts.query or re.search(r'\.[a-zA-Z0-9]{2,5}$', parts.path) or parts.path == '/multiview':
            continue
        yield url, ' '.join(label.split())


@lru_cache(maxsize=64)
def load_domains(url, referer):
    return fetch(url, referer)


def extract_sources(text, page, domain_loader=load_domains):
    text = html.unescape(text).replace(r'\/', '/')
    sources = set(re.findall(r'https?://[^\s\'"<>`]+\.m3u8(?:\?[^\s\'"<>`]*)?', text))
    calls = re.findall(
        r"getRandomStream\(\s*['\"]([^'\"]+\.m3u8[^'\"]*)['\"]\s*(?:,\s*['\"]([^'\"]+)['\"])?\s*\)",
        text,
    )
    if not calls:
        return sorted(sources)
    default = re.search(r"function\s+getRandomStream\([^)]*subdomain\s*=\s*['\"]([^'\"]+)", text)
    domains = []
    for name in set(re.findall(r"fetch\(\s*['\"]([^'\"]+\.txt)['\"]", text)):
        domains += [
            d.strip()
            for d in domain_loader(urljoin(page, name), page).splitlines()
            if re.fullmatch(r'[A-Za-z0-9.-]+', d.strip())
        ]
    if not domains:
        raise ValueError('No current stream domains could be loaded')
    for path, subdomain in calls:
        for domain in sorted(set(domains)):
            sources.add(
                f'https://{subdomain or (default.group(1) if default else "admin2")}.{domain}/{path.lstrip("/")}'
            )
    return sorted(sources)


def live_media(url, referer, depth=0):
    """Require a live media manifest and a reachable segment, not just HTTP 200."""
    if depth > 3:
        return False
    text = fetch(url, referer)
    if not text.lstrip('\ufeff').startswith('#EXTM3U') or '#EXT-X-ENDLIST' in text:
        return False
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if any(line.startswith('#EXT-X-STREAM-INF:') for line in lines):
        variants = [line for line in lines if not line.startswith('#')]
        return any(live_media(urljoin(url, variant), referer, depth + 1) for variant in variants[:3])
    segments = [line for line in lines if not line.startswith('#')]
    if not segments or '#EXTINF:' not in text:
        return False
    segment = urljoin(url, segments[-1])
    with urlopen(Request(segment, headers={'User-Agent': UA, 'Referer': referer, 'Range': 'bytes=0-1023'}), timeout=TIMEOUT) as response:
        return bool(response.read(1024))


def inspect_hls_with_ua(url, referer, user_agent, timeout=6, depth=0, default_referer=None):
    """Bounded unauthenticated HLS probe using a specific User-Agent."""
    if depth > 2:
        return 'unverified', 'max_depth'
    parsed = urlsplit(url)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username:
        return 'unverified', 'invalid_url'
    ref = clean_opt(referer) or clean_opt(default_referer) or BASE
    headers = {
        'User-Agent': user_agent,
        'Referer': ref,
        'Accept': 'application/vnd.apple.mpegurl, application/x-mpegURL, */*',
    }
    origin = _origin_from_referer(ref)
    if origin:
        headers['Origin'] = origin
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout) as response:
            manifest = response.read(200_000).decode('utf-8', errors='replace').lstrip('\ufeff').strip()
    except HTTPError as exc:
        return 'unverified', f'http_{exc.code}'
    except Exception as exc:
        return 'unverified', f'manifest_error:{type(exc).__name__}'
    if not manifest.startswith('#EXTM3U'):
        head = manifest[:40].lower()
        reason = 'html_challenge' if '<html' in head or '<!doctype' in head else 'not_m3u8'
        return 'unverified', reason
    lines = [line.strip() for line in manifest.splitlines() if line.strip()]
    if not any(line.startswith('#EXT-X-') for line in lines):
        return 'unverified', 'missing_hls_tags'
    if any(line.startswith('#EXT-X-STREAM-INF:') for line in lines):
        variants = [line for line in lines if not line.startswith('#')]
        result = 'reachable'
        last_reason = 'variant_unverified'
        for variant in variants[:2]:
            try:
                status, reason = inspect_hls_with_ua(
                    urljoin(url, variant), ref, user_agent, timeout, depth + 1, default_referer=ref
                )
                if status == 'verified':
                    return status, reason
                if status == 'reachable':
                    result = status
                last_reason = reason
            except Exception as exc:
                last_reason = f'variant_error:{type(exc).__name__}'
        return result, last_reason
    if '#EXT-X-TARGETDURATION:' not in manifest or '#EXTINF:' not in manifest:
        return 'unverified', 'missing_media_tags'
    if '#EXT-X-ENDLIST' in manifest:
        return 'reachable', 'vod_endlist'
    segments = [line for line in lines if not line.startswith('#')]
    if not segments:
        return 'reachable', 'no_segments'
    segment_url = urljoin(url, segments[-1])
    segment = urlsplit(segment_url)
    if segment.scheme not in ('https', 'http') or not segment.hostname or segment.username:
        return 'reachable', 'invalid_segment_url'
    try:
        with urlopen(Request(segment_url, headers={**headers, 'Range': 'bytes=0-2047'}), timeout=timeout) as response:
            chunk = response.read(2048)
        if chunk and '#EXT-X-KEY:' in manifest:
            return 'verified', 'encrypted_segment'
        ts = len(chunk) >= 376 and chunk[0] == 0x47 and chunk[188] == 0x47
        mp4 = len(chunk) >= 8 and chunk[4:8] in (b'ftyp', b'styp', b'moof')
        if ts or mp4:
            return 'verified', 'media_segment_ok'
        return 'reachable', 'segment_non_media_bytes'
    except HTTPError as exc:
        return 'reachable', f'segment_http_{exc.code}'
    except Exception as exc:
        return 'reachable', f'segment_error:{type(exc).__name__}'


def inspect_hls_detail(url, referer, timeout=6, depth=0):
    """Bounded unauthenticated HLS probe returning (status, reason)."""
    return inspect_hls_with_ua(url, referer, UA, timeout=timeout, depth=depth)


def inspect_hls_scan_uas(url, referer, timeout=6):
    """Sweep candidate User-Agents for a URL until one verifies/reaches media."""
    host = (urlsplit(url).hostname or '').lower()
    candidates = _ua_pool_for_host(host)
    attempts = []
    best = ('unverified', 'no_ua_attempts', UA, attempts)
    rank = {'unverified': 0, 'unplayable': 0, 'reachable': 1, 'verified': 2}

    for candidate_ua in candidates:
        status, reason = inspect_hls_with_ua(url, referer, candidate_ua, timeout=timeout)
        attempts.append({'user_agent': candidate_ua, 'status': status, 'reason': reason})
        if rank.get(status, 0) > rank.get(best[0], 0):
            best = (status, reason, candidate_ua, attempts)
        if status == 'verified':
            _remember_host_ua(host, candidate_ua)
            return status, reason, candidate_ua, attempts
        if candidate_ua == candidates[0] and status == 'unverified' and reason not in (
            'http_400',
            'http_401',
            'http_403',
            'http_406',
            'http_429',
            'html_challenge',
            'manifest_error:RemoteDisconnected',
        ):
            break

    if best[0] == 'unverified' and attempts:
        best = (best[0], attempts[-1]['reason'], best[2], attempts)
    if best[0] == 'reachable':
        _remember_host_ua(host, best[2])
    return best


def inspect_hls(url, referer, timeout=6, depth=0):
    """Bounded unauthenticated HLS probe. Never equate HTTP 200 with playback."""
    status, _ = inspect_hls_detail(url, referer, timeout=timeout, depth=depth)
    return status


def verify_candidates(entries):
    """Probe each (url, referrer) pair across candidate UAs and report best match."""
    pairs = {}
    for entry in entries:
        ref = _entry_referrer(entry)
        pairs.setdefault((entry['url'], ref), (entry['url'], ref))
    checked_at = dt.datetime.now(dt.timezone.utc).isoformat()
    rank = {'unverified': 0, 'unplayable': 0, 'reachable': 1, 'verified': 2}

    def probe(item):
        url, referer = item
        try:
            state, reason, matched_ua, attempts = inspect_hls_scan_uas(url, referer)
        except Exception as exc:
            state, reason, matched_ua, attempts = 'unverified', f'probe_error:{type(exc).__name__}', UA, []
        return url, {
            'status': state,
            'reason': reason,
            'user_agent': matched_ua,
            'ua_attempts': attempts,
            'checked_at': checked_at,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = {}
        for url, info in pool.map(probe, pairs.values()):
            prev = results.get(url)
            if prev is None or rank.get(info['status'], 0) > rank.get(prev['status'], 0):
                results[url] = info
        return results


def safe(value):
    return ' '.join(clean_opt(value).replace('"', "'").split())


def _entry_referrer(entry):
    return clean_opt(entry.get('page') or extract_referrer(entry))


def render(entries):
    header = f'#EXTM3U x-tvg-url="{safe(EPG_URL)}" url-tvg="{safe(EPG_URL)}"'
    lines = [header]
    for entry in entries:
        referrer = _entry_referrer(entry)
        if is_blocked_referrer(referrer, extract_referrer(entry)):
            continue
        label = safe(entry.get('display_name', entry['name']))
        stream_status = entry.get('stream_status', 'unverified')
        if stream_status not in ('verified', 'reachable', 'unverified'):
            stream_status = 'unverified'
        user_agent = safe(entry.get('user_agent') or entry.get('http-user-agent') or UA)
        entry_lines = [
            f'#EXTINF:-1 tvg-id="{safe(entry.get("tvg_id", ""))}" tvg-name="{label}" '
            f'tvg-logo="{safe(entry.get("poster", ""))}" group-title="{safe(entry["group"])}" '
            f'x-stream-status="{stream_status}",{label}',
        ]
        if referrer:
            entry_lines.append(f'#EXTVLCOPT:http-referrer={referrer}')
        entry_lines.append(f'#EXTVLCOPT:http-user-agent={user_agent}')
        entry_lines.append(entry['url'])
        lines.extend(entry_lines)
    return '\n'.join(lines) + '\n'


def write_playlist(path, content):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(f'{path}.tmp')
    temporary.write_text(content, encoding='utf-8')
    temporary.replace(target)


def discover_roxie(base, pool):
    pages, errors, labels = {}, [], {base: 'RoxieStreams'}
    pending = {base}
    for _ in range(5):
        batch = sorted(pending - pages.keys())
        print(f'Crawl batch: {len(batch)} pages on {base}', flush=True)
        if not batch:
            break
        if len(pages) + len(batch) > 200:
            raise RuntimeError('Crawl exceeded 200 pages; review website structure')
        pending = set()
        futures = {pool.submit(fetch, url, base): url for url in batch}
        for future in concurrent.futures.as_completed(futures):
            page = futures[future]
            try:
                text = future.result()
                pages[page] = text
                for url, label in internal_links(text, page, base):
                    if label:
                        labels.setdefault(url, label)
                    if url not in pages:
                        pending.add(url)
            except Exception as exc:
                pages[page] = ''
                errors.append({'page': page, 'error': str(exc)})
    if pending - pages.keys():
        errors.append({'error': 'Crawl depth limit reached'})
    return pages, labels, errors


def collect_roxie(pages, labels, base_url=None):
    errors = []
    candidates = {}
    unsupported = []
    table_schedules = extract_table_schedules(pages, base_url=base_url)

    for page, text in sorted(pages.items()):
        try:
            sources = extract_sources(text, page)
            start_utc, end_utc, schedule_source = extract_event_schedule(text)
            start_iso = start_utc.isoformat() if start_utc else None
            end_iso = end_utc.isoformat() if end_utc else None

            norm_page = _norm_url(page, base_url)
            table_sched = table_schedules.get(norm_page) or table_schedules.get(page)
            if table_sched and schedule_source != 'jsonld':
                start_iso, end_iso, schedule_source = table_sched

            for url in sources:
                candidates.setdefault(url, []).append({
                    'name': clean_title(labels.get(page) or urlsplit(page).path.strip('/')),
                    'group': roxie_group(page),
                    'provider': 'RoxieStreams',
                    'page': page,
                    'url': url,
                    'start_utc': start_iso,
                    'end_utc': end_iso,
                    'schedule_source': schedule_source,
                })
            if not sources and re.search(r'<(?:iframe|video)\b', text):
                unsupported.append(page)
        except Exception as exc:
            errors.append({'page': page, 'error': str(exc)})
    return candidates, unsupported, errors


def _run_pool_task(pool, fn, *args):
    if pool is not None:
        return fn(*args, pool)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as temp_pool:
        return fn(*args, temp_pool)


def discover_base_only(base, pool=None):
    """Crawl only the primary base URL without trying backup mirrors."""
    pages, labels, candidates, unsupported, errors = {}, {}, {}, [], []
    try:
        pages, labels, errors = _run_pool_task(pool, discover_roxie, base)
        candidates, unsupported, source_errors = collect_roxie(pages, labels, base_url=base)
        errors.extend(source_errors)
        if not candidates:
            errors.append({'error': 'No HLS sources discovered'})
    except Exception as exc:
        pages, candidates, unsupported, errors = {}, {}, [], [{'error': str(exc)}]
    attempts = [{
        'base': base,
        'pages': len(pages),
        'candidates': len(candidates),
        'errors': errors.copy(),
    }]
    return pages, candidates, unsupported, errors, attempts


def select_roxie(pool=None):
    """Select a RoxieStreams mirror with failover across BASE and BACKUPS."""
    global BASE, _LAST_ACTIVE_BASE
    primary_base = BASE
    attempts = []
    best = None
    pages, candidates, unsupported, errors = {}, {}, [], []
    for base in dict.fromkeys((primary_base, *BACKUPS)):
        try:
            pages, labels, errors = _run_pool_task(pool, discover_roxie, base)
            candidates, unsupported, source_errors = collect_roxie(pages, labels, base_url=base)
            errors.extend(source_errors)
            if not candidates:
                errors.append({'error': 'No HLS sources discovered'})
        except Exception as exc:
            pages, candidates, unsupported, errors = {}, {}, [], [{'error': str(exc)}]
        attempts.append({'base': base, 'pages': len(pages), 'errors': errors.copy()})
        if not errors:
            BASE = base
            _LAST_ACTIVE_BASE = base
            return pages, candidates, unsupported, errors, attempts
        if candidates:
            if best is None or len(candidates) > len(best[2]):
                best = (base, pages, candidates, unsupported, errors)
            if all(error.get('page') for error in errors):
                print(f'Skipping {len(errors)} failed pages on {base}; continuing', flush=True)
                BASE = base
                _LAST_ACTIVE_BASE = base
                return pages, candidates, unsupported, errors, attempts
        print(f'Incomplete discovery on {base}; trying backup', flush=True)
    if best is not None:
        base, pages, candidates, unsupported, errors = best
        BASE = base
        _LAST_ACTIVE_BASE = base
    else:
        _LAST_ACTIVE_BASE = primary_base
    return pages, candidates, unsupported, errors, attempts


def scrape_all_roxie_bases(pool=None):
    """Crawl primary and backup RoxieStreams mirrors and merge candidates by URL."""
    global _LAST_ACTIVE_BASE
    primary_base = BASE
    _LAST_ACTIVE_BASE = primary_base
    if not SCRAPE_ALL_BASES:
        return discover_base_only(primary_base, pool)

    merged_pages = {}
    merged_candidates = {}
    merged_unsupported = []
    merged_errors = []
    attempts = []
    bases = list(dict.fromkeys((primary_base, *BACKUPS)))

    for base in bases:
        try:
            pages, labels, errors = _run_pool_task(pool, discover_roxie, base)
            candidates, unsupported, source_errors = collect_roxie(pages, labels, base_url=base)
            errors.extend(source_errors)
            if not candidates:
                errors.append({'error': 'No HLS sources discovered'})
        except Exception as exc:
            pages, candidates, unsupported, errors = {}, {}, [], [{'error': str(exc)}]

        attempts.append({
            'base': base,
            'pages': len(pages),
            'candidates': len(candidates),
            'errors': errors.copy(),
        })
        merged_pages.update(pages)
        for url, aliases in candidates.items():
            merged_candidates.setdefault(url, []).extend(aliases)
        for page in unsupported:
            if page not in merged_unsupported:
                merged_unsupported.append(page)
        for err in errors:
            tagged = dict(err)
            tagged.setdefault('base', base)
            merged_errors.append(tagged)

    return merged_pages, merged_candidates, merged_unsupported, merged_errors, attempts


def _merge_entry_schedules(entries):
    """Propagate known schedules only across aliases sharing the same (url, page)."""
    best_by_key = {}
    for entry in entries:
        start = entry.get('start_utc')
        if not start:
            continue
        key = (entry['url'], _norm_url(entry.get('page') or ''))
        cur = best_by_key.get(key)
        if cur is None or start < cur[0]:
            best_by_key[key] = (start, entry.get('end_utc'), entry.get('schedule_source', 'none'))
    for entry in entries:
        if not entry.get('start_utc'):
            key = (entry['url'], _norm_url(entry.get('page') or ''))
            if key in best_by_key:
                start, end, src = best_by_key[key]
                entry['start_utc'] = start
                entry['end_utc'] = end
                entry['schedule_source'] = src
    return entries


def _unpack_discovery_result(result, fallback_base):
    if len(result) == 6:
        pages, candidates, unsupported, errors, attempts, active_base = result
        return pages, candidates, unsupported, errors, attempts, active_base
    pages, candidates, unsupported, errors, attempts = result
    return pages, candidates, unsupported, errors, attempts, _LAST_ACTIVE_BASE or fallback_base


def main():
    print('Discovering stream pages...', flush=True)
    primary_base = BASE
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        if SCRAPE_ALL_BASES and SCRAPE_MERGE_BASES:
            raw_result = scrape_all_roxie_bases(pool)
        else:
            raw_result = select_roxie(pool)
        pages, candidates, unsupported, errors, attempts, active_base = _unpack_discovery_result(
            raw_result, primary_base
        )
        print('Loading PPV public catalogue and direct HLS sources...', flush=True)
        catalog, ppv_entries, ppv_status = ppv_catalog(fetch)
        for entry in ppv_entries:
            candidates.setdefault(entry['url'], []).append(entry)
        entries = [dict(alias) for aliases in candidates.values() for alias in aliases]
        print(f'Checking {len(candidates)} HLS candidates from {len(pages)} pages...', flush=True)

    entries = _merge_entry_schedules(entries)
    entries = decorate(entries, catalog)
    entries = [
        entry for entry in entries
        if not is_blocked_referrer(_entry_referrer(entry), extract_referrer(entry))
    ]

    probes = verify_candidates(entries)
    total_candidates = len(entries)
    playable_entries = []
    removed_streams = []
    removed_seen = set()
    fallback_entries = []

    for entry in entries:
        info = probes.get(entry['url'])
        if info is None:
            entry.setdefault('stream_status', 'unverified')
            playable_entries.append(entry)
            continue
        status = info.get('status', 'unverified')
        is_playable = info.get('playable')
        if is_playable is None:
            is_playable = status in ('verified', 'reachable')
        if is_playable:
            entry['stream_status'] = status if status in ('verified', 'reachable') else 'verified'
            entry['user_agent'] = info.get('user_agent') or entry.get('user_agent') or UA
            playable_entries.append(entry)
        else:
            reason = info.get('reason', 'unknown')
            dedup_key = (entry['url'], reason)
            if dedup_key not in removed_seen:
                removed_seen.add(dedup_key)
                removed_streams.append({
                    'url': entry['url'],
                    'tvg_id': entry.get('tvg_id', ''),
                    'name': entry.get('display_name', entry.get('name', '')),
                    'status': status,
                    'reason': reason,
                    'user_agent': info.get('user_agent', UA),
                    'ua_attempts_count': len(info.get('ua_attempts', [])),
                    'checked_at': info.get('checked_at'),
                })
            fallback_entry = dict(entry)
            fallback_entry['stream_status'] = 'unverified'
            fallback_entry['user_agent'] = info.get('user_agent') or entry.get('user_agent') or UA
            fallback_entries.append(fallback_entry)

    fallback_used = False
    blank_playlist_written = False
    if playable_entries:
        entries = playable_entries
    elif PUBLISH_UNVERIFIED_ON_EMPTY and fallback_entries:
        entries = fallback_entries
        fallback_used = True
        print(
            f'No playable streams verified from runner; publishing {len(entries)} unverified entries.',
            flush=True,
        )
    else:
        entries = []

    removed_count = len(removed_streams)
    counts = {
        state: sum(e['stream_status'] == state for e in entries)
        for state in ('verified', 'reachable', 'unverified')
    }

    report = {
        'updated_utc': dt.datetime.now(dt.timezone.utc).isoformat(),
        'pages': len(pages),
        'candidate_urls': len(candidates),
        'checked_entries': total_candidates,
        'removed_urls': removed_count,
        'live_urls': counts['verified'],
        'published_urls': len(entries),
        'fallback_unverified_published': fallback_used,
        'blank_playlist_written': blank_playlist_written,
        'unverified_urls': counts['unverified'],
        'verified_urls': counts['verified'],
        'reachable_urls': counts['reachable'],
        'not_checked_urls': 0,
        'validation_mode': 'lightweight_hls',
        'unavailable_urls': removed_count,
        'unsupported_pages': unsupported,
        'errors': errors,
        'ppv': ppv_status,
        'event_groups': len({e['event_id'] for e in entries if 'event_id' in e}),
        'event_posters': sum('assets/logos/' not in e.get('poster', '') for e in entries),
        'scheduled_entries': sum(1 for e in entries if e.get('start_utc')),
        'roxie_source': primary_base,
        'roxie_active_source': active_base,
        'roxie_attempts': attempts,
        'streams': [
            {
                'url': e['url'],
                'tvg_id': e.get('tvg_id', ''),
                'name': e.get('display_name', e.get('name', '')),
                'status': e['stream_status'],
                'user_agent': e.get('user_agent', UA),
                'start_utc': e.get('start_utc'),
                'end_utc': e.get('end_utc'),
                'schedule_source': e.get('schedule_source', 'none'),
                'checked_at': probes.get(e['url'], {}).get('checked_at'),
            }
            for e in entries
        ],
        'removed_streams': removed_streams,
    }
    Path('ppv-catalog.json').write_text(json.dumps(catalog, indent=2) + '\n', encoding='utf-8')

    if not entries:
        if WRITE_BLANK_ON_EMPTY:
            blank_header = f'#EXTM3U x-tvg-url="{safe(EPG_URL)}" url-tvg="{safe(EPG_URL)}"\n'
            write_playlist('playlist.m3u', blank_header)
            blank_playlist_written = True
            report['blank_playlist_written'] = True
            Path('status.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
            print(json.dumps(report, indent=2))
            print('No playable streams found; wrote blank playlist.m3u.', flush=True)
            return
        Path('status.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(report, indent=2))
        if FAIL_ON_EMPTY:
            raise RuntimeError('No entries discovered; playlist was not updated. See status.json.')
        print('No entries to publish; preserving existing playlist.m3u.', flush=True)
        return

    Path('status.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, indent=2))
    write_xmltv('epg.xml', entries, catalog=catalog)
    if errors:
        print(f'Publishing partial discovery; {len(errors)} errors recorded in status.json.', flush=True)
    write_playlist('playlist.m3u', render(entries))


if __name__ == '__main__':
    main()
