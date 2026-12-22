"""Generate XMLTV EPG data from decorated IPTV entries and PPV catalog metadata."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Iterable, Mapping
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from metadata import event_key, extract_referrer, is_blocked_referrer

DEFAULT_DURATION_SECONDS = 4 * 3600
DEFAULT_EPG_SHIFT_HOURS = 0.0
MAX_ENDED_EPG_SECONDS = 60 * 60
XML_INVALID_CHARS_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
NBA_PREFIX_RE = re.compile(r'^\s*NBA\s*[:\-–—]?\s*', re.IGNORECASE)
SLUG_RE = re.compile(r'[^a-z0-9]+')

try:
    PHT: dt.tzinfo = ZoneInfo('Asia/Manila')
except Exception:
    PHT = dt.timezone(dt.timedelta(hours=8))

EPG_URL = os.getenv(
    'EPG_URL',
    'https://raw.githubusercontent.com/'
    + os.getenv('GITHUB_REPOSITORY', 'Kamidake/Project101')
    + '/main/epg.xml',
)


def _env_shift_seconds() -> int:
    raw = os.getenv('EPG_SHIFT_HOURS')
    if raw is None or not raw.strip():
        return int(DEFAULT_EPG_SHIFT_HOURS * 3600)
    try:
        return int(float(raw.strip()) * 3600)
    except ValueError:
        return int(DEFAULT_EPG_SHIFT_HOURS * 3600)


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_utc_epoch(value: object) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, dt.datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
        return int(stamp.astimezone(dt.timezone.utc).timestamp())
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0
        if raw.isdigit():
            return int(raw)
        try:
            parsed = dt.datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            return 0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return int(parsed.astimezone(dt.timezone.utc).timestamp())
    return 0


def _xmltv_ts(epoch_seconds: int) -> str:
    stamp = dt.datetime.fromtimestamp(int(epoch_seconds), tz=PHT)
    return stamp.strftime('%Y%m%d%H%M%S +0800')


def _format_pht_start(start_epoch: int) -> str:
    start_dt = dt.datetime.fromtimestamp(int(start_epoch), tz=PHT)
    return start_dt.strftime('%b %d @ %I:%M %p PHT')


def _format_pht_short_date(epoch_seconds: int) -> str:
    stamp = dt.datetime.fromtimestamp(int(epoch_seconds), tz=PHT)
    return stamp.strftime('%b %d')


def _xml_escape(value: object) -> str:
    cleaned = XML_INVALID_CHARS_RE.sub('', str(value or ''))
    return escape(cleaned)


def _fallback_tvg_id(entry: Mapping[str, object]) -> str:
    seed = ' | '.join(
        part
        for part in (
            str(entry.get('name') or entry.get('display_name') or '').strip(),
            str(entry.get('group') or '').strip(),
            str(entry.get('url') or '').strip(),
        )
        if part
    )
    slug = SLUG_RE.sub('.', seed.lower()).strip('.')[:40] or 'stream'
    digest = hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]
    return f'{slug}.{digest}'


def resolve_tvg_id(entry: Mapping[str, object]) -> str:
    """Return explicit tvg_id or a deterministic fallback matching playlist.m3u."""
    explicit = str(entry.get('tvg_id') or '').strip()
    if explicit:
        return explicit
    return _fallback_tvg_id(entry)


def _normalize_catalog(catalog: object) -> list[Mapping[str, object]]:
    if isinstance(catalog, Mapping):
        for key in ('events', 'items', 'streams', 'catalog'):
            value = catalog.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, Mapping)]
        return []
    if isinstance(catalog, Iterable) and not isinstance(catalog, (str, bytes)):
        return [item for item in catalog if isinstance(item, Mapping)]
    return []


def _catalog_index(catalog: Iterable[Mapping[str, object]] | None) -> dict[str, Mapping[str, object]]:
    index: dict[str, Mapping[str, object]] = {}
    for item in _normalize_catalog(catalog):
        for field in ('name', 'display_name', 'title'):
            label = str(item.get(field) or '').strip()
            if label:
                key = event_key(label)
                if key:
                    index.setdefault(key, item)
        url = str(item.get('url') or '').strip()
        if url:
            index.setdefault(url, item)
    return index


def _match_catalog(
    entry: Mapping[str, object],
    cat_by_key: Mapping[str, Mapping[str, object]],
) -> Mapping[str, object] |
