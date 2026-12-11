import hashlib
import html
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

LOGO_BASE = 'https://raw.githubusercontent.com/Kamidake/Project101/main/assets/logos/'

GROUPS = {
    'nfl': 'NFL', 'redzone': 'NFL', 'nba': 'NBA', 'wnba': 'WNBA', 'nhl': 'NHL',
    'mlb': 'MLB', 'soccer': 'Soccer', 'f1': 'Formula 1', 'nascar': 'NASCAR',
    'motogp': 'MotoGP', 'mxgp': 'MXGP', 'wwe': 'WWE', 'ufc': 'UFC',
    'boxing': 'Boxing', 'fighting': 'Combat Sports', 'motorsports': 'Motorsports',
    'aew': 'AEW', 'tna': 'TNA', 'ppv': 'PPV',
}

LOGOS = {
    'NFL': 'nfl', 'NBA': 'nba', 'WNBA': 'wnba', 'NHL': 'nhl', 'MLB': 'mlb',
    'Soccer': 'soccer', 'Formula 1': 'formula-1', 'NASCAR': 'nascar', 'MotoGP': 'motogp',
    'MXGP': 'mxgp', 'WWE': 'wwe', 'UFC': 'ufc', 'Boxing': 'boxing',
    'Combat Sports': 'combat-sports', 'Motorsports': 'motorsports',
    'AEW': 'aew', 'TNA': 'tna', 'PPV': 'ppv',
}

ALLOWED_GROUPS = {'NBA', 'Combat Sports', 'Boxing', 'AEW', 'WWE', 'UFC', 'TNA', 'PPV'}
PPV_GROUP = 'PPV'
STREAM_DURATION_SECONDS = 10800  # 3 hours
GRACE_PERIOD_SECONDS = 900       # 15 minutes

TNA_REGEX = re.compile(r'\btna\b', re.IGNORECASE)
UFC_REGEX = re.compile(r'\bufc\b', re.IGNORECASE)
PPV_REGEX = re.compile(r'\bppv\b', re.IGNORECASE)


def clean_title(value):
    """Clean up HTML entities and normalize whitespace."""
    return ' '.join(html.unescape(str(value or '')).split())


def normalize_for_identity(title):
    """Normalize titles to group matching events across minor formatting differences."""
    t = clean_title(title).lower()
    t = re.sub(r'\s+(?:vs\.?|v|@|at)\s+', ' vs ', t)
    t = re.sub(r'[^a-z0-9 ]+', ' ', t)
    return ' '.join(t.split())


def roxie_group(page):
    """Determine the group based on the URL path slug."""
    path = urlsplit(str(page or '')).path.strip('/')
    slug = path.split('/')[0].split('-')[0].lower() if path else ''
    return GROUPS.get(slug, 'Live')


def fallback_logo(group):
    """Return the default logo URL for a given group."""
    return f"{LOGO_BASE}{LOGOS.get(group, 'live')}.png"


def _safe_int(value, default=0):
    if value is None or value == '':
        return default
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return default


def _extract_referrer(entry, http_referer):
    parts = [http_referer]
    for key in ('referer', 'http_referer', 'referrer'):
        val = str(entry.get(key) or '').strip().lower()
        if val:
            parts.append(val)
    return ' '.join(parts).strip()


def _resolve_group(entry, raw_url, search_string, http_referer):
    current_group = entry.get('group')
    if current_group in ALLOWED_GROUPS:
        return current_group

    referrer_text = _extract_referrer(entry, http_referer)
    if referrer_text and PPV_REGEX.search(referrer_text):
        return PPV_GROUP

    if TNA_REGEX.search(search_string):
        return 'TNA'
    if UFC_REGEX.search(search_string):
        return 'UFC'

    slug_group = roxie_group(entry.get('page') or raw_url)
    if slug_group in ALLOWED_GROUPS:
        return slug_group

    if PPV_REGEX.search(search_string):
        return PPV_GROUP

    return slug_group


def decorate(entries):
    """Deduplicate events and streams to keep the playlist and EPG clean."""
    events = {}
    now_ts = int(time.time())
    today_bucket = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime('%Y-%m-%d')

    for seq, source in enumerate(entries):
        entry = dict(source)
        raw_url = str(entry.get('url') or '').strip()
        if not raw_url:
            continue

        starts_at = _safe_int(entry.get('starts_at'), 0)
        default_end = (starts_at + STREAM_DURATION_SECONDS) if starts_at else 0
        ends_at = _safe_int(entry.get('ends_at'), default_end)

        if ends_at and now_ts > (ends_at + GRACE_PERIOD_SECONDS):
            continue

        page_val = str(entry.get('page') or '').lower()
        referer_val = str(entry.get('referer') or '').lower()
        http_referer = f"{page_val} {referer_val}".strip()

        url_val = raw_url.lower()
        name_val = str(entry.get('name') or '').lower()
        search_string = f"{http_referer} {url_val} {name_val}".strip()

        current_group = _resolve_group(entry, raw_url, search_string, http_referer)
        entry['group'] = current_group
        if current_group not in ALLOWED_GROUPS:
            continue

        clean_name = clean_title(entry.get('name') or '')
        if not clean_name:
            continue

        identity_name = normalize_for_identity(clean_name) or clean_name.lower()
        entry['display_name'] = clean_name

        starts_at_rounded = (starts_at // 3600) * 3600 if starts_at else f"undated:{today_bucket}"
        event_key = (current_group, identity_name, starts_at_rounded)

        parsed = urlsplit(raw_url)
        dedup_key = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        entry['poster'] = entry.get('poster') or fallback_logo(current_group)
        entry['event_id'] = f"{current_group}:{identity_name}:{starts_at_rounded}"
        entry['provider'] = entry.get('provider') or 'RoxieStreams'
        entry['url'] = raw_url
        entry['_dedup_key'] = dedup_key
        entry['_seq'] = seq

        events.setdefault(event_key, []).append(entry)

    final_entries = []

    for event_key, bucket_entries in events.items():
        seen_dedup = {}
        for entry in sorted(bucket_entries, key=lambda e: (e['_dedup_key'], e['_seq'])):
            dedup_key = entry.pop('_dedup_key')
            seq = entry.pop('_seq')
            alt_index = seen_dedup.get(dedup_key, 0)
            seen_dedup[dedup_key] = alt_index + 1

            base_name = entry['display_name']
            entry['name'] = base_name if alt_index == 0 else f"{base_name} ({alt_index + 1})"

            tvg_identity = (event_key[0], identity_name, event_key[2], dedup_key, alt_index, seq)
            digest = hashlib.sha256(repr(tvg_identity).encode('utf-8')).hexdigest()[:16]
            entry['tvg_id'] = f"zerostreams.{digest}"

            final_entries.append(entry)

    return sorted(
        final_entries,
        key=lambda e: (e.get('group', ''), e.get('name', ''), e.get('url', '')),
    )
