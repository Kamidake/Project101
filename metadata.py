"""Public PPV catalogue metadata and consistent IPTV presentation."""
from collections import defaultdict
import hashlib
import html
import json
import os
import re
import time
import unicodedata
from urllib.parse import quote, unquote, urlsplit

PPV_BASES = ('https://api.ppv.st/api', 'https://api.ppv.cx/api')
LOGO_BASE = 'https://raw.githubusercontent.com/' + os.getenv('GITHUB_REPOSITORY', 'Kamidake/Project101') + '/main/assets/logos/'
GROUPS = {
    'nfl': 'NFL',
    'nba': 'NBA',
    'wwe': 'WWE',
    'ufc': 'UFC',
    'boxing': 'Boxing',
    'fighting': 'Combat Sports',
}
LOGOS = {
    'NFL': 'nfl',
    'NBA': 'nba',
    'WWE': 'wwe',
    'UFC': 'ufc',
    'Boxing': 'boxing',
    'Combat Sports': 'combat-sports',
    'PPV': 'ppv',
}
ALLOWED_GROUPS = {'NBA', 'Boxing', 'Combat Sports', 'UFC', 'PPV', 'WWE'}
ALLOWED_TAGS = {'NBA', 'UFC', 'WWE', 'BOXING', 'FIGHTING', 'PPV'}
STRICT_ALLOWLIST = os.getenv('ALLOWED_GROUPS_ONLY', '0').strip().lower() in ('1', 'true', 'yes', 'on')
BLOCKED_REFERRER_WORDS = ('soccer', 'nhl', 'f1', 'nfl', 'floracing', 'redzone')
BLOCKED_REFERRER_RE = re.compile(
    r'(?:' + '|'.join(re.escape(w) for w in BLOCKED_REFERRER_WORDS) + r')',
    flags=re.I,
)


def extract_referrer(item):
    if not isinstance(item, dict):
        return ''
    vals = []

    def _walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                key = str(k).strip().lower().replace('_', '-')
                if 'refer' in key or key == 'origin':
                    _walk(v)
                elif key == 'headers' and isinstance(v, dict):
                    for hk, hv in v.items():
                        hkey = str(hk).strip().lower().replace('_', '-')
                        if 'refer' in hkey or hkey == 'origin':
                            _walk(hv)
        elif isinstance(obj, (list, tuple, set)):
            for x in obj:
                _walk(x)
        elif obj:
            vals.append(str(obj))

    _walk(item)
    return ' '.join(vals)


def is_blocked_referrer(*values):
    for v in values:
        if not v:
            continue
        raw = str(v)
        decoded = unquote(raw)
        for candidate in (raw, decoded):
            if BLOCKED_REFERRER_RE.search(candidate):
                return True
    return False


def filter_blocked_entries(entries):
    kept = []
    for entry in entries:
        if is_blocked_referrer(extract_referrer(entry)):
            continue
        kept.append(entry)
    return kept


def normalize_group(group, tag='', category=''):
    for candidate in (group, tag, category):
        text = str(candidate or '').strip()
        if not text:
            continue
        low = text.casefold()
        if low in GROUPS:
            return GROUPS[low]
        if low in {'combat', 'combat sports', 'mma'}:
            return 'Combat Sports'
        if text in ALLOWED_GROUPS:
            return text
    return 'PPV'


def is_allowed(group, provider='', tag='', category='', referrer=''):
    if is_blocked_referrer(referrer):
        return False
    if str(group) == 'Shared Channels':
        return True
    if group in ALLOWED_GROUPS:
        return True
    for value in (tag, category):
        norm = str(value or '').strip().upper()
        if norm in ALLOWED_TAGS or norm in {'COMBAT SPORTS', 'COMBAT'}:
            return True
    if not STRICT_ALLOWLIST:
        return True
    return str(group or '').strip() in ('', 'Live') and str(provider).casefold() == 'ppv'


def clean_title(value):
    value = ' '.join(html.unescape(str(value)).split())
    value = re.sub(r'\bvs\.?\s*', 'vs ', value, flags=re.I)
    value = re.sub(r'(?<=[A-Za-z0-9])\s+at\s+(?=[A-Za-z0-9])', ' vs ', value, flags=re.I)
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
    if not isinstance(value, str):
        return False
    parts = urlsplit(value)
    return parts.scheme in ('http', 'https') and parts.path.lower().endswith('.m3u8')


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


def _fetch_with_referrer(fetcher, url, referer):
    if is_blocked_referrer(referer):
        raise ValueError(f'Blocked HTTP referrer: {referer}')
    return fetcher(url, referer)


def ppv_catalog(fetcher, now=None):
    now = int(time.time()) if now is None else now
    referer = 'https://ppv.st/'
    if is_blocked_referrer(referer):
        return [], [], {'status': 'blocked', 'error': 'Blocked HTTP referrer', 'active_events': 0, 'direct_candidates': 0}
    failure = None
    for api in PPV_BASES:
        try:
            index = json.loads(_fetch_with_referrer(fetcher, api + '/streams', referer))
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
            item_ref = extract_referrer(item) or referer
            if is_blocked_referrer(item_ref):
                continue
            tag = item.get('tag') or ''
            group = normalize_group(tag if tag in ('NBA', 'UFC', 'WWE') else cat_name, tag=tag, category=cat_name)
            raw_uri = item.get('uri_name')
            uri = str(raw_uri) if raw_uri else ''
            page = 'https://ppv.st/live/' + quote(uri, safe='/')
            if is_blocked_referrer(item_ref, page, uri):
                continue
            if STRICT_ALLOWLIST and not is_allowed(group, provider='PPV', tag=tag, category=cat_name, referrer=item_ref):
                continue
            catalog.append({
                'name': clean_title(item.get('name') or 'Untitled Stream'),
                'poster': item.get('poster') or '',
                'tag': tag,
                'category': cat_name,
                'uri': raw_uri,
                'starts_at': item.get('starts_at'),
                'ends_at': item.get('ends_at'),
                'page': page,
                'referer': item_ref,
                'http-referrer': item_ref,
            })
            if not uri:
                errors.append({'id': item.get('id'), 'error': 'Missing stream URI'})
                continue
            try:
                response = json.loads(_fetch_with_referrer(fetcher, api + '/streams/' + quote(uri, safe='/'), item_ref))
                if response.get('success') is not True or not isinstance(response.get('data'), dict):
                    raise ValueError('Unexpected PPV stream schema')
                detail = response['data']
                if detail.get('auth') or detail.get('vip_stream'):
                    continue
                found = 0
                for variant in [detail] + list(detail.get('substreams') or []):
                    variant_ref = extract_referrer(variant) or item_ref
                    variant_uri = str(variant.get('uri') or uri)
                    variant_page = 'https://ppv.st/live/' + quote(variant_uri, safe='/')
                    if is_blocked_referrer(variant_ref, variant_page):
                        continue
                    for url in direct_sources(variant):
                        found += 1
                        entries.append({
                            'name': clean_title(item.get('name') or detail.get('name') or 'Untitled Stream'),
                            'group': group if group in ALLOWED_GROUPS else 'PPV',
                            'page': variant_page,
                            'referer': variant_ref,
                            'http-referrer': variant_ref,
                            'url': url,
                            'provider': 'PPV',
                            'poster': item.get('poster') or '',
                            'source_tag': variant.get('source_tag') or detail.get('source_tag') or '',
                            'locale': variant.get('locale') or item.get('locale') or '',
                            'identity': f'ppv:{variant.get("id", item.get("id"))}:{urlsplit(url).path}',
                            'starts_at': _safe_int(item.get('starts_at'), 0),
                        })
                if found == 0:
                    embed_only += 1
            except Exception as exc:
                errors.append({'uri': uri, 'error': str(exc)})
    return catalog, entries, {
        'status': 'partial' if errors else ('direct-hls' if entries else 'embed-only'),
        'active_events': len(catalog),
        'direct_candidates': len(entries),
        'embed_only_events': embed_only,
        'errors': errors,
    }


def roxie_group(page):
    slug = urlsplit(page).path.strip('/').split('-')[0].lower()
    return GROUPS.get(slug, 'Live')


def fallback_logo(group):
    return LOGO_BASE + LOGOS.get(group, 'live') + '.png'


def decorate(entries, catalog):
    """Dedupe exact URLs; merge matching event names, number distinct feeds."""
    metadata = {}
    for item in catalog:
        item_ref = extract_referrer(item)
        if is_blocked_referrer(item_ref):
            continue
        if is_allowed(
            item.get('tag') or item.get('category', ''),
            provider='PPV',
            tag=item.get('tag', ''),
            category=item.get('category', ''),
            referrer=item_ref,
        ):
            metadata.setdefault(event_key(item['name']), item)
    by_url = defaultdict(list)
    for entry in entries:
        if is_blocked_referrer(extract_referrer(entry)):
            continue
        by_url[entry['url']].append(dict(entry))
    unique = []
    for url, aliases in sorted(by_url.items()):
        aliases.sort(key=lambda e: (e.get('provider', 'RoxieStreams'), e['page'], e['name']))
        entry = aliases[0]
        names = {event_key(e['name']) for e in aliases}
        entry['provider'] = ' + '.join(sorted({e.get('provider', 'RoxieStreams') for e in aliases}))
        if len(names) > 1:
            channel = urlsplit(url).path.rsplit('/', 1)[-1].removesuffix('.m3u8')
            entry['name'] = channel.upper() + ' — Shared Feed'
            entry['group'] = 'Shared Channels'
            entry['poster'] = ''
        else:
            entry['name'] = clean_title(entry['name'])
            match = metadata.get(event_key(entry['name']))
            if match:
                entry['name'] = clean_title(match['name'])
                entry['poster'] = match['poster']
                entry['starts_at'] = _safe_int(match.get('starts_at'), 0)
        entry['poster'] = entry.get('poster') or fallback_logo(entry['group'])
        starts_at = _safe_int(entry.get('starts_at'), 0)
        date = time.strftime('%Y-%m-%d', time.gmtime(starts_at)) if starts_at else ''
        entry['event_id'] = f'{entry["group"]}:{event_key(entry["name"])}:{date}'
        identity = entry.get('identity') or f'{entry["provider"]}:{urlsplit(url).netloc}:{urlsplit(url).path}'
        entry['tvg_id'] = 'zerostreams.' + hashlib.sha256(identity.encode()).hexdigest()[:16]
        unique.append(entry)
    groups = defaultdict(list)
    for entry in unique:
        groups[entry['event_id']].append(entry)
    result = []
    for key in sorted(groups):
        feeds = sorted(groups[key], key=lambda e: (e['provider'], e.get('source_tag', ''), e['url']))
        for index, entry in enumerate(feeds, 1):
            details = [f'Feed {index}'] if len(feeds) > 1 else []
            details.extend(
                provider for provider in entry['provider'].split(' + ')
                if provider.casefold() != 'roxiestreams'
            )
            if entry.get('source_tag'):
                details.append(entry['source_tag'])
            if entry.get('locale'):
                details.append(entry['locale'].upper())
            entry['display_name'] = entry['name'] + (' — ' + ' · '.join(details) if details else '')
            result.append(entry)
    filtered = filter_blocked_entries(result)
    if STRICT_ALLOWLIST:
        filtered = [
            entry for entry in filtered
            if is_allowed(
                entry.get('group'),
                provider=entry.get('provider', ''),
                referrer=extract_referrer(entry),
            )
        ]
    return filtered
