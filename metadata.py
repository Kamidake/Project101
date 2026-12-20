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
LOGO_BASE = 'https://raw.githubusercontent.com/' + os.getenv('GITHUB_REPOSITORY', 'Zer0Spce/ZeroStreamsBAK') + '/main/assets/logos/'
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
BLOCKED_REFERRER_WORDS = ('soccer', 'nhl', 'f1')
BLOCKED_REFERRER_RE = re.compile(
    r'(?:^|[^a-z])(?:' + '|'.join(re.escape(w) for w in BLOCKED_REFERRER_WORDS) + r')(?:$|[^a-z])',
    flags=re.I,
)


def _collect_referrer_values(value, out):
    if value is None:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            key = str(k).strip().lower().replace('_', '-')
            if 'refer' in key or key in ('origin', 'headers', 'meta', 'params', 'stream'):
                _collect_referrer_values(v, out)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _collect_referrer_values(item, out)
    else:
        out.append(str(value))


def extract_referrer(item):
    if not isinstance(item, dict):
        return ''
    vals = []
    _collect_referrer_values(item, vals)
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
        ref = extract_referrer(entry)
        if is_blocked_referrer(ref, entry.get('page'), entry.get('url')):
            continue
        kept.append(entry)
    return kept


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
    except (
