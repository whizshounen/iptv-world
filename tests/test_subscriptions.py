from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

import build
import catalog
import probes
import subscriptions as sub


STAMP = '2026-12-01T00:00:00+00:00'
FRESH = '2026-12-01T03:00:00+00:00'
NAMES = ['Ria', 'Prima', 'Citra', 'Arena', 'QJ']


def card(name, href, label='channel-schedule-card-cta-1'):
    return f'<a id="{label}" href="{href}" title="View {name}">{name}</a>'


def guide(name, ident):
    return f'https://www.astro.com.my/content/channels/Astro-{name}-{ident}'


def lineup():
    return [{'id': str(i), 'name': f'Astro {name}', 'guide_url': guide(name, i)}
            for i, name in enumerate(NAMES, 1)]


class SubscriptionTests(unittest.TestCase):
    def test_only_official_subscription_cards_are_read(self):
        html = ''.join([
            card('Astro Ria', 'https://content.astro.com.my/channels/Astro-Ria-193'),
            card('Astro Ria', 'https://content.astro.com.my/channels/Astro-Ria-193'),
            card('Astro Lookalike', 'https://astro.com.my.example.net/channels/Astro-Ria-193'),
            card('Astro Awani', guide('Awani', 436)), card('Astro First', guide('First-HD', 175)),
            card('Astro Citra', guide('Citra', 301) + '?token=omit'),
            card('Astro Prima', guide('Prima', 316), label='unrelated-link'),
        ])
        self.assertEqual(sub.parse_lineup(html), [dict(id='193', name='Astro Ria',
            guide_url='https://content.astro.com.my/channels/Astro-Ria-193')])

    def test_refresh_follows_guide_updates_and_falls_back_for_one_dead_link(self):
        backup_url = guide('Old-Prima', 2)
        previous = dict(checked_at=STAMP, channels=[
            dict(id='1', name='Astro Ria', guide_url=guide('Old-Ria', 1)),
            dict(id='2', name='Astro Prima', guide_url=backup_url),
        ])
        dead = {guide('Prima', 2), guide('Citra', 3)}
        with patch.object(sub, 'fetch_lineup', return_value=lineup()), patch.object(
                sub, 'resolve_guide', side_effect=lambda row: row['guide_url'] if row['guide_url'] not in dead else None):
            refreshed = sub.refresh(previous, FRESH)
        self.assertEqual(refreshed['status'], 'current')
        self.assertEqual(refreshed['checked_at'], FRESH)
        self.assertEqual(refreshed['channels'][0]['guide_url'], guide('Ria', 1))
        self.assertTrue(refreshed['channels'][0]['guide_verified'])
        self.assertEqual(refreshed['channels'][1]['guide_url'], backup_url)
        self.assertTrue(refreshed['channels'][1]['guide_verified'])
        self.assertEqual(refreshed['channels'][2]['guide_url'], sub.ASTRO_LIST)
        self.assertFalse(refreshed['channels'][2]['guide_verified'])

    def test_failed_or_partial_upstream_refresh_keeps_last_good_data(self):
        previous = dict(status='current', checked_at=STAMP, channels=lineup())
        with patch.object(sub, 'fetch_lineup', side_effect=OSError('outage')):
            self.assertEqual(sub.refresh(previous, FRESH), dict(previous, status='stale'))
        with patch.object(sub, 'fetch_lineup', return_value=lineup()[:2]):
            self.assertEqual(sub.refresh(previous, FRESH), dict(previous, status='stale'))
        with patch.object(sub, 'fetch_lineup', return_value=lineup()), patch.object(sub, 'resolve_guide', return_value=None):
            self.assertEqual(sub.refresh(previous, FRESH), dict(previous, status='stale'))
        self.assertEqual(previous['status'], 'current')

    def test_directory_exposes_subscriptions_without_injecting_web_pages_into_m3u(self):
        data = dict(status='current', checked_at=STAMP,
                    channels=[dict(lineup()[0], guide_verified=True)])
        pool = {'tv1.my': dict(meta=dict(country='MY', name='TV1', brand='RTM'), logo='')}
        selection = {'tv1.my': dict(id='TV1.my', url='https://example.net/tv.m3u8',
                                   ua='', working_ua=probes.UA_VLC, referrer='')}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'dist'
            build.output(path, {'MY': 'Malaysia'}, pool, selection,
                         {'live_channels': 1}, subscription_state=data)
            [malaysia] = json.loads((path / 'index.json').read_text())
            self.assertEqual(malaysia['subscriptions']['Astro']['access'], 'subscription')
            self.assertEqual(malaysia['subscriptions']['Astro']['channel_count'], 1)
            guide_doc = (path / sub.GUIDE_FILE).read_text()
            for text in ('Subscription required', 'Astro Ria', sub.ASTRO_WATCH, sub.AWANI_WATCH):
                self.assertIn(text, guide_doc)
            for m3u in (path / 'world.m3u', path / malaysia['playlist']):
                self.assertEqual([row['url'] for row in catalog.parse(m3u.read_text())],
                                 ['https://example.net/tv.m3u8'])


if __name__ == '__main__':
    unittest.main()
