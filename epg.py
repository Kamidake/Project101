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
DEFAULT_EPG_SHIFT_HOURS = 8.0  # Warning: stacks +8h on top of Asia/Manila (+0800) timestamps.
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

    channels: dict[str, tuple[str, str]] = {}
    programmes: list[tuple[str, int, int, str]] = []
    seen_programmes: set[tuple[str, int, int]] = set()
    skipped_blocked = 0
    skipped_expired = 0

    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        page_ref = str(entry.get('page') or '')
        if is_blocked_referrer(page_ref, extract_referrer(dict(entry))):
            skipped_blocked += 1
            continue

        title = str(entry.get('display_name') or entry.get('name') or 'Live Stream').strip()
        group = str(entry.get('group') or 'Live').strip()
        poster = str(entry.get('poster') or '').strip()
        tvg_id = resolve_tvg_id(entry)

        cat_match = _match_catalog(entry, cat_by_key)
        if is_epg_expired(entry, cat_match, now=now_ts):
            skipped_expired += 1
            continue

        scraped_start = _parse_utc_epoch(entry.get('start_utc'))
        scraped_stop = _parse_utc_epoch(entry.get('end_utc'))
        schedule_source = str(entry.get('schedule_source') or '').strip()

        if schedule_source in ('table', 'jsonld') and scraped_start > 0:
            start = scraped_start
            stop = scraped_stop
        else:
            start = _safe_int(entry.get('starts_at'), 0) or scraped_start
            stop = _safe_int(entry.get('ends_at'), 0) or scraped_stop

        has_explicit_schedule = start > 0

        if cat_match:
            if start <= 0:
                start = _safe_int(cat_match.get('starts_at'), 0)
                has_explicit_schedule = start > 0
            if stop <= 0:
                stop = _safe_int(cat_match.get('ends_at'), 0)
            if not poster:
                poster = str(cat_match.get('poster') or '').strip()

        if start <= 0:
            start = now_ts
            stop = now_ts + default_duration_seconds
        elif stop <= start:
            stop = start + default_duration_seconds

        start += offset_sec
        stop += offset_sec

        start_text = _format_pht_start(start)
        title_date = _format_pht_short_date(start)
        clean_title = NBA_PREFIX_RE.sub('', title).strip() or title
        prog_title = f'{title_date} | {clean_title}'

        channels.setdefault(tvg_id, (title, poster))

        dedup_key = (tvg_id, start, stop)
        if dedup_key in seen_programmes:
            continue
        seen_programmes.add(dedup_key)

        prog_lines = [
            f'  <programme start="{_xmltv_ts(start)}" stop="{_xmltv_ts(stop)}" channel="{_xml_escape(tvg_id)}">',
            f'    <title>{_xml_escape(prog_title)}</title>',
            f'    <category>{_xml_escape(group)}</category>',
        ]
        if cat_match and cat_match.get('category'):
            prog_lines.append(f'    <sub-title>{_xml_escape(cat_match["category"])}</sub-title>')
        if has_explicit_schedule or (schedule_source and schedule_source != 'none'):
            desc = f'{title} — Scheduled: {start_text}'
            if schedule_source and schedule_source != 'none':
                desc += f' ({schedule_source})'
        else:
            desc = f'{title} — Live: {start_text}'
        prog_lines.append(f'    <desc>{_xml_escape(desc)}</desc>')
        if poster:
            prog_lines.append(f'    <icon src="{_xml_escape(poster)}" />')
        prog_lines.append('  </programme>')
        programmes.append((tvg_id, start, stop, '\n'.join(prog_lines)))

    programmes.sort(key=lambda item: (item[0], item[1], item[2]))

    print(
        f'EPG built: {len(channels)} channels, {len(programmes)} programmes '
        f'(skipped expired={skipped_expired}, blocked={skipped_blocked})',
        file=sys.stderr,
    )

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<tv generator-info-name="{_xml_escape(generator_name)}">',
    ]
    for tvg_id, (title, poster) in sorted(channels.items()):
        lines.append(f'  <channel id="{_xml_escape(tvg_id)}">')
        lines.append(f'    <display-name>{_xml_escape(title)}</display-name>')
        if poster:
            lines.append(f'    <icon src="{_xml_escape(poster)}" />')
        lines.append('  </channel>')
    lines.extend(block for _, _, _, block in programmes)
    lines.append('</tv>')
    return '\n'.join(lines) + '\n'


def write_xmltv(
    output_path: str | os.PathLike[str],
    entries: Iterable[Mapping[str, object]],
    catalog: Iterable[Mapping[str, object]] | None = None,
    *,
    now: int | None = None,
    shift_seconds: int | None = None,
) -> Path:
    """Atomically write XMLTV output to disk."""
    target = Path(output_path)
    xml_text = build_xmltv(entries, catalog=catalog, now=now, shift_seconds=shift_seconds)
    tmp_path = target.with_name(f'{target.name}.{os.getpid()}.tmp')
    tmp_path.write_text(xml_text, encoding='utf-8')
    tmp_path.replace(target)
    return target


def main() -> None:
    """Build epg.xml from status.json/ppv-catalog.json if present."""
    now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
    status_path = Path('status.json')
    catalog_path = Path('ppv-catalog.json')
    catalog: object = []
    if catalog_path.exists():
        try:
            catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        except Exception as exc:
            print(f'EPG warning: failed to read {catalog_path}: {exc}', file=sys.stderr)
            catalog = []

    entries: list[dict[str, object]] = []
    if status_path.exists():
        status_data = json.loads(status_path.read_text(encoding='utf-8'))
        if isinstance(status_data, Mapping):
            for stream in status_data.get('streams') or []:
                if isinstance(stream, dict):
                    entries.append({
                        'tvg_id': stream.get('tvg_id') or '',
                        'display_name': stream.get('name') or 'Live Stream',
                        'name': stream.get('name') or 'Live Stream',
                        'group': stream.get('group') or 'Live',
                        'poster': stream.get('poster') or '',
                        'url': stream.get('url') or '',
                        'start_utc': stream.get('start_utc'),
                        'end_utc': stream.get('end_utc'),
                        'schedule_source': stream.get('schedule_source') or 'none',
                    })

    entries = [
        dict(item)
        for item in filter_expired_epg_entries(entries, catalog=catalog, now=now_ts)
    ]
    write_xmltv('epg.xml', entries, catalog=catalog, now=now_ts)


if __name__ == '__main__':
    main()
