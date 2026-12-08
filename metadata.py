import hashlib
import html
import re
import time
from urllib.parse import urlsplit

LOGO_BASE = 'https://raw.githubusercontent.com/Kamidake/Project101/main/assets/logos/'

GROUPS = {
    'nfl': 'NFL', 'redzone': 'NFL', 'nba': 'NBA', 'wnba': 'WNBA', 'nhl': 'NHL',
    'mlb': 'MLB', 'soccer': 'Soccer', 'f1': 'Formula 1', 'nascar': 'NASCAR',
    'motogp': 'MotoGP', 'mxgp': 'MXGP', 'wwe': 'WWE', 'ufc': 'UFC',
    'boxing': 'Boxing', 'fighting': 'Combat Sports', 'motorsports': 'Motorsports',
    'aew': 'AEW', 'tna': 'TNA', 'ppv': 'Combat Sports',
}

LOGOS = {
    'NFL': 'nfl', 'NBA': 'nba', 'WNBA': 'wnba', 'NHL': 'nhl', 'MLB': 'mlb',
    'Soccer': 'soccer', 'Formula 1': 'formula-1', 'NASCAR': 'nascar', 'MotoGP': 'motogp',
    'MXGP': 'mxgp', 'WWE': 'wwe', 'UFC': 'ufc', 'Boxing': 'boxing',
    'Combat Sports': 'combat-sports', 'Motorsports': 'motorsports',
    'AEW': 'aew', 'TNA': 'tna',
}

ALLOWED_GROUPS = {'NBA', 'Combat Sports', 'Boxing', 'AEW', 'WWE', 'UFC', 'TNA'}
PPV_GROUP = 'Combat Sports'

TNA_REGEX = re.compile(r'\btna\b', re.IGNORECASE)
UFC_REGEX = re.compile(r'\bufc\b', re.IGNORECASE)
PPV_REGEX = re.compile(r'\bppv\b', re.IGNORECASE)


def clean_title(value):
    """Clean up HTML entities and normalize whitespace."""
    return ' '.join(html.unescape(str(value or '')).split())


def normalize_for_identity(title):
    """Normalize titles to group matching events across minor formatting differences."""
    t = clean_title(title).lower()
    t = re.sub(r'\s+(?:vs\.?|v|@|at|-)\s+', ' vs ', t)
    t = re.sub(r'[^a-z0-9 ]+', '', t)
    return ' '.join(t.split())


def roxie_group(page):
    """Determine the group based on the URL path slug."""
    path = urlsplit(str(page or '')).path.strip('/')
    slug = path.split('/')[0].split('-')[0].lower() if path else ''
    return GROUPS.get(slug, 'Live')


def fallback_logo(group):
    """Return the default logo URL for a given group."""
    return LOGO_BASE + LOGOS.get(group, 'live') + '.png'


def _safe_int(value, default=0):
    if value is None or value == '':
        return default
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return default


def decorate(entries):
    """Deduplicate events and streams to keep the playlist and EPG clean."""
    events = {}
    now_ts = int(time.time())

    for source in entries:
        entry = dict(source)
        raw_url = str(entry.get('url') or '').strip()
        if not raw_url:
            continue

        starts_at = _safe_int(entry.get('starts_at'), 0)
        default_end = (starts_at + 10800) if starts_at else 0
        ends_at = _safe_int(entry.get('ends_at'), default_end)

        if ends_at and now_ts > (ends_at + 900):
            continue

        page_val = str(entry.get('page') or '').lower()
        referer_val = str(entry.get('referer') or '').lower()
        http_referer = f"{page_val} {referer_val}".strip()

        url_val = raw_url.lower()
        name_val = str(entry.get('name') or '').lower()
        search_string = f"{http_referer} {url_val} {name_val}"

        current_group = entry.get('group')
        if PPV_REGEX.search(http_referer):
            if not current_group or current_group not in ALLOWED_GROUPS:
                current_group = PPV_GROUP
        elif not current_group or current_group == 'Live':
            if TNA_REGEX.search(search_string):
                current_group = 'TNA'
            elif UFC_REGEX.search(search_string):
                current_group = 'UFC'
            else:
                current_group = roxie_group(entry.get('page') or raw_url)

        entry['group'] = current_group
        if current_group not in ALLOWED_GROUPS:
            continue

        clean_name = clean_title(entry.get('name') or '')
        if not clean_name:
            continue

        identity_name = normalize_for_identity(clean_name)
        entry['display_name'] = clean_name

        starts_at_rounded = (starts_at // 3600) * 3600 if starts_at else 0
        event_key = (current_group, identity_name, starts_at_rounded)

        parsed = urlsplit(raw_url)
        dedup_key = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        events.setdefault(event_key, {})
        if dedup_key not in events[event_key]:
            entry['poster'] = entry.get('poster') or fallback_logo(current_group)
            entry['event_id'] = f"{current_group}:{clean_name}:{starts_at}"
            entry['provider'] = entry.get('provider') or 'RoxieStreams'
            entry['url'] = raw_url
            events[event_key][dedup_key] = entry

    final_entries = []

    for event_key, url_dict in events.items():
        sorted_keys = sorted(url_dict.keys())
        for index, dedup_key in enumerate(sorted_keys):
            entry = url_dict[dedup_key]
            base_name = entry['display_name']
            entry['name'] = base_name if index == 0 else f"{base_name} ({index + 1})"

            tvg_identity = (event_key[0], entry['name'], event_key[2])
            entry['tvg_id'] = 'zerostreams.' + hashlib.sha256(
                repr(tvg_identity).encode('utf-8')
            ).hexdigest()[:16]

            final_entries.append(entry)

    return sorted(
        final_entries,
        key=lambda e: (e.get('group', ''), e.get('name', ''), e.get('url', '')),
    )
