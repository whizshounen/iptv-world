import gzip
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import build
import catalog
import probes

NOW = 1_795_000_000
PRIMARY = 'https://streams.example.net/main.m3u8'
MIRROR = 'https://backup.example.net/main.m3u8'
SINGAPORE = 'https://streams.example.net/cna.m3u8'
BAD = 'https://bad.example.net/live.m3u8'
REF = 'https://watch.example.net/'


def primary_index(url=PRIMARY):
    return ('TV1.my', 'HD', url, None, REF, '', 'TV1 (720p)')


def mirror(url=MIRROR):
    return dict(channel='TV1.my', feed='SD', url=url, user_agent='TestAgent', referrer=REF)


def sources(index=None, mirrors=None):
    return {
        'index': index if index is not None else [primary_index(),
                  ('CNA.sg', 'East', SINGAPORE, None, None, '', 'CNA East')],
        'channels': [dict(id='TV1.my', name='TV1 (Malaysia)', country='MY'),
                     dict(id='CNA.sg', name='CNA, Asia', country='SG', network='Mediacorp'),
                     dict(id='Closed.my', name='Closed', country='MY', closed='2021-01-01'),
                     dict(id='Adult.sg', name='Adult', country='SG', is_nsfw=True)],
        'countries': [dict(code='MY', name='Malaysia'), dict(code='SG', name='Singapore')],
        'mirrors': mirrors if mirrors is not None else [mirror()],
    }


class CatalogTests(unittest.TestCase):
    def test_parse_names_with_commas_and_allow_only_playback_options(self):
        payload = ('\ufeff#EXTM3U\n#EXTINF:-1 tvg-id="X.us" tvg-name="Name, Inc.",Channel, Inc.\n'
                   '#KODIPROP:inputstream.adaptive.license_key=omit\n'
                   '#EXTVLCOPT:http-user-agent=TestAgent\n#EXTVLCOPT:http-referrer=https://site.example/\n'
                   'https://tv.example/live.m3u8\n')
        [entry] = list(catalog.parse(payload))
        self.assertEqual(entry['name'], 'Channel, Inc.')
        self.assertEqual(entry['tvg-id'], 'X.us')
        self.assertEqual(entry['agent'], 'TestAgent')
        self.assertEqual(entry['referrer'], 'https://site.example/')
        self.assertTrue(entry['requires_license'])
        self.assertFalse(any('omit' in value for value in entry.values() if isinstance(value, str)))

    def test_original_astro_input_collapses_mirrors_but_keeps_distinct_ppv_slots(self):
        playlist = '''#EXTM3U
###EXTINF:-1 tvg-id="astro316",105 Astro Prima Feed 2
###EXTVLCOPT:http-user-agent=TestAgent
###https://example.net/prima2.m3u8
#EXTINF:-1 tvg-id="astro316",110 Astro Prima Feed 3
https://example.org/prima3.m3u8
#EXTINF:-1 tvg-id="astro193",104 Astro Ria
#KODIPROP:inputstream.adaptive.license_key=ignore
https://example.net/encrypted.mpd
#EXTINF:-1 tvg-id="AstroFirst",818 Astro First (PPV)
https://example.net/ppv1.m3u8
#EXTINF:-1 tvg-id="AstroFirst",819 Astro First (PPV)
https://example.org/ppv2.m3u8
#EXTINF:-1 tvg-id="103.astro",103 Unrelated TV
https://example.org/unrelated.m3u8
'''
        rows = list(catalog.astro_rows(playlist))
        self.assertEqual([row['id'] for row in rows],
                         ['Astro316.my', 'Astro316.my', 'AstroFirst818.my', 'AstroFirst819.my'])
        self.assertEqual([row['access'] for row in rows], ['Subscription', 'Subscription', 'PPV', 'PPV'])
        self.assertEqual(rows[0]['ua'], 'TestAgent')
        self.assertEqual(rows[0]['name'], 'Astro Prima')

    def test_public_playback_url_policy(self):
        for url in ('http://user:pass@example.test/a', 'https://example.test/live/account/pass/1.m3u8',
                    'http://103.196.177.230/some/path', 'https://example.test/?password=secret',
                    'http://127.0.0.1/a', 'http://169.254.169.254/a', 'http://[::1]/a',
                    'https://printer.local/feeds', 'https://example.net:99999/',
                    'rtsp://example.test/channel', 'https://example.test/\nheader'):
            with self.subTest(url=url):
                self.assertFalse(catalog.candidate_url(url))
        self.assertTrue(catalog.candidate_url('https://example.test/live.m3u8'))

    def test_feed_identity_does_not_merge_different_markets_or_countries(self):
        self.assertEqual(catalog.feed_key('BBCNews.uk', 'HD'), catalog.feed_key('BBCNews.uk', 'SD'))
        self.assertNotEqual(catalog.feed_key('BBCNews.uk', 'US'), catalog.feed_key('BBCNews.uk', 'SD'))
        self.assertNotEqual(catalog.feed_key('BBCNews.uk', 'SD'), catalog.feed_key('BBCNews.us', 'SD'))
        self.assertEqual(catalog.feed_key('100.astro', 'SD'), '')

    def test_brand_uses_explicit_metadata_not_incidental_name_words(self):
        self.assertEqual(catalog.brand_for('News24', 'BBC Television'), 'BBC')
        self.assertEqual(catalog.brand_for('Township Fox Hunting'), 'Other broadcasters')
        self.assertEqual(catalog.brand_for('Colors of Wood', 'Independent'), 'Other broadcasters')


class HealTests(unittest.TestCase):
    def test_curated_sources_and_mirror_scope(self):
        s = sources(mirrors=[mirror(), mirror(BAD) | {'feed': 'East'}, mirror(BAD) | {'channel': None}])
        s['index'] += [('Closed.my', 'SD', BAD, None, None, '', ''),
                       ('Adult.sg', 'SD', BAD, None, None, '', ''),
                       ('Invalid.my', 'SD', BAD, None, None, '', '')]
        pool, countries, excluded = build.assemble({}, s, NOW)
        self.assertEqual(set(pool), {'tv1.my', 'cna.sg@east'})
        self.assertEqual(set(pool['tv1.my']['cands']), {PRIMARY, MIRROR})
        self.assertEqual(pool['tv1.my']['meta']['brand'], 'RTM')
        self.assertEqual(countries['MY'], 'Malaysia')
        self.assertEqual(excluded, 3)

    def test_astro_mirror_heals_with_source_unavailable(self):
        source = sources()
        source['astro'] = [dict(id='Astro316.my', name='Astro Prima', access='Subscription',
                               url=url, ua=None, referrer=None, logo='') for url in (PRIMARY, MIRROR)]
        pool, countries, _ = build.assemble({}, source, NOW)
        key = 'astro316.my'
        pool[key]['primary'] = PRIMARY
        state = dict(version=4, countries=countries, feeds=pool)
        # Other upstreams are fine. The old Astro metadata must survive even
        # though this provider's legacy IDs are not part of IPTV-Org.
        pool, _, _ = build.assemble(state, sources(), NOW + 3600)
        rec = pool[key]
        first = {catalog.profile(c): (probes.UA_VLC, 'hls-segment')
                 for k in (key, 'cna.sg@east') for c in pool[k]['cands'].values()}
        with patch.object(build.astro_quality, 'available', return_value=True), patch.object(
                build.astro_quality, 'verify', side_effect=lambda url, *a: (url == MIRROR, 'decoded television')):
            confirmed = build.confirm_malaysia(pool, first, 2)
        selected, _ = build.select(pool, confirmed, NOW + 3600)
        self.assertEqual(selected[key]['url'], MIRROR)
        self.assertIn('cna.sg@east', selected)
        self.assertEqual(rec['meta']['country'], 'MY')
        self.assertEqual(rec['meta']['brand'], 'Astro')
        self.assertEqual(build.display_name(key, rec, selected[key]), 'Astro Prima [Malay] [Subscription]')

    def test_excluded_malaysian_channel_cannot_return_from_history_or_upstream(self):
        s = sources()
        channel = 'MYTVFreeMovies.my'
        s['my_public'] = [(channel, 'Free Movies', 'MYTV', '', BAD)]
        with patch.object(catalog, 'MY_CHANNEL_EXCLUSIONS', set()):
            old_pool, countries, _ = build.assemble({}, s, NOW)
        self.assertIn(channel.casefold(), old_pool)
        state = dict(version=4, countries=countries, feeds=old_pool)
        s['my_public'] = []
        s['channels'].append(dict(id=channel, name='Free Movies', country='MY'))
        s['index'].append((channel, 'HD', BAD, None, None, '', 'Free Movies'))
        pool, _, _ = build.assemble(state, s, NOW + 60)
        self.assertEqual(set(pool), {'tv1.my', 'cna.sg@east'})

    def test_rtm_aura_and_astro_aura_are_distinct(self):
        s = sources()
        s['astro'] = [dict(id='Astro400.my', name='Astro Aura', access='Subscription',
                           url=PRIMARY, ua=None, referrer=None, logo='')]
        s['my_public'] = [row for row in catalog.MY_PUBLIC if row[0] == 'RTMAura.my']
        pool, _, _ = build.assemble({}, s, NOW)
        self.assertEqual(pool['rtmaura.my']['meta']['brand'], 'RTM')
        self.assertEqual(pool['rtmaura.my']['meta']['name'], 'Aura (RTM)')
        self.assertEqual(pool['astro400.my']['meta']['brand'], 'Astro')

    def test_regional_stream_headers_and_verified_fallback(self):
        s = sources()
        s['my_public'] = [row for row in catalog.MY_PUBLIC if row[0] in ('TVSPlus.my', 'SelangorTV.my')]
        pool, _, _ = build.assemble({}, s, NOW)
        tvs = pool['tvsplus.my']
        (candidate,) = tvs['cands'].values()
        self.assertEqual(candidate['referrer'], 'https://tvs-player.glueapi.io/')
        candidate['working_ua'] = probes.UA_VLC
        self.assertIn('#EXTVLCOPT:http-referrer=https://tvs-player.glueapi.io/\n',
                      build.m3u_entry('tvsplus.my', tvs, candidate, 'TVS'))
        self.assertNotIn('tvs.my', pool)

        selangor = pool['selangortv.my']
        primary, fallback = sorted(selangor['cands'].values(), key=lambda c: c['rank'])
        ok = (probes.UA_VLC, 'hls-segment')
        alive = {catalog.profile(c): ok for c in (primary, fallback)}
        selected, _ = build.select(pool, alive, NOW)
        self.assertEqual(selected['selangortv.my'], primary)
        del alive[catalog.profile(primary)]
        selected, _ = build.select(pool, alive, NOW)
        self.assertEqual(selected['selangortv.my'], fallback)

    def test_astro_excludes_ppv_and_reviewed_wrong_channel_routes(self):
        s = sources()
        wrong = 'https://caonima.898757.xyz/not-the-claimed-channel.m3u8'
        s['astro'] = [dict(id=ident, name=name, access=access, url=url, ua=None, referrer=None, logo='')
                      for ident, name, access, url in [('AstroFirst818.my', 'Astro First 818', 'PPV', PRIMARY),
                      ('Astro536.my', 'Astro Premier League', 'Subscription', wrong),
                      ('Astro536.my', 'Astro Premier League', 'Subscription', MIRROR)]]
        s['my_public'] = [('AstroAwani.my', 'Astro Awani', 'Astro', 'Malay / English', BAD)]
        pool, _, _ = build.assemble({}, s, NOW)
        self.assertNotIn('astrofirst818.my', pool)
        self.assertEqual(set(pool['astro536.my']['cands']), {MIRROR})
        self.assertEqual(pool['astroawani.my']['meta']['source'], 'my-public')
        self.assertNotIn('access', pool['astroawani.my']['meta'])

    def test_migrates_only_attributed_live_history(self):
        trusted = 'https://old.example.net/public.m3u8'
        state = dict(version=3, channels={'one': dict(tvg_id='TV1.my@SD', live=[trusted, BAD], cands={
            trusted: dict(src='iptv-org', opts=[]), BAD: dict(src='prev', opts=[]),
        })})
        pool, _, _ = build.assemble(state, sources(), NOW)
        self.assertEqual(set(pool['tv1.my']['cands']), {PRIMARY, MIRROR, trusted})

    def test_historical_mirrors_expire_and_pool_is_bounded(self):
        many = [mirror(f'https://mirror{i}.example.net/live.m3u8') for i in range(20)]
        pool, countries, _ = build.assemble({}, sources(mirrors=many), NOW)
        self.assertEqual(len(pool['tv1.my']['cands']), build.MIRROR_LIMIT)
        state = dict(version=4, countries=countries, feeds=pool)
        next_pool, _, _ = build.assemble(state, sources(mirrors=[]), NOW + build.HISTORY_TTL + 1)
        self.assertEqual(set(next_pool['tv1.my']['cands']), {PRIMARY})

    def test_duplicate_url_keeps_other_channels_with_working_alternate(self):
        s = sources(index=[primary_index(), ('CNA.sg', 'East', PRIMARY, None, REF, '', 'CNA East')])
        pool, _, _ = build.assemble({}, s, NOW)
        alive = {catalog.profile(c): ('TestAgent', 'hls-segment')
                 for rec in pool.values() for c in rec['cands'].values()}
        picked, dropped = build.select(pool, alive, NOW)
        self.assertEqual(picked['cna.sg@east']['url'], PRIMARY)
        self.assertEqual(picked['tv1.my']['url'], MIRROR)
        self.assertEqual(dropped, 0)

    def test_country_guard_for_large_localized_outage(self):
        with self.assertRaisesRegex(build.HoldBuild, 'Major country'):
            build.coverage_guard({'live_channels': 500, 'country_counts': {'SG': 50}}, Counter(MY=500))
        with self.assertRaisesRegex(build.HoldBuild, 'Global coverage'):
            build.coverage_guard({'live_channels': 200}, Counter(MY=100))
        with self.assertRaisesRegex(build.HoldBuild, 'No verified'):
            build.coverage_guard({}, Counter())

    def test_coverage_guard_uses_available_when_upstream_shrank(self):
        # A source that no longer lists a country must not hold the build forever.
        with self.assertRaisesRegex(build.HoldBuild, 'Major country'):
            build.coverage_guard({'live_channels': 500, 'country_counts': {'QA': 61}},
                                 Counter(QA=17, US=480), Counter(QA=61, US=600))
        build.coverage_guard({'live_channels': 500, 'country_counts': {'QA': 61}},
                             Counter(QA=17, US=480), Counter(QA=19, US=600))

    def test_coverage_guard_relaxes_a_stale_release(self):
        previous = {'live_channels': 500, 'country_counts': {'DE': 325}}
        available = Counter(DE=400, US=400)
        counts = Counter(DE=156, US=350)
        with self.assertRaisesRegex(build.HoldBuild, 'Major country'):
            build.coverage_guard(previous, counts, available)
        build.coverage_guard(previous, counts, available, relax=True)
        from datetime import datetime, timezone
        base = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        self.assertEqual(build.release_age({'checked_at': '2026-01-01T00:00:00+00:00'}, base + 7 * 3600), 7 * 3600)
        self.assertIsNone(build.release_age({}, base))

    def test_world_groups_each_country_once_and_country_files_group_brands(self):
        pool, selected = {}, {}
        for i, (country, name, brand) in enumerate([
            ('AU', 'Channel 10', 'ABC Television'), ('AU', 'Channel 2', 'ABC'),
            ('AU', 'Local One', catalog.OTHER_BRAND), ('AT', 'ORF 1', 'ORF'),
            ('AU', 'Zed', 'Zed'),
        ]):
            key = f'station{i}.{country.lower()}'
            pool[key] = dict(meta=dict(country=country, name=name, brand=brand), logo='')
            selected[key] = dict(id=key, url=f'https://example.net/{i}.m3u8',
                                 ua='', working_ua=probes.UA_VLC, referrer='')
        with TemporaryDirectory() as tmp:
            dist = Path(tmp) / 'dist'
            build.output(dist, {'AT': 'Austria', 'AU': 'Australia'}, pool, selected, {'live_channels': 5})
            world = list(catalog.parse((dist / 'world.m3u').read_text()))
            australia = list(catalog.parse((dist / 'by-country/au.m3u').read_text()))
            self.assertEqual([e['group-title'] for e in world], ['Australia'] * 4 + ['Austria'])
            self.assertEqual([e['name'] for e in world], ['Channel 2', 'Channel 10', 'Local One', 'Zed', 'ORF 1'])
            self.assertEqual([e['group-title'] for e in australia], ['ABC', 'ABC', 'Zed', catalog.OTHER_BRAND])
            index = json.loads((dist / 'index.json').read_text())
            self.assertEqual(list(index[0]['brands']), ['ABC', 'Zed', catalog.OTHER_BRAND])

    def test_world_leads_with_categories_then_malaysia(self):
        pool, selected = {}, {}
        names = {'AT': 'Austria', 'MY': 'Malaysia', 'SG': 'Singapore'}
        for i, (code, name) in enumerate(names.items()):
            key = f'station{i}'
            pool[key] = dict(meta=dict(country=code, name=name, brand='Test'), logo='')
            selected[key] = dict(id=key, url=f'https://example.net/{i}.m3u8',
                                 ua='', working_ua=probes.UA_VLC, referrer='')
        category_rows = {
            'Movies': ['#EXTINF:-1 tvg-id="m" tvg-name="Film" group-title="Movies",Film\n'
                       'https://example.net/movie.m3u8\n'],
            'Sports': ['#EXTINF:-1 tvg-id="s" tvg-name="Sukan" group-title="Sports",Sukan\n'
                       'https://example.net/sport.m3u8\n'],
        }
        with TemporaryDirectory() as tmp:
            dist = Path(tmp) / 'dist'
            build.output(dist, names, pool, selected, {'live_channels': 3},
                         category_rows=category_rows)
            world = list(catalog.parse((dist / 'world.m3u').read_text()))
            self.assertEqual([e['group-title'] for e in world],
                             ['Movies', 'Sports', 'Malaysia', 'Austria', 'Singapore'])
            index = json.loads((dist / 'index.json').read_text())
            self.assertEqual([item['code'] for item in index], ['MY', 'AT', 'SG'])

    def test_probe_falls_back_and_audits_the_working_headers(self):
        def validator(url, uas, *, referrer=None):
            self.assertEqual(referrer, REF)
            return uas == [probes.UA_BROWSER], 'hls-segment'
        with patch.object(probes, 'verified_profile', return_value=(probes.UA_BROWSER, 'hls-segment')) as detect, \
                patch.object(probes, 'validate_url', side_effect=validator):
            self.assertEqual(build.check((PRIMARY, 'FailedAgent', REF)), (probes.UA_BROWSER, 'hls-segment'))
            detect.assert_called_once_with(PRIMARY, ('FailedAgent', probes.UA_VLC, probes.UA_BROWSER), referrer=REF)
            stats = build.audit([dict(url=PRIMARY, working_ua=probes.UA_BROWSER, referrer=REF)], 0, 1)
            self.assertEqual(stats, {'checked': 1, 'passed': 1})

    def test_multi_run_failover_source_outage_hold_and_recovery(self):
        current = {PRIMARY, SINGAPORE}
        astro = dict(status='current', checked_at='2026-12-01T00:00:00+00:00', channels=[dict(
            id='193', name='Astro Ria', guide_url='https://www.astro.com.my/content/channels/Astro-Ria-193',
            guide_verified=True)])
        with TemporaryDirectory() as tmp, patch.object(build, 'fetch_sources', return_value=sources()) as fetch, \
                patch.object(build.subscriptions, 'refresh', return_value=astro) as subscription_refresh, \
                patch.object(probes, 'verified_profile', side_effect=lambda url, uas, **kw: (
                    next(iter(uas)) if url in current else None, 'hls-segment')):
            root = Path(tmp)
            world = root / 'dist/world.m3u'
            archive = root / 'state.json.gz'
            build.rebuild(root, 4)
            self.assertIn(PRIMARY, world.read_text())
            self.assertIn('group-title="Malaysia"', world.read_text())
            self.assertIn('group-title="Singapore"', world.read_text())
            self.assertIn('Astro Ria', (root / 'dist/subscriptions.md').read_text())
            subscription_refresh.return_value = dict(astro, status='stale')

            # All upstream sources disappear and a working alternate takes over.
            fetch.return_value = dict.fromkeys(build.SOURCES)
            current.remove(PRIMARY)
            current.add(MIRROR)
            build.rebuild(root, 4)
            healed = world.read_bytes()
            state = archive.read_bytes()
            self.assertIn(MIRROR.encode(), healed)
            self.assertIn(b'http-user-agent=TestAgent', healed)
            self.assertIn(b'http-referrer=https://watch.example.net/', healed)
            stats = json.loads((root / 'dist/stats.json').read_text())
            self.assertEqual(stats['primary_switches'], 1)
            self.assertEqual(subscription_refresh.call_args.args[0], astro)
            with gzip.open(archive, 'rt') as f:
                saved = json.load(f)
            self.assertEqual(saved['feeds']['tv1.my']['primary'], MIRROR)
            self.assertEqual(saved['subscriptions']['status'], 'stale')

            # Empty output is held; neither the playlist nor state is replaced.
            current.clear()
            with self.assertRaises(build.HoldBuild):
                build.rebuild(root, 4)
            self.assertEqual(world.read_bytes(), healed)
            self.assertEqual(archive.read_bytes(), state)

            current.update((PRIMARY, SINGAPORE))
            build.rebuild(root, 4)
            self.assertIn(PRIMARY, world.read_text())
            self.assertNotIn(MIRROR, world.read_text())
            index = json.loads((root / 'dist/index.json').read_text())
            self.assertEqual([(item['code'], item['brands']) for item in index],
                             [('MY', {'RTM': 1}), ('SG', {'Mediacorp': 1})])
            self.assertIn('group-title="RTM"', (root / 'dist/by-country/my.m3u').read_text())

    def test_failed_audit_never_creates_a_replacement(self):
        with TemporaryDirectory() as tmp, patch.object(build, 'fetch_sources', return_value=sources()), \
                patch.object(build, 'audit', side_effect=build.HoldBuild('audit failed')), \
                patch.object(probes, 'verified_profile', return_value=(probes.UA_VLC, 'hls-segment')):
            root = Path(tmp)
            with self.assertRaisesRegex(build.HoldBuild, 'audit failed'):
                build.rebuild(root, 4)
            self.assertFalse((root / 'dist').exists())
            self.assertFalse((root / 'state.json.gz').exists())


if __name__ == '__main__':
    unittest.main()
