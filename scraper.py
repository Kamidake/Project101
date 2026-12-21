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
FAIL_ON_EMPTY = os.getenv('FAIL_ON_EMPTY_PLAYABLE', '0').strip().lower() in ('1', 'true', 'yes', 'on')
PUBLISH_UNVERIFIED_ON_EMPTY = os.getenv('PUBLISH_UNVERIFIED_ON_EMPTY', '0').strip().lower() in ('1', 'true', 'yes', 'on')
WRITE_BLANK_ON_EMPTY = os.getenv('WRITE_BLANK_ON_EMPTY', '1').strip().lower() in ('1', 'true', 'yes', 'on')
SCRAPE_ALL_BASES = os.getenv('SCRAPE_ALL_BASES', '0').strip().lower() in ('1', 'true', 'yes', 'on')
SCRAPE_MERGE_BASES = os.getenv('SCRAPE_MERGE_BASES', '0').strip().lower() in ('1', 'true', 'yes', 'on')
PROBE_ALL_UAS = os.getenv('PROBE_ALL_UAS', '1').strip().lower() in ('1', 'true', 'yes', 'on')
MAX_UA_PROBES = max(1, int(os.getenv('MAX_UA_PROBES', '14')))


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


def fetch(url, referer=BASE):
    referer = clean_opt(referer) or BASE
    for attempt in range(2):
        try:
            with urlopen(Request(url, headers={'User-Agent': UA, 'Referer': referer}), timeout=TIMEOUT) as response:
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


def inspect_hls_with_ua(url, referer, user_agent, timeout=6, depth=0):
    """Bounded unauthenticated HLS probe using a specific User-Agent."""
    if depth > 2:
        return 'unverified', 'max_depth'
    parsed = urlsplit(url)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username:
        return 'unverified', 'invalid_url'
    ref = clean_opt(referer) or BASE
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
                status, reason = inspect_hls_with_ua(urljoin(url, variant), ref, user_agent, timeout, depth + 1)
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
            'http_403',
            'http_401',
            'http_429',
            'html_challenge',
        ):
            break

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
        lines += [
            f'#EXTINF:-1 tvg-id="{safe(entry.get("tvg_id", ""))}" tvg-name="{label}" '
            f'tvg-logo="{safe(entry.get("poster", ""))}" group-title="{safe(entry["group"])}" '
            f'x-stream-status="{stream_status}",{label}',
            f'#EXTVLCOPT:http-referrer={referrer}',
            f'#EXTVLCOPT:http-user-agent={user_agent}',
            entry['url'],
        ]
    return '\n'.join(lines) + '\n'


def write_playlist(path, content):
    temporary = Path(f'{path}.tmp')
    temporary.write_text(content, encoding='utf-8')
    temporary.replace(path)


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


def collect_roxie(pages, labels):
    errors = []
    candidates = {}
    unsupported = []
    for page, text in sorted(pages.items()):
        try:
            sources = extract_sources(text, page)
            for url in sources:
                candidates.setdefault(url, []).append({
                    'name': clean_title(labels.get(page) or urlsplit(page).path.strip('/')),
                    'group': roxie_group(page),
                    'provider': 'RoxieStreams',
                    'page': page,
                    'url': url,
                })
            if not sources and re.search(r'<(?:iframe|video)\b', text):
                unsupported.append(page)
        except Exception as exc:
            errors.append({'page': page, 'error': str(exc)})
    return candidates, unsupported, errors


def discover_base_only(base, pool):
    """Crawl only the primary base URL without trying backup mirrors."""
    try:
        pages, labels, errors = discover_roxie(base, pool)
        candidates, unsupported, source_errors = collect_roxie(pages, labels)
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


def select_roxie(pool):
    """Select a RoxieStreams mirror with failover when SCRAPE_ALL_BASES is off."""
    global BASE
    if not SCRAPE_ALL_BASES:
        return discover_base_only(BASE, pool)

    attempts = []
    best = None
    for base in dict.fromkeys((BASE, *BACKUPS)):
        BASE = base
        try:
            pages, labels, errors = discover_roxie(base, pool)
            candidates, unsupported, source_errors = collect_roxie(pages, labels)
            errors.extend(source_errors)
            if not candidates:
                errors.append({'error': 'No HLS sources discovered'})
        except Exception as exc:
            pages, candidates, unsupported, errors = {}, {}, [], [{'error': str(exc)}]
        attempts.append({'base': base, 'pages': len(pages), 'errors': errors.copy()})
        if not errors:
            return pages, candidates, unsupported, errors, attempts
        if candidates:
            if best is None or len(candidates) > len(best[2]):
                best = (base, pages, candidates, unsupported, errors)
            if all(error.get('page') for error in errors):
                print(f'Skipping {len(errors)} failed pages on {base}; continuing', flush=True)
                return pages, candidates, unsupported, errors, attempts
        print(f'Incomplete discovery on {base}; trying backup', flush=True)
    if best is not None:
        BASE, pages, candidates, unsupported, errors = best
    return pages, candidates, unsupported, errors, attempts


def scrape_all_roxie_bases(pool):
    """Crawl primary and backup RoxieStreams mirrors and merge candidates by URL."""
    primary_base = BASE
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
            pages, labels, errors = discover_roxie(base, pool)
            candidates, unsupported, source_errors = collect_roxie(pages, labels)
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


def main():
    print('Discovering stream pages...', flush=True)
    primary_base = BASE
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        if SCRAPE_ALL_BASES and SCRAPE_MERGE_BASES:
            pages, candidates, unsupported, errors, attempts = scrape_all_roxie_bases(pool)
        else:
            pages, candidates, unsupported, errors, attempts = select_roxie(pool)
        print('Loading PPV public catalogue and direct HLS sources...', flush=True)
        catalog, ppv_entries, ppv_status = ppv_catalog(fetch)
        for entry in ppv_entries:
            candidates.setdefault(entry['url'], []).append(entry)
        entries = [dict(alias) for aliases in candidates.values() for alias in aliases]
        print(f'Checking {len(candidates)} HLS candidates from {len(pages)} pages...', flush=True)

    entries = decorate(entries, catalog)
    entries = [
        entry for entry in entries
        if not is_blocked_referrer(_entry_referrer(entry), extract_referrer(entry))
    ]

    probes = verify_candidates(entries)
    total_candidates = len(entries)
    playable_entries = []
    removed_streams = []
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
            removed_streams.append({
                'url': entry['url'],
                'tvg_id': entry.get('tvg_id', ''),
                'name': entry.get('display_name', entry.get('name', '')),
                'status': status,
                'reason': info.get('reason', 'unknown'),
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
        'validation_mode': 'lightweight_hls_ua_scan',
        'unavailable_urls': removed_count,
        'unsupported_pages': unsupported,
        'errors': errors,
        'ppv': ppv_status,
        'event_groups': len({e['event_id'] for e in entries if 'event_id' in e}),
        'event_posters': sum('assets/logos/' not in e.get('poster', '') for e in entries),
        'roxie_source': primary_base,
        'roxie_attempts': attempts,
        'streams': [
            {
                'url': e['url'],
                'tvg_id': e.get('tvg_id', ''),
                'name': e.get('display_name', e.get('name', '')),
                'status': e['stream_status'],
                'user_agent': e.get('user_agent', UA),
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
