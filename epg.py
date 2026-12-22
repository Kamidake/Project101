"""Generate XMLTV EPG data from decorated IPTV entries and PPV catalog metadata."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Iterable, Mapping
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from metadata import event_key, extract_referrer, is_blocked_referrer

DEFAULT_DURATION_SECONDS = 4 * 3600
DEFAULT_EPG_SHIFT_HOURS = 8.0  # Shifts PHT (+0800) by +8h (effectively UTC+16).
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
        hours = float(raw.strip())
    except ValueError:
        return int(DEFAULT_EPG_SHIFT_HOURS * 3600)
    if not math.isfinite(hours):
        return int(DEFAULT_EPG_SHIFT_HOURS * 3600)
    return int(hours * 3600)


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_utc_epoch(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value) if math.isfinite(value) else 0
    if isinstance(value, dt.datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
        return int(stamp.astimezone(dt.timezone.utc).timestamp())
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0
        try:
            num = float(raw)
        except ValueError:
            num = None
        if num is not None:
            return int(num) if math.isfinite(num) else 0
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
) -> Mapping[str, object] | None:
    for field in ('name', 'display_name'):
        raw = str(entry.get(field) or '').strip()
        if raw:
            key = event_key(raw)
            if key and key in cat_by_key:
                return cat_by_key[key]
    url = str(entry.get('url') or '').strip()
    if url and url in cat_by_key:
        return cat_by_key[url]
    return None


def resolve_epg_end_epoch(
    entry: Mapping[str, object],
    catalog_match: Mapping[str, object] | None = None,
) -> int:
    """Return the best available UTC end epoch for an entry, or 0 if unknown."""
    for candidate in (
        entry.get('end_utc'),
        entry.get('ends_at'),
        catalog_match.get('ends_at') if catalog_match else None,
    ):
        epoch = _parse_utc_epoch(candidate)
        if epoch > 0:
            return epoch
    return 0


def is_epg_expired(
    entry: Mapping[str, object],
    catalog_match: Mapping[str, object] | None = None,
    *,
    now: int | None = None,
    max_age_seconds: int = MAX_ENDED_EPG_SECONDS,
) -> bool:
    """True when the EPG end time is more than max_age_seconds in the past."""
    end_epoch = resolve_epg_end_epoch(entry, catalog_match)
    if end_epoch <= 0:
        return False
    now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now is None else int(now)
    return (now_ts - end_epoch) > max(0, int(max_age_seconds))


def filter_expired_epg_entries(
    entries: Iterable[Mapping[str, object]],
    catalog: Iterable[Mapping[str, object]] | None = None,
    *,
    now: int | None = None,
    max_age_seconds: int = MAX_ENDED_EPG_SECONDS,
) -> list[Mapping[str, object]]:
    """Remove entries whose EPG end time expired more than max_age_seconds ago."""
    now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now is None else int(now)
    cat_by_key = _catalog_index(catalog)
    kept: list[Mapping[str, object]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        cat_match = _match_catalog(entry, cat_by_key)
        if is_epg_expired(entry, cat_match, now=now_ts, max_age_seconds=max_age_seconds):
            continue
        kept.append(entry)
    return kept


def build_xmltv(
    entries: Iterable[Mapping[str, object]],
    catalog: Iterable[Mapping[str, object]] | None = None,
    *,
    now: int | None = None,
    default_duration_seconds: int = DEFAULT_DURATION_SECONDS,
    shift_seconds: int | None = None,
    generator_name: str = 'Project101',
) -> str:
    """Build an XMLTV document matching entry ``tvg_id`` values."""
    now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now is None else int(now)
    offset_sec = _env_shift_seconds() if shift_seconds is None else int(shift_seconds)
    cat_by_key = _catalog_index(catalog)
