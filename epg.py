"""Generate XMLTV EPG data from decorated IPTV entries and PPV catalog metadata."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
from typing import Iterable, Mapping
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from metadata import event_key, extract_referrer, is_blocked_referrer

DEFAULT_DURATION_SECONDS = 4 * 3600
DEFAULT_EPG_SHIFT_HOURS = 16.0
MAX_ENDED_EPG_SECONDS = 60 * 60
XML_INVALID_CHARS_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
NBA_PREFIX_RE = re.compile(r'^\s*NBA\s*[:\-–—]?\s*', re.IGNORECASE)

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
    stamp = dt.datetime.fromtimestamp(int(epoch_seconds), tz=dt.timezone.utc)
    return stamp.strftime('%Y%m%d%H%M%S +0000')


def _format_pht_start(start_epoch: int) -> str:
    start_dt = dt.datetime.fromtimestamp(int(start_epoch), tz=PHT)
    return start_dt.strftime('%b %d @ %I:%M %p PHT')


def _format_pht_date(epoch_seconds: int) -> str:
    stamp = dt.datetime.fromtimestamp(int(epoch_seconds), tz=PHT)
    return stamp.strftime('%b %d, %Y')


def _format_pht_short_date(epoch_seconds: int) -> str:
    stamp = dt.datetime.fromtimestamp(int(epoch_seconds), tz=PHT)
    return stamp.strftime('%b %d')


def _xml_escape(value: object) -> str:
    cleaned = XML_INVALID_CHARS_RE.sub('', str(value or ''))
    return escape(cleaned)


def _catalog_index(catalog: Iterable[Mapping[str, object]] | None) -> dict[str, Mapping[str, object]]:
    index: dict[str, Mapping[str, object]] = {}
    if not catalog:
        return index
    for item in catalog:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get('name') or '').strip()
        if not name:
            continue
        key = event_key(name)
        if key:
            index.setdefault(key, item)
    return index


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
        base_name = str(entry.get('name') or entry.get('display_name') or '').strip()
        cat_match = cat_by_key.get(event_key(base_name)) if base_name else None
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
    programmes: list[str] = []
    seen_programmes: set[tuple[str, int, int]] = set()

    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        page_ref = str(entry.get('page') or '')
        if is_blocked_referrer(page_ref, extract_referrer(dict(entry))):
            continue

        tvg_id = str(entry.get('tvg_id') or '').strip()
        if not tvg_id:
            continue

        title = str(entry.get('display_name') or entry.get('name') or 'Live Stream').strip()
        base_name = str(entry.get('name') or title).strip()
        group = str(entry.get('group') or 'Live').strip()
        poster = str(entry.get('poster') or '').strip()

        cat_match = cat_by_key.get(event_key(base_name))
        if is_epg_expired(entry, cat_match, now=now_ts):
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

        raw_schedule_epoch = start if start > 0 else now_ts

        if start <= 0:
            start = now_ts
            stop = now_ts + default_duration_seconds
        elif stop <= start:
            stop = start + default_duration_seconds

        start_text = _format_pht_start(start)
        title_date = _format_pht_short_date(raw_schedule_epoch)
        clean_title = NBA_PREFIX_RE.sub('', title).strip() or title
        prog_title = f'{title_date} | {clean_title}'

        start += offset_sec
        stop += offset_sec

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
        programmes.append('\n'.join(prog_lines))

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
    lines.extend(programmes)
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
    tmp_path = target.with_name(target.name + '.tmp')
    tmp_path.write_text(xml_text, encoding='utf-8')
    tmp_path.replace(target)
    return target


def main() -> None:
    """Build epg.xml from status.json/ppv-catalog.json if present."""
    status_path = Path('status.json')
    catalog_path = Path('ppv-catalog.json')
    catalog = json.loads(catalog_path.read_text(encoding='utf-8')) if catalog_path.exists() else []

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

    entries = [dict(item) for item in filter_expired_epg_entries(entries, catalog=catalog)]
    write_xmltv('epg.xml', entries, catalog=catalog)


if __name__ == '__main__':
    main()
