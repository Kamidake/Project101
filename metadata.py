"""Public PPV catalogue metadata and consistent IPTV presentation."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import html
import json
import os
import re
import time
import unicodedata
from urllib.parse import quote, unquote, urljoin, urlsplit
import urllib.error
import urllib.request

PPV_BASES = ('https://api.ppv.st/api', 'https://api.ppv.cx/api')
LOGO_BASE = 'https://raw.githubusercontent.com/' + os.getenv('GITHUB_REPOSITORY', 'Kamidake/Project101') + '/main/assets/logos/'
GROUPS = {
    'nfl': 'NFL',
    'nba': 'NBA',
    'wwe': 'WWE',
    'aew': 'AEW',
    'tna': 'TNA',
    'ufc': 'UFC',
    'boxing': 'Boxing',
    'fighting': 'Combat Sports',
}
GROUP_ALIASES = {
    'aew': 'AEW',
    'all elite': 'AEW',
    'all elite wrestling': 'AEW',
    'tna': 'TNA',
    'tna wrestling': 'TNA',
    'impact': 'TNA',
    'impact wrestling': 'TNA',
    'wwe': 'WWE',
    'world wrestling entertainment': 'WWE',
    'combat': 'Combat Sports',
    'combat sports': 'Combat Sports',
    'mma': 'Combat Sports',
}
LOGOS = {
    'NFL': 'nfl',
    'NBA': 'nba',
    'WWE': 'wwe',
    'AEW': 'aew',
    'TNA': 'tna',
    'UFC': 'ufc',
    'Boxing': 'boxing',
    'Combat Sports': 'combat-sports',
    'PPV': 'ppv',
}
ALLOWED_GROUPS = {'NBA', 'Boxing', 'Combat Sports', 'UFC', 'PPV', 'WWE', 'AEW', 'TNA'}
ALLOWED_TAGS = {'NBA', 'UFC', 'WWE', 'AEW', 'TNA', 'BOXING', 'FIGHTING', 'PPV'}
WRESTLING_TAGS = {'WWE', 'AEW', 'TNA'}
STRICT_ALLOWLIST = os.getenv('ALLOWED_GROUPS_ONLY', '0').strip().lower() in ('1', 'true', 'yes', 'on')
CHECK_PLAYABLE = os.getenv('CHECK_PLAYABLE', '0').strip().lower() in ('1', 'true', 'yes', 'on')
PLAYABLE_WORKERS = max(1, int(os.getenv('PLAYABLE_WORKERS', '12') or '12'))
PLAYABLE_TIMEOUT = max(1.0, float(os.getenv('PLAYABLE_TIMEOUT', '6.0') or '6.0'))
PLAYABLE_CHECK_SEGMENT = os.getenv('PLAYABLE_CHECK_SEGMENT', '1').strip().lower() in ('1', 'true', 'yes', 'on')
REJECT_ENDED_VOD = os.getenv('REJECT_ENDED_VOD', '1').strip().lower() in ('1', 'true', 'yes', 'on')

BLOCKED_REFERRER_WORDS = ('soccer', 'ncaa', 'nhl', 'f1', 'nfl', 'floracing', 'redzone')
BLOCKED_REFERRER_RE = re.compile(
    r'(?:^|[^a-z0-9])(?:' + '|'.join(re.escape(w) for w in BLOCKED_REFERRER_WORDS) + r')(?:$|[^a-z0-9])',
    flags=re.I,
)
TNA_WORD_RE = re.compile(r'\btna\b', flags=re.IGNORECASE)
EXT_X_KEY_URI_RE = re.compile(r'#EXT-X-KEY:[^#\r\n]*URI="([^"]+)"', flags=re.I)


def _decode_fully(value, max_rounds=3):
    current = str(value)
    for _ in range(max_rounds):
        nxt = unquote(current)
        if nxt == current:
            break
        current = nxt
    return current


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
        decoded = _decode_fully(raw)
        for candidate in (raw, decoded):
            if BLOCKED_REFERRER_RE.search(candidate):
                return True
    return False


def filter_blocked_entries(entries):
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if is_blocked_referrer(
            extract_referrer(entry),
            entry.get('http-referrer'),
            entry.get('referer'),
        ):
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
        if low in GROUP_ALIASES:
            return GROUP_ALIASES[low]
        upper = text.upper()
        if upper in WRESTLING_TAGS:
            return upper
        if text in ALLOWED_GROUPS:
            return text
    return 'PPV'


def apply_tna_group_override(name, group):
    """Move streams whose name/tvg-name contains the standalone word TNA to TNA."""
    if name and TNA_WORD_RE.search(str(name)):
        return 'TNA'
    return group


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
    parts = urlsplit(value.strip())
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and parts.path.lower().endswith('.m3u8')


def direct_sources(detail):
    """Accept only directly published HLS. Keep iframe integrations intact."""
    if not isinstance(detail, dict) or detail.get('auth') or detail.get('vip_stream'):
        return []
    urls = set()
    for field in ('m3u8', 'playlist_full'):
        val = detail.get(field)
        if hls_url(val):
            urls.add(val.strip())
    for source in detail.get('sources') or []:
        if not isinstance(source, dict):
            continue
        if str(source.get('type') or '').lower() in ('hls', 'playlist', 'm3u8'):
            val = source.get('data')
            if hls_url(val):
                urls.add(val.strip())
    return sorted(urls)


def _fetch_with_referrer(fetcher, url, referer):
    if is_blocked_referrer(referer):
        raise ValueError(f'Blocked HTTP referrer: {referer}')
    return fetcher(url, referer)


def _entry_headers(entry, range_header='bytes=0-65535'):
    headers = {
        'User-Agent': 'Mozilla/5.0',
        'Accept': '*/*',
    }
    if range_header:
        headers['Range'] = range_header
    referer = entry.get('http-referrer') or entry.get('referer') or entry.get('page')
    if referer:
        headers['Referer'] = referer
        parts = urlsplit(referer)
        if parts.scheme and parts.netloc:
            headers['Origin'] = f'{parts.scheme}://{parts.netloc}'
    extra = entry.get('headers')
    if isinstance(extra, dict):
        headers.update(extra)
    return headers


def _fetch_bytes(url, headers, timeout=6.0, max_bytes=65536):
    req = urllib.request.Request(url, headers=headers, method='GET')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, 'status', resp.getcode())
        content_type = (resp.headers.get('Content-Type') or '').lower()
        raw = resp.read(max_bytes)
        return status, content_type, raw


def _check_url_with_retry(url, headers, timeout=6.0, max_bytes=65536, retries=1):
    for attempt in range(retries + 1):
        try:
            status, content_type, raw = _fetch_bytes(url, headers, timeout=timeout, max_bytes=max_bytes)
            if status in (200, 206):
                return True, status, content_type, raw
            if status in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            return False, status, content_type, b''
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            return False, exc.code, '', b''
        except Exception:
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            return False, None, '', b''
    return False, None, '', b''


def _looks_like_html(content_type, raw):
    ct = (content_type or '').lower()
    if 'text/html' in ct or 'application/xhtml+xml' in ct:
        return True
    text = (raw or b'').decode('utf-8', errors='ignore').lstrip()[:256].lower()
    return text.startswith('<!doctype html') or text.startswith('<html')


def _manifest_uris(text):
    return [
        line.strip() for line in (text or '').splitlines()
        if line.strip() and not line.strip().startswith('#')
    ]


def _check_encryption_keys(manifest_url, text, headers, timeout):
    for match in EXT_X_KEY_URI_RE.finditer(text or ''):
        key_uri = match.group(1).strip()
        if not key_uri or key_uri.startswith('data:'):
            continue
        resolved = urljoin(manifest_url, key_uri)
        key_headers = dict(headers)
        key_headers.pop('Range', None)
        ok, _, key_ct, key_raw = _check_url_with_retry(resolved, key_headers, timeout=timeout, max_bytes=64, retries=0)
        if not ok or not key_raw or _looks_like_html(key_ct, key_raw):
            return False
    return True


def is_stream_playable(
    entry,
    timeout=PLAYABLE_TIMEOUT,
    check_segment=PLAYABLE_CHECK_SEGMENT,
    reject_ended_vod=REJECT_ENDED_VOD,
):
    """Return True if the HLS manifest, keys, and media segments are reachable and live."""
    url = (entry or {}).get('url') or ''
    if not hls_url(url):
        return False
    if is_blocked_referrer(extract_referrer(entry), entry.get('http-referrer'), entry.get('referer')):
        return False

    headers = _entry_headers(entry, range_header='bytes=0-65535')
    ok, _, content_type, raw = _check_url_with_retry(url, headers, timeout=timeout, max_bytes=65536)
    if not ok or not raw or _looks_like_html(content_type, raw):
        return False
    body = raw.decode('utf-8', errors='replace').lstrip('\ufeff')
    if '#EXTM3U' not in body:
        return False
    if reject_ended_vod and '#EXT-X-ENDLIST' in body:
        return False
    if not _check_encryption_keys(url, body, headers, timeout):
        return False

    if not check_segment:
        return True

    uris = _manifest_uris(body)
    if not uris:
        return False

    first_uri = urljoin(url, uris[0])
    seg_headers = dict(headers)
    seg_headers['Range'] = 'bytes=0-4095'

    ok, _, target_ct, target_raw = _check_url_with_retry(first_uri, seg_headers, timeout=timeout, max_bytes=65536)
    if not ok or not target_raw or _looks_like_html(target_ct, target_raw):
        return False

    target_text = target_raw.decode('utf-8', errors='replace').lstrip('\ufeff')
    if '#EXTM3U' in target_text:
        if reject_ended_vod and '#EXT-X-ENDLIST' in target_text:
            return False
        if not _check_encryption_keys(first_uri, target_text, seg_headers, timeout):
            return False
        media_uris = _manifest_uris(target_text)
        if not media_uris:
            return False
        for rel in media_uris[:2]:
            seg_url = urljoin(first_uri, rel)
            ok, _, seg_ct, seg_raw = _check_url_with_retry(seg_url, seg_headers, timeout=timeout, max_bytes=1024)
            if not ok or not seg_raw or _looks_like_html(seg_ct, seg_raw):
                return False
        return True

    return True


def filter_playable_with_stats(
    entries,
    max_workers=PLAYABLE_WORKERS,
    timeout=PLAYABLE_TIMEOUT,
    check_segment=PLAYABLE_CHECK_SEGMENT,
    reject_ended_vod=REJECT_ENDED_VOD,
):
    """Remove unplayable streams while preserving order and returning probe counts."""
    total = len(entries or [])
    if total == 0:
        return [], {'checked': 0, 'playable': 0, 'removed': 0}

    results = [False] * total
    to_check = []
    for idx, entry in enumerate(entries):
        if isinstance(entry, dict) and entry.get('_playable_verified') is True:
            results[idx] = True
        else:
            to_check.append((idx, entry))

    if to_check:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_to_idx = {
                pool.submit(is_stream_playable, entry, timeout, check_segment, reject_ended_vod): idx
                for idx, entry in to_check
            }
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    results[idx] = bool(future.result())
                except Exception:
                    results[idx] = False

    playable = []
    for entry, ok in zip(entries, results):
        if ok:
            cleaned = dict(entry) if isinstance(entry, dict) else entry
            if isinstance(cleaned, dict):
                cleaned.pop('_playable_verified', None)
            playable.append(cleaned)
    return playable, {
        'checked': len(to_check),
        'playable': len(playable),
        'removed': max(0, total - len(playable)),
    }


def filter_playable_entries(
    entries,
    max_workers=PLAYABLE_WORKERS,
    timeout=PLAYABLE_TIMEOUT,
    check_segment=PLAYABLE_CHECK_SEGMENT,
    reject_ended_vod=REJECT_ENDED_VOD,
):
    """Remove unplayable streams while preserving input order."""
    playable, _ = filter_playable_with_stats(
        entries,
        max_workers=max_workers,
        timeout=timeout,
        check_segment=check_segment,
        reject_ended_vod=reject_ended_vod,
    )
    return playable


verify_playable_entries = filter_playable_entries


def ppv_catalog(fetcher, now=None, verify_playable=None):
    if verify_playable is None:
        verify_playable = CHECK_PLAYABLE
    now = int(time.time()) if now is None else now
    referer = 'https://ppv.st/'
    if is_blocked_referrer(referer):
        return [], [], {'status': 'blocked', 'error': 'Blocked HTTP referrer', 'active_events': 0, 'direct_candidates': 0}
    failure = None
    index = None
    working_bases = []
    for api in PPV_BASES:
        try:
            candidate = json.loads(_fetch_with_referrer(fetcher, api + '/streams', referer))
            if candidate.get('success') is not True or not isinstance(candidate.get('streams'), list):
                raise ValueError('Unexpected PPV catalogue schema')
            working_bases.append(api)
            if index is None:
                index = candidate
        except Exception as exc:
            failure = str(exc)
    if index is None:
        return [], [], {'status': 'unavailable', 'error': failure, 'active_events': 0, 'direct_candidates': 0}

    catalog, entries, errors = [], [], []
    embed_only = 0
    for category in index['streams']:
        if not isinstance(category, dict):
            continue
        cat_name = category.get('category') or 'Live'
        for item in category.get('streams') or []:
            if not isinstance(item, dict) or not active(item, now):
                continue
            item_ref = extract_referrer(item) or referer
            if is_blocked_referrer(item_ref):
                continue
            tag = item.get('tag') or ''
            tag_upper = str(tag).strip().upper()
            group_source = tag if tag_upper in ('NBA', 'UFC', *WRESTLING_TAGS) else cat_name
            group = normalize_group(group_source, tag=tag, category=cat_name)
            raw_uri = item.get('uri_name')
            uri = str(raw_uri) if raw_uri else ''
            page = 'https://ppv.st/live/' + quote(uri, safe='/')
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
            detail = None
            detail_error = None
            for api in working_bases:
                try:
                    response = json.loads(_fetch_with_referrer(fetcher, api + '/streams/' + quote(uri, safe='/'), item_ref))
                    if response.get('success') is not True or not isinstance(response.get('data'), dict):
                        raise ValueError('Unexpected PPV stream schema')
                    detail = response['data']
                    break
                except Exception as exc:
                    detail_error = str(exc)
            if detail is None:
                errors.append({'uri': uri, 'error': detail_error or 'Failed to fetch stream detail'})
                continue
            if detail.get('auth') or detail.get('vip_stream'):
                continue
            found = 0
            for variant in [detail] + [v for v in (detail.get('substreams') or []) if isinstance(v, dict)]:
                variant_ref = extract_referrer(variant) or item_ref
                variant_uri = str(variant.get('uri') or uri)
                variant_page = 'https://ppv.st/live/' + quote(variant_uri, safe='/')
                if is_blocked_referrer(variant_ref):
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

    raw_candidates = len(entries)
    probe_stats = {'checked': raw_candidates, 'playable': raw_candidates, 'removed': 0}
    if verify_playable and entries:
        entries, probe_stats = filter_playable_with_stats(entries)
        for entry in entries:
            entry['_playable_verified'] = True

    return catalog, entries, {
        'status': 'partial' if errors else ('direct-hls' if entries else 'embed-only'),
        'active_events': len(catalog),
        'raw_direct_candidates': raw_candidates,
        'direct_candidates': len(entries),
        'removed_unplayable': probe_stats['removed'],
        'embed_only_events': embed_only,
        'errors': errors,
    }


def roxie_group(page):
    slug = urlsplit(page).path.strip('/').split('-')[0].lower()
    return GROUPS.get(slug, 'Live')


def fallback_logo(group):
    norm = normalize_group(group) if group not in LOGOS else group
    return LOGO_BASE + LOGOS.get(norm, 'live') + '.png'


def decorate(entries, catalog, verify_playable=None):
    """Dedupe exact URLs, optionally drop unplayable feeds, merge matching events, number feeds."""
    should_verify = CHECK_PLAYABLE if verify_playable is None else bool(verify_playable)
    if should_verify and entries:
        entries = filter_playable_entries(entries)

    metadata = {}
    for item in catalog:
        if not isinstance(item, dict):
            continue
        item_ref = extract_referrer(item)
        if is_blocked_referrer(item_ref):
            continue
        norm_group = normalize_group(item.get('tag') or item.get('category', ''), tag=item.get('tag', ''), category=item.get('category', ''))
        if is_allowed(
            norm_group,
            provider='PPV',
            tag=item.get('tag', ''),
            category=item.get('category', ''),
            referrer=item_ref,
        ):
            metadata.setdefault(event_key(item.get('name') or ''), item)

    by_url = defaultdict(list)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        url = (entry.get('url') or '').strip()
        if not url:
            continue
        if is_blocked_referrer(extract_referrer(entry), entry.get('http-referrer'), entry.get('referer')):
            continue
        item = dict(entry)
        item['url'] = url
        by_url[url].append(item)

    unique = []
    for url, aliases in sorted(by_url.items()):
        aliases.sort(key=lambda e: (e.get('provider', 'RoxieStreams'), e.get('page', ''), e.get('name', '')))
        entry = aliases[0]
        for alias in aliases:
            if alias.get('start_utc') and not entry.get('start_utc'):
                entry['start_utc'] = alias['start_utc']
                entry['end_utc'] = alias.get('end_utc')
                entry['schedule_source'] = alias.get('schedule_source', 'none')
        names = {event_key(e.get('name') or '') for e in aliases}
        entry['provider'] = ' + '.join(sorted({e.get('provider', 'RoxieStreams') for e in aliases}))
        is_shared = len(names) > 1
        if is_shared:
            channel = urlsplit(url).path.rsplit('/', 1)[-1].removesuffix('.m3u8')
            entry['name'] = channel.upper() + ' — Shared Feed'
            entry['group'] = 'Shared Channels'
            entry['poster'] = ''
            identity = f'shared:{urlsplit(url).netloc}:{urlsplit(url).path}'
        else:
            entry['name'] = clean_title(entry.get('name') or 'Untitled Stream')
            match = metadata.get(event_key(entry['name']))
            if match:
                entry['name'] = clean_title(match['name'])
                entry['poster'] = match.get('poster') or entry.get('poster') or ''
                cat_start = _safe_int(match.get('starts_at'), 0)
                if cat_start and not entry.get('start_utc'):
                    entry['starts_at'] = cat_start
            identity = entry.get('identity') or f'{entry["provider"]}:{urlsplit(url).netloc}:{urlsplit(url).path}'
            entry['poster'] = entry.get('poster') or fallback_logo(entry.get('group') or 'Live')

        starts_at = _safe_int(entry.get('starts_at'), 0)
        date = time.strftime('%Y-%m-%d', time.gmtime(starts_at)) if starts_at else ''
        entry['event_id'] = f'{entry.get("group") or "Live"}:{event_key(entry["name"])}:{date}'
        entry['tvg_id'] = 'live.' + hashlib.sha256(identity.encode()).hexdigest()[:16]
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
            prev_group = entry.get('group')
            entry['group'] = apply_tna_group_override(
                entry.get('display_name') or entry.get('name'),
                prev_group,
            )
            if entry['group'] == 'TNA' and (
                not entry.get('poster') or entry.get('poster') == fallback_logo(prev_group)
            ):
                entry['poster'] = fallback_logo('TNA')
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
