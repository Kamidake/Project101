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
EVENT_GRACE_MINUTES = env_int('EVENT_EXPIRED_GRACE_MINUTES', 60, minimum=0)
DROP_EXPIRED_EVENTS = env_bool('DROP_EXPIRED_EVENTS', True)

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
        '%
