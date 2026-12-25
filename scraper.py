"""Discover RoxieStreams HLS sources and export currently reachable live feeds."""
import concurrent.futures
import datetime as dt
import html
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

from epg import EPG_URL, build_xmltv, resolve_tvg_id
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


def clean_opt(value):
    return re.sub(r'[\r\n\x00]+', ' ', str(value or '')).strip()


FAIL_ON_EMPTY = env_bool('FAIL_ON_EMPTY_PLAYABLE', True)
PUBLISH_UNVERIFIED_ON_EMPTY = env_bool('PUBLISH_UNVERIFIED_ON_EMPTY', False)
WRITE_BLANK_ON_EMPTY = env_bool('WRITE_BLANK_ON_EMPTY', False)
SCRAPE_ALL_BASES = env_bool('SCRAPE_ALL_BASES', False)
SCRAPE_MERGE_BASES = env_bool('SCRAPE_MERGE_BASES', False)
PROBE_ALL_UAS = env_bool('PROBE_ALL_UAS', True)
MAX_UA_PROBES = env_int('MAX_UA_PROBES', 14, minimum=1)
DEFAULT_EVENT_TZ = os.getenv('EVENT_DEFAULT_TZ', 'Asia/Manila').strip() or 'Asia/Manila'
DEFAULT_EVENT_HOURS = env_int('EVENT_DEFAULT_DURATION_HOURS', 3, minimum=1)
EVENT_GRACE_MINUTES = env_int('EVENT_EXPIRED_GRACE_MINUTES', 60, minimum=0)
DROP_EXPIRED_EVENTS = env_bool('DROP_EXPIRED_EVENTS', True)
EXPAND_FALLBACK_VARIANTS = env_bool('EXPAND_FALLBACK_VARIANTS', False)

FALLBACK_STREAM_URL = clean_opt(os.getenv('FALLBACK_STREAM_URL', ''))
FALLBACK_STREAM_NAME = clean_opt(os.getenv('FALLBACK_STREAM_NAME', 'Fallback Stream')) or 'Fallback Stream'
FALLBACK_STREAM_GROUP = clean_opt(os.getenv('FALLBACK_STREAM_GROUP', 'Live Sports')) or 'Live Sports'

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
    'SGT': ZoneInfo('Asia/Singapore'),
    'HKT': ZoneInfo('Asia/Hong_Kong'),
    'BST': ZoneInfo('Europe/London'),
    'CET': ZoneInfo('Europe/Berlin'),
    'CEST': ZoneInfo('Europe/Berlin'),
}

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
_DOMAIN_CACHE = {}
_DOMAIN_CACHE_LOCK = threading.Lock()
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


def _parse_iso_utc(value):
    if not value:
        return None
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def is_stream_expired(entry, now=None, grace_minutes=EVENT_GRACE_MINUTES):
    """Return True if the entry's scheduled end (or start + default duration) passed > grace_minutes ago."""
    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    end_dt = _parse_iso_utc(entry.get('end_utc'))
    if end_dt is None:
        start_dt = _parse_iso_utc(entry.get('start_utc'))
        if start_dt is None:
            return False
        end_dt = start_dt + dt.timedelta(hours=DEFAULT_EVENT_HOURS)
    cutoff = now_utc - dt.timedelta(minutes=grace_minutes)
    return end_dt <= cutoff


def filter_active_entries(entries, now=None, grace_minutes=EVENT_GRACE_MINUTES):
    if not DROP_EXPIRED_EVENTS:
        return list(entries)
    return [e for e in entries if not is_stream_expired(e, now=now, grace_minutes=grace_minutes)]


def _is_countdown_text(text):
    return bool(re.search(r'\b\d+\s*d\s+\d+\s*h\s+\d+\s*m', text, flags=re.IGNORECASE))


def parse_event_datetime(raw, default_tz=DEFAULT_EVENT_TZ):
    text = ' '.join(clean_opt(raw).split())
    if not text or _is_countdown_text(text):
        return None

    default_zone = _resolve_tz(default_tz)
    iso_candidate = re.sub(r'Z$', '+00:00', text, flags=re.IGNORECASE)
    try:
        parsed = dt.datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=default_zone)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        pass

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
            self.in_row = False
            self.in_cell = False
            self.cell_index = -1


def extract_table_schedules(pages, base_url=None):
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
    if not text:
        return None, None, 'none'
    start, end, source = _extract_jsonld_schedule(text)
    if start:
        return start, end or (start + dt.timedelta(hours=DEFAULT_EVENT_HOURS)), source
    for match in re.finditer(
        r'<(?:time|span|div|p)[^>]*(?:datetime|data-start|data-event-time|data-time)=["\']([^"\']+)["\'][^>]*>',
        text,
        flags=re.IGNORECASE,
    ):
        start = parse_event_datetime(match.group(1))
        if start:
            return start, start + dt.timedelta(hours=DEFAULT_EVENT_HOURS), 'html_attr'
    plain = ' '.join(re.sub(r'<[^>]+>', ' ', html.unescape(text)).split())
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


def _origin_from_referer(referer):
    parts = urlsplit(referer or '')
    if parts.scheme in ('http', 'https') and parts.netloc:
        return f'{parts.scheme}://{parts.netloc}'
    return ''


def fetch(url, referer=None, base_url=None):
    default_ref = clean_opt(referer) or (base_url or BASE)
    for attempt in range(2):
        try:
            with urlopen(Request(url, headers={'User-Agent': UA, 'Referer': default_ref}), timeout=TIMEOUT) as response:
                return response.read(2_000_000).decode('utf-8', errors='replace')
        except Exception:
            if attempt:
                raise
            time.sleep(0.5)


def fetch_m3u8(url, referer=None, user_agent=None):
    """Fetch an HLS manifest with matching Referer, Origin, and Accept headers."""
    parsed = urlsplit(url)
    origin = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''
    ref = clean_opt(referer) or (f'{origin}/' if origin else BASE)
    headers = {
        'User-Agent': clean_opt(user_agent) or UA,
        'Referer': ref,
        'Accept': 'application/vnd.apple.mpegurl, application/x-mpegURL, */*',
    }
    if origin:
        headers['Origin'] = origin
    with urlopen(Request(url, headers=headers), timeout=TIMEOUT) as response:
        return response.read(500_000).decode('utf-8', errors='replace').lstrip('\ufeff')


def parse_hls_manifest(url, referer=None, depth=0, max_depth=2):
    """Parse an M3U8 manifest into variants, nested variants, keys, and sample segments."""
    text = fetch_m3u8(url, referer=referer)
    if not text.strip().startswith('#EXTM3U'):
        raise ValueError(f'Not an M3U8 manifest: {url}')

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    variants = []
    segments = []
    keys = []
    pending_inf = None

    for ln in lines:
        if ln.startswith('#EXT-X-KEY:'):
            keys.append(ln)
        elif ln.startswith('#EXT-X-STREAM-INF:'):
            pending_inf = ln
        elif ln.startswith('#EXTINF:'):
            pending_inf = ln
        elif not ln.startswith('#'):
            resolved = urljoin(url, ln)
            if pending_inf and 'STREAM-INF' in pending_inf:
                res_match = re.search(r'RESOLUTION=(\d+x\d+)', pending_inf)
                bw_match = re.search(r'BANDWIDTH=(\d+)', pending_inf)
                name_match = re.search(r'(?:NAME|GROUP-ID)="([^"]+)"', pending_inf)
                variants.append({
                    'meta': pending_inf,
                    'url': resolved,
                    'resolution': res_match.group(1) if res_match else '',
                    'bandwidth': int(bw_match.group(1)) if bw_match else 0,
                    'label': name_match.group(1) if name_match else '',
                })
            else:
                segments.append(resolved)
            pending_inf = None

    nested = []
    if depth < max_depth:
        for variant in variants[:6]:
            try:
                nested.append(parse_hls_manifest(variant['url'], referer=url, depth=depth + 1, max_depth=max_depth))
            except Exception:
                continue

    return {
        'url': url,
        'is_master': bool(variants),
        'is_live': '#EXT-X-ENDLIST' not in text,
        'encrypted': bool(keys),
        'keys': keys,
        'variants': variants,
        'nested': nested,
        'segments_sample': segments[-5:],
        'segment_count': len(segments),
        'extra_urls': sorted(set(re.findall(r'https?://[^\s"\'<>]+', text))),
    }


def extract_hls_variants(url, referer=None):
    """Return leaf variant dicts for a master M3U8, or an empty list if single-media/unreachable."""
    try:
        parsed = parse_hls_manifest(url, referer=referer)
    except Exception:
        return []
    found = []
    seen = set()

    def collect(node):
        for v in node.get('variants') or []:
            v_url = v['url']
            if v_url not in seen:
                seen.add(v_url)
                found.append(v)
        for child in node.get('nested') or []:
            collect(child)

    collect(parsed)
    return found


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
        host = (parts.hostname or '').lower()
        if host in ROXIE_HOSTS:
            target = urlsplit(base)
            url = urlunsplit((target.scheme, target.netloc, parts.path, parts.query, ''))
            parts = urlsplit(url)
        if parts.netloc != urlsplit(base).netloc:
            continue
        if parts.query or re.search(r'\.[a-zA-Z0-9]{2,5}$', parts.path) or parts.path == '/multiview':
            continue
        yield url, ' '.join(label.split())


def clear_domain_cache():
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_CACHE.clear()


def load_domains(url, referer, ttl_seconds=900):
    host = (urlsplit(referer or url).hostname or '').lower()
    key = (host, url)
    now = time.monotonic()
    with _DOMAIN_CACHE_LOCK:
        cached = _DOMAIN_CACHE.get(key)
        if cached and (now - cached[0]) < ttl_seconds:
            return cached[1]
    body = fetch(url, referer)
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_CACHE[key] = (now, body)
    return body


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
    origin = _origin_from_referer(page) or page
    for name in set(re.findall(r"fetch\(\s*['\"]([^'\"]+\.txt)['\"]", text)):
        domains += [
            d.strip()
            for d in domain_loader(urljoin(page, name), origin).splitlines()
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
    return inspect_hls_with_ua(url, referer, UA, timeout=timeout, depth=depth)


def inspect_hls(url, referer, timeout=6, depth=0):
    status, _ = inspect_hls_detail(url, referer, timeout=timeout, depth=depth)
    return status


def inspect_hls_scan_uas(url, referer, timeout=6):
    """Sweep candidate User-Agents for a URL until one verifies/reaches media."""
    host = (urlsplit(url).hostname or '').lower()
    candidates = []
    seen = set()
    with _HOST_UA_LOCK:
        cached = _HOST_UA_CACHE.get(host)
    if cached:
        candidates.append(cached)
        seen.add(cached)
    for candidate in (UA, *UA_CANDIDATES):
        cleaned = clean_opt(candidate)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)
    candidates = candidates[:1] if not PROBE_ALL_UAS else candidates[:MAX_UA_PROBES]

    attempts = []
    best = ('unverified', 'no_ua_attempts', UA, attempts)
    rank = {'unverified': 0, 'unplayable': 0, 'reachable': 1, 'verified': 2}

    for candidate_ua in candidates:
        status, reason = inspect_hls_with_ua(url, referer, candidate_ua, timeout=timeout)
        attempts.append({'user_agent': candidate_ua, 'status': status, 'reason': reason})
        if rank.get(status, 0) > rank.get(best[0], 0):
            best = (status, reason, candidate_ua, attempts)
        if status == 'verified':
            with _HOST_UA_LOCK:
                _HOST_UA_CACHE[host] = candidate_ua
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
        with _HOST_UA_LOCK:
            _HOST_UA_CACHE[host] = best[2]
    return best


def verify_candidates(entries):
    """Probe each (url, referrer) pair across candidate UAs and report best match."""
    pairs = {}
    for entry in entries:
        ref = clean_opt(entry.get('page') or extract_referrer(entry))
        pairs.setdefault((entry['url'], ref), (entry['url'], ref))
    checked_at = dt.datetime.now(dt.timezone.utc).isoformat()
    rank = {'unverified': 0, 'unplayable': 0, 'reachable': 1, 'verified': 2}

    def probe(item):
        url, referer = item
        try:
            state, reason, matched_ua, attempts = inspect_hls_scan_uas(url, referer)
        except Exception as exc:
            state, reason, matched_ua, attempts = 'unverified', f'probe_error:{type(exc).__name__}', UA, []
        return (url, referer), {
            'status': state,
            'reason': reason,
            'user_agent': matched_ua,
            'referer': referer,
            'ua_attempts': attempts,
            'checked_at': checked_at,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        by_pair = {}
        by_url = {}
        for key, info in pool.map(probe, pairs.values()):
            url, _ = key
            prev_pair = by_pair.get(key)
            if prev_pair is None or rank.get(info['status'], 0) > rank.get(prev_pair['status'], 0):
                by_pair[key] = info
            prev_url = by_url.get(url)
            if prev_url is None or rank.get(info['status'], 0) > rank.get(prev_url['status'], 0):
                by_url[url] = info
        return {'by_pair': by_pair, 'by_url': by_url}


def safe(value):
    return ' '.join(clean_opt(value).replace('"', "'").split())


def _entry_referrer(entry):
    return clean_opt(entry.get('page') or extract_referrer(entry))


def prepare_published_entries(entries):
    """Filter expired/blocked entries and lock deterministic tvg_id values."""
    prepared = []
    for entry in entries:
        if is_stream_expired(entry):
            continue
        referrer = _entry_referrer(entry)
        if is_blocked_referrer(referrer, extract_referrer(entry)):
            continue
        item = dict(entry)
        item['tvg_id'] = safe(resolve_tvg_id(item))
        prepared.append(item)
    return prepared


def render(entries):
    header = f'#EXTM3U x-tvg-url="{safe(EPG_URL)}" url-tvg="{safe(EPG_URL)}"'
    lines = [header]
    for entry in prepare_published_entries(entries):
        referrer = _entry_referrer(entry)
        label = safe(entry.get('display_name', entry['name']))
        stream_status = entry.get('stream_status', 'unverified')
        if stream_status not in ('verified', 'reachable', 'unverified'):
            stream_status = 'unverified'
        user_agent = safe(entry.get('user_agent') or entry.get('http-user-agent') or UA)
        entry_lines = [
            f'#EXTINF:-1 tvg-id="{entry["tvg_id"]}" tvg-name="{label}" '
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


def write_xmltv(path, entries, catalog=None):
    xml_content = build_xmltv(entries, catalog=catalog)
    if isinstance(xml_content, bytes):
        xml_content = xml_content.decode('utf-8')
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(f'{path}.tmp')
    temporary.write_text(xml_content, encoding='utf-8')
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
        futures = {pool.submit(fetch, url, base, base): url for url in batch}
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


def collect_roxie(pages, labels, base_url=None, now=None, grace_minutes=EVENT_GRACE_MINUTES):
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

    for url in list(candidates.keys()):
        active = filter_active_entries(candidates[url], now=now, grace_minutes=grace_minutes)
        if active:
            candidates[url] = active
        else:
            candidates.pop(url, None)

    return candidates, unsupported, errors


def _run_pool_task(pool, fn, *args):
    if pool is not None:
        return fn(*args, pool)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as temp_pool:
        return fn(*args, temp_pool)


def discover_base_only(base, pool=None):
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


def discover_merged_bases(pool=None):
    global BASE, _LAST_ACTIVE_BASE
    merged_pages, merged_candidates, merged_unsupported, merged_errors, attempts = {}, {}, [], [], []
    for base in dict.fromkeys((BASE, *BACKUPS)):
        try:
            pages, labels, errors = _run_pool_task(pool, discover_roxie, base)
            candidates, unsupported, source_errors = collect_roxie(pages, labels, base_url=base)
            errors.extend(source_errors)
        except Exception as exc:
            pages, candidates, unsupported, errors = {}, {}, [], [{'error': str(exc)}]
        merged_pages.update(pages)
        for url, items in candidates.items():
            merged_candidates.setdefault(url, []).extend(items)
        merged_unsupported.extend(unsupported)
        merged_errors.extend(errors)
        attempts.append({
            'base': base,
            'pages': len(pages),
            'candidates': len(candidates),
            'errors': errors.copy(),
        })
        if candidates and _LAST_ACTIVE_BASE == BASE:
            _LAST_ACTIVE_BASE = base
    return merged_pages, merged_candidates, list(dict.fromkeys(merged_unsupported)), merged_errors, attempts


def select_roxie(pool=None):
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
        if candidates:
            BASE = base
            _LAST_ACTIVE_BASE = base
            return pages, candidates, unsupported, errors, attempts
        if best is None or len(pages) > len(best[0]):
            best = (pages, candidates, unsupported, errors)
    if best is not None:
        pages, candidates, unsupported, errors = best
    return pages, candidates, unsupported, errors, attempts


def build_fallback_entries(base_url=None):
    url = clean_opt(FALLBACK_STREAM_URL)
    if not url:
        return []
    parts = urlsplit(url)
    origin_ref = f'{parts.scheme}://{parts.netloc}/' if parts.scheme and parts.netloc else (clean_opt(base_url) or BASE)
    base_entry = {
        'name': clean_title(FALLBACK_STREAM_NAME),
        'group': FALLBACK_STREAM_GROUP,
        'provider': 'Fallback',
        'page': origin_ref,
        'url': url,
        'start_utc': None,
        'end_utc': None,
        'schedule_source': 'fallback',
    }
    if not EXPAND_FALLBACK_VARIANTS:
        return [base_entry]
    variants = extract_hls_variants(url, referer=origin_ref)
    if not variants:
        return [base_entry]
    expanded = []
    for idx, var in enumerate(variants, start=1):
        suffix_parts = [p for p in (var.get('label'), var.get('resolution')) if p]
        suffix = ' '.join(suffix_parts) or f'Variant {idx}'
        expanded.append({
            **base_entry,
            'name': clean_title(f'{FALLBACK_STREAM_NAME} ({suffix})'),
            'url': var['url'],
        })
    return expanded


def main():
    clear_domain_cache()
    playlist_path = os.getenv('PLAYLIST_PATH', 'playlist.m3u')
    epg_path = os.getenv('EPG_PATH', 'epg.xml')
    report_path = os.getenv('REPORT_PATH', 'report.json')

    publish_unverified = env_bool('PUBLISH_UNVERIFIED_ON_EMPTY', PUBLISH_UNVERIFIED_ON_EMPTY)
    fail_on_empty = env_bool('FAIL_ON_EMPTY_PLAYABLE', FAIL_ON_EMPTY)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        if SCRAPE_MERGE_BASES:
            pages, candidates, unsupported, errors, attempts = discover_merged_bases(pool=pool)
        elif SCRAPE_ALL_BASES:
            pages, candidates, unsupported, errors, attempts = discover_base_only(BASE, pool=pool)
        else:
            pages, candidates, unsupported, errors, attempts = select_roxie(pool=pool)

    flat_entries = [item for items in candidates.values() for item in items]
    flat_entries = filter_active_entries(flat_entries)

    used_fallback = False
    fallback_entries = []
    if not flat_entries:
        fallback_entries = build_fallback_entries(base_url=BASE)
        if fallback_entries:
            flat_entries = filter_active_entries(fallback_entries)
            used_fallback = bool(flat_entries)
        if not flat_entries and fail_on_empty:
            runtime_err = next(
                (err.get('error') for err in reversed(errors) if err.get('error')),
                'No HLS sources discovered',
            )
            raise RuntimeError(runtime_err)

    raw_probes = verify_candidates(flat_entries) if flat_entries else {}
    if isinstance(raw_probes, dict) and 'by_pair' in raw_probes:
        by_pair = raw_probes.get('by_pair') or {}
        by_url = raw_probes.get('by_url') or {}
    else:
        by_pair = {}
        by_url = raw_probes if isinstance(raw_probes, dict) else {}

    entries = []
    for entry in flat_entries:
        url = entry['url']
        ref = _entry_referrer(entry)
        info = by_pair.get((url, ref)) or by_url.get(url) or {}
        enriched = dict(entry)
        enriched['stream_status'] = info.get('status', 'unverified')
        if info.get('user_agent'):
            enriched['user_agent'] = info['user_agent']
        entries.append(enriched)

    catalog_items = []
    if entries:
        try:
            raw_catalog = ppv_catalog(entries)
            if isinstance(raw_catalog, tuple) and raw_catalog:
                catalog_items = raw_catalog[0] if isinstance(raw_catalog[0], list) else []
            elif isinstance(raw_catalog, list):
                catalog_items = raw_catalog
        except Exception:
            catalog_items = []

    entries = decorate(entries, catalog_items)
    playable = [e for e in entries if e.get('stream_status') in ('verified', 'reachable')]
    is_partial_discovery = bool(candidates) and bool(errors)

    if playable:
        publish_entries = playable
    elif publish_unverified or is_partial_discovery or used_fallback:
        publish_entries = entries
    else:
        publish_entries = []

    published_entries = prepare_published_entries(publish_entries)

    wrote_playlist = False
    if published_entries:
        write_playlist(playlist_path, render(published_entries))
        wrote_playlist = True
    elif WRITE_BLANK_ON_EMPTY:
        write_playlist(playlist_path, render([]))
        wrote_playlist = True

    if wrote_playlist:
        try:
            write_xmltv(epg_path, published_entries, catalog=catalog_items)
        except Exception as exc:
            errors.append({'epg': epg_path, 'error': str(exc)})

    report = {
        'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(),
        'validation_mode': os.getenv('VALIDATION_MODE', 'lightweight_hls'),
        'base': BASE,
        'used_fallback_stream': used_fallback,
        'fallback_stream_url': clean_opt(FALLBACK_STREAM_URL) if used_fallback else '',
        'fallback_expanded_count': len(fallback_entries) if used_fallback else 0,
        'attempts': attempts,
        'pages_crawled': len(pages),
        'candidate_urls': len(candidates),
        'total_entries': len(entries),
        'playable_entries': len(playable),
        'published_entries': len(published_entries),
        'verified_urls': len({e['url'] for e in entries if e.get('stream_status') == 'verified'}),
        'reachable_urls': len({e['url'] for e in entries if e.get('stream_status') in ('verified', 'reachable')}),
        'unsupported_pages': unsupported,
        'errors': errors,
    }
    Path(report_path).parent.mkdir(parents=True, exist_ok=True)
    Path(report_path).write_text(json.dumps(report, indent=2), encoding='utf-8')

    if flat_entries and not published_entries and fail_on_empty and not publish_unverified and not is_partial_discovery:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
