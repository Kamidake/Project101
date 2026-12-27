"""Discover RoxieStreams HLS/DASH sources with roxie_scraper-style discovery and EPG export."""
import base64
import concurrent.futures
import datetime as dt
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import random
import re
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    BeautifulSoup = None
    HAS_BS4 = False

from epg import EPG_URL, build_xmltv, resolve_tvg_id
from metadata import (
    clean_title,
    decorate,
    extract_referrer,
    is_blocked_referrer,
    ppv_catalog,
    roxie_group,
)

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

BASE = os.getenv('SOURCE_URL', os.getenv('ROXIE_BASE', 'https://roxiestreams.su/')).rstrip('/') + '/'
BACKUPS = tuple(
    x.rstrip('/') + '/'
    for x in os.getenv(
        'ROXIE_BACKUP_URLS',
        os.getenv(
            'ROXIE_MIRRORS',
            'https://roxiestreams.su,https://roxiestreams.info,https://roxiestreams.biz,https://roxiestreams.cc',
        ),
    ).split(',')
    if x.strip()
)
ROXIE_HOSTS = {
    (urlsplit(u).hostname or '').lower()
    for u in (BASE, *BACKUPS)
    if urlsplit(u).hostname
} or {'roxiestreams.su', 'roxiestreams.info', 'roxiestreams.biz', 'roxiestreams.cc'}

DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/159.0.0.0 Safari/537.36'
)
TIMEOUT = 12
ROXIE_TZ = 'America/Los_Angeles'
FORCE_PW = os.getenv('FORCE_PW', '0').strip().lower() in ('1', 'true', 'yes', 'on')

CATEGORIES = {
    'soccer': 'Soccer',
    'mlb': 'MLB',
    'nba': 'NBA',
    'nfl': 'NFL',
    'nhl': 'NHL',
    'fighting': 'Fighting',
    'motorsports': 'Motorsports',
}

CATEGORY_LOGOS = {
    'soccer': 'https://a.espncdn.com/i/leaguelogos/soccer/500/2.png',
    'mlb': 'https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png',
    'nba': 'https://a.espncdn.com/i/teamlogos/leagues/500/nba.png',
    'nfl': 'https://a.espncdn.com/i/teamlogos/leagues/500/nfl.png',
    'nhl': 'https://a.espncdn.com/i/teamlogos/leagues/500/nhl.png',
    'fighting': 'https://a.espncdn.com/i/teamlogos/leagues/500/ufc.png',
    'motorsports': 'https://a.espncdn.com/i/teamlogos/leagues/500/f1.png',
    'default': f'{BASE}imgs/iconn.png',
}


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
PRESERVE_PLAYLIST_ON_EMPTY = env_bool('PRESERVE_PLAYLIST_ON_EMPTY', True)
USE_REQUESTS = env_bool('USE_REQUESTS', False)
SCRAPE_ALL_BASES = env_bool('SCRAPE_ALL_BASES', False)
SCRAPE_MERGE_BASES = env_bool('SCRAPE_MERGE_BASES', False)
PROBE_ALL_UAS = env_bool('PROBE_ALL_UAS', True)
MAX_UA_PROBES = env_int('MAX_UA_PROBES', 14, minimum=1)
PLAYWRIGHT_MAX_TARGETS = env_int('PLAYWRIGHT_MAX_TARGETS', 30, minimum=1)
KEEP_UNKEYED_DASH = env_bool('KEEP_UNKEYED_DASH', False)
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

UA = clean_opt(os.getenv('HTTP_USER_AGENT', os.getenv('USER_AGENT', DEFAULT_UA))) or DEFAULT_UA

UA_CANDIDATES = (
    UA,
    DEFAULT_UA,
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.8154.109 Mobile Safari/537.36',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/160.0.8195.43 Mobile/15E148 Safari/604.1',
    'VLC/3.0.21 LibVLC/3.0.21',
    'Lavf/61.1.100',
    'ExoPlayerLib/2.19.1 (Linux; Android 14) ExoPlayerLib/2.19.1',
    'curl/8.10.1',
)

_HOST_UA_CACHE = {}
_HOST_UA_LOCK = threading.Lock()
_DOMAIN_CACHE = {}
_DOMAIN_CACHE_LOCK = threading.Lock()
_WARMED_ORIGINS = set()
_PW_COOKIES = {}
_PW_COOKIES_LOCK = threading.Lock()
_LAST_ACTIVE_BASE = BASE
_LAST_DIAGNOSTICS = {
    'dropped_expired_entries': 0,
    'dropped_unkeyed_dash': 0,
    'intercepted_playwright_streams': 0,
}


def candidate_bases():
    seen = set()
    out = []
    for raw in (BASE, *BACKUPS):
        norm = raw.rstrip('/') + '/'
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _cookie_header_value():
    env_cookie = clean_opt(os.getenv('HTTP_COOKIE', ''))
    with _PW_COOKIES_LOCK:
        pw_cookie = '; '.join(f'{k}={v}' for k, v in _PW_COOKIES.items() if k and v)
    if env_cookie and pw_cookie:
        return f'{env_cookie}; {pw_cookie}'
    return env_cookie or pw_cookie


def _build_request_headers(url, referer=None, user_agent=None, accept=None, include_origin=False):
    parsed = urlsplit(url)
    origin = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''
    ref = clean_opt(referer) or (f'{origin}/' if origin else BASE)
    headers = {
        'User-Agent': clean_opt(user_agent) or UA,
        'Referer': ref,
    }
    if accept:
        headers['Accept'] = accept
    if include_origin and origin:
        headers['Origin'] = origin
    auth = clean_opt(os.getenv('HTTP_AUTHORIZATION', ''))
    if auth:
        headers['Authorization'] = auth
    cookie = _cookie_header_value()
    if cookie:
        headers['Cookie'] = cookie
    return headers


def warm_origin(origin):
    clean_origin = (origin or '').rstrip('/')
    if not clean_origin or clean_origin in _WARMED_ORIGINS:
        return
    _WARMED_ORIGINS.add(clean_origin)
    try:
        headers = _build_request_headers(
            clean_origin + '/',
            referer=clean_origin + '/',
            accept='text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        )
        with urlopen(Request(clean_origin + '/', headers=headers), timeout=TIMEOUT) as resp:
            resp.read(4096)
    except Exception:
        pass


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


def parse_roxie_time(when_str):
    when_clean = re.sub(r'\s+', ' ', str(when_str or '')).strip()
    if not when_clean:
        return None
    for fmt in (
        '%B %d, %Y %I:%M %p',
        '%b %d, %Y %I:%M %p',
        '%B %d, %Y %H:%M',
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d %H:%M',
    ):
        try:
            parsed = dt.datetime.strptime(when_clean, fmt).replace(tzinfo=ZoneInfo(ROXIE_TZ))
            return parsed.astimezone(dt.timezone.utc)
        except ValueError:
            continue
    return None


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
    return parse_roxie_time(text)


def decode_embedded_strings(page_html):
    chunks = [page_html or '']
    for b64 in re.findall(r'atob\(\s*[\'"]([A-Za-z0-9+/=]{16,})[\'"]\s*\)', page_html or ''):
        try:
            raw = base64.b64decode(b64).decode('utf-8', errors='ignore')
            if raw:
                chunks.append(raw)
        except Exception:
            continue
    for b64 in re.findall(r'["\'](eyJ[A-Za-z0-9+/=]{20,})["\']', page_html or ''):
        try:
            raw = base64.b64decode(b64).decode('utf-8', errors='ignore')
            if raw:
                chunks.append(raw)
        except Exception:
            continue
    return '\n'.join(chunks)


def normalize_hex_key(raw):
    cleaned = re.sub(r'[^0-9a-fA-F]', '', str(raw or ''))
    return cleaned.lower() if len(cleaned) == 32 else ''


def extract_clearkeys(page_html):
    keys = {}
    searchable = decode_embedded_strings(page_html)
    for block in re.findall(r'clearkeys?\s*:\s*\{([^}]*)\}', searchable, re.IGNORECASE | re.DOTALL):
        for raw_kid, raw_key in re.findall(
            r'["\']?([0-9a-fA-F-]{32,36})["\']?\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']',
            block,
        ):
            kid = normalize_hex_key(raw_kid)
            key = normalize_hex_key(raw_key)
            if kid and key:
                keys[kid] = key
    for block in re.findall(r'clearkey\s*:\s*\{([^}]*)\}', searchable, re.IGNORECASE | re.DOTALL):
        m_kid = re.search(r'keyId\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        m_key = re.search(r'\bkey\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        if m_kid and m_key:
            kid = normalize_hex_key(m_kid.group(1))
            key = normalize_hex_key(m_key.group(1))
            if kid and key:
                keys[kid] = key
    return keys


def extract_subplayer_urls(page_html, base_url):
    out = {}
    searchable = decode_embedded_strings(page_html)
    for m in re.finditer(
        r'<(?:iframe|embed)[^>]+(?:src|data)\s*=\s*["\']([^"\']+)["\']',
        searchable,
        re.IGNORECASE,
    ):
        u = m.group(1)
        if 'youtube.com' in u.lower() or 'chatango' in u.lower():
            continue
        abs_u = urljoin(base_url, u)
        if abs_u:
            out[abs_u] = True
    for m in re.finditer(
        r'playIframePlayer\s*\(\s*[\'"]([^\'"]+)[\'"]\s*\)',
        searchable,
        re.IGNORECASE,
    ):
        abs_u = urljoin(base_url, m.group(1))
        if abs_u:
            out[abs_u] = True
    for m in re.finditer(r'["\']((?:https?://[^"\']+)?/raw/[^"\']+)["\']', searchable, re.IGNORECASE):
        abs_u = urljoin(base_url, m.group(1))
        if abs_u:
            out[abs_u] = True
    return list(out.keys())


def _is_hidden_node(el):
    for n in [el, *el.parents]:
        if not getattr(n, 'attrs', None):
            continue
        if n.has_attr('hidden'):
            return True
        style = str(n.get('style') or '').lower()
        if re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)', style):
            return True
        classes = n.get('class') or []
        if isinstance(classes, str):
            classes = classes.split()
        class_str = ' ' + ' '.join(c.lower() for c in classes) + ' '
        if ' d-none ' in class_str or ' hidden ' in class_str:
            return True
    return False


class _EventsTableParser(HTMLParser):
    def __init__(self, target_url, slug, default_logo, label):
        super().__init__(convert_charrefs=True)
        self.target_url = target_url
        self.slug = slug
        self.default_logo = default_logo
        self.label = label
        self.events = []
        self.seen = set()

        self.table_stack = []
        self.in_row = False
        self.row_hidden = False
        self.row_cells = []
        self.cur_cell = None

    @staticmethod
    def _is_hidden_attrs(attrs_dict):
        if 'hidden' in attrs_dict:
            return True
        style = str(attrs_dict.get('style') or '').lower()
        if re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)', style):
            return True
        classes = str(attrs_dict.get('class') or '').lower().split()
        return any(c in ('d-none', 'hidden') for c in classes)

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        hidden = self._is_hidden_attrs(attrs_dict)

        if tag == 'table':
            classes = set(str(attrs_dict.get('class') or '').lower().split())
            matched = (attrs_dict.get('id') == 'eventsTable') or ('schedule-table' in classes)
            parent_hidden = self.table_stack[-1][1] if self.table_stack else False
            self.table_stack.append((matched, parent_hidden or hidden))
            return

        if not self.table_stack:
            return
        table_matched, table_hidden = self.table_stack[-1]
        if not table_matched or table_hidden:
            return

        if tag == 'tr':
            self.in_row = True
            self.row_hidden = hidden
            self.row_cells = []
            self.cur_cell = None
            return

        if not self.in_row:
            return

        if tag in ('td', 'th'):
            classes = set(str(attrs_dict.get('class') or '').lower().split())
            self.cur_cell = {
                'is_start_time': 'event-start-time' in classes,
                'hidden': hidden,
                'text': [],
                'href': '',
                'img': '',
            }
            return

        if self.cur_cell is None:
            return

        if hidden:
            self.cur_cell['hidden'] = True
        if tag == 'a' and not self.cur_cell['href']:
            self.cur_cell['href'] = str(attrs_dict.get('href') or '').strip()
        elif tag == 'img' and not self.cur_cell['img'] and attrs_dict.get('src'):
            self.cur_cell['img'] = str(attrs_dict.get('src')).strip()

    def handle_data(self, data):
        if self.in_row and self.cur_cell is not None:
            self.cur_cell['text'].append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.in_row and self.cur_cell is not None:
            self.row_cells.append(self.cur_cell)
            self.cur_cell = None
            return

        if tag == 'tr' and self.in_row:
            self._finalize_row()
            self.in_row = False
            self.row_cells = []
            return

        if tag == 'table' and self.table_stack:
            self.table_stack.pop()

    def _finalize_row(self):
        if self.row_hidden or len(self.row_cells) < 2:
            return
        first_td = self.row_cells[0]
        time_td = next((c for c in self.row_cells if c['is_start_time']), None)
        if not time_td or first_td['hidden'] or time_td['hidden']:
            return

        title = re.sub(r'\s+', ' ', ''.join(first_td['text'])).strip()
        raw_href = first_td['href']
        if not title or not raw_href or raw_href == '#' or raw_href.lower().startswith('javascript:'):
            return
        if re.match(r'^(?:no\s+events|tbd|coming\s+soon|test)', title, re.IGNORECASE):
            return

        start_dt = parse_roxie_time(' '.join(''.join(time_td['text']).split()))
        if start_dt is None:
            return

        href = urljoin(self.target_url, raw_href)
        dedup_key = f'{title.lower()}|{int(start_dt.timestamp())}'
        if dedup_key in self.seen:
            return
        self.seen.add(dedup_key)

        img_src = next((c['img'] for c in self.row_cells if c['img']), '')
        row_logo = urljoin(self.target_url, img_src) if img_src else self.default_logo
        self.events.append({
            'title': title,
            'url': href,
            'start_utc': start_dt.isoformat(),
            'end_utc': (start_dt + dt.timedelta(hours=DEFAULT_EVENT_HOURS)).isoformat(),
            'cat': self.label,
            'slug': self.slug,
            'logo': row_logo,
        })


def _parse_events_stdlib(html_body, target_url, slug, label):
    logo = CATEGORY_LOGOS.get(slug.lower(), CATEGORY_LOGOS['default'])
    parser = _EventsTableParser(target_url, slug, logo, label)
    try:
        parser.feed(html_body or '')
        parser.close()
    except Exception:
        return []
    return parser.events


def parse_events_from_html(html_body, target_url, slug, label):
    if not HAS_BS4 or BeautifulSoup is None:
        return _parse_events_stdlib(html_body, target_url, slug, label)
    logo = CATEGORY_LOGOS.get(slug.lower(), CATEGORY_LOGOS['default'])
    soup = BeautifulSoup(html_body or '', 'html.parser')
    tables = soup.select('table#eventsTable, table.schedule-table')
    if not tables:
        return []
    events = []
    seen = set()
    for table in tables:
        if _is_hidden_node(table):
            continue
        rows = table.select('tbody tr') or table.find_all('tr')
        for tr in rows:
            if _is_hidden_node(tr):
                continue
            first_td = tr.find('td')
            a = first_td.find('a', href=True) if first_td else None
            td_t = tr.select_one('td.event-start-time')
            if not a or not td_t or _is_hidden_node(a) or _is_hidden_node(td_t):
                continue
            title = re.sub(r'\s+', ' ', a.get_text(' ', strip=True)).strip()
            raw_href = str(a.get('href') or '').strip()
            if not title or not raw_href or raw_href == '#' or raw_href.lower().startswith('javascript:'):
                continue
            if re.match(r'^(?:no\s+events|tbd|coming\s+soon|test)', title, re.IGNORECASE):
                continue
            start_dt = parse_roxie_time(td_t.get_text(' ', strip=True))
            if start_dt is None:
                continue
            href = urljoin(target_url, raw_href)
            dedup_key = f'{title.lower()}|{int(start_dt.timestamp())}'
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            img = tr.find('img')
            row_logo = urljoin(target_url, str(img.get('src'))) if img and img.get('src') else logo
            events.append({
                'title': title,
                'url': href,
                'start_utc': start_dt.isoformat(),
                'end_utc': (start_dt + dt.timedelta(hours=DEFAULT_EVENT_HOURS)).isoformat(),
                'cat': label,
                'slug': slug,
                'logo': row_logo,
            })
    return events


def _origin_from_referer(referer):
    parts = urlsplit(referer or '')
    if parts.scheme in ('http', 'https') and parts.netloc:
        return f'{parts.scheme}://{parts.netloc}'
    return ''


def fetch(url, referer=None, base_url=None):
    default_ref = clean_opt(referer) or (base_url or BASE)
    parsed = urlsplit(url)
    origin = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''
    uas = (UA, DEFAULT_UA) if UA != DEFAULT_UA else (UA,)
    last_exc = None
    warmed = False

    for candidate_ua in uas:
        headers = _build_request_headers(url, referer=default_ref, user_agent=candidate_ua)
        for attempt in range(2):
            try:
                with urlopen(Request(url, headers=headers), timeout=TIMEOUT) as response:
                    return response.read(2_000_000).decode('utf-8', errors='replace')
            except HTTPError as exc:
                last_exc = exc
                if exc.code in (401, 403) and not warmed and origin:
                    warmed = True
                    warm_origin(origin)
                    headers = _build_request_headers(url, referer=default_ref, user_agent=candidate_ua)
                    continue
                if attempt == 0:
                    time.sleep(0.5)
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.5)
    if last_exc is not None:
        raise last_exc


def fetch_m3u8(url, referer=None, user_agent=None):
    headers = _build_request_headers(
        url,
        referer=referer,
        user_agent=user_agent,
        accept='application/vnd.apple.mpegurl, application/x-mpegURL, */*',
        include_origin=True,
    )
    with urlopen(Request(url, headers=headers), timeout=TIMEOUT) as response:
        return response.read(500_000).decode('utf-8', errors='replace').lstrip('\ufeff')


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
    try:
        body = fetch(url, referer)
    except Exception:
        body = ''
    if body:
        with _DOMAIN_CACHE_LOCK:
            _DOMAIN_CACHE[key] = (now, body)
    return body


def extract_sources_detailed(text, page, domain_loader=load_domains):
    searchable = decode_embedded_strings(html.unescape(text or '').replace(r'\/', '/'))
    page_keys = extract_clearkeys(searchable)
    results = []
    seen = set()

    def add_src(src_type, src_url, keys=None):
        clean_url = (src_url or '').strip()
        if not clean_url or clean_url in seen:
            return
        norm_keys = dict(keys or {})
        if src_type == 'dash' and not norm_keys and not KEEP_UNKEYED_DASH:
            _LAST_DIAGNOSTICS['dropped_unkeyed_dash'] += 1
            return
        seen.add(clean_url)
        results.append({'type': src_type, 'url': clean_url, 'keys': norm_keys})

    for u in re.findall(r'https?://[^\s"\'<>]+\.mpd(?:\?[^\s"\'<>]*)?', searchable, re.IGNORECASE):
        add_src('dash', u, page_keys)
    for u in re.findall(
        r'(?:manifest|file|src)\s*:\s*["\']([^"\']+\.mpd(?:\?[^"\']*)?)["\']',
        searchable,
        re.IGNORECASE,
    ):
        add_src('dash', urljoin(page, u), page_keys)

    for u in re.findall(r'https?://[^\s\'"<>`]+\.m3u8(?:\?[^\s\'"<>`]*)?', searchable, re.IGNORECASE):
        add_src('hls', u)
    for u in re.findall(
        r'(?:file|src|stream_url)\s*[=:]\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
        searchable,
        re.IGNORECASE,
    ):
        add_src('hls', urljoin(page, u))

    calls = re.findall(
        r'getRandomStream\(\s*[\'"]([^\'"]+)[\'"]\s*(?:,\s*[\'"]([^\'"]*)[\'"])?\s*\)',
        searchable,
        re.IGNORECASE,
    )
    if calls:
        default_sub = re.search(r'function\s+getRandomStream\([^)]*subdomain\s*=\s*[\'"]([^\'"]+)', searchable)
        domains = []
        origin = _origin_from_referer(page) or page
        domain_files = set(re.findall(r'fetch\(\s*[\'"]([^\'"]+\.txt)[\'"]', searchable))
        if not domain_files:
            domain_files.add('domainsz77.txt')
        for name in sorted(domain_files):
            body = domain_loader(urljoin(page, name), origin)
            for line in body.splitlines():
                d = line.strip()
                if d and '.' in d and ' ' not in d and '<' not in d and re.fullmatch(r'[A-Za-z0-9.-]+', d):
                    domains.append(d)
        unique_domains = list(dict.fromkeys(domains))
        if unique_domains:
            for stream_path, subdomain in calls:
                sub = (subdomain or (default_sub.group(1) if default_sub else 'admin2')).strip()
                pool_domains = list(unique_domains)
                if len(pool_domains) > 1:
                    random.shuffle(pool_domains)
                for domain in pool_domains[:8]:
                    add_src('hls', f'https://{sub}.{domain}/{stream_path.lstrip("/")}')

    return results


def extract_sources(text, page, domain_loader=load_domains):
    return sorted({item['url'] for item in extract_sources_detailed(text, page, domain_loader=domain_loader)})


def live_media(url, referer, depth=0):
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
    headers = _build_request_headers(segment, referer=referer, user_agent=UA)
    headers['Range'] = 'bytes=0-1023'
    response = urlopen(Request(segment, headers=headers), timeout=TIMEOUT)
    try:
        return bool(response.read(1024))
    finally:
        close_fn = getattr(response, 'close', None)
        if callable(close_fn):
            close_fn()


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


def inspect_hls_with_ua(url, referer, user_agent, timeout=6, depth=0, default_referer=None):
    if depth > 2:
        return 'unverified', 'max_depth'
    parsed = urlsplit(url)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username:
        return 'unverified', 'invalid_url'
    ref = clean_opt(referer) or clean_opt(default_referer) or BASE
    headers = _build_request_headers(
        url,
        referer=ref,
        user_agent=user_agent,
        accept='application/vnd.apple.mpegurl, application/x-mpegURL, application/dash+xml, */*',
        include_origin=True,
    )
    try:
        response = urlopen(Request(url, headers=headers), timeout=timeout)
        try:
            manifest = response.read(200_000).decode('utf-8', errors='replace').lstrip('\ufeff').strip()
        finally:
            close_fn = getattr(response, 'close', None)
            if callable(close_fn):
                close_fn()
    except HTTPError as exc:
        return 'unverified', f'http_{exc.code}'
    except Exception as exc:
        return 'unverified', f'manifest_error:{type(exc).__name__}'

    low = manifest[:120].lower()
    if '<html' in low or '<!doctype html' in low or '403 forbidden' in low or '404 not found' in low:
        return 'unverified', 'html_challenge'

    if '<mpd' in low or 'urn:mpeg:dash:schema:mpd' in manifest:
        return 'reachable', 'alive_mpd'

    if not manifest.startswith('#EXTM3U'):
        return 'unverified', 'not_m3u8'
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
        seg_headers = {**headers, 'Range': 'bytes=0-2047'}
        response = urlopen(Request(segment_url, headers=seg_headers), timeout=timeout)
        try:
            chunk = response.read(2048)
        finally:
            close_fn = getattr(response, 'close', None)
            if callable(close_fn):
                close_fn()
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
            'http_400', 'http_401', 'http_403', 'http_406', 'http_429',
            'html_challenge', 'manifest_error:RemoteDisconnected',
        ):
            break

    if best[0] == 'unverified' and attempts:
        best = (best[0], attempts[-1]['reason'], best[2], attempts)
    if best[0] == 'reachable':
        with _HOST_UA_LOCK:
            _HOST_UA_CACHE[host] = best[2]
    return best


def verify_candidates(entries):
    pairs = {}
    for entry in entries:
        if entry.get('stream_type') == 'dash' and not entry.get('clearkeys') and not KEEP_UNKEYED_DASH:
            continue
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
        keys = entry.get('clearkeys') or {}
        if entry.get('stream_type') == 'dash' and keys:
            for kid, key in keys.items():
                entry_lines.append('#KODIPROP:inputstream.adaptive.license_type=clearkey')
                entry_lines.append(f'#KODIPROP:inputstream.adaptive.license_key={kid}:{key}')
        entry_lines.append(entry['url'])
        lines.extend(entry_lines)
    return '\n'.join(lines) + '\n'


def _atomic_write_text(path, content):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(f'{path}.tmp.{os.getpid()}.{threading.get_ident()}')
    temporary.write_text(content, encoding='utf-8', newline='\n')
    temporary.replace(target)


def write_playlist(path, content):
    _atomic_write_text(path, content)


def write_xmltv(path, entries, catalog=None):
    xml_content = build_xmltv(entries, catalog=catalog)
    if isinstance(xml_content, bytes):
        xml_content = xml_content.decode('utf-8')
    _atomic_write_text(path, xml_content)


def scrape_category_pages_playwright(base, labels=None):
    pages, out_labels, errors = {}, dict(labels or {}), []
    if not HAS_PLAYWRIGHT:
        return pages, out_labels, [{'page': base, 'error': 'Playwright not installed'}]

    clean_base = base.rstrip('/')
    block_re = re.compile(
        r'(doubleclick\.net|googlesyndication|google-analytics|googletagmanager|facebook\.net|adservice|amazon-adsystem|outbrain|taboola|\.(?:png|jpe?g|gif|svg|webp|woff2?|ttf))',
        re.IGNORECASE,
    )
    auth_header = clean_opt(os.getenv('HTTP_AUTHORIZATION', ''))

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled'],
        )
        context = browser.new_context(
            user_agent=UA,
            viewport={'width': 1280, 'height': 720},
            ignore_https_errors=True,
            extra_http_headers={'Authorization': auth_header} if auth_header else None,
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        context.route(
            '**/*',
            lambda route: route.abort() if block_re.search(route.request.url) else route.continue_(),
        )
        page = context.new_page()

        for slug, label in CATEGORIES.items():
            url = f'{clean_base}/{slug}'
            try:
                resp = page.goto(url, wait_until='domcontentloaded', timeout=25000)
                page.wait_for_timeout(1500)
                status = resp.status if resp else 0
                if status not in (200, 304):
                    errors.append({'page': url, 'error': f'HTTP Error {status}'})
                    continue
                body = page.content()
                pages[url] = body
                out_labels[url] = label
                for ev in parse_events_from_html(body, url, slug, label):
                    ev_url = ev['url']
                    out_labels.setdefault(ev_url, ev['title'])
                    pages.setdefault(ev_url, '')
            except Exception as exc:
                errors.append({'page': url, 'error': str(exc)})

        for c in context.cookies():
            if c.get('name') and c.get('value'):
                with _PW_COOKIES_LOCK:
                    _PW_COOKIES[c['name']] = c['value']

        browser.close()

    return pages, out_labels, errors


def scrape_category_pages(base, pool):
    pages, labels, errors = {}, {}, []
    clean_base = base.rstrip('/')

    if USE_REQUESTS:
        def fetch_cat(slug, label):
            url = f'{clean_base}/{slug}'
            try:
                text = fetch(url, clean_base + '/', clean_base + '/')
                events = parse_events_from_html(text, url, slug, label)
                return slug, label, url, text, events, None
            except Exception as exc:
                return slug, label, url, '', [], str(exc)

        futures = [pool.submit(fetch_cat, slug, label) for slug, label in CATEGORIES.items()]
        for fut in concurrent.futures.as_completed(futures):
            slug, label, url, text, events, err = fut.result()
            if text:
                pages[url] = text
                labels[url] = label
            if err:
                errors.append({'page': url, 'error': err})
            for ev in events:
                ev_url = ev['url']
                labels.setdefault(ev_url, ev['title'])
                pages.setdefault(ev_url, '')

    if not pages and HAS_PLAYWRIGHT:
        pw_pages, pw_labels, pw_errors = scrape_category_pages_playwright(base, labels=labels)
        pages.update(pw_pages)
        labels.update(pw_labels)
        errors.extend(pw_errors)

    pending_events = [u for u, body in pages.items() if body == '']
    for i in range(0, len(pending_events), 10):
        batch = pending_events[i:i + 10]
        futs = {pool.submit(fetch, u, clean_base + '/', clean_base + '/'): u for u in batch}
        for fut in concurrent.futures.as_completed(futs):
            u = futs[fut]
            try:
                body = fut.result()
                pages[u] = body
                for sub_url in extract_subplayer_urls(body, u):
                    if sub_url not in pages:
                        try:
                            pages[sub_url] = fetch(sub_url, u, clean_base + '/')
                            labels.setdefault(sub_url, labels.get(u, 'RoxieStreams'))
                        except Exception as exc:
                            errors.append({'page': sub_url, 'error': str(exc)})
            except Exception as exc:
                pages[u] = ''
                errors.append({'page': u, 'error': str(exc)})

    return pages, labels, errors


def discover_roxie(base, pool):
    pages, labels, errors = scrape_category_pages(base, pool)
    if pages:
        return pages, labels, errors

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
        if not text:
            continue
        try:
            detailed = extract_sources_detailed(text, page)
            start_utc, end_utc, schedule_source = extract_event_schedule(text)
            start_iso = start_utc.isoformat() if start_utc else None
            end_iso = end_utc.isoformat() if end_utc else None
            norm_page = _norm_url(page, base_url)
            table_sched = table_schedules.get(norm_page) or table_schedules.get(page)
            if table_sched and schedule_source != 'jsonld':
                start_iso, end_iso, schedule_source = table_sched
            for src in detailed:
                url = src['url']
                candidates.setdefault(url, []).append({
                    'name': clean_title(labels.get(page) or urlsplit(page).path.strip('/')),
                    'group': roxie_group(page),
                    'provider': 'RoxieStreams',
                    'page': page,
                    'url': url,
                    'stream_type': src['type'],
                    'clearkeys': src.get('keys') or {},
                    'start_utc': start_iso,
                    'end_utc': end_iso,
                    'schedule_source': schedule_source,
                })
            if not detailed and re.search(r'<(?:iframe|video)\b', text):
                unsupported.append(page)
        except Exception as exc:
            errors.append({'page': page, 'error': str(exc)})

    for url in list(candidates.keys()):
        before_count = len(candidates[url])
        active = filter_active_entries(candidates[url], now=now, grace_minutes=grace_minutes)
        _LAST_DIAGNOSTICS['dropped_expired_entries'] += max(0, before_count - len(active))
        if active:
            candidates[url] = active
        else:
            candidates.pop(url, None)

    return candidates, unsupported, errors


def extract_event_schedule(text):
    if not text:
        return None, None, 'none'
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
                    return start, end or (start + dt.timedelta(hours=DEFAULT_EVENT_HOURS)), 'jsonld'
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


class _TableScheduleParser(HTMLParser):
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


def resolve_missing_with_playwright(pages, labels, base_url):
    if not HAS_PLAYWRIGHT:
        return {}
    targets = [
        url for url, body in pages.items()
        if not body or not extract_sources_detailed(body, url)
    ][:PLAYWRIGHT_MAX_TARGETS]
    if not targets:
        return {}

    captured = {}
    intercepted = []
    seen_intercepted = set()
    auth_header = clean_opt(os.getenv('HTTP_AUTHORIZATION', ''))

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled'],
        )
        context = browser.new_context(
            user_agent=UA,
            ignore_https_errors=True,
            extra_http_headers={'Authorization': auth_header} if auth_header else None,
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = context.new_page()
        active_target = {'url': base_url}

        def on_response(resp):
            u = resp.url
            if re.search(r'\.(?:m3u8|mpd)(?:\?|$)', u, re.IGNORECASE):
                ref = resp.request.headers.get('referer') or active_target['url']
                key = (u, ref)
                if key not in seen_intercepted:
                    seen_intercepted.add(key)
                    intercepted.append({
                        'page': ref,
                        'url': u,
                        'stream_type': 'dash' if '.mpd' in u.lower() else 'hls',
                    })

        page.on('response', on_response)

        for url in targets:
            active_target['url'] = url
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=15000)
                page.wait_for_timeout(1200)
                btns = page.locator("[onclick*='playIframePlayer']")
                for i in range(min(btns.count(), 5)):
                    try:
                        btns.nth(i).click(timeout=1200)
                        page.wait_for_timeout(800)
                    except Exception:
                        continue
                chunks = [page.content()]
                for frame in page.frames:
                    try:
                        if frame.url and frame.url != 'about:blank':
                            chunks.append(frame.content())
                    except Exception:
                        continue
                captured[url] = '\n'.join(chunks)
            except Exception:
                continue

        for c in context.cookies():
            if c.get('name') and c.get('value'):
                with _PW_COOKIES_LOCK:
                    _PW_COOKIES[c['name']] = c['value']

        browser.close()

    extra_candidates, _, _ = collect_roxie(captured, labels, base_url=base_url)

    for item in intercepted:
        src_url = item['url']
        ref = item['page']
        page_keys = extract_clearkeys(captured.get(ref, ''))
        if item['stream_type'] == 'dash' and not page_keys and not KEEP_UNKEYED_DASH:
            _LAST_DIAGNOSTICS['dropped_unkeyed_dash'] += 1
            continue
        _LAST_DIAGNOSTICS['intercepted_playwright_streams'] += 1
        extra_candidates.setdefault(src_url, []).append({
            'name': clean_title(labels.get(ref) or urlsplit(ref).path.strip('/')),
            'group': roxie_group(ref),
            'provider': 'RoxieStreams',
            'page': ref,
            'url': src_url,
            'stream_type': item['stream_type'],
            'clearkeys': page_keys,
            'start_utc': None,
            'end_utc': None,
            'schedule_source': 'playwright_network',
        })

    return extra_candidates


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
        'labels': dict(labels),
        'errors': errors.copy(),
    }]
    return pages, candidates, unsupported, errors, attempts


def discover_merged_bases(pool=None):
    global BASE, _LAST_ACTIVE_BASE
    merged_pages, merged_candidates, merged_unsupported, merged_errors, attempts = {}, {}, [], [], []
    for base in candidate_bases():
        labels = {}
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
            'labels': dict(labels),
            'errors': errors.copy(),
        })
        if candidates and _LAST_ACTIVE_BASE == BASE:
            _LAST_ACTIVE_BASE = base
    return merged_pages, merged_candidates, list(dict.fromkeys(merged_unsupported)), merged_errors, attempts


def select_roxie(pool=None):
    global BASE, _LAST_ACTIVE_BASE
    attempts = []
    best = None
    pages, candidates, unsupported, errors = {}, {}, [], []
    for base in candidate_bases():
        labels = {}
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
            'labels': dict(labels),
            'errors': errors.copy(),
        })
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
    return [{
        'name': clean_title(FALLBACK_STREAM_NAME),
        'group': FALLBACK_STREAM_GROUP,
        'provider': 'Fallback',
        'page': origin_ref,
        'url': url,
        'stream_type': 'dash' if '.mpd' in url.lower() else 'hls',
        'clearkeys': {},
        'start_utc': None,
        'end_utc': None,
        'schedule_source': 'fallback',
    }]


def main():
    clear_domain_cache()
    _LAST_DIAGNOSTICS['dropped_expired_entries'] = 0
    _LAST_DIAGNOSTICS['dropped_unkeyed_dash'] = 0
    _LAST_DIAGNOSTICS['intercepted_playwright_streams'] = 0

    playlist_path = os.getenv('PLAYLIST_PATH', os.getenv('OUTPUT_M3U', 'playlist.m3u'))
    epg_path = os.getenv('EPG_PATH', os.getenv('OUTPUT_EPG', 'epg.xml'))
    report_path = os.getenv('REPORT_PATH', 'report.json')
    mpd_queue_path = os.getenv('MPD_QUEUE_PATH', os.getenv('OUTPUT_MPD_QUEUE', 'mpd_needs_keys.json'))

    publish_unverified = env_bool('PUBLISH_UNVERIFIED_ON_EMPTY', PUBLISH_UNVERIFIED_ON_EMPTY)
    fail_on_empty = env_bool('FAIL_ON_EMPTY_PLAYABLE', FAIL_ON_EMPTY)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        if SCRAPE_MERGE_BASES:
            pages, candidates, unsupported, errors, attempts = discover_merged_bases(pool=pool)
        elif SCRAPE_ALL_BASES:
            pages, candidates, unsupported, errors, attempts = discover_base_only(BASE, pool=pool)
        else:
            pages, candidates, unsupported, errors, attempts = select_roxie(pool=pool)

    page_labels = {}
    for attempt in attempts:
        if isinstance(attempt, dict) and isinstance(attempt.get('labels'), dict):
            page_labels.update(attempt['labels'])

    if (FORCE_PW or not candidates) and pages and HAS_PLAYWRIGHT:
        extra = resolve_missing_with_playwright(pages, page_labels, BASE)
        for url, items in extra.items():
            candidates.setdefault(url, []).extend(items)

    flat_entries = [item for items in candidates.values() for item in items]
    before_filter = len(flat_entries)
    flat_entries = filter_active_entries(flat_entries)
    _LAST_DIAGNOSTICS['dropped_expired_entries'] += max(0, before_filter - len(flat_entries))

    used_fallback = False
    fallback_entries = []
    if not flat_entries:
        fallback_entries = build_fallback_entries(base_url=BASE)
        if fallback_entries:
            flat_entries = filter_active_entries(fallback_entries)
            used_fallback = bool(flat_entries)
        if not flat_entries and fail_on_empty:
            if PRESERVE_PLAYLIST_ON_EMPTY and Path(playlist_path).exists() and Path(playlist_path).stat().st_size > 32:
                print(f'No streams discovered; keeping existing {playlist_path}', flush=True)
            runtime_err = next(
                (err.get('error') for err in reversed(errors) if err.get('error')),
                'No HLS sources discovered',
            )
            raise RuntimeError(runtime_err)

    raw_probes = verify_candidates(flat_entries) if flat_entries else {}
    by_pair = raw_probes.get('by_pair') or {} if isinstance(raw_probes, dict) else {}
    by_url = raw_probes.get('by_url') or {} if isinstance(raw_probes, dict) else {}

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
    elif PRESERVE_PLAYLIST_ON_EMPTY and Path(playlist_path).exists() and Path(playlist_path).stat().st_size > 32:
        print(f'Published entries empty; preserving existing {playlist_path}', flush=True)

    if wrote_playlist:
        try:
            write_xmltv(epg_path, published_entries, catalog=catalog_items)
        except Exception as exc:
            errors.append({'epg': epg_path, 'error': str(exc)})

    mpd_queue = [
        {
            'title': e.get('name', ''),
            'page': _entry_referrer(e),
            'mpd': e.get('url', ''),
        }
        for e in flat_entries
        if e.get('stream_type') == 'dash' and not e.get('clearkeys')
    ]
    _atomic_write_text(mpd_queue_path, json.dumps(mpd_queue, indent=2))

    report_attempts = [
        {k: v for k, v in a.items() if k != 'labels'} if isinstance(a, dict) else a
        for a in attempts
    ]

    report = {
        'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(),
        'validation_mode': os.getenv('VALIDATION_MODE', 'lightweight_hls'),
        'base': BASE,
        'used_fallback_stream': used_fallback,
        'fallback_stream_url': clean_opt(FALLBACK_STREAM_URL) if used_fallback else '',
        'fallback_expanded_count': len(fallback_entries) if used_fallback else 0,
        'attempts': report_attempts,
        'pages_crawled': len(pages),
        'candidate_urls': len(candidates),
        'total_entries': len(entries),
        'playable_entries': len(playable),
        'published_entries': len(published_entries),
        'verified_urls': len({e['url'] for e in entries if e.get('stream_status') == 'verified'}),
        'reachable_urls': len({e['url'] for e in entries if e.get('stream_status') in ('verified', 'reachable')}),
        'diagnostics': dict(_LAST_DIAGNOSTICS),
        'unsupported_pages': unsupported,
        'errors': errors,
    }
    _atomic_write_text(report_path, json.dumps(report, indent=2))

    if flat_entries and not published_entries and fail_on_empty and not publish_unverified and not is_partial_discovery:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
