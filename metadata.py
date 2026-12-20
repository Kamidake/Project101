"""Public PPV catalogue metadata and consistent IPTV presentation."""
from collections import defaultdict
import hashlib
import html
import json
import os
import re
import time
import unicodedata
from urllib.parse import quote, urlsplit

PPV_BASES = ('https://api.ppv.st/api', 'https://api.ppv.cx/api')
LOGO_BASE = 'https://raw.githubusercontent.com/' + os.getenv('GITHUB_REPOSITORY', 'Zer0Spce/ZeroStreamsBAK') + '/main/assets/logos/'
GROUPS = {
    'nba': 'NBA',
    'wwe': 'WWE',
    'ufc': 'UFC',
    'boxing': 'Boxing',
    'fighting': 'Combat Sports',
}
LOGOS = {
    'NBA': 'nba',
    'WWE': 'wwe',
    'UFC': 'ufc',
    'Boxing': 'boxing',
    'Combat Sports': 'combat-sports',
    'PPV': 'ppv',
}
ALLOWED_GROUPS = {'NBA', 'Boxing', 'Combat Sports', 'UFC', 'PPV', 'WWE'}
ALLOWED_TAGS = {'NBA', 'UFC', 'WWE', 'BOXING', 'FIGHTING', 'PPV'}


def is_allowed(group, provider='', tag='', category=''):
    if str(provider).casefold() == 'ppv':
        return True
    if group in ALLOWED_GROUPS:
        return True
    for value in (tag, category):
        norm = str(value or '').strip().upper()
        if norm in ALLOWED_TAGS or norm in {'COMBAT SPORTS', 'COMBAT'}:
            return True
    return False


def clean_title(value):
    value = ' '.join(html.unescape(str(value)).split())
    value = re.sub(r'\bvs\.?\s*', 'vs ', value, flags=re.I)
    value = re.sub(r'\s+at\s+', ' vs ', value, flags=re.I)
    value = re.sub(r'\bLA Clippers\b', 'Los Angeles Clippers', value)
    value = re.sub(r'\bDenamrk\b', 'Denmark', value)
    value = re.sub(r'\s*-\s*(Race|Malaysian Grand Prix)\b', r': \1', value)
    return value.strip()


def event_key(name):
    text = unicodedata.normalize('NFKD', clean_title(name)).casefold()
    return re.sub(r'[^a-z0-9]+', ' ', text).strip()


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def active(item, now):
    if item.get('always_live') in (True, 1, '1'):
        return True
    start = _safe_int(item.get('starts_at'), 0)
    end = _safe_int(item.get('ends_at'), 0)
    return start > 0 and start <= now and (end == 0 or now < end)


def hls_url(value):
    return isinstance(value, str) and urlsplit(value).scheme in ('http', 'https') and '.m3u8' in urlsplit(value).path.lower()


def direct_sources(detail):
    """Accept only directly published HLS. Keep iframe integrations intact."""
    if detail.get('auth') or detail.get('vip_stream'):
        return []
    urls = set()
    for field in ('m3u8', 'playlist_full'):
        if hls_url(detail.get(field)):
            urls.add(detail[field])
    for source in detail.get('sources') or []:
        if source.get('type') in ('hls', 'playlist', 'm3u8') and hls_url(source.get('data')):
            urls.add(source['data'])
    return sorted(urls)


def ppv_catalog(fetcher, now=None):
    now = int(time.time()) if now is None else now
    failure = None
    for api in PPV_BASES:
        try:
            index = json.loads(fetcher(api + '/streams', 'https://ppv.st/'))
            if index.get('success') is not True or not isinstance(index.get('streams'), list):
                raise ValueError('Unexpected PPV catalogue schema')
            break
        except Exception as exc:
            failure = str(exc)
    else:
        return [], [], {'status': 'unavailable', 'error': failure, 'active_events': 0, 'direct_candidates': 0}
    catalog, entries, errors = [], [], []
    embed_only = 0
    for category in index['streams']:
        cat_name = category.get('category') or 'Live'
        for item in category.get('streams') or []:
            if not active(item, now):
                continue
            tag = item.get('tag') or ''
            group = tag if tag in ('NBA', 'UFC', 'WWE') else cat_name
            if not is_allowed(group, provider='PPV', tag=tag, category=cat_name):
                continue
            raw_uri = item.get('uri_name')
            uri = str(raw_uri) if raw_uri else ''
            catalog.append({
                'name': clean_title(item.get('name') or 'Untitled Stream'),
                'poster': item.get('poster') or '',
                'tag': tag,
                'category': cat_name,
                'uri': raw_uri,
                'starts_at': item.get('starts_at'),
                'ends_at': item.get('ends_at'),
                'page': 'https://ppv.st/live/' + uri,
            })
            if not uri:
                errors.append({'id': item.get('id'), 'error': 'Missing stream URI'})
                continue
            try:
                response = json.loads(fetcher(api + '/streams/' + quote(uri, safe='/'), 'https://ppv.st/'))
                if response.get('success') is not True or not isinstance(response.get('data'), dict):
                    raise ValueError('Unexpected PPV stream schema')
                detail = response['data']
                if detail.get('auth') or detail.get('vip_stream'):
                    continue
                found = 0
                for variant in [detail] + list(detail.get('
