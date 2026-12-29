#!/usr/bin/env python3
"""Refresh, verify and publish the country/brand IPTV catalog."""
import argparse
import concurrent.futures as cf
import gzip
import hashlib
import json
import os
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
import random
import re
import shutil
import tempfile
import time
import unicodedata
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import astro_quality
import catalog
import genres
import probes
import subscriptions

ROOT = Path(__file__).resolve().parent
STATE_VERSION = 4
MIRROR_LIMIT = 6
HISTORY_TTL = 30 * 86400
AUDIT_SIZE = 100
MIN_COVERAGE = 0.78
MIN_MAJOR_COUNTRY_COVERAGE = 0.55
MIN_CATEGORY_COVERAGE = 0.55
# If the published release is older than this, a smaller but still healthy
# build is accepted instead of holding forever.
STALE_HOLD_SECONDS = 6 * 3600
MIN_COVERAGE_RELAXED = 0.60
SOURCES = {
    'index': (catalog.INDEX, 1_000),
    'channels': (catalog.API + 'channels.json', 10_000),
    'countries': (catalog.API + 'countries.json', 100),
    'mirrors': (catalog.API + 'streams.json', 1_000),
    'astro': (catalog.ASTRO_SOURCE, 5),
}


class HoldBuild(RuntimeError):
    """Keep the last published files when the new run cannot be trusted."""


def load_state(path):
    if not path.exists():
        return {}
    try:
        with gzip.open(path, 'rt', encoding='utf-8') as f:
            state = json.load(f)
        if state.get('version') in (3, STATE_VERSION):
            return state
    except (OSError, ValueError, AttributeError) as exc:
        print(f'[state] unavailable ({type(exc).__name__})', flush=True)
    return {}


def fetch_source(kind, source):
    url, minimum = source
    error = 'invalid payload'
    for _ in range(2):
        try:
            req = Request(url, headers={'User-Agent': probes.UA_BROWSER})
            with urlopen(req, timeout=25) as response:
                if urlsplit(response.geturl()).hostname != urlsplit(url).hostname:
                    raise ValueError('unexpected source redirect')
                body = response.read(16 * 1024 * 1024 + 1)
            if len(body) > 16 * 1024 * 1024:
                raise ValueError('oversized source')
            if kind in ('index', 'astro'):
                text = body.decode('utf-8-sig')
                if not text.startswith('#EXTM3U'):
                    raise ValueError('not an M3U index')
                rows = list(catalog.astro_rows(text) if kind == 'astro' else catalog.index_rows(text))
            else:
                rows = json.loads(body)
            if not isinstance(rows, list) or len(rows) < minimum or (
                    kind not in ('index', 'astro') and not all(isinstance(row, dict) for row in rows)):
                raise ValueError('bad source shape')
            print(f'[source] {kind}: {len(rows)} rows', flush=True)
            return rows
        except (OSError, ValueError) as exc:
            error = type(exc).__name__
    print(f'[source] {kind}: unavailable ({error})', flush=True)
    return None


def fetch_sources():
    with cf.ThreadPoolExecutor(max_workers=len(SOURCES)) as ex:
        tasks = {key: ex.submit(fetch_source, key, source) for key, source in SOURCES.items()}
        return dict({key: task.result() for key, task in tasks.items()}, my_public=catalog.MY_PUBLIC)


def assemble(state, sources, now):
    """Normalize source feeds and retain only scoped, bounded mirror history."""
    v4 = state.get('version') == STATE_VERSION
    old_pool = state.get('feeds', {}) if v4 else {}
    old_countries = state.get('countries', {}) if v4 else {}
    countries = {row['code']: catalog.text(row['name']) for row in sources['countries'] or []
                 if isinstance(row.get('code'), str) and row['code'].isascii()
                 and row['code'].isalpha() and len(row['code']) == 2 and row.get('name')}
    if len(countries) < len(sources['countries'] or []) * 0.90 or not countries:
        countries = old_countries
    today = datetime.fromtimestamp(now, timezone.utc).date()
    meta = catalog.channels_by_id(sources['channels'] or [], countries, today)
    if len(meta) < max(len(sources['channels'] or []) * 0.90, len(old_pool) * 0.80):
        meta = {}  # use cached feed metadata rather than a partial catalog
    if not countries or (not meta and not old_pool):
        raise HoldBuild('No usable channel/country catalog or cached metadata')
    if not sources['index'] and not old_pool:
        raise HoldBuild('No usable current index or trusted mirror history')

    astro_rows = sources.get('astro') or []
    my_public = sources.get('my_public') or []
    my_media = {row['id'].casefold(): dict(country='MY', brand='Astro', name=row['name'],
                access=row['access'], source='astro', language=catalog.ASTRO_LANGUAGES.get(row['id'].casefold()))
                for row in astro_rows}
    my_media.update({ident.casefold(): dict(country='MY', brand=brand, name=name,
                     language=language, source='my-public') for ident, name, brand, language, _ in my_public})
    pool = {}
    index_keys = set()
    excluded = 0

    def record(key, ident):
        nonlocal excluded
        if ident.casefold() in catalog.MY_CHANNEL_EXCLUSIONS:
            excluded += 1
            return None
        if key in pool:
            return pool[key]
        old = old_pool.get(key, {})
        info = my_media.get(ident.casefold()) or meta.get(ident.casefold())
        # Use cached Astro labels for the scoped legacy mirrors. Other IDs
        # still need catalog metadata unless that catalog is unavailable.
        cached = old.get('meta', {})
        if not info and (not meta or cached.get('source') in ('astro', 'my-public')):
            info = cached
        if not info or info.get('excluded') or info['country'] not in countries:
            excluded += 1
            return None
        rec = dict(meta=info, logo=old.get('logo', ''), primary=old.get('primary', ''), cands={})
        pool[key] = rec
        return rec

    def add(key, rec, channel, feed, url, ua, ref, logo, rank, seen):
        if not catalog.candidate_url(url):
            return
        if rec['meta'].get('source') == 'astro' and (
                rec['meta'].get('access') == 'PPV' or (key, host(url)) in astro_quality.WRONG_CHANNELS):
            return
        if logo and catalog.is_http_logo(logo):
            rec['logo'] = logo
        ua, ref = catalog.playback(ua, ref)
        prior = old_pool.get(key, {}).get('cands', {}).get(url, {})
        candidate = dict(url=url, id=channel + ('@' + feed if feed else ''), ua=ua, referrer=ref,
                         rank=rank, seen=seen, ok=prior.get('ok', 0),
                         working_ua=prior.get('working_ua', ''))
        rec['cands'].setdefault(url, candidate)

    for channel, feed, url, ua, ref, logo, _ in sources['index'] or []:
        if key := catalog.feed_key(channel, feed):
            if rec := record(key, channel):
                index_keys.add(key)
                add(key, rec, channel, feed, url, ua, ref, logo, 0, now)

    for row in astro_rows:
        ident = row['id']
        key = catalog.feed_key(ident, '')
        if key and (rec := record(key, ident)):
            add(key, rec, ident, '', row['url'], row['ua'], row['referrer'], row['logo'], 0, now)

    for ident, _, _, _, url in my_public:
        key = catalog.feed_key(ident, '')
        if key and (rec := record(key, ident)):
            add(key, rec, ident, '', url, None, catalog.MY_PUBLIC_REFERRERS.get(ident), '', 0, now)
            for mirror in catalog.MY_PUBLIC_MIRRORS.get(ident, ()):
                add(key, rec, ident, '', mirror, None, None, '', 1, now)

    for key, old in old_pool.items():
        record(key, key.partition('@')[0])
        if key not in pool:
            continue
        for url, c in old['cands'].items():
            if now - max(c['seen'], c['ok']) > HISTORY_TTL:
                continue
            channel, _, feed = c['id'].partition('@')
            if catalog.feed_key(channel, feed) == key:
                add(key, pool[key], channel, feed, url, c['ua'], c['referrer'], '', 2, c['seen'])

    for channel, feed, url, ua, ref, _, _ in catalog.stream_rows(sources['mirrors'] or []):
        key = catalog.feed_key(channel, feed)
        # Mirror data adds alternates, not unlisted streams/feed markets.
        if key and key in pool:
            rec = pool[key]
            previous = rec['cands'].get(url)
            if previous and previous['rank'] == 2:
                del rec['cands'][url]
            add(key, rec, channel, feed, url, ua, ref, '', 1, now)

    # Migration: only explicitly attributed upstream history is trusted. The
    # old 'prev' source mixed current public URLs with third-party bundles.
    if state.get('version') == 3:
        for old in state.get('channels', {}).values():
            channel, _, feed = old['tvg_id'].partition('@')
            key = catalog.feed_key(channel, feed)
            if not key or key not in index_keys:
                continue
            live = set(old.get('live', []))
            for url, c in old['cands'].items():
                if c.get('src') != 'iptv-org' or url not in live:
                    continue
                opts = dict(o.partition('=')[::2] for o in c.get('opts', []))
                add(key, pool[key], channel, feed, url, opts.get('#EXTVLCOPT:http-user-agent'),
                    opts.get('#EXTVLCOPT:http-referrer'), '', 2, now)

    for key, rec in list(pool.items()):
        candidates = list(rec['cands'].values())
        # Preserve up to two proven historical options while reserving room for
        # fresh source candidates. Prefer a previously successful primary.
        historical = sorted((c for c in candidates if c['rank'] == 2 and c['ok']),
                            key=lambda c: (c['url'] != rec['primary'], -c['ok'], c['url']))[:2]
        # Rotate unproven mirror choices, so a long list of dead endpoints
        # cannot permanently hide a healthy candidate beyond the cap.
        rotation = random.Random(f'{key}:{now // 10_800}')
        tie_break = {url: rotation.random() for url in sorted(rec['cands'])}
        ordered = sorted(candidates, key=lambda c: (c['rank'], not bool(c['ok']), -c['ok'],
                                                    -catalog.quality(c['id']), tie_break[c['url']]))
        reserved = {c['url'] for c in historical}
        keep = [c for c in ordered if c['url'] not in reserved][:MIRROR_LIMIT - len(historical)] + historical
        if not keep:
            del pool[key]
        else:
            rec['cands'] = {c['url']: c for c in keep}
    return pool, countries, excluded


def check(profile, preferred='', *, live_only=False):
    url, explicit, ref = profile
    uas = tuple(dict.fromkeys(ua for ua in (explicit, preferred, probes.UA_VLC, probes.UA_BROWSER) if ua))
    options = {'live_only': True} if live_only else {}
    ua, kind = probes.verified_profile(url, uas, referrer=ref or None, **options)
    return (ua, kind) if ua else None


def host(url):
    return urlsplit(url).hostname or ''


def run_checks(profiles, check_one, threads, host_limit=6, phase=''):
    """Use bounded global and per-host concurrency without blocking worker slots."""
    queues = defaultdict(deque)
    for profile in profiles:
        queues[host(profile[0])].append(profile)
    ready = deque(queues)
    running = Counter()
    checks = {}
    next_report = time.monotonic() + 60
    with cf.ThreadPoolExecutor(max_workers=threads) as ex:
        pending = {}
        while ready or pending:
            while ready and len(pending) < threads:
                key = ready.popleft()
                profile = queues[key].popleft()
                pending[ex.submit(check_one, profile)] = key, profile
                running[key] += 1
                if queues[key] and running[key] < host_limit:
                    ready.append(key)
            done, _ = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for task in done:
                key, profile = pending.pop(task)
                if queues[key] and running[key] == host_limit:
                    ready.append(key)
                running[key] -= 1
                checks[profile] = task.result()
            if phase and time.monotonic() >= next_report:
                print(f'[probe] {phase}: {len(checks)}/{len(profiles)} checked', flush=True)
                next_report = time.monotonic() + 60
    return checks


def confirm_malaysia(pool, alive, threads):
    """Decode the restored Astro and new Malaysian sources, not just prefixes."""
    local = sorted({p for rec in pool.values() if rec['meta'].get('source') in ('astro', 'my-public')
                    for c in rec['cands'].values() if (p := catalog.profile(c)) in alive})
    if not local:
        return alive
    if not astro_quality.available():
        raise HoldBuild('Install FFmpeg (including ffprobe) and Tesseract to audit Malaysian video')

    def work(profile):
        url, _, ref = profile
        ua = alive[profile][0]
        return astro_quality.verify(url, ua, ref or None)

    checked = run_checks(local, work, min(threads, 16), host_limit=3)
    reasons = Counter(reason for _, reason in checked.values())
    print(f'[my-tv] content audit: {dict(sorted(reasons.items()))}', flush=True)
    return {p: result for p, result in alive.items() if p not in checked or checked[p][0]}


def probe(pool, now, threads):
    jobs, by_host = {}, defaultdict(list)
    primaries = set()
    for rec in pool.values():
        for c in rec['cands'].values():
            p = catalog.profile(c)
            if p not in jobs:
                by_host[host(c['url'])].append(p)
                jobs[p] = c['working_ua']
            if c['url'] == rec['primary']:
                primaries.add(p)
    sample, rest = [], {}
    for key, group in sorted(by_host.items()):
        other = sorted(p for p in group if p not in primaries)
        random.Random(f'{key}:{now // 3600}').shuffle(other)
        n = max(3, min(12, len(group) // 12))
        sample.extend([p for p in group if p in primaries] + other[:n])
        if other[n:]:
            rest[key] = other[n:]
    print(f'[probe] {len(jobs)} profiles on {len(by_host)} hosts; first pass {len(sample)}', flush=True)
    def work(p):
        return check(p, jobs[p])
    results = run_checks(sample, work, threads, phase='first pass')
    responsive = {host(p[0]) for p, result in results.items() if result}
    remaining = [p for key, profiles in rest.items() if key in responsive for p in profiles]
    print(f'[probe] second pass {len(remaining)}; {len(jobs) - len(sample) - len(remaining)} deferred', flush=True)
    results.update(run_checks(remaining, work, threads, phase='second pass'))
    alive = confirm_malaysia(pool, {p: result for p, result in results.items() if result}, threads)
    return alive, {'candidate_profiles': len(jobs), 'probed_profiles': len(results),
                   'verified_profiles': len(alive), 'deferred_profiles': len(jobs) - len(results)}


def select(pool, alive, now):
    options = {}
    for key, rec in pool.items():
        live = []
        for c in rec['cands'].values():
            if result := alive.get(catalog.profile(c)):
                c['ok'], c['working_ua'] = now, result[0]
                live.append(c)
        if live:
            options[key] = sorted(live, key=lambda c: (c['url'] != rec['primary'], c['rank'],
                                                      -catalog.quality(c['id']), c['url']))
    selected, used = {}, set()
    for key in sorted(options, key=lambda k: (len(options[k]), options[k][0]['rank'], k)):
        rec = pool[key]
        for c in options[key]:
            if c['url'] not in used:
                used.add(c['url'])
                selected[key] = c
                break
    return selected, len(options) - len(selected)


def coverage_guard(previous, country_counts, available=None, relax=False):
    """Hold a bad release, but never chase a baseline the sources cannot reach.

    available is what the current sources could still supply per country, so a
    baseline that shrank upstream (or that a source no longer lists) cannot hold
    the build forever. relax lets a stale release accept a smaller healthy build.
    """
    count = sum(country_counts.values())
    if not count:
        raise HoldBuild('No verified streams')
    baseline = previous.get('live_channels', 0)
    if available:
        baseline = min(baseline, sum(available.values()))
    floor = MIN_COVERAGE_RELAXED if relax else MIN_COVERAGE
    if count < baseline * floor:
        raise HoldBuild(f'Global coverage dropped to {count}/{baseline}; keeping last good release')
    regressions = [f'{cc}: {country_counts.get(cc, 0)}/{min(n, available.get(cc, n)) if available else n}'
                   for cc, n in sorted(previous.get('country_counts', {}).items())
                   if n >= 30 and country_counts.get(cc, 0)
                   < (min(n, available.get(cc, n)) if available else n) * MIN_MAJOR_COUNTRY_COVERAGE]
    if regressions:
        if not relax:
            raise HoldBuild('Major country coverage dropped: ' + ', '.join(regressions))
        print('[relax] accepting lower coverage: ' + ', '.join(regressions), flush=True)


def release_age(previous, now):
    try:
        checked = datetime.fromisoformat(previous.get('checked_at') or '')
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        return now - checked.timestamp()
    except (TypeError, ValueError):
        return None


def audit(candidates, seed, threads, size=AUDIT_SIZE):
    sample = random.Random(seed).sample(list(candidates), min(size, len(candidates)))
    profiles = [(c['url'], c['working_ua'], c['referrer']) for c in sample]
    def work(p):
        url, ua, ref = p
        for _ in range(2):
            if probes.validate_url(url, [ua], referrer=ref or None)[0]:
                return True
        return False
    outcomes = run_checks(profiles, work, min(threads, 32))
    passed = sum(outcomes.values())
    print(f'[audit] {passed}/{len(sample)} playback profiles re-verified', flush=True)
    if not sample or passed * 10 < len(sample) * 9:
        raise HoldBuild('Playback audit below 90%; keeping last good release')
    return {'passed': passed, 'checked': len(sample)}


def display_name(key, rec, candidate):
    feed = candidate['id'].partition('@')[2]
    language = rec['meta'].get('language')
    access = rec['meta'].get('access')
    return (rec['meta']['name'] + (f' ({feed})' if '@' in key else '')
            + (f' [{language}]' if language else '') + (f' [{access}]' if access else ''))


def m3u_entry(key, rec, candidate, group):
    name = catalog.text(display_name(key, rec, candidate))
    attrs = f'tvg-id="{candidate["id"]}" tvg-name="{name}" group-title="{catalog.text(group)}"'
    if catalog.is_http_logo(rec.get('logo', '')):
        attrs += f' tvg-logo="{rec["logo"]}"'
    lines = [f'#EXTINF:-1 {attrs},{name}']
    ua = candidate['working_ua']
    if ua != probes.UA_VLC or candidate['ua']:
        lines.append(f'#EXTVLCOPT:http-user-agent={ua}')
    if candidate['referrer']:
        lines.append(f'#EXTVLCOPT:http-referrer={candidate["referrer"]}')
    return '\n'.join(lines + [candidate['url'], ''])


def alphabetical(value):
    folded = unicodedata.normalize('NFKD', value.casefold())
    plain = ''.join(c for c in folded if not unicodedata.combining(c))
    return tuple(int(part) if i % 2 else part for i, part in enumerate(re.split(r'([0-9]+)', plain)))


def output(path, countries, pool, selected, stats, *, subscription_state=None, category_rows=None):
    (path / 'by-country').mkdir(parents=True)
    grouped = defaultdict(list)
    for key, candidate in selected.items():
        rec = pool[key]
        grouped[rec['meta']['country']].append((key, rec, candidate))
    header = '#EXTM3U\n'
    index = []
    with (path / 'world.m3u').open('w', encoding='utf-8') as world:
        world.write(header)
        if category_rows:
            for name, rows in category_rows.items():
                world.write(''.join(rows))
        for code in sorted(grouped, key=lambda k: (k != 'MY', alphabetical(countries[k]), k)):
            name = countries[code]
            brands = defaultdict(list)
            # M3U has one flat group field. In the worldwide view this is
            # strictly the country; a separate playlist shows its brand view.
            for key, rec, candidate in sorted(grouped[code], key=lambda item: (
                    alphabetical(display_name(*item)), item[0])):
                world.write(m3u_entry(key, rec, candidate, name))
                brand = catalog.country_brand(code, rec['meta']['brand'])
                brands[brand].append((key, rec, candidate))
            rel = f'by-country/{code.lower()}.m3u'
            brand_order = sorted(brands, key=lambda b: (b == catalog.OTHER_BRAND, alphabetical(b), b))
            with (path / rel).open('w', encoding='utf-8') as one:
                one.write(header)
                for brand in brand_order:
                    for key, rec, candidate in brands[brand]:
                        one.write(m3u_entry(key, rec, candidate, brand))
            index.append(dict(code=code, name=name, playlist=rel, channels=len(grouped[code]),
                              brands={b: len(brands[b]) for b in brand_order}))
    if sum(item['channels'] for item in index) != stats['live_channels']:
        raise HoldBuild('Country index does not match global playlist')
    if subscription_state is not None:
        (path / subscriptions.GUIDE_FILE).write_text(
            subscriptions.markdown(subscription_state, alphabetical), encoding='utf-8')
        for item in index:
            if item['code'] == 'MY':
                item['subscriptions'] = {'Astro': {
                    'access': 'subscription', 'channel_count': len(subscription_state['channels']),
                    'guide': subscriptions.GUIDE_FILE, 'status': subscription_state['status'],
                }}
                break
    for filename, data in [('index.json', index), ('stats.json', stats)]:
        body = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=filename == 'stats.json')
        (path / filename).write_text(body + '\n', encoding='utf-8')


def refresh_categories(path, previous_dist, source_path, threads):
    """Only reviewed routes can enter the genre views, independently of World."""
    try:
        pool, groups = genres.load(source_path)
    except (OSError, ValueError) as exc:
        raise HoldBuild(f'Could not load category sources: {exc}') from exc
    if set(groups.values()) != set(genres.GROUPS):
        raise HoldBuild('Category sources must contain both Movies and Sports')
    dest = path / 'by-category'
    previous = previous_dist / 'by-category' / 'en-ms.m3u'
    baseline = genres.seed_primaries(pool, groups, previous)
    jobs = sorted({catalog.profile(c) for rec in pool.values() for c in rec['cands'].values()})
    results = run_checks(jobs, lambda p: check(p, live_only=True), min(threads, 32),
                         host_limit=4, phase='movies/sports')
    alive = {p: result for p, result in results.items() if result}
    selected, _ = select(pool, alive, int(time.time()))
    grouped = defaultdict(list)
    for key, c in selected.items():
        grouped[groups[key]].append((key, pool[key], c))
    for cat in genres.GROUPS:
        count = len(grouped[cat])
        if not count or count < baseline[cat] * MIN_CATEGORY_COVERAGE:
            raise HoldBuild(f'{genres.GROUPS[cat]} coverage dropped to {count}/{baseline[cat]}; '
                            'keeping last good release')
    dest.mkdir(parents=True)
    index, entries, rows_by_name = [], [], {}
    for cat, name in genres.GROUPS.items():
        rows = [m3u_entry(*item, name) for item in sorted(grouped[cat], key=lambda item: (
            alphabetical(display_name(*item)), item[0]))]
        filename = f'{cat}.m3u'
        (dest / filename).write_text('#EXTM3U\n' + ''.join(rows), encoding='utf-8')
        index.append(dict(name=name, playlist=filename, channels=len(rows)))
        entries.extend(rows)
        rows_by_name[name] = rows
    (dest / 'en-ms.m3u').write_text('#EXTM3U\n' + ''.join(entries), encoding='utf-8')
    (dest / 'index.json').write_text(json.dumps(index, indent=2) + '\n', encoding='utf-8')
    counts = {row['name']: row['channels'] for row in index}
    print(f'[categories] {counts} ({len(alive)}/{len(jobs)} live profiles)', flush=True)
    return counts, rows_by_name


def install(root, stage):
    """Replace only after all gates pass, preserving old files on I/O error."""
    dist = root / 'dist'
    backup = stage / 'previous'
    if dist.exists():
        dist.rename(backup)
    try:
        (stage / 'dist').rename(dist)
        os.replace(stage / 'state.json.gz', root / 'state.json.gz')
    except OSError:
        if dist.exists():
            shutil.rmtree(dist)
        if backup.exists():
            backup.rename(dist)
        raise


def rebuild(root, threads, *, genre_source=None):
    now = int(datetime.now(timezone.utc).timestamp())
    state = load_state(root / 'state.json.gz')
    sources = fetch_sources()
    pool, countries, excluded = assemble(state, sources, now)
    alive, metrics = probe(pool, now, threads)
    selected, duplicates = select(pool, alive, now)
    counts = Counter(pool[key]['meta']['country'] for key in selected)
    previous = state.get('stats', {})
    stats_path = root / 'dist' / 'stats.json'
    if stats_path.is_file():
        previous = json.loads(stats_path.read_text(encoding='utf-8'))
    available = Counter(pool[key]['meta']['country'] for key in pool)
    age = release_age(previous, now)
    stale = age is not None and age > STALE_HOLD_SECONDS
    if stale:
        print(f'[relax] published release is {age / 3600:.1f}h old; coverage gate relaxed', flush=True)
    coverage_guard(previous, counts, available, relax=stale)
    audit_stats = audit([selected[k] for k in sorted(selected)], now // 3600, threads)
    switched = sum(pool[key]['primary'] not in ('', c['url']) for key, c in selected.items())
    for key, c in selected.items():
        pool[key]['primary'] = c['url']
    checked_at = datetime.fromtimestamp(now, timezone.utc).isoformat()
    subscription_state = subscriptions.refresh(state.get('subscriptions', {}), datetime.now(timezone.utc).isoformat())
    stats = dict(metrics, live_channels=len(selected), candidate_feeds=len(pool), primary_switches=switched,
                 duplicate_urls_collapsed=duplicates, country_counts=dict(counts), countries=len(counts),
                 excluded_rows=excluded, audit=audit_stats,
                 astro_verified_channels=sum(pool[key]['meta']['country'] == 'MY'
                     and pool[key]['meta']['brand'] == 'Astro' for key in selected),
                 astro_checked_at=checked_at,
                 sources={key: len(rows) if rows is not None else None for key, rows in sources.items()},
                 checked_at=checked_at)
    with tempfile.TemporaryDirectory(prefix='.heal-', dir=root) as tmp:
        stage = Path(tmp)
        category_rows = None
        if genre_source is not None:
            stats['category_counts'], category_rows = refresh_categories(
                stage / 'dist', root / 'dist', genre_source, threads)
        output(stage / 'dist', countries, pool, selected, stats,
               subscription_state=subscription_state, category_rows=category_rows)
        with gzip.open(stage / 'state.json.gz', 'wt', encoding='utf-8', compresslevel=5) as f:
            json.dump(dict(version=STATE_VERSION, countries=countries, feeds=pool, stats=stats,
                           subscriptions=subscription_state), f,
                      ensure_ascii=False, separators=(',', ':'), sort_keys=True)
        install(root, stage)
    print(f'[out] {len(selected)} verified feeds, {len(counts)} countries, {len(alive)} verified profiles', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT, help='directory holding state.json.gz and dist/')
    parser.add_argument('--threads', type=int, default=int(os.environ.get('THREADS', '160')))
    args = parser.parse_args()
    if args.threads < 1:
        parser.error('--threads must be positive')
    args.root.mkdir(parents=True, exist_ok=True)
    try:
        rebuild(args.root, args.threads, genre_source=ROOT / 'genre-sources.json')
    except HoldBuild as exc:
        print(f'[hold] {exc}', flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
