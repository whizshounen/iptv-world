import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import build
import catalog
import genres
import probes

MOVIE = 'https://movies.example.net/primary.m3u8'
BACKUP = 'https://movies.example.net/backup.m3u8'
SPORT = 'https://sports.example.net/live.m3u8'
REF = 'https://watch.example.net/'


def station(ident, category, name, languages, *streams):
    return dict(id=ident, category=category, name=name, languages=languages,
                official=REF, streams=list(streams))


def rows():
    return [station('Film.us', 'movies', 'Film Channel', ['English'], dict(url=MOVIE),
                    dict(url=BACKUP, agent='TestPlayer', referrer=REF)),
            station('Sports.my', 'sports', 'Sukan', ['Malay', 'English'], dict(url=SPORT))]


class CategoryTests(unittest.TestCase):
    def test_source_rejects_unknown_language_duplicate_and_expiring_entry_points(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / 'genres.json'
            for invalid in (rows() + rows(), rows()[:1] + [dict(rows()[1], languages=['Malay', 'Indonesian'])],
                            [dict(rows()[0], streams=[dict(url=MOVIE + '?Token=secret&expires=123')])],
                            [dict(rows()[0], streams=[dict(url=MOVIE + '?X-Amz-Signature=abc')])],
                            [dict(rows()[0], streams=[dict(url=MOVIE.replace('/primary', '/eyJabcd.eyJefg.xyz/primary'))])],
                            [dict(rows()[0], streams=[dict(url=MOVIE), dict(url=MOVIE)])]):
                with self.subTest(invalid=invalid):
                    source.write_text(json.dumps(invalid))
                    with self.assertRaises(ValueError):
                        genres.load(source)
            source.write_text(json.dumps(rows()))
            self.assertEqual(genres.load(source)[0]['sports.my']['meta']['language'], 'English / Malay')
            self.assertTrue(genres.stable_stream(MOVIE + '?station=1'))

    def test_two_groups_with_one_url_per_station_and_live_mirror_failover(self):
        reachable = {MOVIE, BACKUP, SPORT}

        def verify(url, uas, *, referrer, live_only):
            self.assertTrue(live_only)
            if url == BACKUP:
                self.assertEqual(referrer, REF)
                self.assertEqual(uas[0], 'TestPlayer')
            return (uas[0], 'hls-segment') if url in reachable else (None, 'unavailable')

        with TemporaryDirectory() as tmp, patch.object(probes, 'verified_profile', side_effect=verify):
            tmp = Path(tmp)
            old, new, source = tmp / 'old', tmp / 'new', tmp / 'category.json'
            source.write_text(json.dumps(rows()))
            counts, category_rows = build.refresh_categories(old, tmp / 'missing', source, 2)
            self.assertEqual(counts, {'Movies': 1, 'Sports': 1})
            self.assertEqual(list(category_rows), ['Movies', 'Sports'])
            self.assertEqual(
                [e['url'] for rows in category_rows.values() for e in catalog.parse(''.join(rows))],
                [MOVIE, SPORT])
            path = 'by-category/en-ms.m3u'
            old_m3u = (old / path).read_text()
            self.assertEqual([e['url'] for e in catalog.parse(old_m3u)], [MOVIE, SPORT])
            reachable.remove(MOVIE)
            build.refresh_categories(new, old, source, 2)
            combined = list(catalog.parse((new / path).read_text()))
            self.assertEqual([(e['group-title'], e['url']) for e in combined],
                             [('Movies', BACKUP), ('Sports', SPORT)])
            self.assertEqual(combined[0]['agent'], 'TestPlayer')
            self.assertEqual(combined[0]['referrer'], REF)
            self.assertEqual(list(catalog.parse((new / 'by-category/sports.m3u').read_text())), combined[1:])
            reachable.add(MOVIE)
            healed = tmp / 'healed'
            build.refresh_categories(healed, new, source, 2)
            self.assertEqual(list(catalog.parse((healed / path).read_text())), combined)
            reachable.remove(SPORT)
            held = tmp / 'held'
            with self.assertRaisesRegex(build.HoldBuild, 'Sports coverage dropped'):
                build.refresh_categories(held, healed, source, 2)
            self.assertEqual((old / path).read_text(), old_m3u)
            self.assertFalse(held.exists())
