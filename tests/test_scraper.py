import datetime as dt
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import epg
import scraper


class ParserTests(unittest.TestCase):
    def test_generated_domain_urls(self):
        source = """fetch('domains.txt'); function getRandomStream(path, subdomain = 'tedesco') {} getRandomStream('tsn.m3u8'); getRandomStream('nfl.m3u8', 'admin2')"""
        urls = scraper.extract_sources(source, scraper.BASE + 'nfl-streams-1', lambda *args: 'example.org\n')
        self.assertEqual(urls, ['https://admin2.example.org/nfl.m3u8', 'https://tedesco.example.org/tsn.m3u8'])

    def test_ignore_external_and_assets(self):
        links = list(scraper.internal_links('<a href="/nfl">NFL</a><a href="https://ads.test/">Ad</a><a href="/x.png">Image</a>', scraper.BASE))
        self.assertEqual(links, [(scraper.BASE + 'nfl', 'NFL')])

    def test_backup_rewrites_absolute_primary_links(self):
        links = list(scraper.internal_links('<a href="https://roxiestreams.info/nfl">NFL</a>', 'https://roxiestreams.biz/', 'https://roxiestreams.biz/'))
        self.assertEqual(links, [('https://roxiestreams.biz/nfl', 'NFL')])

    def test_failover_uses_first_complete_mirror(self):
        primary = 'https://roxiestreams.info/'
        backup = 'https://roxiestreams.biz/'
        with patch('scraper.BASE', primary), patch('scraper.BACKUPS', (backup,)), patch('scraper.discover_roxie', side_effect=[({}, {}, [{'error': 'offline'}]), ({backup: 'player'}, {}, [])]), patch('scraper.collect_roxie', side_effect=[({}, [], []), ({'https://example.org/live.m3u8': []}, [], [])]):
            pages, candidates, unsupported, errors, attempts = scraper.select_roxie(None)
            self.assertEqual(scraper.BASE, backup)
            self.assertEqual(errors, [])
            self.assertEqual(len(attempts), 2)
            self.assertTrue(candidates)

    def test_domain_file_failure_triggers_backup(self):
        primary = 'https://roxiestreams.info/'
        backup = 'https://roxiestreams.su/'
        with patch('scraper.BASE', primary), patch('scraper.BACKUPS', (backup,)), patch('scraper.discover_roxie', side_effect=lambda *args: ({'p': 'player'}, {}, [])), patch('scraper.collect_roxie', side_effect=[({}, [], [{'error': 'domains unavailable'}]), ({'stream': []}, [], [])]):
            result = scraper.select_roxie(None)
            self.assertEqual(scraper.BASE, backup)
            self.assertEqual(result[3], [])

    def test_page_failure_keeps_successful_mirror(self):
        primary = 'https://roxiestreams.info/'
        error = {'page': primary + 'tna', 'error': 'timeout'}
        candidates = {'https://example.org/live.m3u8': []}
        with patch('scraper.BASE', primary), patch('scraper.BACKUPS', ('https://roxiestreams.biz/',)), patch('scraper.discover_roxie', return_value=({primary: 'ok'}, {}, [error])) as discover, patch('scraper.collect_roxie', return_value=(candidates, [], [])):
            result = scraper.select_roxie(None)
            self.assertEqual(result[1], candidates)
            self.assertEqual(result[3], [error])
            self.assertEqual(discover.call_count, 1)

    def test_partial_discovery_publishes_playlist(self):
        url = 'https://example.org/live.m3u8'
        entry = {
            'name': 'Football Match',
            'group': 'NFL',
            'page': scraper.BASE + 'live',
            'url': url,
            'provider': 'RoxieStreams',
        }
        error = {'page': scraper.BASE + 'tna', 'error': 'timeout'}
        probe_bundle = {
            'by_pair': {(url, scraper.BASE + 'live'): {'status': 'reachable', 'checked_at': '2026-11-10T00:00:00Z'}},
            'by_url': {url: {'status': 'reachable', 'checked_at': '2026-11-10T00:00:00Z'}},
        }
        with patch('scraper.select_roxie', return_value=({scraper.BASE: 'ok'}, {url: [entry]}, [], [error], [])), \
             patch('scraper.ppv_catalog', return_value=([], [], {})), \
             patch('scraper.verify_candidates', return_value=probe_bundle), \
             patch('scraper.Path.write_text') as writes, \
             patch('scraper.Path.replace') as replace:
            scraper.main()
            self.assertTrue(replace.called)
            self.assertTrue(any('timeout' in str(call.args[0]) for call in writes.call_args_list))

    def test_empty_discovery_preserves_playlist(self):
        with patch('scraper.FALLBACK_STREAM_URL', ''), \
             patch('scraper.WRITE_BLANK_ON_EMPTY', False), \
             patch('scraper.select_roxie', return_value=({}, {}, [], [{'error': 'offline'}], [])), \
             patch('scraper.ppv_catalog', return_value=([], [], {})), \
             patch('scraper.verify_candidates', return_value={'by_pair': {}, 'by_url': {}}), \
             patch('scraper.Path.write_text'), \
             patch('scraper.Path.replace') as replace:
            with self.assertRaises(RuntimeError):
                scraper.main()
            replace.assert_not_called()

    def test_empty_discovery_uses_fallback_stream_when_configured(self):
        fallback_url = 'https://ppv.atone77721.workers.dev/SportsWebcast.m3u8'
        probe_bundle = {
            'by_pair': {
                (fallback_url, 'https://ppv.atone77721.workers.dev/'): {
                    'status': 'reachable',
                    'user_agent': scraper.DEFAULT_UA,
                    'checked_at': '2026-12-24T00:00:00Z',
                }
            },
            'by_url': {
                fallback_url: {
                    'status': 'reachable',
                    'user_agent': scraper.DEFAULT_UA,
                    'checked_at': '2026-12-24T00:00:00Z',
                }
            },
        }
        with patch('scraper.FALLBACK_STREAM_URL', fallback_url), \
             patch('scraper.select_roxie', return_value=({}, {}, [], [{'error': 'offline'}], [])), \
             patch('scraper.ppv_catalog', return_value=([], [], {})), \
             patch('scraper.verify_candidates', return_value=probe_bundle), \
             patch('scraper.Path.write_text') as writes, \
             patch('scraper.Path.replace') as replace:
            scraper.main()
            self.assertTrue(replace.called)
            bodies = [str(call.args[0]) for call in writes.call_args_list]
            playlist = next(body for body in bodies if body.startswith('#EXTM3U'))
            report = next(body for body in bodies if '"validation_mode"' in body)
            self.assertIn(fallback_url, playlist)
            self.assertIn('"used_fallback_stream": true', report)

    def test_reject_vod_and_fake_manifest(self):
        for text in ['<html>Denied</html>', '#EXTM3U\n#EXTINF:6,\nx.ts\n#EXT-X-ENDLIST']:
            with patch('scraper.fetch', return_value=text):
                self.assertFalse(scraper.live_media('https://example.org/live.m3u8', scraper.BASE))

    def test_live_master_follows_variant_and_segment(self):
        from io import BytesIO
        manifests = [
            '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nmedia.m3u8',
            '#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nsegment.ts',
        ]
        with patch('scraper.fetch', side_effect=manifests), patch('scraper.urlopen', return_value=BytesIO(b'video')) as request:
            self.assertTrue(scraper.live_media('https://example.org/master.m3u8', scraper.BASE))
            self.assertEqual(request.call_args.args[0].full_url, 'https://example.org/segment.ts')

    def test_publishes_clean_hls_names_with_status(self):
        url = 'https://cdn.example.org/live.m3u8'
        entry = {
            'name': 'Football Match',
            'group': 'NFL',
            'page': scraper.BASE + 'live',
            'url': url,
            'provider': 'RoxieStreams',
        }
        probe_bundle = {
            'by_pair': {(url, scraper.BASE + 'live'): {'status': 'reachable', 'checked_at': '2026-11-10T00:00:00Z'}},
            'by_url': {url: {'status': 'reachable', 'checked_at': '2026-11-10T00:00:00Z'}},
        }
        with patch('scraper.select_roxie', return_value=({scraper.BASE: 'ok'}, {url: [entry]}, [], [], [])), \
             patch('scraper.ppv_catalog', return_value=([], [], {'status': 'embed-only'})), \
             patch('scraper.verify_candidates', return_value=probe_bundle), \
             patch('scraper.Path.write_text') as writes, \
             patch('scraper.Path.replace') as replace:
            scraper.main()
            self.assertTrue(replace.called)
            bodies = [str(call.args[0]) for call in writes.call_args_list]
            playlist = next(body for body in bodies if body.startswith('#EXTM3U'))
            report = next(body for body in bodies if '"validation_mode"' in body)
            self.assertIn('x-stream-status="reachable"', playlist)
            self.assertNotIn(' — Unverified', playlist)
            self.assertIn('"reachable_urls": 1', report)
            self.assertIn('"verified_urls": 0', report)
            self.assertIn('"validation_mode": "lightweight_hls"', report)

    def test_m3u_clean_labels_and_safe_status(self):
        entry = {
            'group': 'NFL"\n',
            'name': 'Game\nInjected',
            'page': scraper.BASE,
            'url': 'https://example.org/live.m3u8',
            'stream_status': 'verified',
        }
        output = scraper.render([entry])
        self.assertIn(',Game Injected\n', output)
        self.assertIn('x-stream-status="verified"', output)
        first_line = output.splitlines()[0]
        self.assertTrue(first_line.startswith('#EXTM3U'))
        self.assertIn('x-tvg-url=', first_line)
        entry['stream_status'] = 'malicious" bad="true'
        self.assertIn('x-stream-status="unverified"', scraper.render([entry]))

    def test_probe_classifies_live_segment_and_blocks_html(self):
        from io import BytesIO

        class Stream(BytesIO):
            pass

        def response(data):
            return Stream(data)

        master = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nvariant.m3u8\n'
        media = b'#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nchunk.ts\n'
        segment = bytes([0x47]) + b'0' * 187 + bytes([0x47]) + b'1' * 400
        with patch('scraper.urlopen', side_effect=[response(master), response(media), response(segment)]):
            self.assertEqual(scraper.inspect_hls('https://example.org/master.m3u8', scraper.BASE), 'verified')
        with patch('scraper.urlopen', return_value=response(b'<html>error</html>')):
            self.assertEqual(scraper.inspect_hls('https://example.org/bad.m3u8', scraper.BASE), 'unverified')
        with patch('scraper.urlopen', side_effect=[response(media), OSError('temporary')]):
            self.assertEqual(scraper.inspect_hls('https://example.org/live.m3u8', scraper.BASE), 'reachable')


class ExpirationFilterTests(unittest.TestCase):
    def test_filter_active_entries_drops_streams_expired_over_60_minutes(self):
        now = dt.datetime(2026, 12, 22, 18, 0, tzinfo=dt.timezone.utc)
        entries = [
            {
                'name': 'Expired Event',
                'group': 'PPV',
                'page': 'https://roxiestreams.info/expired',
                'url': 'https://cdn.example.com/expired.m3u8',
                'end_utc': (now - dt.timedelta(minutes=61)).isoformat(),
                'stream_status': 'verified',
            },
            {
                'name': 'Within Grace Event',
                'group': 'PPV',
                'page': 'https://roxiestreams.info/grace',
                'url': 'https://cdn.example.com/grace.m3u8',
                'end_utc': (now - dt.timedelta(minutes=30)).isoformat(),
                'stream_status': 'verified',
            },
            {
                'name': '24/7 Feed',
                'group': '24/7',
                'page': 'https://roxiestreams.info/247',
                'url': 'https://cdn.example.com/247.m3u8',
                'stream_status': 'reachable',
            },
        ]

        active = scraper.filter_active_entries(entries, now=now, grace_minutes=60)
        urls = [e['url'] for e in active]

        self.assertEqual(
            urls,
            [
                'https://cdn.example.com/grace.m3u8',
                'https://cdn.example.com/247.m3u8',
            ],
        )

    def test_render_removes_streams_expired_over_60_minutes(self):
        now = dt.datetime(2026, 12, 22, 18, 0, tzinfo=dt.timezone.utc)
        entries = [
            {
                'name': 'Expired Event',
                'group': 'PPV',
                'page': 'https://roxiestreams.info/expired',
                'url': 'https://cdn.example.com/expired.m3u8',
                'end_utc': (now - dt.timedelta(minutes=90)).isoformat(),
                'stream_status': 'verified',
            },
            {
                'name': 'Live Event',
                'group': 'PPV',
                'page': 'https://roxiestreams.info/live',
                'url': 'https://cdn.example.com/live.m3u8',
                'end_utc': (now - dt.timedelta(minutes=15)).isoformat(),
                'stream_status': 'verified',
            },
        ]

        class _FixedDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.astimezone(tz)

        with patch.object(scraper.dt, 'datetime', _FixedDateTime):
            playlist = scraper.render(entries)

        self.assertNotIn('https://cdn.example.com/expired.m3u8', playlist)
        self.assertIn('https://cdn.example.com/live.m3u8', playlist)


class PlaylistEpgAlignmentTests(unittest.TestCase):
    def test_every_playlist_tvg_id_matches_epg_channel_id(self):
        entries = [
            {
                'name': 'NBA: Lakers vs Celtics',
                'display_name': 'Lakers vs Celtics',
                'group': 'NBA',
                'page': 'https://roxiestreams.info/nba-1',
                'url': 'https://cdn.example.com/nba1.m3u8',
                'tvg_id': 'nba.lakers.celtics',
                'stream_status': 'verified',
            },
            {
                'name': 'UFC Main Card',
                'group': 'MMA',
                'page': 'https://roxiestreams.info/ufc',
                'url': 'https://cdn.example.com/ufc.m3u8',
                'stream_status': 'reachable',
            },
        ]

        prepared = scraper.prepare_published_entries(entries)
        playlist = scraper.render(prepared)
        xmltv = epg.build_xmltv(prepared, shift_seconds=0)

        playlist_ids = set(re.findall(r'tvg-id="([^"]+)"', playlist))
        self.assertTrue(playlist_ids, 'Expected at least one tvg-id in playlist')

        root = ET.fromstring(xmltv)
        channel_ids = {
            elem.attrib['id']
            for elem in root.findall('channel')
            if 'id' in elem.attrib
        }

        missing_in_epg = playlist_ids - channel_ids
        self.assertFalse(
            missing_in_epg,
            f'Playlist tvg-id values missing from EPG channels: {sorted(missing_in_epg)}',
        )


class EpgTimezoneShiftTests(unittest.TestCase):
    def _sample_entries(self):
        start_utc = dt.datetime(2026, 12, 23, 9, 0, tzinfo=dt.timezone.utc)
        end_utc = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
        return start_utc, [
            {
                'tvg_id': 'aew.feed.1',
                'name': 'AEW — Feed 1',
                'group': 'AEW',
                'page': 'https://roxiestreams.info/aew-1',
                'url': 'https://cdn.example.com/aew1.m3u8',
                'start_utc': start_utc.isoformat(),
                'end_utc': end_utc.isoformat(),
                'schedule_source': 'table',
            }
        ]

    def test_build_xmltv_uses_pht_plus_0800_without_16h_shift(self):
        start_utc, entries = self._sample_entries()
        env_without_shift = {k: v for k, v in os.environ.items() if k != 'EPG_SHIFT_HOURS'}
        with patch.dict(os.environ, env_without_shift, clear=True):
            xmltv = epg.build_xmltv(entries, now=int(start_utc.timestamp()))

        root = ET.fromstring(xmltv)
        programme = root.find('programme')
        self.assertIsNotNone(programme)
        self.assertEqual(programme.attrib['start'], '20261224010000 +0800')
        self.assertEqual(programme.attrib['stop'], '20261224040000 +0800')
        self.assertEqual(programme.attrib['channel'], 'aew.feed.1')

    def test_build_xmltv_respects_epg_shift_hours_override(self):
        start_utc, entries = self._sample_entries()
        with patch.dict(os.environ, {'EPG_SHIFT_HOURS': '2'}, clear=False):
            xmltv = epg.build_xmltv(entries, now=int(start_utc.timestamp()))

        root = ET.fromstring(xmltv)
        programme = root.find('programme')
        self.assertIsNotNone(programme)
        self.assertEqual(programme.attrib['start'], '20261223190000 +0800')
        self.assertEqual(programme.attrib['stop'], '20261223220000 +0800')


if __name__ == '__main__':
    unittest.main()
